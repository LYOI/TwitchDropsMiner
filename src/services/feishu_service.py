"""Feishu (Lark) custom-bot webhook notification service for drop claims.

Feishu custom bots accept a JSON body with ``msg_type`` plus either ``text`` or
``interactive`` (card) content. When the bot has "签名校验" enabled, the request
must also carry ``timestamp`` and ``sign``:

    string_to_sign = f"{timestamp}\\n{secret}"
    sign = base64(hmac_sha256(key=string_to_sign, msg=""))

Unlike Discord, a failed delivery still returns HTTP 200, so the response body
must be inspected for a non-zero ``code``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import time
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from src.diagnostics import Diagnostics
    from src.models.drop import BaseDrop


logger = logging.getLogger("TwitchDrops")

# Feishu blue-ish header template that reads well on both light and dark themes.
CARD_TEMPLATE = "blue"

# Markdown metacharacters that would break the lark_md field rendering.
_MARKDOWN_CHARS = "\\*_~`[]()"


def _escape_markdown(text: str) -> str:
    """Escape lark_md special characters in values coming from Twitch."""
    escaped = ""
    for char in text:
        escaped += f"\\{char}" if char in _MARKDOWN_CHARS else char
    return escaped


def _truncate(text: str, limit: int = 512) -> str:
    """Truncate a card field to a safe length."""
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1].rstrip()}…"


class FeishuNotifier:
    """Send drop claim notifications through a Feishu / Lark custom bot."""

    # open.feishu.cn (China) and open.larksuite.com (international) share the path.
    _WEBHOOK_RE = re.compile(
        r"https://(?:open\.feishu\.cn|open\.larksuite\.com)"
        r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{8,128}"
    )

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        secret: str = "",
        diagnostics: Diagnostics | None = None,
    ):
        """
        Initialize the Feishu notifier.

        Args:
            webhook_url: Bot webhook URL, e.g.
                https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx-xxxx-xxxx
            secret: Optional signing secret shown by Feishu when 签名校验 is on.
            diagnostics: Shared diagnostics recorder.
        """
        self.webhook_url = webhook_url if self.is_valid_webhook(webhook_url) else None
        self.secret = (secret or "").strip()
        self.enabled = bool(self.webhook_url)
        self.diagnostics = diagnostics

    @staticmethod
    def is_valid_webhook(value: object) -> bool:
        """Accept only Feishu/Lark bot endpoints without URL modifiers."""
        return isinstance(value, str) and FeishuNotifier._WEBHOOK_RE.fullmatch(value) is not None

    @staticmethod
    def is_valid_secret(value: object) -> bool:
        """A signing secret is optional; when present it must be a plain token."""
        return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]{0,200}", value) is not None

    def _with_signature(self, payload: dict) -> dict:
        """Attach timestamp/sign when a signing secret is configured."""
        if not self.secret:
            return payload
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{self.secret}"
        digest = hmac.new(
            string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256
        ).digest()
        payload["timestamp"] = timestamp
        payload["sign"] = base64.b64encode(digest).decode("utf-8")
        return payload

    @staticmethod
    def _fields(drop: BaseDrop) -> list[dict]:
        """Build short lark_md fields for the drop card."""
        campaign = drop.campaign
        benefits = ", ".join(b.name for b in drop.benefits) or "Unknown"
        return [
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**游戏**\n{_truncate(_escape_markdown(campaign.game.name))}",
                },
            },
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**活动**\n{_truncate(_escape_markdown(campaign.name))}",
                },
            },
            {
                "is_short": False,
                "text": {
                    "tag": "lark_md",
                    "content": f"**掉落**\n{_truncate(_escape_markdown(drop.name))}",
                },
            },
            {
                "is_short": False,
                "text": {
                    "tag": "lark_md",
                    "content": f"**奖励**\n{_truncate(_escape_markdown(benefits))}",
                },
            },
        ]

    async def notify_drop_claimed(self, drop: BaseDrop) -> bool:
        """Send a card when a drop has been claimed."""
        if not self.enabled:
            return False
        try:
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": CARD_TEMPLATE,
                    "title": {"tag": "plain_text", "content": "🎁 Twitch Drop 已领取"},
                },
                "elements": [
                    {"tag": "div", "fields": self._fields(drop)},
                    {"tag": "hr"},
                    {
                        "tag": "note",
                        "elements": [
                            {"tag": "plain_text", "content": "TwitchDropsMiner Bot"}
                        ],
                    },
                ],
            }
            return await self._send({"msg_type": "interactive", "card": card})
        except Exception:
            logger.warning("Failed to build Feishu notification")
            return False

    async def test_connection(self) -> bool:
        """Send a one-off test card so the user can verify the webhook."""
        if not self.enabled:
            return False
        try:
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "green",
                    "title": {"tag": "plain_text", "content": "✅ 飞书连接测试成功"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": "掉落被领取时会推送通知到这个群。",
                        },
                    },
                    {
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": "TwitchDropsMiner Bot"}],
                    },
                ],
            }
            return await self._send({"msg_type": "interactive", "card": card})
        except Exception:
            logger.warning("Feishu connection test failed")
            return False

    async def _send(self, payload: dict) -> bool:
        """POST the payload and treat a non-zero business code as failure."""
        if not self.webhook_url:
            return False

        body = self._with_signature(dict(payload))
        try:
            async with aiohttp.ClientSession() as session, session.post(
                self.webhook_url,
                json=body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if self.diagnostics is not None:
                    self.diagnostics.record("feishu", status=response.status)
                if response.status != 200:
                    logger.warning("Feishu notification rejected (HTTP %s)", response.status)
                    return False
                try:
                    data = await response.json(content_type=None)
                except Exception:
                    logger.warning("Feishu notification returned a non-JSON body")
                    return False
                code = data.get("code", data.get("StatusCode", 0))
                if isinstance(code, int) and code == 0:
                    logger.debug("Feishu notification sent successfully")
                    return True
                logger.warning("Feishu notification rejected (code %s)", code)
                return False
        except asyncio.TimeoutError:
            if self.diagnostics is not None:
                self.diagnostics.record("feishu", outcome="timeout")
            logger.warning("Feishu notification timeout")
            return False
        except Exception:
            if self.diagnostics is not None:
                self.diagnostics.record("feishu", outcome="connection")
            logger.warning("Feishu notification connection failed")
            return False
