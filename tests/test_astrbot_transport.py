"""Unit tests for the AstrBot outbound transport."""

from __future__ import annotations

import json
import subprocess
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

import agentscroll.integrations.astrbot as astrbot_module
from agentscroll.config import AgentScrollSettings, AstrBotIntegrationSettings
from agentscroll.integrations import build_share_transports
from agentscroll.integrations.astrbot import AstrBotTransport
from agentscroll.sharing import SendResult


TARGET = "qq:GroupMessage:123456789"


def test_astrbot_transport_validates_target(monkeypatch) -> None:
    monkeypatch.setenv("AGENTSCROLL_ASTRBOT_API_KEY", "test-key")
    transport = AstrBotTransport(AstrBotIntegrationSettings())

    transport.validate_target(TARGET)
    with pytest.raises(ValueError, match="platform:message_type:session_id"):
        transport.validate_target("not-an-umo")


def test_astrbot_transport_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("AGENTSCROLL_ASTRBOT_API_KEY", raising=False)

    with pytest.raises(ValueError, match="API key environment variable is not set"):
        AstrBotTransport(AstrBotIntegrationSettings())


def test_astrbot_transport_retries_connect_failure_and_posts_expected_payload(
    monkeypatch,
) -> None:
    monkeypatch.setenv("AGENTSCROLL_ASTRBOT_API_KEY", "test-key")
    transport = AstrBotTransport(AstrBotIntegrationSettings())
    request = httpx.Request(
        "POST",
        "http://127.0.0.1:6185/api/v1/im/message",
    )
    responses = iter(
        [
            httpx.ConnectError("connect", request=request),
            httpx.Response(200, json={"status": "ok"}),
        ]
    )
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(astrbot_module.httpx, "post", post)
    monkeypatch.setattr(astrbot_module.time, "sleep", lambda _seconds: None)

    result = transport.send(TARGET, "hello")

    assert result == SendResult("sent", "ok", 2)
    assert len(calls) == 2
    assert calls[-1][0] == "http://127.0.0.1:6185/api/v1/im/message"
    assert calls[-1][1]["json"] == {"umo": TARGET, "message": "hello"}
    assert calls[-1][1]["headers"] == {"Authorization": "Bearer test-key"}


def test_astrbot_transport_does_not_retry_read_timeout(monkeypatch) -> None:
    monkeypatch.setenv("AGENTSCROLL_ASTRBOT_API_KEY", "test-key")
    transport = AstrBotTransport(AstrBotIntegrationSettings())
    request = httpx.Request(
        "POST",
        "http://127.0.0.1:6185/api/v1/im/message",
    )
    calls = 0

    def post(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("read", request=request)

    monkeypatch.setattr(astrbot_module.httpx, "post", post)

    result = transport.send(TARGET, "hello")

    assert result == SendResult("unknown", "ReadTimeout", 1)
    assert calls == 1


@pytest.mark.parametrize("choice", [1, 0, 4, True, None])
def test_astrbot_reviews_images_once_and_sends_only_selected_original(
    choice, monkeypatch, tmp_path,
) -> None:
    monkeypatch.setenv("AGENTSCROLL_ASTRBOT_API_KEY", "test-key")
    monkeypatch.setattr("agentscroll.config.INFERENCE_AUDIT_DIR", tmp_path)
    monkeypatch.setattr("agentscroll.inference.llm_client.CODEX_EXEC_RUN_DIR", tmp_path)
    settings = AgentScrollSettings(
        provider="codex_exec", model="test", api={"base_url": "https://example.com"},
    )
    transport = build_share_transports(["astrbot"], settings)["astrbot"]
    sizes = {"first": (480, 480), "long": (1280, 4900), "clear": (900, 1200)}
    original_client = httpx.Client

    def get(request):
        assert request.headers["Referer"] == "https://example.com/"
        name = request.url.path.lstrip("/")
        if name not in sizes:
            return httpx.Response(200, content=b"not an image")
        image = BytesIO()
        Image.new("RGB", sizes[name]).save(image, "PNG")
        return httpx.Response(200, content=image.getvalue())

    monkeypatch.setattr(
        astrbot_module.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(get), **kwargs),
    )
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        request = httpx.Request("POST", url)
        if url.endswith("/file"):
            return httpx.Response(
                200, json={"status": "ok", "data": {"attachment_id": "photo-1"}},
                request=request,
            )
        return httpx.Response(200, json={"status": "ok"}, request=request)

    monkeypatch.setattr(astrbot_module.httpx, "post", post)
    reviews = []

    def run(command, **kwargs):
        previews = [Path(command[i + 1]) for i, arg in enumerate(command) if arg == "--image"]
        reviews.append(previews)
        assert "新闻正文" in kwargs["input"] and "聊天评论" in kwargs["input"]
        for preview in previews:
            with Image.open(preview) as image:
                assert image.format == "JPEG" and max(image.size) <= 768
        if choice is None:
            raise subprocess.TimeoutExpired(command, 30)
        Path(command[command.index("--output-last-message") + 1]).write_text(
            json.dumps({"image": choice})
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    urls = [f"https://images.example.com/{name}" for name in ("first", "long", "broken", "clear")]
    if choice == 0:
        urls = urls[:1]
    results = [
        transport.send_image(
            target, urls, referer="https://example.com/post", text="新闻正文", comment="聊天评论",
        )
        for target in (TARGET, "qq:GroupMessage:987654321")
    ]
    assert len(reviews) == 1
    assert len(reviews[0]) == (1 if choice == 0 else 3)
    assert all(not preview.exists() for preview in reviews[0])
    if type(choice) is not int or choice != 1:
        assert not calls
        assert all(r.status == ("skipped" if choice == 0 else "failed") for r in results)
        return

    assert results == [SendResult("sent", "ok", 1)] * 2
    upload, delivery, _, _ = calls
    assert upload[0].endswith("/api/v1/file")
    _, image, content_type = upload[1]["files"]["file"]
    assert content_type == "image/png"
    with Image.open(BytesIO(image)) as picture:
        assert picture.size == sizes["first"]
    assert delivery[1]["json"] == {
        "umo": TARGET,
        "message": [{"type": "image", "attachment_id": "photo-1"}],
    }
