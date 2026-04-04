"""
Video service — gọi KIE.AI (generate/extend/upscale) và APIFREE (lipsync).

Mỗi hàm submit trả về task_id.
Retry logic nằm ở executor.py — service chỉ lo gọi API đúng format.
"""

import asyncio
import logging
from typing import Optional

import httpx
from fastapi import HTTPException

from app.config import get_settings
from app.services.scheduler import Model, Resolution, VideoRequest

logger   = logging.getLogger(__name__)
settings = get_settings()

_KIE_HEADERS = lambda: {
    "Authorization": f"Bearer {settings.kie_api_key}",
    "Content-Type":  "application/json",
}
_APIFREE_HEADERS = lambda: {
    "Authorization": f"Bearer {settings.apifree_api_key}",
    "Content-Type":  "application/json",
}


async def _post(url: str, payload: dict, headers: dict, timeout: float = 30) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                status_code=e.response.status_code,
                detail=f"Upstream error {e.response.status_code}: {e.response.text[:300]}",
            )
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=f"Network error: {e}")


async def _get(url: str, headers: dict, timeout: float = 15) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _extract_kie_task_id(data: dict) -> str:
    task_id = (
        data.get("taskId")
        or (data.get("data") or {}).get("taskId")
        or data.get("id")
    )
    if not task_id:
        raise HTTPException(status_code=502, detail=f"No taskId in response: {data}")
    return task_id


# ── Lipsync (APIFREE) ─────────────────────────────────────────────────────────

async def submit_lipsync(req: VideoRequest, audio_url: str) -> str:
    """Submit lipsync → returns request_id. Polling riêng."""
    payload = {
        "model":             "skywork-ai/skyreels-v3/standard/single-avatar",
        "first_frame_image": req.images[0] if req.images else "",
        "audios":            [audio_url],
        "prompt":            req.merged_prompt,
    }
    url  = f"{settings.apifree_api_base}/v1/video/submit"
    data = await _post(url, payload, _APIFREE_HEADERS())
    request_id = (
        data.get("request_id")
        or (data.get("resp_data") or {}).get("request_id")
    )
    if not request_id:
        raise HTTPException(status_code=502, detail=f"No request_id from lipsync: {data}")
    logger.info("Lipsync submitted: %s", request_id)
    return request_id


async def poll_lipsync(request_id: str) -> str:
    """Poll lipsync status → trả video_url khi done."""
    poll_url   = f"{settings.apifree_api_base}/v1/video/{request_id}/status"
    result_url = f"{settings.apifree_api_base}/v1/video/{request_id}/result"
    timeout    = settings.lipsync_poll_timeout_seconds
    interval   = settings.lipsync_poll_interval_seconds
    elapsed    = 0.0

    while elapsed < timeout:
        await asyncio.sleep(interval)
        elapsed += interval
        try:
            status_data = await _get(poll_url, _APIFREE_HEADERS())
            status = (
                status_data.get("status")
                or (status_data.get("resp_data") or {}).get("status")
                or ""
            )
            if status == "success":
                result = await _get(result_url, _APIFREE_HEADERS())
                video_list = (
                    result.get("video_list")
                    or (result.get("resp_data") or {}).get("video_list")
                    or []
                )
                if not video_list:
                    raise HTTPException(status_code=502, detail="Lipsync done but no video_list")
                return video_list[0]
            if status in ("failed", "error"):
                raise HTTPException(status_code=502, detail=f"Lipsync failed: {status_data}")
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Lipsync poll error: %s", e)

    raise HTTPException(status_code=408, detail=f"Lipsync timeout after {timeout}s")


# ── Grok Generate ─────────────────────────────────────────────────────────────

def _grok_model_name(req: VideoRequest) -> str:
    if req.images:
        return "grok-imagine/image-to-video"
    return "grok-imagine/text-to-video"


def _grok_input(req: VideoRequest, ratio: str, resolution: str) -> dict:
    inp: dict = {
        "prompt":       req.merged_prompt,
        "mode":         "normal",
        "duration":     int(req.duration),
        "resolution":   resolution,
        "aspect_ratio": ratio,
    }
    if req.images:
        inp["image_urls"] = req.images
    return inp


async def submit_grok_generate(req: VideoRequest, ratio: str) -> str:
    resolution = req.resolution.value
    if req.request_type == "generate+upscale":
        resolution = "720p"

    payload = {
        "model":      _grok_model_name(req),
        "input":      _grok_input(req, ratio, resolution),
        "callBackUrl": settings.callback_url,
    }
    url  = f"{settings.kie_api_base}/api/v1/jobs/createTask"
    data = await _post(url, payload, _KIE_HEADERS())
    return _extract_kie_task_id(data)


# ── Grok Extend ───────────────────────────────────────────────────────────────

async def submit_grok_extend(req: VideoRequest, original_task_id: str) -> str:
    payload = {
        "model": "grok-imagine/extend",
        "input": {
            "task_id":      original_task_id,
            "prompt":       req.merged_prompt,
            "extend_at":    "0",
            "extend_times": str(min(10, max(6, int(req.duration)))),
        },
        "callBackUrl": settings.callback_url,
    }
    url  = f"{settings.kie_api_base}/api/v1/jobs/createTask"
    data = await _post(url, payload, _KIE_HEADERS())
    return _extract_kie_task_id(data)


# ── Veo 1080P — polling (GET, no callback) ───────────────────────────────────

class Veo1080pNotReadyError(Exception):
    """Raised when 1080p is not ready after max attempts — caller should fallback to 720p."""
    pass


async def poll_veo_1080p(task_id: str, index: int = 0,
                         max_attempts: int = 3, poll_interval: float = 30.0) -> str:
    """
    Poll GET /api/v1/veo/get-1080p-video until 1080p is ready.
    Returns video URL when done.
    Raises Veo1080pNotReadyError if not ready after max_attempts → caller fallbacks to 720p.
    Raises HTTPException on permanent auth/server error.
    """
    import logging as _logging
    _logger = _logging.getLogger(__name__)

    url = f"{settings.kie_api_base}/api/v1/veo/get-1080p-video"

    for attempt in range(max_attempts):
        await asyncio.sleep(poll_interval if attempt > 0 else 5.0)

        params = {"taskId": task_id, "index": index}
        _logger.info(
            "Polling 1080p (attempt %d/%d): GET %s?taskId=%s&index=%d",
            attempt + 1, max_attempts, url, task_id, index,
        )

        async with httpx.AsyncClient(timeout=30) as client:
            try:
                resp = await client.get(url, params=params, headers=_KIE_HEADERS())
                data = resp.json()
            except Exception as e:
                _logger.warning("1080p poll network error: %s", e)
                continue

        code = data.get("code")
        _logger.info("1080p poll response: code=%s msg=%s data=%s", code, data.get("msg", ""), data.get("data"))

        if code == 200:
            result_url = (data.get("data") or {}).get("resultUrl")
            if result_url:
                _logger.info("1080p ready: %s", result_url)
                return result_url
            continue

        # Hard errors — no point retrying
        if code in (401, 402, 404, 455, 500):
            raise HTTPException(
                status_code=502,
                detail=f"1080p poll permanent error code={code}: {data.get('msg')}",
            )
        # 422/429 — still processing, keep polling

    raise Veo1080pNotReadyError(
        f"1080p not ready after {max_attempts} attempts (taskId={task_id}) — fallback to 720p"
    )


# ── Veo 4K — POST with callback ───────────────────────────────────────────────

async def submit_veo_4k(task_id: str, index: int = 0) -> str:
    """
    POST /api/v1/veo/get-4k-video — triggers 4K generation.
    Returns taskId from response. Result comes via callback.
    """
    import logging as _logging
    _logger = _logging.getLogger(__name__)

    payload = {
        "taskId":      task_id,
        "index":       index,
        "callBackUrl": settings.callback_url,
    }
    url = f"{settings.kie_api_base}/api/v1/veo/get-4k-video"

    _logger.info(
        "Submitting 4K: POST %s  taskId=%s  callBackUrl=%s",
        url, task_id, settings.callback_url,
    )

    data = await _post(url, payload, _KIE_HEADERS())
    _logger.info("4K submit response: %s", data)

    # 4K may return 422 with resultUrls if already generated
    if data.get("code") == 422:
        inner = data.get("data") or {}
        result_urls = inner.get("resultUrls") or []
        if result_urls:
            _logger.info("4K already generated: %s", result_urls[0])
            return result_urls[0]   # return URL directly, not a task_id
        # still processing — task_id same as original
        task_id_4k = inner.get("taskId") or task_id
        _logger.info("4K still processing, taskId=%s", task_id_4k)
        return task_id_4k

    return _extract_kie_task_id(data)


# ── Veo Generate ──────────────────────────────────────────────────────────────

def _veo_generation_type(images: list[str]) -> str:
    if not images:
        return "TEXT_2_VIDEO"
    return "FIRST_AND_LAST_FRAMES_2_VIDEO"


async def submit_veo_generate(req: VideoRequest, ratio: str, veo_model: str = "veo3_fast") -> str:
    payload: dict = {
        "prompt":       req.merged_prompt,
        "model":        veo_model,
        "aspect_ratio": ratio,
        "callBackUrl":  settings.callback_url,
    }
    images = req.images[:2]  # Veo tối đa 2 ảnh
    if images:
        payload["imageUrls"]       = images
        payload["generationType"]  = _veo_generation_type(images)
    else:
        payload["generationType"]  = "TEXT_2_VIDEO"

    url  = f"{settings.kie_api_base}/api/v1/veo/generate"
    data = await _post(url, payload, _KIE_HEADERS())
    return _extract_kie_task_id(data)


# ── Veo Extend ────────────────────────────────────────────────────────────────

async def submit_veo_extend(req: VideoRequest, original_task_id: str, veo_model: str = "fast") -> str:
    payload = {
        "taskId":      original_task_id,
        "prompt":      req.merged_prompt,
        "model":       veo_model,
        "callBackUrl": settings.callback_url,
    }
    url  = f"{settings.kie_api_base}/api/v1/veo/extend"
    data = await _post(url, payload, _KIE_HEADERS())
    return _extract_kie_task_id(data)