"""
Directus service — upload file lên Directus và trả về public URL.
Dùng httpx async để không block event loop.
"""

import logging
import mimetypes
from pathlib import Path
from typing import Optional

import httpx

from app.config import get_settings

logger   = logging.getLogger(__name__)
settings = get_settings()


async def upload_video(file_path: str | Path, filename: str | None = None) -> str:
    """
    Upload 1 file video lên Directus.
    Trả về public URL dạng: https://cms.../assets/<id>
    Raise Exception nếu lỗi.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    fname    = filename or path.name
    mimetype = mimetypes.guess_type(fname)[0] or "video/mp4"

    headers = {"Authorization": f"Bearer {settings.directus_access_token}"}

    data = {}
    if settings.directus_folder_id:
        data["folder"] = settings.directus_folder_id

    with open(path, "rb") as f:
        files = {"file": (fname, f, mimetype)}
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"{settings.directus_url}/files",
                headers=headers,
                files=files,
                data=data,
            )

    if resp.status_code not in (200, 201):
        raise Exception(
            f"Directus upload failed: HTTP {resp.status_code} — {resp.text[:300]}"
        )

    result = resp.json()
    file_id = result["data"]["id"]
    public_url = f"{settings.directus_url}/assets/{file_id}"
    logger.info("Directus upload OK: %s → %s", fname, public_url)
    return public_url