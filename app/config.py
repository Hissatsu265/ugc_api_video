from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
from typing import Optional


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server
    app_host: str = "0.0.0.0"
    app_port: int = 8006

    # Ngrok
    ngrok_domain: str                        # static domain bắt buộc
    ngrok_auth_token: Optional[str] = None   # optional nếu đã authed trước

    # KIE.AI
    kie_api_key: str = "dummy"
    kie_api_base: str = "https://api.kie.ai"

    # APIFREE (lipsync)
    apifree_api_key: str = "dummy"
    apifree_api_base: str = "https://api.apifree.ai"

    # Retry
    max_retries: int = 2
    retry_delay_seconds: float = 5.0

    # Task / SSE
    task_timeout_seconds: int = 600
    task_max_concurrent: int = 20
    sse_keepalive_seconds: int = 15

    # Lipsync polling
    lipsync_poll_interval_seconds: float = 10.0
    lipsync_poll_timeout_seconds: int = 300

    # MongoDB
    mongodb_uri: str = ""
    mongodb_db_name: str = "anymateme_eduhub_prod"
    mongodb_jobs_collection: str = "video_jobs-ugc"

    # Directus
    directus_url:          str = "https://cms.anymateme.shop"
    directus_access_token: str = ""
    directus_folder_id:    str = ""

    # CORS
    cors_origins: str = "*" 

    @property
    def public_base_url(self) -> str:
        return f"https://{self.ngrok_domain}"

    @property
    def callback_url(self) -> str:
        return f"{self.public_base_url}/callback"

    @property
    def cors_origins_list(self) -> list[str]:
        if self.cors_origins == "*":
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",")]


@lru_cache
def get_settings() -> Settings:
    return Settings()