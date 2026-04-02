"""
Ngrok tunnel manager — khởi động tunnel khi app startup, dọn dẹp khi shutdown.
Dùng static domain (free tier hỗ trợ 1 static domain).
"""

import logging
from pyngrok import ngrok, conf

logger = logging.getLogger(__name__)


def start_tunnel(port: int, domain: str, auth_token: str | None = None) -> str:
    """
    Mở ngrok tunnel tới localhost:port với static domain.
    Trả về public URL.
    """
    if auth_token:
        conf.get_default().auth_token = auth_token

    tunnel = ngrok.connect(
        addr=port,
        proto="http",
        domain=domain,
    )
    public_url: str = tunnel.public_url
    logger.info("🌐 Ngrok tunnel: %s → localhost:%d", public_url, port)
    return public_url


def stop_tunnel() -> None:
    ngrok.kill()
    logger.info("Ngrok tunnel closed")