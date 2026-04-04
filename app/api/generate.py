
"""
POST /generate  → trả job_id + execution plan preview ngay
GET /generate/stream/{job_id}  → SSE: progress + video per request + done
"""

import asyncio
import json
import logging
import uuid
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.schemas import VideoGenerateRequest, JobCreatedResponse
from app.job_store import RequestState, job_store
from app.services.scheduler import parse_payload, schedule, calc_totals
from app.services.executor import execute_plan
from app.services import mongo_service as mongo
from app.services import job_logger as jlog
from app.config import get_settings

logger   = logging.getLogger(__name__)
router   = APIRouter()
settings = get_settings()


@router.post("/generate", response_model=JobCreatedResponse)
async def generate(req: VideoGenerateRequest):
    job_id = str(uuid.uuid4())

    # ── Tách audio_url khỏi scene non-lipsync ────────────────────────────────
    # Dump 1 lần duy nhất, deepcopy để tránh shared reference
    import copy
    all_scenes_dump = req.model_dump()["scenes"]

    # scenes_input_with_audio: bản đầy đủ với audio_url gốc (dùng để merge sau)
    scenes_input_with_audio = copy.deepcopy(all_scenes_dump)

    # scenes_raw: xóa audio_url khỏi non-lipsync (gửi vào scheduler/prompt)
    scenes_raw = copy.deepcopy(all_scenes_dump)
    non_lipsync_audio: dict[str, str] = {}
    for scene in scenes_raw:
        if scene.get("scene_type") != "lipsync" and scene.get("audio_url"):
            non_lipsync_audio[scene["scene_id"]] = scene["audio_url"]
            scene["audio_url"] = None

    req_data = req.model_dump()
    req_data["scenes"] = scenes_raw

    try:
        payload = parse_payload(req_data)
        plan    = schedule(payload)
    except (ValueError, KeyError) as e:
        raise HTTPException(status_code=422, detail=str(e))

    if not plan:
        raise HTTPException(status_code=422, detail="No video requests generated from scenes")

    total_video_seconds = sum(s.duration for s in payload.scenes)

    request_states = [
        RequestState(
            request_id   = vr.request_id,
            request_type = vr.request_type,
            scene_ids    = vr.scene_ids,
        )
        for vr in plan
    ]

    # audio_urls cho lipsync (APIFREE cần)
    audio_urls = {s.scene_id: s.audio_url for s in payload.scenes if s.audio_url}

    try:
        job = await job_store.create(job_id, request_states, total_video_seconds)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))

    total_credits, total_usd = calc_totals(plan)

    # ── Log execution plan to file ────────────────────────────────────────────
    payload_summary = {
        "ratio":             req.ratio,
        "resolution":        req.resolution,
        "model":             req.model or "auto",
        "scene_count":       len(payload.scenes),
        "total_seconds":     total_video_seconds,
        "estimated_seconds": job.estimated_seconds,
    }
    jlog.log_plan(job_id, plan, payload_summary)

    # ── Save to MongoDB ───────────────────────────────────────────────────────
    mongo.save_job(job_id, {
        "status":            "running",
        "ratio":             req.ratio,
        "resolution":        req.resolution,
        "model":             req.model,
        "avatar_url":        req.avatar_url,
        "product_url":       req.product_url,
        "avatar_with_product_url": req.avatar_with_product_url,
        "total_video_seconds": total_video_seconds,
        "estimated_seconds": job.estimated_seconds,
        "cost_usd":          total_usd,
        "cost_credits":      total_credits,
        "requests": [
            {
                "request_id":   r.request_id,
                "request_type": r.request_type,
                "scene_ids":    r.scene_ids,
                "status":       "pending",
            }
            for r in request_states
        ],
        "scenes": [s.model_dump() for s in req.scenes],
    })

    # ── Build plan summary for response ──────────────────────────────────────
    plan_summary = [
        {
            "request_id":   vr.request_id,
            "request_type": vr.request_type,
            "scene_ids":    vr.scene_ids,
            "duration":     vr.duration,
            "is_extend":    vr.is_extend,
            "extend_from":  vr.extend_from,
            "images":       vr.images,
        }
        for vr in plan
    ]

    # ── Fire-and-forget executor ──────────────────────────────────────────────
    asyncio.create_task(
        execute_plan(
            job_id       = job_id,
            plan         = plan,
            job          = job,
            ratio        = req.ratio,
            audio_urls   = audio_urls,
            veo_model    = req.veo_model,
            scenes_input = scenes_input_with_audio,
        )
    )

    logger.info("Job %s: %d requests, %.0fs video, est %.0fs, ~$%.3f",
                job_id, len(plan), total_video_seconds, job.estimated_seconds, total_usd)

    return JobCreatedResponse(
        job_id            = job_id,
        total_requests    = len(plan),
        estimated_seconds = job.estimated_seconds,
        plan              = plan_summary,
        cost_usd          = round(total_usd, 4),
        cost_credits      = total_credits,
    )


@router.get("/generate/stream/{job_id}")
async def stream_job(job_id: str):
    """
    SSE events:
      ping      → keepalive
      progress  → {job_id, progress, status, requests: [{request_id, status, task_id, scene_ids}]}
      video     → {request_id, scene_ids, video_url, task_id}
      done      → {job_id, video_urls, task_ids, total}
      error     → {detail}
    """
    async def event_generator():
        timeout       = settings.task_timeout_seconds
        keepalive     = settings.sse_keepalive_seconds
        elapsed       = 0
        sent_videos:  set[str] = set()
        last_progress = -1

        while elapsed < timeout:
            job = await job_store.get(job_id)
            if job is None:
                yield _sse("error", {"detail": f"Job {job_id} not found or expired"})
                return

            # Push video mới xong (cả done và done_fallback_720p)
            for r in job.requests:
                if (r.status in ("done", "done_fallback_720p") and r.request_id not in sent_videos
                        and r.video_url and not r.request_id.endswith("_gen")):
                    sent_videos.add(r.request_id)
                    yield _sse("video", {
                        "request_id": r.request_id,
                        "scene_ids":  r.scene_ids,
                        "video_url":  r.video_url,
                        "task_id":    r.task_id,
                    })

            # Push progress
            progress = job.calc_progress()
            if progress != last_progress:
                last_progress = progress
                yield _sse("progress", {
                    "job_id":   job_id,
                    "progress": progress,
                    "status":   job.status,
                    "requests": [
                        {
                            "request_id":   r.request_id,
                            "request_type": r.request_type,
                            "status":       r.status,
                            "task_id":      r.task_id,
                            "attempt":      r.attempt,
                            "scene_ids":    r.scene_ids,
                        }
                        for r in job.requests
                        if not r.request_id.endswith("_gen")
                    ],
                })

            # Done
            if job.status == "done":
                await job_store.pop(job_id)
                yield _sse("done", {
                    "job_id":     job_id,
                    "video_urls": job.video_urls,
                    "task_ids":   job.task_ids,
                    "total":      len(job.video_urls),
                    # clips: per-request info with task_id_720p for future upscale
                    "clips": [
                        {
                            "request_id":    r.request_id,
                            "scene_ids":     r.scene_ids,
                            "task_id":       r.task_id,
                            "task_id_720p":  r.task_id_720p,
                            "video_url":     r.video_url,
                            "video_url_720p": r.video_url_720p,
                            "status":        r.status,
                        }
                        for r in job.requests
                        if not r.request_id.endswith("_gen")
                    ],
                })
                return

            # Wait
            try:
                await asyncio.wait_for(
                    asyncio.shield(job.progress_event.wait()),
                    timeout=keepalive,
                )
            except asyncio.TimeoutError:
                elapsed += keepalive
                yield _sse("ping", {"elapsed": elapsed})

        await job_store.pop(job_id)
        yield _sse("error", {"detail": f"Timeout after {timeout}s"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":               "no-cache",
            "X-Accel-Buffering":           "no",
            "Connection":                  "keep-alive",
            "Access-Control-Allow-Origin": "*",
        },
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"