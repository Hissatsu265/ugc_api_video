"""
Audio service — tải audio/video về rồi ghép lại bằng ffmpeg.

Rules:
  - Audio dài hơn video → cắt bớt audio
  - Video dài hơn audio:
      1. Cắt bỏ 3 frame đầu video (≈ 0.1s @ 30fps)
      2. Nếu video vẫn còn dài hơn audio + 1s → cắt bớt video sao cho video = audio + 1s
  - Nhiều scene gộp → concat audio theo offset timestamp của từng scene

Phụ thuộc: ffmpeg + ffprobe phải có trên máy
"""

import asyncio
import logging
import os
import tempfile
import uuid
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# Thư mục lưu file tạm
_TMP_DIR = Path(tempfile.gettempdir()) / "video_backend"
_TMP_DIR.mkdir(exist_ok=True)


# ── Download helpers ──────────────────────────────────────────────────────────

async def _download(url: str, suffix: str) -> Path:
    """Tải file về /tmp/video_backend/<uuid><suffix>."""
    dest = _TMP_DIR / f"{uuid.uuid4().hex}{suffix}"
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    f.write(chunk)
    logger.debug("Downloaded %s → %s", url, dest)
    return dest


async def _get_duration(path: Path) -> float:
    """Dùng ffprobe để lấy duration (giây)."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    return float(stdout.decode().strip())


async def _run_ffmpeg(*args: str) -> None:
    """Chạy ffmpeg với args cho trước. Raise nếu lỗi."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    logger.debug("ffmpeg: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg error: {stderr.decode()[:500]}")


def _tmp(suffix: str) -> Path:
    return _TMP_DIR / f"{uuid.uuid4().hex}{suffix}"


# ── Single scene: 1 video + 1 audio ──────────────────────────────────────────

async def merge_single(video_url: str, audio_url: str) -> str:
    """
    Ghép 1 audio vào 1 video.
    Trả về URL local file path (caller upload lên CDN nếu cần).
    """
    video_path = await _download(video_url, ".mp4")
    audio_path = await _download(audio_url, ".wav")

    try:
        result = await _merge_one_video_one_audio(video_path, audio_path)
        return result
    finally:
        _safe_remove(video_path)
        _safe_remove(audio_path)


async def _merge_one_video_one_audio(video_path: Path, audio_path: Path) -> str:
    """Core merge logic. Trả về path file kết quả."""
    video_dur = await _get_duration(video_path)
    audio_dur = await _get_duration(audio_path)

    logger.info("Merge: video=%.2fs  audio=%.2fs", video_dur, audio_dur)

    # Bước 1: cắt 3 frame đầu video nếu video dài hơn audio
    trimmed_video = video_path
    if video_dur > audio_dur:
        frame_cut = 3 / 30  # 3 frames @ 30fps = 0.1s
        tmp = _tmp(".mp4")
        await _run_ffmpeg(
            "-ss", f"{frame_cut}",
            "-i", str(video_path),
            "-c", "copy",
            str(tmp),
        )
        trimmed_video = tmp
        video_dur = await _get_duration(trimmed_video)
        logger.info("After 3-frame trim: video=%.2fs", video_dur)

    # Bước 2: nếu video vẫn dài hơn audio + 1s → cắt video = audio + 1s
    target_video_path = trimmed_video
    if video_dur > audio_dur + 1.0:
        target_dur = audio_dur + 1.0
        tmp2 = _tmp(".mp4")
        await _run_ffmpeg(
            "-i", str(trimmed_video),
            "-t", f"{target_dur:.3f}",
            "-c", "copy",
            str(tmp2),
        )
        if trimmed_video != video_path:
            _safe_remove(trimmed_video)
        target_video_path = tmp2
        video_dur = target_dur
        logger.info("After video trim: video=%.2fs", video_dur)

    # Bước 3: cắt audio nếu dài hơn video
    target_audio_path = audio_path
    if audio_dur > video_dur:
        tmp3 = _tmp(".wav")
        await _run_ffmpeg(
            "-i", str(audio_path),
            "-t", f"{video_dur:.3f}",
            "-c", "copy",
            str(tmp3),
        )
        target_audio_path = tmp3
        logger.info("Audio trimmed to %.2fs", video_dur)

    # Bước 4: ghép
    out = _tmp("_merged.mp4")
    await _run_ffmpeg(
        "-i", str(target_video_path),
        "-i", str(target_audio_path),
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        "-map", "0:v:0",
        "-map", "1:a:0",
        str(out),
    )

    # Dọn tmp
    if target_video_path != video_path:
        _safe_remove(target_video_path)
    if target_audio_path != audio_path:
        _safe_remove(target_audio_path)

    logger.info("Merge done → %s", out)
    return str(out)


# ── Multi-scene: 1 video + nhiều audio ghép theo offset ──────────────────────

async def merge_multi(
    video_url: str,
    scenes: list[dict],  # [{"audio_url": "...", "start": 0.0, "duration": 4.0}, ...]
) -> str:
    """
    Ghép nhiều audio theo offset vào 1 video.
    scenes: list[{audio_url, start (giây), duration (giây)}]
    Trả về path file kết quả.
    """
    video_path = await _download(video_url, ".mp4")

    # Tải tất cả audio song song
    audio_paths: list[Path] = await asyncio.gather(*[
        _download(s["audio_url"], ".wav")
        for s in scenes
    ])

    try:
        result = await _merge_multi_audio(video_path, scenes, audio_paths)
        return result
    finally:
        _safe_remove(video_path)
        for p in audio_paths:
            _safe_remove(p)


async def _merge_multi_audio(
    video_path: Path,
    scenes: list[dict],
    audio_paths: list[Path],
) -> str:
    """
    Build 1 combined audio track từ nhiều audio với offset rồi ghép vào video.

    Cách làm:
      1. Lấy tổng duration = sum(scene.duration)
      2. Dùng ffmpeg amix/adelay để đặt từng audio đúng vị trí
      3. Ghép combined audio vào video theo cùng rules trim như single
    """
    video_dur = await _get_duration(video_path)
    total_audio_dur = sum(s["duration"] for s in scenes)

    logger.info(
        "Multi-merge: video=%.2fs  %d audio tracks  total_audio=%.2fs",
        video_dur, len(scenes), total_audio_dur,
    )

    # Build ffmpeg filter_complex để delay + mix các audio
    # Ví dụ: 2 audio track:
    #   [0:a]atrim=duration=4,adelay=0|0[a0];
    #   [1:a]atrim=duration=5,adelay=4000|4000[a1];
    #   [a0][a1]amix=inputs=2:normalize=0[aout]

    inputs = []
    for p in audio_paths:
        inputs += ["-i", str(p)]

    filter_parts = []
    mix_labels   = []

    for i, (scene, audio_path) in enumerate(zip(scenes, audio_paths)):
        start_ms = int(scene["start"] * 1000)
        dur      = scene["duration"]
        label    = f"a{i}"
        filter_parts.append(
            f"[{i}:a]atrim=duration={dur:.3f},adelay={start_ms}|{start_ms}[{label}]"
        )
        mix_labels.append(f"[{label}]")

    n = len(scenes)
    filter_parts.append(
        f"{''.join(mix_labels)}amix=inputs={n}:normalize=0[aout]"
    )
    filter_complex = ";".join(filter_parts)

    combined_audio = _tmp("_combined.wav")
    await _run_ffmpeg(
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[aout]",
        "-t", f"{total_audio_dur:.3f}",
        str(combined_audio),
    )

    logger.info("Combined audio built: %s", combined_audio)

    # Giờ merge combined audio vào video với same trim rules
    result = await _merge_one_video_one_audio(video_path, combined_audio)
    _safe_remove(combined_audio)
    return result


# ── Helpers ───────────────────────────────────────────────────────────────────

def _safe_remove(path: Path) -> None:
    try:
        if path and path.exists():
            os.remove(path)
    except Exception as e:
        logger.debug("Could not remove %s: %s", path, e)


def build_scene_audio_list(
    scene_ids:        list[str],  # scene_ids của request này (theo thứ tự)
    all_scenes_input: list[dict], # raw scene dicts từ request (có audio_url + duration)
) -> Optional[list[dict]]:
    """
    Từ danh sách scene_id của 1 request, build list audio với offset tính từ 0.
    Trả về None nếu không có scene nào có audio_url.

    Ví dụ:
      scene_ids = ["sc_001", "sc_002"]
      sc_001 duration=4, audio_url="url1"
      sc_002 duration=5, audio_url="url2"
      → [{"audio_url": "url1", "start": 0, "duration": 4},
         {"audio_url": "url2", "start": 4, "duration": 5}]
    """
    # Map scene_id → scene dict
    scene_map = {s["scene_id"]: s for s in all_scenes_input}

    result = []
    cursor = 0.0
    for sid in scene_ids:
        scene = scene_map.get(sid)
        if not scene:
            continue
        duration  = float(scene.get("duration", 0))
        audio_url = scene.get("audio_url")
        if audio_url:
            result.append({
                "audio_url": audio_url,
                "start":     cursor,
                "duration":  duration,
            })
        cursor += duration

    return result if result else None


# ── Concat nhiều video thành 1 ────────────────────────────────────────────────

# Target normalize: 720p 30fps h264 aac — đủ chất lượng, tương thích rộng
_NORMALIZE_WIDTH  = 720
_NORMALIZE_HEIGHT = 1280   # 9:16 portrait
_NORMALIZE_FPS    = 30
_NORMALIZE_CRF    = 23     # chất lượng video (18=cao, 28=thấp)


async def _get_video_info(path: Path) -> dict:
    """Lấy width, height, fps, has_audio của video."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,codec_name",
        "-show_entries", "format=duration",
        "-of", "json",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    try:
        info   = json.loads(stdout.decode())
        stream = (info.get("streams") or [{}])[0]
        fmt    = info.get("format", {})
        fps_raw = stream.get("r_frame_rate", "30/1")
        num, den = (fps_raw.split("/") + ["1"])[:2]
        fps = float(num) / max(float(den), 1)
        return {
            "width":    int(stream.get("width",  0)),
            "height":   int(stream.get("height", 0)),
            "fps":      round(fps, 3),
            "codec":    stream.get("codec_name", ""),
            "duration": float(fmt.get("duration", 0)),
        }
    except Exception:
        return {"width": 0, "height": 0, "fps": 0, "codec": "", "duration": 0}


async def _normalize_clip(path: Path, target_w: int, target_h: int, fps: int) -> Path:
    """
    Re-encode clip về target resolution + fps + h264/aac.
    Dùng pad để giữ aspect ratio nếu clip khác tỉ lệ.
    """
    out = _tmp("_norm.mp4")

    # scale giữ ratio rồi pad về đúng kích thước
    vf = (
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black,"
        f"fps={fps}"
    )

    await _run_ffmpeg(
        "-i", str(path),
        "-vf", vf,
        "-c:v", "libx264",
        "-crf", str(_NORMALIZE_CRF),
        "-preset", "fast",
        "-c:a", "aac",
        "-ar", "44100",
        "-ac", "2",
        # Thêm silent audio nếu clip không có audio
        "-af", "aresample=44100",
        str(out),
    )
    return out


async def concat_videos(video_paths: list[str]) -> str:
    """
    Ghép nhiều video file (local path) lại theo đúng thứ tự.

    - Tự động detect nếu các clip khác resolution / fps / codec
    - Normalize tất cả về cùng format trước khi concat
    - Nếu chỉ có 1 video → trả luôn (không xử lý)
    """
    import json as _json_mod
    global json
    json = _json_mod

    if not video_paths:
        raise ValueError("concat_videos: empty list")

    if len(video_paths) == 1:
        return video_paths[0]

    # Lấy info của tất cả clip
    infos = await asyncio.gather(*[_get_video_info(Path(p)) for p in video_paths])

    widths  = {i["width"]  for i in infos if i["width"]}
    heights = {i["height"] for i in infos if i["height"]}
    fpss    = {i["fps"]    for i in infos if i["fps"]}
    codecs  = {i["codec"]  for i in infos if i["codec"]}

    needs_normalize = (
        len(widths)  > 1 or
        len(heights) > 1 or
        len(fpss)    > 1 or
        (codecs - {"h264"})  # có codec khác h264
    )

    if needs_normalize:
        logger.info(
            "Clips need normalization — widths=%s heights=%s fps=%s codecs=%s",
            widths, heights, fpss, codecs,
        )
        # Target: majority vote — chọn resolution xuất hiện nhiều nhất
        # Nếu có 2 clip 1080p và 1 clip 720p → normalize về 1080p
        from collections import Counter
        res_votes = Counter(
            (i["width"], i["height"])
            for i in infos
            if i["width"] and i["height"]
        )
        # =========================================================
        # if res_votes:
        #     (target_w, target_h), vote_count = res_votes.most_common(1)[0]
        #     logger.info(
        #         "Normalize target by majority vote: %dx%d (%d/%d clips)",
        #         target_w, target_h, vote_count, len(infos),
        #     )
        # else:
        #     target_w, target_h = _NORMALIZE_WIDTH, _NORMALIZE_HEIGHT
        #     logger.info("Normalize target: fallback to default %dx%d", target_w, target_h)
        UHD_THRESHOLD = 3840  # width >= 3840 coi là 4K

        uhd_clips = [
            (i["width"], i["height"])
            for i in infos
            if i["width"] >= UHD_THRESHOLD
        ]

        if uhd_clips:
            # Nếu có nhiều clip 4K khác nhau (4K, 4K+) → lấy cái lớn nhất
            target_w, target_h = max(uhd_clips, key=lambda r: r[0] * r[1])
            logger.info("4K clip detected — normalize target: %dx%d", target_w, target_h)
        elif res_votes:
            (target_w, target_h), vote_count = res_votes.most_common(1)[0]
            logger.info(
                "Normalize target by majority vote: %dx%d (%d/%d clips)",
                target_w, target_h, vote_count, len(infos),
            )
        else:
            target_w, target_h = _NORMALIZE_WIDTH, _NORMALIZE_HEIGHT
            logger.info("Normalize target: fallback to default %dx%d", target_w, target_h)
        # ===========================================================
        target_fps = _NORMALIZE_FPS

        normalized: list[Path] = []
        for vp in video_paths:
            n = await _normalize_clip(Path(vp), target_w, target_h, target_fps)
            normalized.append(n)
            logger.info("Normalized: %s → %s", vp, n)
        clip_paths_to_concat = [str(p) for p in normalized]
    else:
        clip_paths_to_concat = video_paths
        normalized = []
        logger.info("All clips compatible — concat directly")

    # Build concat list
    list_file = _tmp(".txt")
    with open(list_file, "w") as f:
        for vp in clip_paths_to_concat:
            escaped = str(vp).replace("\\", "/")
            f.write(f"file '{escaped}'\n")

    out = _tmp("_final.mp4")
    try:
        await _run_ffmpeg(
            "-f", "concat",
            "-safe", "0",
            "-i", str(list_file),
            "-c", "copy",
            str(out),
        )
    finally:
        _safe_remove(list_file)
        for n in normalized:
            _safe_remove(n)

    logger.info("Concat %d videos → %s", len(video_paths), out)
    return str(out)