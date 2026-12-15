"""External service integrations."""

from __future__ import annotations

from collections.abc import Iterable

from agentscroll.config import AgentScrollSettings
from agentscroll.sharing import ShareTransport
from agentscroll.sharing.images import ShareImageSelector

from .astrbot import AstrBotTransport


def build_share_transports(
    names: Iterable[str],
    settings: AgentScrollSettings,
) -> dict[str, ShareTransport]:
    requested = set(names)
    unsupported = requested - {"astrbot"}
    if unsupported:
        raise ValueError(
            f"Unsupported sharing transports: {', '.join(sorted(unsupported))}"
        )
    transports: dict[str, ShareTransport] = {}
    if "astrbot" in requested:
        transports["astrbot"] = AstrBotTransport(
            settings.integrations.astrbot, image_selector=ShareImageSelector(settings)
        )
    return transports


__all__ = ["AstrBotTransport", "build_share_transports"]
