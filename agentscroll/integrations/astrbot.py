"""AstrBot transport for outbound share messages."""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from PIL import Image

from agentscroll.config import AstrBotIntegrationSettings
from agentscroll.sharing.dispatcher import SendResult
from agentscroll.sharing.images import IMAGE_EXTENSIONS, ShareImageSelector


ASTRBOT_BASE_URL_ENV = "AGENTSCROLL_ASTRBOT_BASE_URL"


class AstrBotTransport:
    """Send already-rendered messages through AstrBot's IM OpenAPI."""

    def __init__(
        self, settings: AstrBotIntegrationSettings, *, image_selector: ShareImageSelector | None = None,
    ) -> None:
        self._image_selector = image_selector
        api_key = os.environ.get(settings.api_key_env, "").strip()
        if not api_key:
            raise ValueError(
                f"AstrBot API key environment variable is not set: {settings.api_key_env}"
            )
        configured_base_url = os.environ.get(ASTRBOT_BASE_URL_ENV, settings.base_url)
        self._base_url = self._normalize_base_url(configured_base_url)
        self._api_key = api_key

    @staticmethod
    def _normalize_base_url(value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("AGENTSCROLL_ASTRBOT_BASE_URL 必须是 HTTP(S) 地址")
        return normalized

    def validate_target(self, target: str) -> None:
        parts = target.split(":", 2)
        if len(parts) != 3 or not all(part.strip() for part in parts):
            raise ValueError("AstrBot target 必须使用 platform:message_type:session_id")

    def send(self, target: str, message: str) -> SendResult:
        return self._send_message(target, message)

    def send_image(
        self, target: str, image_urls: Sequence[str], *, referer: str, text: str, comment: str,
    ) -> SendResult:
        if self._image_selector is None:
            return SendResult("skipped", "no_image_selector", 0)
        image = self._image_selector(image_urls, referer, text, comment)
        if isinstance(image, SendResult):
            return image
        data, image_format = image
        filename = f"agentscroll-{uuid4().hex}.{IMAGE_EXTENSIONS[image_format]}"
        try:
            response = httpx.post(
                f"{self._base_url}/api/v1/file",
                headers={"Authorization": f"Bearer {self._api_key}"},
                files={"file": (filename, data, Image.MIME[image_format])},
                timeout=httpx.Timeout(10, connect=3),
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            return SendResult("failed", f"upload_HTTP {exc.response.status_code}", 0)
        except (httpx.HTTPError, ValueError) as exc:
            return SendResult("failed", f"upload_{type(exc).__name__}", 0)
        attachment = payload.get("data") if (
            isinstance(payload, dict) and payload.get("status") == "ok"
        ) else None
        attachment_id = (
            attachment.get("attachment_id") if isinstance(attachment, dict) else None
        )
        if not attachment_id:
            return SendResult("failed", "upload_missing_attachment", 0)
        return self._send_message(
            target, [{"type": "image", "attachment_id": attachment_id}]
        )

    def _send_message(self, target: str, message: str | list[dict[str, str]]) -> SendResult:
        delays = (0, 1, 3)
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                time.sleep(delay)
            try:
                response = httpx.post(
                    f"{self._base_url}/api/v1/im/message",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={"umo": target, "message": message},
                    timeout=httpx.Timeout(10, connect=3),
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt < len(delays):
                    continue
                return SendResult("failed", type(exc).__name__, attempt)
            except httpx.RequestError as exc:
                return SendResult("unknown", type(exc).__name__, attempt)

            if not response.is_success:
                return SendResult("failed", f"HTTP {response.status_code}", attempt)
            try:
                payload = response.json()
            except ValueError:
                return SendResult("failed", "invalid_json_response", attempt)
            if not isinstance(payload, dict) or payload.get("status") != "ok":
                return SendResult("failed", "astrbot_error_response", attempt)
            return SendResult("sent", "ok", attempt)
        raise AssertionError("unreachable")


__all__ = ["ASTRBOT_BASE_URL_ENV", "AstrBotTransport"]
