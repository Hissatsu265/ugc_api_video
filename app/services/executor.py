# """
# Executor — chạy execution plan với concurrent execution.

# Logic song song:
#   - Tất cả request KHÔNG có is_extend → gửi đồng thời (asyncio.gather)
#   - Request có is_extend=True → chờ extend_from xong rồi mới gửi
#   - generate+upscale → 2-step tuần tự bên trong, nhưng song song với request khác

# Dependency graph đơn giản:
#   - Mỗi req có thể có extend_from → 1 parent tối đa
#   - Không có circular dependency (scheduler đảm bảo)
# """

# import asyncio
# import logging
# from typing import Optional

# from fastapi import HTTPException

# from app.config import get_settings
# from app.job_store import JobEntry, RequestState, job_store
# from app.services.scheduler import Model, VideoRequest
# from app.services import video_service as svc
# from app.services import mongo_service as mongo
# from app.services import job_logger as jlog

# logger   = logging.getLogger(__name__)
# settings = get_settings()


# # ── Wait helper ───────────────────────────────────────────────────────────────

# async def _wait_for_req(job: JobEntry, req_state: RequestState) -> Optional[str]:
#     """Chờ callback về cho 1 request. Polling mỗi 3s."""
#     timeout  = settings.task_timeout_seconds
#     waited   = 0.0
#     interval = 3.0

#     while waited < timeout:
#         for r in job.requests:
#             if r.request_id == req_state.request_id:
#                 if r.status == "done":
#                     return r.video_url
#                 if r.status == "failed":
#                     return None
#         await asyncio.sleep(interval)
#         waited += interval

#     logger.warning("Timeout waiting for req %s", req_state.request_id)
#     return None


# # ── Submit with retry ─────────────────────────────────────────────────────────

# async def _submit_with_retry(
#     job_id:    str,
#     req:       VideoRequest,
#     req_state: RequestState,
#     submit_fn,                  # async () → task_id (và dict payload để log)
#     job:       JobEntry,
#     api_name:  str,
# ) -> Optional[str]:
#     """Submit 1 request với retry. Trả về video_url hoặc None."""
#     max_retries = settings.max_retries
#     delay       = settings.retry_delay_seconds

#     for attempt in range(max_retries + 1):
#         if attempt > 0:
#             await job_store.set_retrying(job_id, req.request_id, attempt)
#             logger.info("Retry %d/%d: %s", attempt, max_retries, req.request_id)
#             await asyncio.sleep(delay)

#         try:
#             task_id, payload_for_log = await submit_fn(attempt)
#             jlog.log_submit(job_id, req.request_id, attempt, api_name, payload_for_log)

#             await job_store.register_task(job_id, req.request_id, task_id)
#             req_state.attempt = attempt

#             # Update MongoDB: running
#             mongo.update_request_status(job_id, req.request_id, {
#                 "status":  "running",
#                 "task_id": task_id,
#                 "attempt": attempt,
#             })

#             video_url = await _wait_for_req(job, req_state)

#             if video_url:
#                 jlog.log_result(job_id, req.request_id, task_id, video_url, None)
#                 mongo.update_request_status(job_id, req.request_id, {
#                     "status":    "done",
#                     "video_url": video_url,
#                     "task_id":   task_id,
#                 })
#                 return video_url

#             # Failed → retry nếu còn lượt
#             if attempt < max_retries:
#                 logger.warning("req %s failed at attempt %d, retrying...", req.request_id, attempt)
#                 continue
#             jlog.log_result(job_id, req.request_id, task_id, None, "callback returned failed")
#             return None

#         except HTTPException as e:
#             logger.error("Submit HTTP error (attempt %d) %s: %s", attempt, req.request_id, e.detail)
#             if attempt >= max_retries:
#                 jlog.log_result(job_id, req.request_id, None, None, e.detail)
#                 await job_store.reject(req_state.task_id or f"_fake_{req.request_id}", e.detail)
#                 mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": e.detail})
#                 return None
#         except Exception as e:
#             logger.exception("Unexpected error %s", req.request_id)
#             if attempt >= max_retries:
#                 err = str(e)
#                 jlog.log_result(job_id, req.request_id, None, None, err)
#                 await job_store.reject(req_state.task_id or f"_fake_{req.request_id}", err)
#                 mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": err})
#                 return None

#     return None


# # ── Single request runners ────────────────────────────────────────────────────

# async def _run_lipsync(job_id: str, req: VideoRequest, req_state: RequestState,
#                        job: JobEntry, audio_url: str) -> Optional[str]:
#     max_retries = settings.max_retries
#     for attempt in range(max_retries + 1):
#         if attempt > 0:
#             await job_store.set_retrying(job_id, req.request_id, attempt)
#             await asyncio.sleep(settings.retry_delay_seconds)
#         try:
#             payload_log = {
#                 "model": "skywork-ai/skyreels-v3/standard/single-avatar",
#                 "first_frame_image": req.images[0] if req.images else "",
#                 "audios": [audio_url],
#                 "prompt": req.merged_prompt[:200],
#             }
#             jlog.log_submit(job_id, req.request_id, attempt, "APIFREE /v1/video/submit", payload_log)

#             lipsync_id = await svc.submit_lipsync(req, audio_url)
#             req_state.task_id = lipsync_id
#             req_state.status  = "running"
#             mongo.update_request_status(job_id, req.request_id, {"status": "running", "task_id": lipsync_id})

#             video_url = await svc.poll_lipsync(lipsync_id)
#             if video_url:
#                 req_state.status    = "done"
#                 req_state.video_url = video_url
#                 jlog.log_result(job_id, req.request_id, lipsync_id, video_url, None)
#                 mongo.update_request_status(job_id, req.request_id, {"status": "done", "video_url": video_url})
#                 job.notify_progress()
#                 return video_url
#         except HTTPException as e:
#             logger.error("Lipsync attempt %d failed: %s", attempt, e.detail)
#             if attempt >= max_retries:
#                 req_state.status = "failed"
#                 req_state.error  = e.detail
#                 jlog.log_result(job_id, req.request_id, None, None, e.detail)
#                 mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": e.detail})
#                 job.notify_progress()
#     return None


# async def _run_upscale(job_id: str, req: VideoRequest, req_state: RequestState,
#                        job: JobEntry, ratio: str, veo_model: str) -> Optional[str]:
#     """2-step: generate 720p → upscale. Tuần tự bên trong nhưng song song với request khác."""
#     # Step 1: generate 720p
#     gen_req_id = req.request_id + "_gen"
#     gen_state  = RequestState(request_id=gen_req_id, request_type="generate_720p", scene_ids=req.scene_ids)
#     job.requests.append(gen_state)

#     task_id_720p = None
#     for attempt in range(settings.max_retries + 1):
#         if attempt > 0:
#             await asyncio.sleep(settings.retry_delay_seconds)
#         try:
#             async def gen_submit(_attempt):
#                 t = await svc.submit_veo_generate(req, ratio, veo_model)
#                 return t, {"model": veo_model, "prompt": req.merged_prompt[:100], "ratio": ratio, "resolution": "720p"}
#             t, log_payload = await gen_submit(attempt)
#             jlog.log_submit(job_id, gen_req_id, attempt, "KIE /api/v1/veo/generate (720p)", log_payload)
#             await job_store.register_task(job_id, gen_req_id, t)
#             url = await _wait_for_req(job, gen_state)
#             if url:
#                 task_id_720p = t
#                 break
#         except Exception as e:
#             logger.error("generate+upscale gen step attempt %d: %s", attempt, e)

#     if not task_id_720p:
#         req_state.status = "failed"
#         req_state.error  = "Generate 720p step failed"
#         mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": "Generate 720p step failed"})
#         job.notify_progress()
#         return None

#     # ── Step 2: upscale to target resolution ────────────────────────────────
#     target_res = req.resolution.value  # "1080p" or "4k"
#     logger.info(
#         "Starting upscale to %s using task_id=%s",
#         target_res, task_id_720p,
#     )

#     if target_res == "1080p":
#         # 1080P: GET polling (no callback), max 3 attempts × 30s
#         # Save 720p task_id always so user can retry upscale later
#         req_state.task_id_720p   = task_id_720p
#         req_state.video_url_720p = gen_state.video_url   # 720p video url from step 1

#         log_payload = {
#             "endpoint": "GET /api/v1/veo/get-1080p-video",
#             "taskId": task_id_720p,
#             "index": 0,
#         }
#         jlog.log_submit(job_id, req.request_id, 0, "KIE GET /api/v1/veo/get-1080p-video", log_payload)
#         logger.info(
#             "Upscale 1080p request: GET https://api.kie.ai/api/v1/veo/get-1080p-video?taskId=%s&index=0",
#             task_id_720p,
#         )

#         from app.services.video_service import Veo1080pNotReadyError
#         try:
#             video_url = await svc.poll_veo_1080p(task_id_720p, max_attempts=3, poll_interval=30.0)
#             req_state.status    = "done"
#             req_state.task_id   = task_id_720p
#             req_state.video_url = video_url
#             jlog.log_result(job_id, req.request_id, task_id_720p, video_url, None)
#             mongo.update_request_status(job_id, req.request_id, {
#                 "status":        "done",
#                 "video_url":     video_url,
#                 "task_id":       task_id_720p,
#                 "task_id_720p":  task_id_720p,
#                 "video_url_720p": req_state.video_url_720p,
#             })
#             job.notify_progress()
#             return video_url

#         except Veo1080pNotReadyError as e:
#             # Not ready in time — fallback to 720p video, save task_id for later
#             fallback_url = req_state.video_url_720p or gen_state.video_url
#             logger.warning(
#                 "1080p not ready (%s) — fallback to 720p: %s | task_id saved: %s",
#                 e, fallback_url, task_id_720p,
#             )
#             req_state.status    = "done"          # job succeeds with 720p
#             req_state.task_id   = task_id_720p
#             req_state.video_url = fallback_url
#             req_state.error     = f"1080p fallback: {e}"
#             jlog.log_result(job_id, req.request_id, task_id_720p, fallback_url,
#                             f"1080p not ready — returned 720p")
#             mongo.update_request_status(job_id, req.request_id, {
#                 "status":         "done_fallback_720p",
#                 "video_url":      fallback_url,
#                 "task_id":        task_id_720p,
#                 "task_id_720p":   task_id_720p,
#                 "video_url_720p": fallback_url,
#                 "note":           "1080p not ready — user can retry upscale with task_id_720p",
#             })
#             job.notify_progress()
#             return fallback_url

#         except Exception as e:
#             logger.error("1080p upscale error: %s", e)
#             # Still fallback to 720p instead of failing
#             fallback_url = req_state.video_url_720p or gen_state.video_url
#             if fallback_url:
#                 logger.warning("Fallback to 720p: %s", fallback_url)
#                 req_state.status    = "done"
#                 req_state.task_id   = task_id_720p
#                 req_state.video_url = fallback_url
#                 req_state.error     = f"1080p error fallback: {e}"
#                 mongo.update_request_status(job_id, req.request_id, {
#                     "status": "done_fallback_720p", "video_url": fallback_url,
#                     "task_id_720p": task_id_720p, "video_url_720p": fallback_url,
#                 })
#                 job.notify_progress()
#                 return fallback_url
#             req_state.status = "failed"
#             req_state.error  = str(e)
#             mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": str(e)})
#             job.notify_progress()
#             return None

#     else:  # 4k — POST with callback
#         for attempt in range(settings.max_retries + 1):
#             if attempt > 0:
#                 await asyncio.sleep(settings.retry_delay_seconds)
#             try:
#                 log_payload = {
#                     "endpoint": "POST /api/v1/veo/get-4k-video",
#                     "taskId": task_id_720p,
#                     "callBackUrl": settings.callback_url,
#                 }
#                 jlog.log_submit(job_id, req.request_id, attempt, "KIE POST /api/v1/veo/get-4k-video", log_payload)
#                 logger.info(
#                     "Upscale 4K request: POST https://api.kie.ai/api/v1/veo/get-4k-video  taskId=%s  callBackUrl=%s",
#                     task_id_720p, settings.callback_url,
#                 )

#                 result = await svc.submit_veo_4k(task_id_720p)

#                 # submit_veo_4k may return a direct URL (already done) or a task_id
#                 if result.startswith("http"):
#                     video_url = result
#                     req_state.status    = "done"
#                     req_state.task_id   = task_id_720p
#                     req_state.video_url = video_url
#                     jlog.log_result(job_id, req.request_id, task_id_720p, video_url, None)
#                     mongo.update_request_status(job_id, req.request_id, {
#                         "status": "done", "video_url": video_url, "task_id": task_id_720p,
#                     })
#                     job.notify_progress()
#                     return video_url

#                 # task_id returned — wait for callback
#                 upscale_task_id = result
#                 await job_store.register_task(job_id, req.request_id, upscale_task_id)
#                 video_url = await _wait_for_req(job, req_state)
#                 if video_url:
#                     req_state.status = "done"
#                     jlog.log_result(job_id, req.request_id, upscale_task_id, video_url, None)
#                     mongo.update_request_status(job_id, req.request_id, {
#                         "status": "done", "video_url": video_url, "task_id": upscale_task_id,
#                     })
#                     job.notify_progress()
#                     return video_url

#             except Exception as e:
#                 logger.error("4K upscale attempt %d: %s", attempt, e)

#         req_state.status = "failed"
#         req_state.error  = "4K upscale failed after retries"
#         mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": "4K upscale failed"})
#         job.notify_progress()
#         return None


# async def _run_generate(job_id: str, req: VideoRequest, req_state: RequestState,
#                         job: JobEntry, ratio: str, veo_model: str,
#                         completed: dict[str, str]) -> Optional[str]:
#     """Grok/Veo generate hoặc extend."""

#     def _build_submit_fn():
#         if req.is_extend and req.extend_from and req.extend_from in completed:
#             # Lấy task_id của request cha
#             original_task_id = None
#             for r in job.requests:
#                 if r.request_id == req.extend_from and r.task_id:
#                     original_task_id = r.task_id
#                     break
#             if not original_task_id:
#                 # Fallback nếu không tìm được task_id
#                 logger.warning("Cannot find task_id for extend_from=%s, skipping extend", req.extend_from)

#             if original_task_id:
#                 if req.model == Model.GROK:
#                     async def fn(attempt):
#                         t = await svc.submit_grok_extend(req, original_task_id)
#                         return t, {"model": "grok-imagine/extend", "task_id": original_task_id,
#                                    "prompt": req.merged_prompt[:100], "extend_times": str(int(req.duration))}
#                     return fn, "KIE /api/v1/jobs/createTask (extend)"
#                 else:
#                     vm = veo_model.replace("veo3_", "")
#                     async def fn(attempt):
#                         t = await svc.submit_veo_extend(req, original_task_id, vm)
#                         return t, {"model": vm, "taskId": original_task_id, "prompt": req.merged_prompt[:100]}
#                     return fn, "KIE /api/v1/veo/extend"

#         # Normal generate
#         if req.model == Model.GROK:
#             async def fn(attempt):
#                 t = await svc.submit_grok_generate(req, ratio)
#                 return t, {"model": "grok-imagine", "prompt": req.merged_prompt[:100],
#                            "images": req.images, "duration": int(req.duration)}
#             return fn, "KIE /api/v1/jobs/createTask (grok)"
#         else:
#             async def fn(attempt):
#                 t = await svc.submit_veo_generate(req, ratio, veo_model)
#                 return t, {"model": veo_model, "prompt": req.merged_prompt[:100], "images": req.images[:2]}
#             return fn, "KIE /api/v1/veo/generate"

#     submit_fn, api_name = _build_submit_fn()
#     return await _submit_with_retry(job_id, req, req_state, submit_fn, job, api_name)


# # ── Main executor ─────────────────────────────────────────────────────────────

# async def execute_plan(
#     job_id:       str,
#     plan:         list[VideoRequest],
#     job:          JobEntry,
#     ratio:        str,
#     audio_urls:   dict[str, str],
#     veo_model:    str = "veo3_fast",
#     scenes_input: list | None = None,
# ) -> None:
#     """
#     Chạy execution plan với concurrent execution.
#     scenes_input: raw scene dicts từ request (có audio_url + duration) để merge audio.
#     """
#     from app.services.audio_service import merge_single, merge_multi, build_scene_audio_list

#     completed: dict[str, str] = {}
#     done_events: dict[str, asyncio.Event] = {req.request_id: asyncio.Event() for req in plan}

#     async def run_one(req: VideoRequest) -> None:
#         req_state = next((r for r in job.requests if r.request_id == req.request_id), None)
#         if not req_state:
#             logger.error("RequestState not found: %s", req.request_id)
#             return

#         # Nếu là extend → chờ parent xong trước
#         if req.is_extend and req.extend_from:
#             parent_event = done_events.get(req.extend_from)
#             if parent_event:
#                 logger.info("%s waiting for parent %s...", req.request_id, req.extend_from)
#                 await parent_event.wait()
#                 # Nếu parent failed → skip
#                 if req.extend_from not in completed:
#                     req_state.status = "failed"
#                     req_state.error  = f"Parent {req.extend_from} failed, skipping extend"
#                     logger.warning("Skipping %s: parent failed", req.request_id)
#                     done_events[req.request_id].set()
#                     job.notify_progress()
#                     return

#         # Chạy theo type
#         if req.request_type == "lipsync":
#             audio_url = next((audio_urls.get(sid) for sid in req.scene_ids if audio_urls.get(sid)), None)
#             if not audio_url:
#                 req_state.status = "failed"
#                 req_state.error  = "Missing audio_url"
#                 logger.error("No audio_url for lipsync %s", req.request_id)
#                 done_events[req.request_id].set()
#                 job.notify_progress()
#                 return
#             video_url = await _run_lipsync(job_id, req, req_state, job, audio_url)

#         elif req.request_type == "generate+upscale":
#             video_url = await _run_upscale(job_id, req, req_state, job, ratio, veo_model)

#         else:  # generate
#             video_url = await _run_generate(job_id, req, req_state, job, ratio, veo_model, completed)

#         if video_url:
#             # ── Audio merge ───────────────────────────────────────────────
#             # Lipsync không merge (APIFREE đã có audio sẵn)
#             if req.request_type != "lipsync" and scenes_input:
#                 try:
#                     audio_scenes = build_scene_audio_list(
#                         req.scene_ids, scenes_input
#                     )
#                     if audio_scenes:
#                         logger.info(
#                             "Merging audio for %s: %d track(s)",
#                             req.request_id, len(audio_scenes),
#                         )
#                         if len(audio_scenes) == 1:
#                             merged = await merge_single(
#                                 video_url, audio_scenes[0]["audio_url"]
#                             )
#                         else:
#                             merged = await merge_multi(video_url, audio_scenes)
#                         video_url = f"file://{merged}"
#                         # Update req_state.video_url với bản đã merge
#                         for r in job.requests:
#                             if r.request_id == req.request_id:
#                                 r.video_url = video_url
#                                 break
#                         logger.info("Audio merge done: %s", merged)
#                 except Exception as e:
#                     logger.error(
#                         "Audio merge failed for %s: %s — using original video",
#                         req.request_id, e,
#                     )

#             completed[req.request_id] = video_url

#         # Set event để unblock các request đang chờ extend từ cái này
#         done_events[req.request_id].set()

#     # Launch tất cả concurrent — asyncio.gather + dependency handled bên trong run_one
#     await asyncio.gather(*[run_one(req) for req in plan], return_exceptions=True)

#     # ── Finalize: collect clip paths (theo đúng thứ tự plan) ────────────────
#     # req_id → local path (hoặc remote URL nếu chưa merge)
#     clip_paths_ordered: list[str] = []
#     for req in plan:
#         if req.request_id.endswith("_gen"):
#             continue
#         for r in job.requests:
#             if r.request_id == req.request_id and r.video_url:
#                 # video_url là "file://..." nếu đã merge, hoặc remote URL nếu không có audio
#                 path = r.video_url.replace("file://", "") if r.video_url.startswith("file://") else None
#                 if path:
#                     clip_paths_ordered.append(path)
#                 else:
#                     # Remote URL — download về để concat
#                     clip_paths_ordered.append(r.video_url)
#                 break

#     final_url: str | None = None

#     if clip_paths_ordered:
#         try:
#             from app.services.audio_service import concat_videos, _download, _safe_remove
#             from app.services.directus_service import upload_video
#             from pathlib import Path

#             # Download các remote URL về local trước khi concat
#             local_clips: list[str] = []
#             downloaded_tmp: list[Path] = []
#             for cp in clip_paths_ordered:
#                 if cp.startswith("http"):
#                     local = await _download(cp, ".mp4")
#                     local_clips.append(str(local))
#                     downloaded_tmp.append(local)
#                 else:
#                     local_clips.append(cp)

#             # Concat
#             final_local = await concat_videos(local_clips)

#             # Upload lên Directus
#             import uuid as _uuid
#             fname = f"video_{job_id[:8]}_{_uuid.uuid4().hex[:6]}.mp4"
#             final_url = await upload_video(final_local, filename=fname)

#             # Dọn tmp
#             _safe_remove(Path(final_local))
#             for p in downloaded_tmp:
#                 _safe_remove(p)
#             # Dọn các clip đã merge
#             for cp in clip_paths_ordered:
#                 if not cp.startswith("http"):
#                     _safe_remove(Path(cp))

#             logger.info("Final video uploaded: %s", final_url)

#         except Exception as e:
#             logger.error("Concat/upload failed: %s — returning individual clips", e)
#             final_url = None

#     if not job.event.is_set():
#         job.video_urls = [final_url] if final_url else [
#             r.video_url for r in job.requests
#             if r.video_url and not r.request_id.endswith("_gen")
#         ]
#         job.status = "done"
#         job.event.set()
#         job.notify_progress()
#     else:
#         # event đã set từ job_store.resolve — cập nhật video_urls với final
#         if final_url:
#             job.video_urls = [final_url]

#     # Build clips summary — includes task_id + 720p info for future upscale
#     clips_summary = [
#         {
#             "request_id":    r.request_id,
#             "request_type":  r.request_type,
#             "status":        r.status,
#             "task_id":       r.task_id,
#             "task_id_720p":  r.task_id_720p,   # always set for upscale flow
#             "video_url":     r.video_url,
#             "video_url_720p": r.video_url_720p, # 720p fallback url
#             "error":         r.error,
#             "attempt":       r.attempt,
#             "scene_ids":     r.scene_ids,
#         }
#         for r in job.requests if not r.request_id.endswith("_gen")
#     ]

#     # Log + MongoDB final update
#     jlog.log_job_done(job_id, job.video_urls)
#     mongo.update_job(job_id, {
#         "status":     job.status,
#         "video_urls": job.video_urls,
#         "task_ids":   job.task_ids,
#         "clips":      clips_summary,   # full clip info including 720p task_ids
#         "requests":   clips_summary,
#     })

#     logger.info("Job %s done. Videos: %d / %d requests",
#                 job_id, len(job.video_urls), len(plan))
"""
Executor — chạy execution plan với concurrent execution.

Logic song song:
  - Tất cả request KHÔNG có is_extend → gửi đồng thời (asyncio.gather)
  - Request có is_extend=True → chờ extend_from xong rồi mới gửi
  - generate+upscale → 2-step tuần tự bên trong, nhưng song song với request khác

Dependency graph đơn giản:
  - Mỗi req có thể có extend_from → 1 parent tối đa
  - Không có circular dependency (scheduler đảm bảo)
"""

import asyncio
import logging
from typing import Optional

from fastapi import HTTPException

from app.config import get_settings
from app.job_store import JobEntry, RequestState, job_store
from app.services.scheduler import Model, VideoRequest
from app.services import video_service as svc
from app.services import mongo_service as mongo
from app.services import job_logger as jlog

logger   = logging.getLogger(__name__)
settings = get_settings()


# ── Wait helper ───────────────────────────────────────────────────────────────

async def _wait_for_req(job: JobEntry, req_state: RequestState) -> Optional[str]:
    """Chờ callback về cho 1 request. Polling mỗi 3s."""
    timeout  = settings.task_timeout_seconds
    waited   = 0.0
    interval = 3.0

    while waited < timeout:
        for r in job.requests:
            if r.request_id == req_state.request_id:
                if r.status == "done":
                    return r.video_url
                if r.status == "failed":
                    return None
        await asyncio.sleep(interval)
        waited += interval

    logger.warning("Timeout waiting for req %s", req_state.request_id)
    return None


# ── Submit with retry ─────────────────────────────────────────────────────────

async def _submit_with_retry(
    job_id:    str,
    req:       VideoRequest,
    req_state: RequestState,
    submit_fn,                  # async () → task_id (và dict payload để log)
    job:       JobEntry,
    api_name:  str,
) -> Optional[str]:
    """Submit 1 request với retry. Trả về video_url hoặc None."""
    max_retries = settings.max_retries
    delay       = settings.retry_delay_seconds

    for attempt in range(max_retries + 1):
        if attempt > 0:
            await job_store.set_retrying(job_id, req.request_id, attempt)
            logger.info("Retry %d/%d: %s", attempt, max_retries, req.request_id)
            await asyncio.sleep(delay)

        try:
            task_id, payload_for_log = await submit_fn(attempt)
            jlog.log_submit(job_id, req.request_id, attempt, api_name, payload_for_log)

            await job_store.register_task(job_id, req.request_id, task_id)
            req_state.attempt = attempt

            # Update MongoDB: running
            mongo.update_request_status(job_id, req.request_id, {
                "status":  "running",
                "task_id": task_id,
                "attempt": attempt,
            })

            video_url = await _wait_for_req(job, req_state)

            if video_url:
                jlog.log_result(job_id, req.request_id, task_id, video_url, None)
                mongo.update_request_status(job_id, req.request_id, {
                    "status":    "done",
                    "video_url": video_url,
                    "task_id":   task_id,
                })
                return video_url

            # Failed → retry nếu còn lượt
            if attempt < max_retries:
                logger.warning("req %s failed at attempt %d, retrying...", req.request_id, attempt)
                continue
            jlog.log_result(job_id, req.request_id, task_id, None, "callback returned failed")
            return None

        except HTTPException as e:
            logger.error("Submit HTTP error (attempt %d) %s: %s", attempt, req.request_id, e.detail)
            if attempt >= max_retries:
                jlog.log_result(job_id, req.request_id, None, None, e.detail)
                await job_store.reject(req_state.task_id or f"_fake_{req.request_id}", e.detail)
                mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": e.detail})
                return None
        except Exception as e:
            logger.exception("Unexpected error %s", req.request_id)
            if attempt >= max_retries:
                err = str(e)
                jlog.log_result(job_id, req.request_id, None, None, err)
                await job_store.reject(req_state.task_id or f"_fake_{req.request_id}", err)
                mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": err})
                return None

    return None


# ── Single request runners ────────────────────────────────────────────────────

async def _run_lipsync(job_id: str, req: VideoRequest, req_state: RequestState,
                       job: JobEntry, audio_url: str) -> Optional[str]:
    max_retries = settings.max_retries
    for attempt in range(max_retries + 1):
        if attempt > 0:
            await job_store.set_retrying(job_id, req.request_id, attempt)
            await asyncio.sleep(settings.retry_delay_seconds)
        try:
            payload_log = {
                "model": "skywork-ai/skyreels-v3/standard/single-avatar",
                "first_frame_image": req.images[0] if req.images else "",
                "audios": [audio_url],
                "prompt": req.merged_prompt[:200],
            }
            jlog.log_submit(job_id, req.request_id, attempt, "APIFREE /v1/video/submit", payload_log)

            lipsync_id = await svc.submit_lipsync(req, audio_url)
            req_state.task_id = lipsync_id
            req_state.status  = "running"
            mongo.update_request_status(job_id, req.request_id, {"status": "running", "task_id": lipsync_id})

            video_url = await svc.poll_lipsync(lipsync_id)
            if video_url:
                req_state.status    = "done"
                req_state.video_url = video_url
                jlog.log_result(job_id, req.request_id, lipsync_id, video_url, None)
                mongo.update_request_status(job_id, req.request_id, {"status": "done", "video_url": video_url})
                job.notify_progress()
                return video_url
        except HTTPException as e:
            logger.error("Lipsync attempt %d failed: %s", attempt, e.detail)
            if attempt >= max_retries:
                req_state.status = "failed"
                req_state.error  = e.detail
                jlog.log_result(job_id, req.request_id, None, None, e.detail)
                mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": e.detail})
                job.notify_progress()
    return None


async def _run_upscale(job_id: str, req: VideoRequest, req_state: RequestState,
                       job: JobEntry, ratio: str, veo_model: str) -> Optional[str]:
    """2-step: generate 720p → upscale. Tuần tự bên trong nhưng song song với request khác."""
    # Step 1: generate 720p
    gen_req_id = req.request_id + "_gen"
    gen_state  = RequestState(request_id=gen_req_id, request_type="generate_720p", scene_ids=req.scene_ids)
    job.requests.append(gen_state)

    task_id_720p = None
    for attempt in range(settings.max_retries + 1):
        if attempt > 0:
            await asyncio.sleep(settings.retry_delay_seconds)
        try:
            async def gen_submit(_attempt):
                t = await svc.submit_veo_generate(req, ratio, veo_model)
                return t, {"model": veo_model, "prompt": req.merged_prompt[:100], "ratio": ratio, "resolution": "720p"}
            t, log_payload = await gen_submit(attempt)
            jlog.log_submit(job_id, gen_req_id, attempt, "KIE /api/v1/veo/generate (720p)", log_payload)
            await job_store.register_task(job_id, gen_req_id, t)
            url = await _wait_for_req(job, gen_state)
            if url:
                task_id_720p = t
                break
        except Exception as e:
            logger.error("generate+upscale gen step attempt %d: %s", attempt, e)

    if not task_id_720p:
        req_state.status = "failed"
        req_state.error  = "Generate 720p step failed"
        mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": "Generate 720p step failed"})
        job.notify_progress()
        return None

    # ── Step 2: upscale to target resolution ────────────────────────────────
    target_res = req.resolution.value  # "1080p" or "4k"
    logger.info(
        "Starting upscale to %s using task_id=%s",
        target_res, task_id_720p,
    )

    if target_res == "1080p":
        # 1080P: GET polling (no callback), max 3 attempts × 30s
        # Save 720p task_id always so user can retry upscale later
        req_state.task_id_720p   = task_id_720p
        req_state.video_url_720p = gen_state.video_url   # 720p video url from step 1

        log_payload = {
            "endpoint": "GET /api/v1/veo/get-1080p-video",
            "taskId": task_id_720p,
            "index": 0,
        }
        jlog.log_submit(job_id, req.request_id, 0, "KIE GET /api/v1/veo/get-1080p-video", log_payload)
        logger.info(
            "Upscale 1080p request: GET https://api.kie.ai/api/v1/veo/get-1080p-video?taskId=%s&index=0",
            task_id_720p,
        )

        from app.services.video_service import Veo1080pNotReadyError
        try:
            video_url = await svc.poll_veo_1080p(task_id_720p, max_attempts=3, poll_interval=30.0)
            req_state.status    = "done"
            req_state.task_id   = task_id_720p
            req_state.video_url = video_url
            jlog.log_result(job_id, req.request_id, task_id_720p, video_url, None)
            mongo.update_request_status(job_id, req.request_id, {
                "status":        "done",
                "video_url":     video_url,
                "task_id":       task_id_720p,
                "task_id_720p":  task_id_720p,
                "video_url_720p": req_state.video_url_720p,
            })
            job.notify_progress()
            return video_url

        except Veo1080pNotReadyError as e:
            # Not ready in time — fallback to 720p video, save task_id for later
            fallback_url = req_state.video_url_720p or gen_state.video_url
            logger.warning(
                "1080p not ready (%s) — fallback to 720p: %s | task_id saved: %s",
                e, fallback_url, task_id_720p,
            )
            req_state.status    = "done"          # job succeeds with 720p
            req_state.task_id   = task_id_720p
            req_state.video_url = fallback_url
            req_state.error     = f"1080p fallback: {e}"
            jlog.log_result(job_id, req.request_id, task_id_720p, fallback_url,
                            f"1080p not ready — returned 720p")
            mongo.update_request_status(job_id, req.request_id, {
                "status":         "done_fallback_720p",
                "video_url":      fallback_url,
                "task_id":        task_id_720p,
                "task_id_720p":   task_id_720p,
                "video_url_720p": fallback_url,
                "note":           "1080p not ready — user can retry upscale with task_id_720p",
            })
            job.notify_progress()
            return fallback_url

        except Exception as e:
            logger.error("1080p upscale error: %s", e)
            # Still fallback to 720p instead of failing
            fallback_url = req_state.video_url_720p or gen_state.video_url
            if fallback_url:
                logger.warning("Fallback to 720p: %s", fallback_url)
                req_state.status    = "done"
                req_state.task_id   = task_id_720p
                req_state.video_url = fallback_url
                req_state.error     = f"1080p error fallback: {e}"
                mongo.update_request_status(job_id, req.request_id, {
                    "status": "done_fallback_720p", "video_url": fallback_url,
                    "task_id_720p": task_id_720p, "video_url_720p": fallback_url,
                })
                job.notify_progress()
                return fallback_url
            req_state.status = "failed"
            req_state.error  = str(e)
            mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": str(e)})
            job.notify_progress()
            return None

    else:  # 4k — POST with callback
        for attempt in range(settings.max_retries + 1):
            if attempt > 0:
                await asyncio.sleep(settings.retry_delay_seconds)
            try:
                log_payload = {
                    "endpoint": "POST /api/v1/veo/get-4k-video",
                    "taskId": task_id_720p,
                    "callBackUrl": settings.callback_url,
                }
                jlog.log_submit(job_id, req.request_id, attempt, "KIE POST /api/v1/veo/get-4k-video", log_payload)
                logger.info(
                    "Upscale 4K request: POST https://api.kie.ai/api/v1/veo/get-4k-video  taskId=%s  callBackUrl=%s",
                    task_id_720p, settings.callback_url,
                )

                result = await svc.submit_veo_4k(task_id_720p)

                # submit_veo_4k may return a direct URL (already done) or a task_id
                if result.startswith("http"):
                    video_url = result
                    req_state.status    = "done"
                    req_state.task_id   = task_id_720p
                    req_state.video_url = video_url
                    jlog.log_result(job_id, req.request_id, task_id_720p, video_url, None)
                    mongo.update_request_status(job_id, req.request_id, {
                        "status": "done", "video_url": video_url, "task_id": task_id_720p,
                    })
                    job.notify_progress()
                    return video_url

                # task_id returned — wait for callback
                upscale_task_id = result
                await job_store.register_task(job_id, req.request_id, upscale_task_id)
                video_url = await _wait_for_req(job, req_state)
                if video_url:
                    req_state.status = "done"
                    jlog.log_result(job_id, req.request_id, upscale_task_id, video_url, None)
                    mongo.update_request_status(job_id, req.request_id, {
                        "status": "done", "video_url": video_url, "task_id": upscale_task_id,
                    })
                    job.notify_progress()
                    return video_url

            except Exception as e:
                logger.error("4K upscale attempt %d: %s", attempt, e)

        req_state.status = "failed"
        req_state.error  = "4K upscale failed after retries"
        mongo.update_request_status(job_id, req.request_id, {"status": "failed", "error": "4K upscale failed"})
        job.notify_progress()
        return None


async def _run_generate(job_id: str, req: VideoRequest, req_state: RequestState,
                        job: JobEntry, ratio: str, veo_model: str,
                        completed: dict[str, str]) -> Optional[str]:
    """Grok/Veo generate hoặc extend."""

    def _build_submit_fn():
        if req.is_extend and req.extend_from and req.extend_from in completed:
            # Lấy task_id của request cha
            original_task_id = None
            for r in job.requests:
                if r.request_id == req.extend_from and r.task_id:
                    original_task_id = r.task_id
                    break
            if not original_task_id:
                # Fallback nếu không tìm được task_id
                logger.warning("Cannot find task_id for extend_from=%s, skipping extend", req.extend_from)

            if original_task_id:
                if req.model == Model.GROK:
                    async def fn(attempt):
                        t = await svc.submit_grok_extend(req, original_task_id)
                        return t, {"model": "grok-imagine/extend", "task_id": original_task_id,
                                   "prompt": req.merged_prompt[:100], "extend_times": str(int(req.duration))}
                    return fn, "KIE /api/v1/jobs/createTask (extend)"
                else:
                    vm = veo_model.replace("veo3_", "")
                    async def fn(attempt):
                        t = await svc.submit_veo_extend(req, original_task_id, vm)
                        return t, {"model": vm, "taskId": original_task_id, "prompt": req.merged_prompt[:100]}
                    return fn, "KIE /api/v1/veo/extend"

        # Normal generate
        if req.model == Model.GROK:
            async def fn(attempt):
                t = await svc.submit_grok_generate(req, ratio)
                return t, {"model": "grok-imagine", "prompt": req.merged_prompt[:100],
                           "images": req.images, "duration": int(req.duration)}
            return fn, "KIE /api/v1/jobs/createTask (grok)"
        else:
            async def fn(attempt):
                t = await svc.submit_veo_generate(req, ratio, veo_model)
                return t, {"model": veo_model, "prompt": req.merged_prompt[:100], "images": req.images[:2]}
            return fn, "KIE /api/v1/veo/generate"

    submit_fn, api_name = _build_submit_fn()
    return await _submit_with_retry(job_id, req, req_state, submit_fn, job, api_name)


# ── Main executor ─────────────────────────────────────────────────────────────

async def execute_plan(
    job_id:       str,
    plan:         list[VideoRequest],
    job:          JobEntry,
    ratio:        str,
    audio_urls:   dict[str, str],
    veo_model:    str = "veo3_fast",
    scenes_input: list | None = None,
) -> None:
    """
    Chạy execution plan với concurrent execution.
    scenes_input: raw scene dicts từ request (có audio_url + duration) để merge audio.
    """
    from app.services.audio_service import merge_single, merge_multi, build_scene_audio_list

    completed: dict[str, str] = {}
    done_events: dict[str, asyncio.Event] = {req.request_id: asyncio.Event() for req in plan}

    async def run_one(req: VideoRequest) -> None:
        req_state = next((r for r in job.requests if r.request_id == req.request_id), None)
        if not req_state:
            logger.error("RequestState not found: %s", req.request_id)
            return

        # Nếu là extend → chờ parent xong trước
        if req.is_extend and req.extend_from:
            parent_event = done_events.get(req.extend_from)
            if parent_event:
                logger.info("%s waiting for parent %s...", req.request_id, req.extend_from)
                await parent_event.wait()
                # Nếu parent failed → skip
                if req.extend_from not in completed:
                    req_state.status = "failed"
                    req_state.error  = f"Parent {req.extend_from} failed, skipping extend"
                    logger.warning("Skipping %s: parent failed", req.request_id)
                    done_events[req.request_id].set()
                    job.notify_progress()
                    return

        # Chạy theo type
        if req.request_type == "lipsync":
            audio_url = next((audio_urls.get(sid) for sid in req.scene_ids if audio_urls.get(sid)), None)
            if not audio_url:
                req_state.status = "failed"
                req_state.error  = "Missing audio_url"
                logger.error("No audio_url for lipsync %s", req.request_id)
                done_events[req.request_id].set()
                job.notify_progress()
                return
            video_url = await _run_lipsync(job_id, req, req_state, job, audio_url)

        elif req.request_type == "generate+upscale":
            video_url = await _run_upscale(job_id, req, req_state, job, ratio, veo_model)

        else:  # generate
            video_url = await _run_generate(job_id, req, req_state, job, ratio, veo_model, completed)

        if video_url:
            # ── Audio merge ───────────────────────────────────────────────
            # Lipsync không merge (APIFREE đã có audio sẵn)
            if req.request_type != "lipsync" and scenes_input:
                try:
                    audio_scenes = build_scene_audio_list(
                        req.scene_ids, scenes_input
                    )
                    if audio_scenes:
                        logger.info(
                            "Merging audio for %s: %d track(s)",
                            req.request_id, len(audio_scenes),
                        )
                        if len(audio_scenes) == 1:
                            merged = await merge_single(
                                video_url, audio_scenes[0]["audio_url"]
                            )
                        else:
                            merged = await merge_multi(video_url, audio_scenes)
                        video_url = f"file://{merged}"
                        # Update req_state.video_url với bản đã merge
                        for r in job.requests:
                            if r.request_id == req.request_id:
                                r.video_url = video_url
                                break
                        logger.info("Audio merge done: %s", merged)
                except Exception as e:
                    logger.error(
                        "Audio merge failed for %s: %s — using original video",
                        req.request_id, e,
                    )

            completed[req.request_id] = video_url

        # Set event để unblock các request đang chờ extend từ cái này
        done_events[req.request_id].set()

    # Launch tất cả concurrent — asyncio.gather + dependency handled bên trong run_one
    await asyncio.gather(*[run_one(req) for req in plan], return_exceptions=True)

    # ── Finalize: collect clip paths (theo đúng thứ tự plan) ────────────────
    # req_id → local path (hoặc remote URL nếu chưa merge)
    clip_paths_ordered: list[str] = []
    for req in plan:
        if req.request_id.endswith("_gen"):
            continue
        for r in job.requests:
            if r.request_id == req.request_id and r.video_url:
                # video_url là "file://..." nếu đã merge, hoặc remote URL nếu không có audio
                path = r.video_url.replace("file://", "") if r.video_url.startswith("file://") else None
                if path:
                    clip_paths_ordered.append(path)
                else:
                    # Remote URL — download về để concat
                    clip_paths_ordered.append(r.video_url)
                break

    final_url: str | None = None

    if clip_paths_ordered:
        try:
            from app.services.audio_service import concat_videos, _download, _safe_remove
            from app.services.directus_service import upload_video
            from pathlib import Path

            # Download các remote URL về local trước khi concat
            local_clips: list[str] = []
            downloaded_tmp: list[Path] = []
            for cp in clip_paths_ordered:
                if cp.startswith("http"):
                    local = await _download(cp, ".mp4")
                    local_clips.append(str(local))
                    downloaded_tmp.append(local)
                else:
                    local_clips.append(cp)

            # Concat
            final_local = await concat_videos(local_clips)

            # Upload lên Directus
            import uuid as _uuid
            fname = f"video_{job_id[:8]}_{_uuid.uuid4().hex[:6]}.mp4"
            final_url = await upload_video(final_local, filename=fname)

            # Dọn tmp
            _safe_remove(Path(final_local))
            for p in downloaded_tmp:
                _safe_remove(p)
            # Dọn các clip đã merge
            for cp in clip_paths_ordered:
                if not cp.startswith("http"):
                    _safe_remove(Path(cp))

            logger.info("Final video uploaded: %s", final_url)

        except Exception as e:
            logger.error("Concat/upload failed: %s — returning individual clips", e)
            final_url = None

    # Always set video_urls and status here — this is the single source of truth
    # job.event may already be set by job_store.resolve() to unblock _wait_for_req
    # but job.status = "done" is ONLY set here, after all post-processing is complete
    job.video_urls = [final_url] if final_url else [
        r.video_url for r in job.requests
        if r.video_url and not r.request_id.endswith("_gen")
    ]
    job.status = "done"
    job.event.set()       # safe to call again even if already set
    job.notify_progress()

    # Build clips summary — includes task_id + 720p info for future upscale
    clips_summary = [
        {
            "request_id":    r.request_id,
            "request_type":  r.request_type,
            "status":        r.status,
            "task_id":       r.task_id,
            "task_id_720p":  r.task_id_720p,   # always set for upscale flow
            "video_url":     r.video_url,
            "video_url_720p": r.video_url_720p, # 720p fallback url
            "error":         r.error,
            "attempt":       r.attempt,
            "scene_ids":     r.scene_ids,
        }
        for r in job.requests if not r.request_id.endswith("_gen")
    ]

    # Log + MongoDB final update
    jlog.log_job_done(job_id, job.video_urls)
    mongo.update_job(job_id, {
        "status":     job.status,
        "video_urls": job.video_urls,
        "task_ids":   job.task_ids,
        "clips":      clips_summary,   # full clip info including 720p task_ids
        "requests":   clips_summary,
    })

    logger.info("Job %s done. Videos: %d / %d requests",
                job_id, len(job.video_urls), len(plan))