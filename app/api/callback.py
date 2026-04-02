"""
POST /callback — nhận kết quả từ KIE.AI khi task xong.
"""

import json
import logging
from fastapi import APIRouter, Request
from app.job_store import job_store

logger = logging.getLogger(__name__)
router = APIRouter()


def _extract(data: dict) -> tuple[str | None, str | None]:
    """Trả về (task_id, video_url)."""
    inner = data.get("data") or {}

    task_id = (
        data.get("taskId")
        or inner.get("taskId")
    )

    # Video URL — thử nhiều field khác nhau
    video_url = (
        data.get("outputUrl")
        or inner.get("outputUrl")
        or (data.get("output") or {}).get("url")
    )

    # resultJson (JSON string lồng bên trong)
    if not video_url:
        rj_str = inner.get("resultJson") or data.get("resultJson")
        if rj_str:
            try:
                rj = json.loads(rj_str)
                urls = rj.get("resultUrls") or rj.get("videoUrls") or []
                if urls:
                    video_url = urls[0]
            except (json.JSONDecodeError, TypeError):
                pass

    return task_id, video_url


@router.post("/callback")
async def callback_handler(request: Request):
    raw = await request.body()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Callback non-JSON body")
        return {"status": "ok"}

    logger.debug("Callback: %s", json.dumps(data, ensure_ascii=False)[:500])

    task_id, video_url = _extract(data)
    code     = data.get("code") or (data.get("data") or {}).get("code")
    is_error = bool(code) and str(code) not in ("200", "0", 200, 0)

    if not task_id:
        logger.warning("Callback missing taskId")
        return {"status": "ok"}

    if is_error:
        msg = data.get("msg") or "unknown error from KIE.AI"
        await job_store.reject(task_id, msg)
    elif video_url:
        await job_store.resolve(task_id, video_url)
    else:
        logger.warning("Callback has taskId but no video_url: %s", data)

    return {"status": "ok"}