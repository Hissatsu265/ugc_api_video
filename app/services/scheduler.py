"""
Video Generation Scheduler
- Gộp các scene LIỀN KỀ đủ điều kiện thành 1 request
- Prompt gộp có timestamp: Scene 1 (0-4s)\nAAAA\nScene 2 (4-9s)\nBBBB
- Output: list[VideoRequest] — execution plan
"""

from dataclasses import dataclass, field
from typing import Optional
from enum import Enum


# ── Constants ─────────────────────────────────────────────────────────────────

class Model(str, Enum):
    GROK = "grok"
    VEO  = "veo"

class Resolution(str, Enum):
    R480P  = "480p"
    R720P  = "720p"
    R1080P = "1080p"
    R4K    = "4k"

GROK_MIN_DUR = 6
GROK_MAX_DUR = 30

MODEL_DURATIONS = {
    Model.GROK: (GROK_MIN_DUR, GROK_MAX_DUR),
    Model.VEO:  [8],
}

RESOLUTION_MODEL_MAP = {
    Resolution.R480P:  Model.GROK,
    Resolution.R720P:  None,
    Resolution.R1080P: Model.VEO,
    Resolution.R4K:    Model.VEO,
}


# ── Pricing ───────────────────────────────────────────────────────────────────

LIPSYNC_USD_PER_SEC  = 0.04
GROK_USD_PER_SEC     = round(0.10 / 6, 6)
GROK_CREDITS_PER_SEC = 20 / 6

@dataclass(frozen=True)
class Price:
    credits: int
    usd:     float

VEO_PRICING: dict[tuple, Price] = {
    (Model.VEO, Resolution.R720P,  8): Price(credits=0, usd=0.30),
    (Model.VEO, Resolution.R1080P, 8): Price(credits=0, usd=0.325),
    (Model.VEO, Resolution.R4K,    8): Price(credits=0, usd=0.90),
}

def lookup_price(model: Model, resolution: Resolution, slot: float) -> Price:
    if model == Model.GROK:
        usd     = round(slot * GROK_USD_PER_SEC, 4)
        credits = round(slot * GROK_CREDITS_PER_SEC)
        return Price(credits=credits, usd=usd)
    key      = (model, resolution, int(slot))
    fallback = (model, Resolution.R720P, int(slot))
    return VEO_PRICING.get(key) or VEO_PRICING.get(fallback) or Price(credits=0, usd=0.0)


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class Scene:
    scene_id:         str
    scene_type:       str
    duration:         float
    prompt:           str
    image_input_type: str   # "avatar" | "avatar_with_product" | "product" | "none"
    script:           Optional[str] = None
    audio_url:        Optional[str] = None

@dataclass
class RequestPayload:
    ratio:                   str
    resolution:              Resolution
    model_preference:        Optional[Model]
    avatar_url:              Optional[str]
    product_url:             Optional[str]
    avatar_with_product_url: Optional[str]
    scenes:                  list[Scene]

@dataclass
class VideoRequest:
    request_id:   str
    request_type: str       # "lipsync" | "generate" | "generate+upscale"
    model:        Model
    duration:     float
    resolution:   Resolution
    scene_ids:    list[str]
    prompts:      list[str]
    merged_prompt: str      # prompt đã gộp với timestamp
    images:       list[str]
    price:        Price = field(default_factory=lambda: Price(0, 0.0))
    is_extend:    bool = False
    extend_from:  Optional[str] = None
    notes:        list[str] = field(default_factory=list)


# ── Prompt merger ─────────────────────────────────────────────────────────────

def merge_prompts(scenes: list[Scene]) -> str:
    """
    Gộp prompt nhiều scene với timestamp.
    Ví dụ:
      scene1 duration=4  prompt="AAAA"
      scene2 duration=5  prompt="BBBB"
    → "Scene 1 (0-4s)\nAAAA\nScene 2 (4-9s)\nBBBB"
    """
    if len(scenes) == 1:
        return scenes[0].prompt

    parts = []
    t = 0.0
    for i, s in enumerate(scenes, 1):
        start = int(t)
        end   = int(t + s.duration)
        parts.append(f"Scene {i} ({start}-{end}s)\n{s.prompt}")
        t += s.duration
    return "\n\n".join(parts)


# ── Scheduler helpers ─────────────────────────────────────────────────────────

def parse_payload(data: dict) -> RequestPayload:
    resolution = Resolution(data.get("resolution", "720p"))
    raw_model  = data.get("model")
    model_pref = Model(raw_model) if raw_model else None

    scenes = []
    for s in data["scenes"]:
        img_type = s.get("image_input_type")
        if not img_type:
            raise ValueError(f"Scene '{s['scene_id']}' thiếu image_input_type")
        scenes.append(Scene(
            scene_id         = s["scene_id"],
            scene_type       = s["scene_type"],
            duration         = float(s["duration"]),
            prompt           = s["prompt"],
            image_input_type = img_type,
            script           = s.get("script"),
            audio_url        = s.get("audio_url"),
        ))

    return RequestPayload(
        ratio                   = data["ratio"],
        resolution              = resolution,
        model_preference        = model_pref,
        avatar_url              = data.get("avatar_url"),
        product_url             = data.get("product_url"),
        avatar_with_product_url = data.get("avatar_with_product_url"),
        scenes                  = scenes,
    )


def resolve_model(payload: RequestPayload) -> Model:
    forced = RESOLUTION_MODEL_MAP.get(payload.resolution)
    if forced:
        return forced
    return payload.model_preference or Model.GROK


def pick_slot(total: float, model: Model) -> float:
    if model == Model.GROK:
        return max(GROK_MIN_DUR, total)
    for d in sorted(MODEL_DURATIONS[model]):
        if d >= total:
            return d
    return max(MODEL_DURATIONS[model])


def get_image_url(scene: Scene, payload: RequestPayload) -> Optional[str]:
    if scene.image_input_type == "avatar":
        return payload.avatar_url
    if scene.image_input_type == "avatar_with_product":
        return payload.avatar_with_product_url
    if scene.image_input_type == "product":
        return payload.product_url
    return None


def img_group(scene: Scene) -> str:
    if scene.scene_type == "lipsync":
        return "lipsync"
    return scene.image_input_type


def build_images(scenes: list[Scene], payload: RequestPayload, model: Model) -> list[str]:
    seen: list[str] = []
    for s in scenes:
        url = get_image_url(s, payload)
        if url and url not in seen:
            seen.append(url)
    return seen[:1] if model == Model.VEO else seen


def can_merge(scenes: list[Scene], payload: RequestPayload, model: Model) -> bool:
    if len(scenes) <= 1:
        return True
    groups = [img_group(s) for s in scenes]
    if "lipsync" in groups:
        return False
    if "avatar" in groups and "avatar_with_product" in groups:
        return False
    if model == Model.VEO:
        real = [g for g in groups if g != "none"]
        if len(set(real)) > 1:
            return False
        if groups[0] == "none":
            return False
    return True


# ── Main scheduler ────────────────────────────────────────────────────────────

def schedule(payload: RequestPayload) -> list[VideoRequest]:
    model   = resolve_model(payload)
    max_dur = GROK_MAX_DUR if model == Model.GROK else max(MODEL_DURATIONS[model])
    reqs:   list[VideoRequest] = []
    counter = 0

    def new_id() -> str:
        nonlocal counter
        counter += 1
        return f"req_{counter:03d}"

    def flush(group: list[Scene]) -> None:
        total         = sum(s.duration for s in group)
        slot          = pick_slot(total, model)
        images        = build_images(group, payload, model)
        merged_prompt = merge_prompts(group)
        notes: list[str] = []

        if len(group) > 1:
            notes.append(f"Gộp {len(group)} scene: {[s.scene_id for s in group]}")
        if slot > total:
            notes.append(f"Tổng {total:.0f}s → slot {slot:.0f}s ({model.value})")

        rtype            = "generate"
        price_resolution = payload.resolution

        if payload.resolution in (Resolution.R1080P, Resolution.R4K):
            rtype = "generate+upscale"
            notes.append(f"Generate 720p → upscale {payload.resolution.value}")
            price_resolution = Resolution.R720P

        price = lookup_price(model, price_resolution, slot)
        if price.usd == 0.0 and model == Model.VEO:
            notes.append("⚠ Không tìm thấy giá — kiểm tra bảng PRICING")

        reqs.append(VideoRequest(
            request_id    = new_id(),
            request_type  = rtype,
            model         = model,
            duration      = slot,
            resolution    = payload.resolution,
            scene_ids     = [s.scene_id for s in group],
            prompts       = [s.prompt for s in group],
            merged_prompt = merged_prompt,
            images        = images,
            price         = price,
            notes         = notes,
        ))

    i = 0
    while i < len(payload.scenes):
        current = payload.scenes[i]

        # Lipsync — luôn đứng độc lập
        if current.scene_type == "lipsync":
            slot  = pick_slot(current.duration, model)
            price = Price(credits=0, usd=round(current.duration * LIPSYNC_USD_PER_SEC, 4))
            reqs.append(VideoRequest(
                request_id    = new_id(),
                request_type  = "lipsync",
                model         = model,
                duration      = slot,
                resolution    = payload.resolution,
                scene_ids     = [current.scene_id],
                prompts       = [current.prompt],
                merged_prompt = current.prompt,
                images        = ([get_image_url(current, payload)] if get_image_url(current, payload) else
                                  ([payload.avatar_url] if payload.avatar_url else [])),
                price         = price,
                notes         = [f"Lipsync riêng | {current.duration:.0f}s × $0.04 = ${price.usd:.3f}"],
            ))
            i += 1
            continue

        # Generate — thử gộp scene liền kề
        group = [current]
        j = i + 1
        while j < len(payload.scenes):
            nxt  = payload.scenes[j]
            if nxt.scene_type == "lipsync":
                break
            test = group + [nxt]
            if sum(s.duration for s in test) > max_dur:
                break
            if not can_merge(test, payload, model):
                break
            group.append(nxt)
            j += 1

        flush(group)
        i += len(group)

    # Extend pass — auto-extend cho Veo khi đủ điều kiện
    if model == Model.VEO:
        can_auto_extend = payload.resolution not in (Resolution.R1080P, Resolution.R4K)
        for k in range(1, len(reqs)):
            prev, curr = reqs[k - 1], reqs[k]
            if "lipsync" in (prev.request_type, curr.request_type):
                continue
            if curr.images != prev.images or curr.is_extend:
                continue
            if can_auto_extend and len(prev.scene_ids) == 1:
                curr.is_extend   = True
                curr.extend_from = prev.request_id
                curr.notes.append(f"↗ AUTO-EXTEND từ {prev.request_id}")
            else:
                reasons = []
                if not can_auto_extend:
                    reasons.append(f"resolution {payload.resolution.value} cần upscale")
                if len(prev.scene_ids) > 1:
                    reasons.append(f"{prev.request_id} có {len(prev.scene_ids)} scene gộp")
                curr.notes.append(
                    f"💡 Gợi ý EXTEND từ {prev.request_id} ({' & '.join(reasons)} → request riêng)"
                )

    return reqs


def calc_totals(requests: list[VideoRequest]) -> tuple[int, float]:
    return (
        sum(r.price.credits for r in requests),
        sum(r.price.usd     for r in requests),
    )


# ── Duration → progress estimation ───────────────────────────────────────────

def estimate_duration_seconds(total_video_seconds: float) -> float:
    """
    Ước tính thời gian xử lý (giây) dựa trên tổng duration video.
    15-20s  → ~5 phút
    30s     → ~6 phút
    60s+    → ~7-8 phút
    """
    if total_video_seconds <= 20:
        return 5 * 60
    if total_video_seconds <= 30:
        return 6 * 60
    if total_video_seconds <= 60:
        return 7.5 * 60
    return 9 * 60