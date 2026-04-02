"""
Job logger — ghi execution plan và các API call ra file log/jobs.log
Dễ đọc, có timestamp, format rõ ràng để debug.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path

# Thư mục log nằm cạnh main.py
LOG_DIR  = Path(__file__).parent.parent.parent / "log"
LOG_FILE = LOG_DIR / "jobs.log"

logger = logging.getLogger(__name__)


def _ensure_dir():
    LOG_DIR.mkdir(exist_ok=True)


def _ts() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def _write(lines: list[str]) -> None:
    _ensure_dir()
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        logger.error("job_logger write error: %s", e)


def log_plan(job_id: str, plan: list, payload_summary: dict) -> None:
    """Ghi execution plan ngay sau khi schedule() xong — trước khi gửi bất kỳ request nào."""
    W = 80
    lines = [
        "",
        "=" * W,
        f"[{_ts()}]  JOB CREATED  {job_id}",
        "=" * W,
        f"  ratio      : {payload_summary.get('ratio')}",
        f"  resolution : {payload_summary.get('resolution')}",
        f"  model      : {payload_summary.get('model')}",
        f"  scenes     : {payload_summary.get('scene_count')}",
        f"  total dur  : {payload_summary.get('total_seconds'):.0f}s",
        f"  est. time  : {payload_summary.get('estimated_seconds'):.0f}s",
        "",
        f"  EXECUTION PLAN  ({len(plan)} requests)",
        "-" * W,
    ]

    for req in plan:
        extend_note = f"  EXTEND from {req.extend_from}" if req.is_extend else ""
        lines += [
            f"  [{req.request_id}] {req.request_type.upper()}  model={req.model.value}"
            f"  dur={req.duration:.0f}s  res={req.resolution.value}{extend_note}",
            f"    scenes  : {req.scene_ids}",
            f"    images  : {req.images}",
            f"    prompt  : {req.merged_prompt[:120].replace(chr(10), ' | ')}",
            f"    price   : {req.price.credits} credits / ${req.price.usd:.4f}",
        ]
        for note in req.notes:
            lines.append(f"    note    : {note}")
        lines.append("")

    _write(lines)


def log_submit(job_id: str, req_id: str, attempt: int, api: str, payload: dict) -> None:
    """Ghi thông tin API call ngay trước khi gửi."""
    lines = [
        f"[{_ts()}]  SUBMIT  job={job_id}  req={req_id}  attempt={attempt}",
        f"  api     : {api}",
        f"  payload : {json.dumps(payload, ensure_ascii=False)[:500]}",
    ]
    _write(lines)


def log_result(job_id: str, req_id: str, task_id: str | None, video_url: str | None, error: str | None) -> None:
    """Ghi kết quả khi request xong (done hoặc failed)."""
    if video_url:
        lines = [
            f"[{_ts()}]  DONE    job={job_id}  req={req_id}",
            f"  task_id   : {task_id}",
            f"  video_url : {video_url}",
        ]
    else:
        lines = [
            f"[{_ts()}]  FAILED  job={job_id}  req={req_id}",
            f"  task_id   : {task_id}",
            f"  error     : {error}",
        ]
    _write(lines)


def log_job_done(job_id: str, video_urls: list[str]) -> None:
    lines = [
        f"[{_ts()}]  JOB DONE  {job_id}",
        f"  total videos : {len(video_urls)}",
    ]
    for i, url in enumerate(video_urls, 1):
        lines.append(f"  [{i}] {url}")
    lines.append("=" * 80)
    _write(lines)