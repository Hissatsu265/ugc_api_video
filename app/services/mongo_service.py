"""
MongoDB service — lưu và update job vào collection video_jobs-ugc.
Graceful: nếu không có MONGODB_URI thì skip, không crash.
"""

import logging
from datetime import datetime
from typing import Optional, Any

logger = logging.getLogger(__name__)

_collection = None


def _get_collection():
    global _collection
    if _collection is not None:
        return _collection

    from app.config import get_settings
    settings = get_settings()

    if not settings.mongodb_uri:
        logger.warning("MONGODB_URI not set — MongoDB logging disabled")
        return None

    try:
        from pymongo import MongoClient
        client = MongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=3000)
        _collection = client[settings.mongodb_db_name][settings.mongodb_jobs_collection]
        logger.info("MongoDB connected: %s / %s", settings.mongodb_db_name, settings.mongodb_jobs_collection)
    except Exception as e:
        logger.error("MongoDB connection failed: %s", e)
        _collection = None

    return _collection


def save_job(job_id: str, data: dict) -> Optional[str]:
    """Insert job document. Trả về inserted_id string hoặc None."""
    col = _get_collection()
    if col is None:
        return None
    try:
        doc = {
            "job_id":     job_id,
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
            **data,
        }
        result = col.insert_one(doc)
        logger.info("MongoDB job saved: %s", job_id)
        return str(result.inserted_id)
    except Exception as e:
        logger.error("MongoDB save_job error: %s", e)
        return None


def update_job(job_id: str, updates: dict) -> None:
    """Update một job đã tồn tại."""
    col = _get_collection()
    if col is None:
        return
    try:
        col.update_one(
            {"job_id": job_id},
            {"$set": {"updated_at": datetime.utcnow(), **updates}},
        )
    except Exception as e:
        logger.error("MongoDB update_job error: %s", e)


def update_request_status(job_id: str, request_id: str, updates: dict) -> None:
    """Update trạng thái của 1 request bên trong job."""
    col = _get_collection()
    if col is None:
        return
    try:
        # Dùng arrayFilters để update phần tử trong array
        col.update_one(
            {"job_id": job_id},
            {
                "$set": {
                    f"requests.$[req].{k}": v
                    for k, v in updates.items()
                } | {"updated_at": datetime.utcnow()}
            },
            array_filters=[{"req.request_id": request_id}],
        )
    except Exception as e:
        logger.error("MongoDB update_request_status error: %s", e)