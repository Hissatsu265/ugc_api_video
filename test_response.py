"""
Standalone ngrok callback listener.
Bật lên để nhận và in raw callback từ KIE.AI / APIFREE.

Chạy: python ngrok_listener.py
Yêu cầu: pip install fastapi uvicorn pyngrok
"""

import json
import logging
import uvicorn
from datetime import datetime
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from pyngrok import ngrok, conf

# ── Config — chỉnh ở đây ─────────────────────────────────────────────────────
PORT        = 8099
NGROK_DOMAIN     = "nonbinding-alyssa-nonfreezing.ngrok-free.dev"
NGROK_AUTH_TOKEN = ""   # điền nếu cần, để rỗng nếu đã auth trước
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

call_count = 0


@asynccontextmanager
async def lifespan(app: FastAPI):
    if NGROK_AUTH_TOKEN:
        conf.get_default().auth_token = NGROK_AUTH_TOKEN
    tunnel = ngrok.connect(addr=PORT, proto="http", domain=NGROK_DOMAIN)
    logger.info("=" * 60)
    logger.info("🌐 Public URL  : %s", tunnel.public_url)
    logger.info("📬 Callback URL: %s/callback", tunnel.public_url)
    logger.info("=" * 60)
    yield
    ngrok.kill()


app = FastAPI(lifespan=lifespan)


@app.post("/callback")
async def callback(request: Request):
    global call_count
    call_count += 1
    ts = datetime.now().strftime("%H:%M:%S")

    raw = await request.body()
    headers = dict(request.headers)

    print(f"\n{'='*60}")
    print(f"[{ts}]  CALLBACK #{call_count}")
    print(f"{'='*60}")

    # Headers
    print("\n── HEADERS ──")
    for k, v in headers.items():
        if k.lower() not in ("host", "user-agent", "accept-encoding", "connection"):
            print(f"  {k}: {v}")

    # Body
    print("\n── BODY ──")
    try:
        data = json.loads(raw)
        print(json.dumps(data, indent=2, ensure_ascii=False))

        # Quick summary
        print("\n── SUMMARY ──")
        task_id = data.get("taskId") or (data.get("data") or {}).get("taskId")
        code    = data.get("code")
        msg     = data.get("msg")
        inner   = data.get("data") or {}

        print(f"  taskId : {task_id}")
        print(f"  code   : {code}")
        print(f"  msg    : {msg}")

        # Try extract video URL
        video_url = (
            data.get("outputUrl")
            or inner.get("outputUrl")
            or (data.get("output") or {}).get("url")
        )
        if not video_url:
            rj = inner.get("resultJson") or data.get("resultJson")
            if rj:
                try:
                    urls = json.loads(rj).get("resultUrls", [])
                    if urls:
                        video_url = urls[0]
                except Exception:
                    pass

        print(f"  video  : {video_url or '(not found)'}")

    except json.JSONDecodeError:
        print(f"  (raw, not JSON):")
        print(f"  {raw.decode('utf-8', errors='replace')}")

    print(f"{'='*60}\n")
    return {"status": "ok"}


@app.get("/")
def health():
    return {"status": "running", "callbacks_received": call_count}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")