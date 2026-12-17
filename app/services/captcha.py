import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from fastapi import HTTPException, status

from app.core.config import get_settings

logger = logging.getLogger(__name__)
TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def verify_turnstile_token(token: str | None, remote_ip: str | None = None) -> None:
    """Verify a Cloudflare Turnstile token when configured on the backend."""
    secret = (get_settings().turnstile_secret_key or "").strip()
    if not secret:
        return

    cleaned_token = (token or "").strip()
    if not cleaned_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification check is required. Please try again.",
        )

    payload: dict[str, str] = {
        "secret": secret,
        "response": cleaned_token,
    }
    if remote_ip and remote_ip != "unknown":
        payload["remoteip"] = remote_ip

    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        TURNSTILE_SITEVERIFY_URL,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("Turnstile verification request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable. Please try again.",
        ) from None

    if not isinstance(data, dict) or not data.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification check failed. Please try again.",
        )
