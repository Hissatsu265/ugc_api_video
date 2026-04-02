import logging
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.tunnel import start_tunnel, stop_tunnel
from app.api.generate import router as generate_router
from app.api.callback import router as callback_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger   = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ───────────────────────────────────────────────────────────────
    start_tunnel(
        port       = settings.app_port,
        domain     = settings.ngrok_domain,
        auth_token = settings.ngrok_auth_token,
    )
    logger.info("🎬 Local    : http://localhost:%d", settings.app_port)
    logger.info("🌐 Public   : %s", settings.public_base_url)
    logger.info("📬 Callback : %s", settings.callback_url)
    logger.info("📖 Docs     : http://localhost:%d/docs", settings.app_port)

    yield

    # ── Shutdown ──────────────────────────────────────────────────────────────
    stop_tunnel()


app = FastAPI(
    title       = "Video Generation API",
    description = "Nano Banana — Video generation backend (Grok + Veo + Lipsync)",
    version     = "1.0.0",
    lifespan    = lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins     = settings.cors_origins_list,
    allow_credentials = True,
    allow_methods     = ["*"],
    allow_headers     = ["*"],
)

app.include_router(generate_router)
app.include_router(callback_router)


@app.get("/", tags=["health"])
def health():
    return {
        "status":       "running",
        "public_url":   settings.public_base_url,
        "callback_url": settings.callback_url,
        "docs":         "/docs",
    }


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host      = settings.app_host,
        port      = settings.app_port,
        reload    = False,
        workers   = 1,
        log_level = "info",
    )