"""Select a source image only when it adds information or humor to the share."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import closing
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageOps

from agentscroll.collector.sources.page_content import _validate_public_url
from agentscroll.config import AgentScrollSettings, build_configured_client
from agentscroll.prompts.share_image import SHARE_IMAGE_PROMPT

from .dispatcher import SendResult

_IMAGE_LIMIT = 5 * 1024 * 1024
_MAX_IMAGES = 9
IMAGE_EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}
ImageData = tuple[bytes, str]


def _candidates(
    image_urls: Sequence[str], referer: str, directory: Path,
) -> list[ImageData]:
    try:
        source = urlparse(referer)
        headers = {"Referer": f"{source.scheme}://{source.netloc}/"}
    except ValueError:
        headers = {}
    candidates = []
    with httpx.Client(headers=headers, timeout=httpx.Timeout(5, connect=3)) as client:
        for url in image_urls:
            try:
                _validate_public_url(url)
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    content = bytearray()
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        content.extend(chunk)
                        if len(content) > _IMAGE_LIMIT:
                            break
                if len(content) > _IMAGE_LIMIT:
                    continue
                with Image.open(
                    BytesIO(content), formats=list(IMAGE_EXTENSIONS)
                ) as picture:
                    image_format = picture.format
                    if not image_format or min(picture.size) < 96:
                        continue
                    picture.thumbnail((768, 768))
                    preview = ImageOps.exif_transpose(picture).convert("RGB")
                    preview.save(directory / f"{len(candidates) + 1}.jpg", quality=85)
                    candidates.append((bytes(content), image_format))
                    if len(candidates) == _MAX_IMAGES:
                        break
            except (
                ValueError, httpx.HTTPError, httpx.InvalidURL, OSError,
                SyntaxError, Image.DecompressionBombError,
            ):
                continue
    return candidates


class ShareImageSelector:
    def __init__(self, settings: AgentScrollSettings) -> None:
        self._settings = settings
        # Destinations can request the same share concurrently.
        self._lock = Lock()
        self._cached_select = lru_cache(maxsize=4)(self._select)

    def __call__(
        self, urls: Sequence[str], referer: str, text: str, comment: str,
    ) -> ImageData | SendResult:
        unique = tuple(dict.fromkeys(url for url in urls if isinstance(url, str)))
        with self._lock:
            return self._cached_select(unique, referer, text, comment)

    def _select(
        self, urls: tuple[str, ...], referer: str, text: str, comment: str,
    ) -> ImageData | SendResult:
        with TemporaryDirectory(prefix="agentscroll-images-") as folder:
            directory = Path(folder)
            images = _candidates(urls, referer, directory)
            if not images:
                return SendResult("failed", "no_usable_image", 0)
            prompt = SHARE_IMAGE_PROMPT + json.dumps(
                {"正文": text, "评论": comment}, ensure_ascii=False,
            )
            with closing(build_configured_client(self._settings)) as client:
                result = client.chat(
                    prompt,
                    jpeg_paths=tuple(directory / f"{i + 1}.jpg" for i in range(len(images))),
                    timeout=30,
                    max_retries=0,
                    json_schema={
                        "type": "object",
                        "properties": {"image": {"type": "integer"}},
                        "required": ["image"],
                        "additionalProperties": False,
                    },
                )
        if not result.ok or not isinstance(result.parsed_json, dict):
            return SendResult("failed", "image_review_failed", 0)
        index = result.parsed_json.get("image")
        if type(index) is not int or not 0 <= index <= len(images):
            return SendResult("failed", "invalid_image_choice", 0)
        if index == 0:
            return SendResult("skipped", "no_added_value", 0)
        return images[index - 1]
