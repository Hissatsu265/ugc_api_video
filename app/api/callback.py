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
    """Trả về (task_id, video_url) — hỗ trợ nhiều format response của KIE.AI."""
    inner = data.get("data") or {}

    task_id = (
        data.get("taskId")
        or inner.get("taskId")
    )

    # ── Video URL — thử lần lượt theo độ ưu tiên ─────────────────────────────

    # 1. data.info.resultUrls[0] — Veo format
    info = inner.get("info") or {}
    result_urls = info.get("resultUrls") or info.get("result_urls") or []
    if result_urls:
        return task_id, result_urls[0]

    # 2. outputUrl trực tiếp
    video_url = data.get("outputUrl") or inner.get("outputUrl")
    if video_url:
        return task_id, video_url

    # 3. output.url
    video_url = (data.get("output") or {}).get("url")
    if video_url:
        return task_id, video_url

    # 4. resultJson (JSON string lồng bên trong) — Grok format cũ
    rj_str = inner.get("resultJson") or data.get("resultJson")
    if rj_str:
        try:
            rj = json.loads(rj_str)
            urls = rj.get("resultUrls") or rj.get("videoUrls") or []
            if urls:
                return task_id, urls[0]
        except (json.JSONDecodeError, TypeError):
            pass

    return task_id, None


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
        logger.warning("Callback missing taskId: %s", str(data)[:200])
        return {"status": "ok"}

    if is_error:
        msg = data.get("msg") or "unknown error from KIE.AI"
        logger.warning("Callback error task=%s: %s", task_id, msg)
        await job_store.reject(task_id, msg)
    elif video_url:
        logger.info("Callback OK task=%s url=%s", task_id, video_url[:80])
        await job_store.resolve(task_id, video_url)
    else:
        logger.warning("Callback task=%s but no video_url found. data=%s", task_id, str(data)[:300])

    return {"status": "ok"}