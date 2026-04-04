# """
# Job store — quản lý trạng thái toàn bộ job tạo video.
# """

# import asyncio
# import logging
# import time
# from dataclasses import dataclass, field
# from datetime import datetime, timedelta
# from typing import Optional

# from app.services.scheduler import estimate_duration_seconds

# logger = logging.getLogger(__name__)


# @dataclass
# class RequestState:
#     request_id:    str
#     request_type:  str
#     status:        str = "pending"   # pending | running | done | failed | retrying
#     task_id:       Optional[str] = None   # KIE.AI task_id (720p for upscale flow)
#     task_id_720p:  Optional[str] = None   # saved 720p task_id for future upscale
#     video_url:     Optional[str] = None   # final video url (may be 720p fallback)
#     video_url_720p: Optional[str] = None  # 720p url saved for user to upscale later
#     error:         Optional[str] = None
#     attempt:       int = 0
#     scene_ids:     list[str] = field(default_factory=list)


# @dataclass
# class JobEntry:
#     job_id:              str
#     total_video_seconds: float
#     requests:            list[RequestState]
#     event:               asyncio.Event = field(default_factory=asyncio.Event)
#     progress_event:      asyncio.Event = field(default_factory=asyncio.Event)
#     started_at:          float = field(default_factory=time.monotonic)
#     estimated_seconds:   float = 0.0
#     status:              str = "running"
#     video_urls:          list[str] = field(default_factory=list)
#     # task_id của từng request, trả về cho user
#     task_ids:            dict[str, str] = field(default_factory=dict)  # req_id → task_id
#     created_at:          datetime = field(default_factory=datetime.utcnow)

#     def _elapsed(self) -> float:
#         return time.monotonic() - self.started_at

#     def calc_progress(self) -> int:
#         if self.status == "done":
#             return 100

#         # Chỉ tính các request thực sự (không tính internal _gen step)
#         real = [r for r in self.requests if not r.request_id.endswith("_gen")]
#         done  = sum(1 for r in real if r.status == "done")
#         total = len(real)
#         if total == 0:
#             return 0

#         elapsed   = self._elapsed()
#         estimated = self.estimated_seconds or 1
#         time_ratio = elapsed / estimated
#         req_ratio  = done / total

#         raw = (time_ratio * 0.6 + req_ratio * 0.4) * 100

#         if time_ratio > 1:
#             overshoot = (time_ratio - 1) * 10
#             raw = 90 + overshoot * 0.2

#         return min(95, max(0, int(raw)))

#     # Statuses considered terminal (job can proceed)
#     DONE_STATUSES = {"done", "failed", "done_fallback_720p"}

#     def all_done(self) -> bool:
#         # Bỏ qua các _gen internal step của upscale flow
#         real = [r for r in self.requests if not r.request_id.endswith("_gen")]
#         return all(r.status in self.DONE_STATUSES for r in real)

#     def notify_progress(self) -> None:
#         self.progress_event.set()
#         self.progress_event.clear()


# class JobStore:
#     def __init__(self, max_jobs: int = 20):
#         self._jobs: dict[str, JobEntry] = {}
#         self._task_map: dict[str, tuple[str, str]] = {}  # task_id → (job_id, req_id)
#         self._lock = asyncio.Lock()
#         self._max  = max_jobs

#     async def create(self, job_id: str, requests: list[RequestState], total_video_seconds: float) -> JobEntry:
#         async with self._lock:
#             if len(self._jobs) >= self._max:
#                 await self._evict()
#                 if len(self._jobs) >= self._max:
#                     raise RuntimeError(f"Server busy: max {self._max} jobs")
#             entry = JobEntry(
#                 job_id              = job_id,
#                 total_video_seconds = total_video_seconds,
#                 requests            = requests,
#                 estimated_seconds   = estimate_duration_seconds(total_video_seconds),
#             )
#             self._jobs[job_id] = entry
#             logger.info("Job created: %s (%d requests, ~%.0fs video, est %.0fs)",
#                         job_id, len(requests), total_video_seconds, entry.estimated_seconds)
#             return entry

#     async def get(self, job_id: str) -> Optional[JobEntry]:
#         async with self._lock:
#             return self._jobs.get(job_id)

#     async def pop(self, job_id: str) -> Optional[JobEntry]:
#         async with self._lock:
#             return self._jobs.pop(job_id, None)

#     async def register_task(self, job_id: str, req_id: str, task_id: str) -> None:
#         async with self._lock:
#             self._task_map[task_id] = (job_id, req_id)
#             job = self._jobs.get(job_id)
#             if job:
#                 for r in job.requests:
#                     if r.request_id == req_id:
#                         r.task_id = task_id
#                         r.status  = "running"
#                         break
#                 job.task_ids[req_id] = task_id
#             logger.info("Task registered: %s → job=%s req=%s", task_id, job_id, req_id)

#     async def resolve(self, task_id: str, video_url: str) -> bool:
#         async with self._lock:
#             mapping = self._task_map.pop(task_id, None)
#             if not mapping:
#                 logger.warning("Callback unknown task: %s", task_id)
#                 return False
#             job_id, req_id = mapping
#             job = self._jobs.get(job_id)
#             if not job:
#                 logger.warning("Job %s not found for task %s", job_id, task_id)
#                 return False
#             for r in job.requests:
#                 if r.request_id == req_id:
#                     r.status    = "done"
#                     r.video_url = video_url
#                     break

#             logger.info("Task resolved: %s → %s (job %s)", task_id, video_url[:60], job_id)
#             job.notify_progress()

#             if job.all_done():
#                 job.video_urls = [r.video_url for r in job.requests
#                                   if r.video_url and not r.request_id.endswith("_gen")]
#                 job.status = "done"
#                 job.event.set()
#             return True

#     async def reject(self, task_id: str, error: str) -> bool:
#         async with self._lock:
#             mapping = self._task_map.pop(task_id, None)
#             if not mapping:
#                 return False
#             job_id, req_id = mapping
#             job = self._jobs.get(job_id)
#             if not job:
#                 return False
#             for r in job.requests:
#                 if r.request_id == req_id:
#                     r.status = "failed"
#                     r.error  = error
#                     break
#             logger.warning("Task rejected: %s — %s", task_id, error)
#             job.notify_progress()
#             if job.all_done():
#                 job.video_urls = [r.video_url for r in job.requests
#                                   if r.video_url and not r.request_id.endswith("_gen")]
#                 job.status = "done"
#                 job.event.set()
#             return True

#     async def set_retrying(self, job_id: str, req_id: str, attempt: int) -> None:
#         async with self._lock:
#             job = self._jobs.get(job_id)
#             if not job:
#                 return
#             for r in job.requests:
#                 if r.request_id == req_id:
#                     r.status  = "retrying"
#                     r.attempt = attempt
#                     break
#             job.notify_progress()

#     async def _evict(self, ttl: int = 300) -> None:
#         cutoff  = datetime.utcnow() - timedelta(seconds=ttl)
#         expired = [k for k, v in self._jobs.items() if v.created_at < cutoff]
#         for k in expired:
#             del self._jobs[k]
#         if expired:
#             logger.info("Evicted %d expired jobs", len(expired))


# job_store = JobStore()
"""
Job store — quản lý trạng thái toàn bộ job tạo video.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from app.services.scheduler import estimate_duration_seconds

logger = logging.getLogger(__name__)


@dataclass
class RequestState:
    request_id:    str
    request_type:  str
    status:        str = "pending"   # pending | running | done | failed | retrying
    task_id:       Optional[str] = None   # KIE.AI task_id (720p for upscale flow)
    task_id_720p:  Optional[str] = None   # saved 720p task_id for future upscale
    video_url:     Optional[str] = None   # final video url (may be 720p fallback)
    video_url_720p: Optional[str] = None  # 720p url saved for user to upscale later
    error:         Optional[str] = None
    attempt:       int = 0
    scene_ids:     list[str] = field(default_factory=list)


@dataclass
class JobEntry:
    job_id:              str
    total_video_seconds: float
    requests:            list[RequestState]
    event:               asyncio.Event = field(default_factory=asyncio.Event)
    progress_event:      asyncio.Event = field(default_factory=asyncio.Event)
    started_at:          float = field(default_factory=time.monotonic)
    estimated_seconds:   float = 0.0
    status:              str = "running"
    video_urls:          list[str] = field(default_factory=list)
    # task_id của từng request, trả về cho user
    task_ids:            dict[str, str] = field(default_factory=dict)  # req_id → task_id
    created_at:          datetime = field(default_factory=datetime.utcnow)

    def _elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def calc_progress(self) -> int:
        if self.status == "done":
            return 100

        # Chỉ tính các request thực sự (không tính internal _gen step)
        real = [r for r in self.requests if not r.request_id.endswith("_gen")]
        done  = sum(1 for r in real if r.status in self.DONE_STATUSES)
        total = len(real)
        if total == 0:
            return 0

        elapsed   = self._elapsed()
        estimated = self.estimated_seconds or 1
        time_ratio = elapsed / estimated
        req_ratio  = done / total

        raw = (time_ratio * 0.6 + req_ratio * 0.4) * 100

        if time_ratio > 1:
            overshoot = (time_ratio - 1) * 10
            raw = 90 + overshoot * 0.2

        return min(95, max(0, int(raw)))

    # Statuses considered terminal (job can proceed)
    DONE_STATUSES = {"done", "failed", "done_fallback_720p"}

    def all_done(self) -> bool:
        # Bỏ qua các _gen internal step của upscale flow
        real = [r for r in self.requests if not r.request_id.endswith("_gen")]
        return all(r.status in self.DONE_STATUSES for r in real)

    def notify_progress(self) -> None:
        self.progress_event.set()
        self.progress_event.clear()


class JobStore:
    def __init__(self, max_jobs: int = 20):
        self._jobs: dict[str, JobEntry] = {}
        self._task_map: dict[str, tuple[str, str]] = {}  # task_id → (job_id, req_id)
        self._lock = asyncio.Lock()
        self._max  = max_jobs

    async def create(self, job_id: str, requests: list[RequestState], total_video_seconds: float) -> JobEntry:
        async with self._lock:
            if len(self._jobs) >= self._max:
                await self._evict()
                if len(self._jobs) >= self._max:
                    raise RuntimeError(f"Server busy: max {self._max} jobs")
            entry = JobEntry(
                job_id              = job_id,
                total_video_seconds = total_video_seconds,
                requests            = requests,
                estimated_seconds   = estimate_duration_seconds(total_video_seconds),
            )
            self._jobs[job_id] = entry
            logger.info("Job created: %s (%d requests, ~%.0fs video, est %.0fs)",
                        job_id, len(requests), total_video_seconds, entry.estimated_seconds)
            return entry

    async def get(self, job_id: str) -> Optional[JobEntry]:
        async with self._lock:
            return self._jobs.get(job_id)

    async def pop(self, job_id: str) -> Optional[JobEntry]:
        async with self._lock:
            return self._jobs.pop(job_id, None)

    async def register_task(self, job_id: str, req_id: str, task_id: str) -> None:
        async with self._lock:
            self._task_map[task_id] = (job_id, req_id)
            job = self._jobs.get(job_id)
            if job:
                for r in job.requests:
                    if r.request_id == req_id:
                        r.task_id = task_id
                        r.status  = "running"
                        break
                job.task_ids[req_id] = task_id
            logger.info("Task registered: %s → job=%s req=%s", task_id, job_id, req_id)

    async def resolve(self, task_id: str, video_url: str) -> bool:
        async with self._lock:
            mapping = self._task_map.pop(task_id, None)
            if not mapping:
                logger.warning("Callback unknown task: %s", task_id)
                return False
            job_id, req_id = mapping
            job = self._jobs.get(job_id)
            if not job:
                logger.warning("Job %s not found for task %s", job_id, task_id)
                return False
            for r in job.requests:
                if r.request_id == req_id:
                    r.status    = "done"
                    r.video_url = video_url
                    break

            logger.info("Task resolved: %s → %s (job %s)", task_id, video_url[:60], job_id)
            job.notify_progress()

            if job.all_done():
                # Set event to unblock executor's _wait_for_req
                # Do NOT set job.status = "done" here — executor does that
                # after finishing post-processing (audio merge, Directus upload)
                job.event.set()
            return True

    async def reject(self, task_id: str, error: str) -> bool:
        async with self._lock:
            mapping = self._task_map.pop(task_id, None)
            if not mapping:
                return False
            job_id, req_id = mapping
            job = self._jobs.get(job_id)
            if not job:
                return False
            for r in job.requests:
                if r.request_id == req_id:
                    r.status = "failed"
                    r.error  = error
                    break
            logger.warning("Task rejected: %s — %s", task_id, error)
            job.notify_progress()
            if job.all_done():
                # Same as resolve: set event for executor, don't set status
                job.event.set()
            return True

    async def set_retrying(self, job_id: str, req_id: str, attempt: int) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            for r in job.requests:
                if r.request_id == req_id:
                    r.status  = "retrying"
                    r.attempt = attempt
                    break
            job.notify_progress()

    async def _evict(self, ttl: int = 300) -> None:
        cutoff  = datetime.utcnow() - timedelta(seconds=ttl)
        expired = [k for k, v in self._jobs.items() if v.created_at < cutoff]
        for k in expired:
            del self._jobs[k]
        if expired:
            logger.info("Evicted %d expired jobs", len(expired))


job_store = JobStore()