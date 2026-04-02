from pydantic import BaseModel, field_validator
from typing import Optional


class SceneInput(BaseModel):
    scene_id:         str
    scene_type:       str
    duration:         float
    prompt:           str
    image_input_type: str
    script:           Optional[str] = None
    audio_url:        Optional[str] = None


class VideoGenerateRequest(BaseModel):
    ratio:                   str = "9:16"
    resolution:              str = "720p"
    model:                   Optional[str] = None
    veo_model:               str = "veo3_fast"
    avatar_url:              Optional[str] = None
    product_url:             Optional[str] = None
    avatar_with_product_url: Optional[str] = None
    scenes:                  list[SceneInput]

    @field_validator("resolution")
    @classmethod
    def check_resolution(cls, v):
        if v not in {"480p", "720p", "1080p", "4k"}:
            raise ValueError(f"resolution must be one of 480p/720p/1080p/4k")
        return v


class JobCreatedResponse(BaseModel):
    job_id:            str
    total_requests:    int
    estimated_seconds: float
    plan:              list[dict]    # execution plan summary
    cost_usd:          float
    cost_credits:      int