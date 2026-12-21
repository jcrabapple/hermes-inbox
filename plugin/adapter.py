"""Hermes Inbox outbound delivery platform adapter + agent tool for Hermes Agent.

Allows any Hermes cron job to deliver rich HTML/CSS or Markdown reports directly
to Hermes Inbox's dedicated Digests & Reports section via:
  - ``--deliver hermes_inbox`` (default category: report)
  - ``--deliver hermes_inbox:digest``
  - ``--deliver hermes_inbox:report``
  - ``--deliver hermes_inbox:briefing``
  - ``--deliver hermes_inbox:alert``
  - ``--deliver hermes_inbox:digest/My Group``
  - Or from an agent turn via the ``hermes_inbox_deliver`` tool.

Zero external dependencies (stdlib only). Auto-discovers local Hermes Inbox at
``http://127.0.0.1:8941`` and reads ``~/.config/hermes-inbox/token`` when
``HERMES_INBOX_TOKEN`` is not explicitly set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret, send_error
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.send_targets import StandaloneSendPolicy, parse_nonempty

logger = logging.getLogger(__name__)

PLATFORM_NAME = "hermes_inbox"
DEFAULT_URL = "http://127.0.0.1:8941"
DEFAULT_HOME_CHANNEL = "report"
VALID_CATEGORIES = frozenset({"digest", "report", "briefing", "alert", "delivery"})
_RICH_FILE_EXTS = frozenset({".html", ".htm", ".md", ".markdown", ".svg"})


def _default_token_path() -> Path:
    cfg = os.environ.get("HERMES_INBOX_CONFIG")
    if cfg:
        return Path(cfg).expanduser() / "token"
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(xdg) / "hermes-inbox" / "token"


def _resolve_url(extra: dict[str, Any] | None = None) -> str:
    extra = extra or {}
    raw = (
        str(extra.get("url") or "").strip()
        or str(get_scoped_secret("HERMES_INBOX_URL", "") or "").strip()
        or DEFAULT_URL
    )
    return raw.rstrip("/")


def _resolve_token(extra: dict[str, Any] | None = None) -> str:
    extra = extra or {}
    tok = (
        str(extra.get("token") or "").strip()
        or str(get_scoped_secret("HERMES_INBOX_TOKEN", "") or "").strip()
    )
    if tok:
        return tok
    token_path = _default_token_path()
    try:
        if token_path.is_file():
            return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _resolve_profile() -> str:
    try:
        from hermes_cli.profiles import get_active_profile_name
        name = str(get_active_profile_name() or "").strip()
        return name or "default"
    except Exception:
        return "default"


def _parse_chat_target(chat_id: str | None) -> tuple[str, Optional[str]]:
    """Map target chat_id to ``(category, optional_group_override)``.

    Examples:
      - ``"digest"`` -> ``("digest", None)``
      - ``"report"`` -> ``("report", None)``
      - ``"digest/Weekly HN"`` -> ``("digest", "Weekly HN")``
      - ``"Weekly HN"`` -> ``("report", "Weekly HN")`` (server infers digest if titled digest)
    """
    raw = str(chat_id or "").strip()
    if not raw:
        return DEFAULT_HOME_CHANNEL, None
    if "/" in raw:
        head, tail = raw.split("/", 1)
        head_low = head.strip().lower()
        tail_clean = tail.strip() or None
        if head_low in VALID_CATEGORIES:
            return head_low, tail_clean
    low = raw.lower()
    if low in VALID_CATEGORIES:
        return low, None
    return DEFAULT_HOME_CHANNEL, raw


def _maybe_read_rich_attachment(message: str, media_files: Optional[list[Any]]) -> tuple[str, Optional[str], list[str]]:
    """If a cron run attached an HTML/Markdown file via MEDIA:, prefer its rich body when helpful."""
    attachments: list[str] = []
    rich_body: Optional[str] = None
    rich_mime: Optional[str] = None
    for entry in media_files or []:
        path_str = entry[0] if isinstance(entry, (tuple, list)) and entry else str(entry)
        if not path_str:
            continue
        p = Path(path_str)
        attachments.append(p.name)
        ext = p.suffix.lower()
        if rich_body is None and ext in _RICH_FILE_EXTS and p.is_file():
            try:
                if p.stat().st_size <= 2_000_000:
                    rich_body = p.read_text(encoding="utf-8", errors="replace")
                    if ext in (".html", ".htm"):
                        rich_mime = "text/html"
                    elif ext == ".svg":
                        rich_mime = "image/svg+xml"
                    else:
                        rich_mime = "text/markdown"
            except OSError:
                pass
    if rich_body is not None:
        # When the cron text is empty or just a short wrapper/note, deliver the rich file body directly.
        if not message.strip() or len(message.strip()) < 600:
            return rich_body, rich_mime, attachments
    return message, None, attachments


def _post_delivery_sync(
    *,
    url: str,
    token: str,
    payload: dict[str, Any],
    timeout: float = 20.0,
) -> dict[str, Any]:
    """POST a delivery payload to ``<url>/api/deliveries`` using stdlib urllib."""
    if not token:
        return send_error(
            "hermes_inbox: no token found (set HERMES_INBOX_TOKEN or start hermes-inbox to create ~/.config/hermes-inbox/token)"
        )
    endpoint = f"{url.rstrip('/')}/api/deliveries"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            if resp.status < 300 and data.get("ok"):
                return {
                    "success": True,
                    "platform": PLATFORM_NAME,
                    "message_id": str(data.get("id", "")),
                    "category": data.get("category"),
                    "title": data.get("title"),
                }
            return send_error(f"hermes_inbox HTTP {resp.status}: {raw[:240]}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:240]
        return send_error(f"hermes_inbox HTTP {exc.code}: {err_body}")
    except Exception as exc:
        return send_error(f"hermes_inbox delivery failed: {exc}")


def check_requirements() -> bool:
    return True


def is_connected(pconfig: Optional[PlatformConfig] = None) -> bool:
    extra = getattr(pconfig, "extra", None) or {}
    return bool(_resolve_token(extra))


def validate_config(pconfig: Optional[PlatformConfig] = None) -> bool:
    return is_connected(pconfig)


class HermesInboxAdapter(BasePlatformAdapter):
    """Outbound-only Hermes Inbox delivery adapter (zero inbound polling)."""

    supports_async_delivery = True
    splits_long_messages = True  # Accept full reports/digests without 4000-char gateway truncation

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        extra = getattr(config, "extra", None) or {}
        self._url = _resolve_url(extra)
        self._token = _resolve_token(extra)
        self._running = False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._url = _resolve_url(getattr(self.config, "extra", None) or {})
        self._token = _resolve_token(getattr(self.config, "extra", None) or {})
        if not self._token:
            logger.warning("[%s] No Hermes Inbox token found; outbound deliveries will fail until configured", self.name)
            return False
        self._running = True
        logger.info("[%s] Outbound delivery adapter ready (%s)", self.name, self._url)
        return True

    async def disconnect(self) -> None:
        self._running = False

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        meta = metadata or {}
        category, group_override = _parse_chat_target(chat_id)
        payload: dict[str, Any] = {
            "body": content,
            "category": category,
            "profile": _resolve_profile(),
            "via": "hermes_cron",
        }
        if group_override:
            payload["group"] = group_override
        if meta.get("job_id"):
            payload["job_id"] = str(meta["job_id"])
        if meta.get("title"):
            payload["title"] = str(meta["title"])
        if meta.get("content_type"):
            payload["content_type"] = str(meta["content_type"])

        result = await asyncio.to_thread(
            _post_delivery_sync,
            url=self._url,
            token=self._token,
            payload=payload,
        )
        if result.get("success"):
            return SendResult(success=True, message_id=result.get("message_id"), raw_response=result)
        return SendResult(success=False, error=str(result.get("error") or "delivery failed"))

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id or DEFAULT_HOME_CHANNEL, "type": "dm"}


def _env_enablement() -> Optional[dict[str, Any]]:
    token = _resolve_token()
    if not token:
        return None
    url = _resolve_url()
    home = str(get_scoped_secret("HERMES_INBOX_HOME_CHANNEL", "") or "").strip() or DEFAULT_HOME_CHANNEL
    return {
        "url": url,
        "token": token,
        "home_channel": {"chat_id": home, "name": f"Hermes Inbox ({home})"},
    }


async def _standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list[Any]] = None,
    force_document: bool = False,
) -> dict[str, Any]:
    """Out-of-process cron/send_message delivery to Hermes Inbox."""
    extra = getattr(pconfig, "extra", None) or {}
    url = _resolve_url(extra)
    token = _resolve_token(extra)
    category, group_override = _parse_chat_target(chat_id)
    body, content_type, attachments = _maybe_read_rich_attachment(message, media_files)
    payload: dict[str, Any] = {
        "body": body,
        "category": category,
        "profile": _resolve_profile(),
        "via": "hermes_cron",
    }
    if content_type:
        payload["content_type"] = content_type
    if group_override:
        payload["group"] = group_override
    if attachments:
        payload["attachments"] = attachments
    res = await asyncio.to_thread(
        _post_delivery_sync,
        url=url,
        token=token,
        payload=payload,
    )
    if res.get("success"):
        res["chat_id"] = chat_id or DEFAULT_HOME_CHANNEL
        if attachments:
            res["media_delivered"] = True
    return res


def _standalone_send_policy() -> StandaloneSendPolicy:
    import dataclasses
    fields = {f.name for f in dataclasses.fields(StandaloneSendPolicy)}
    extra = {"sends_while_disabled": True} if "sends_while_disabled" in fields else {}
    return StandaloneSendPolicy(label="Hermes Inbox", media=True, all_sends=True, **extra)


# ── Agent-callable tool: hermes_inbox_deliver ────────────────────────────

_DELIVER_TOOL_SCHEMA = {
    "name": "hermes_inbox_deliver",
    "description": (
        "Deliver a formatted report, digest, or briefing (HTML/CSS or Markdown) directly "
        "into the dedicated Digests & Reports section of Hermes Inbox. Use this when you want "
        "the full report or digest itself delivered to the Hermes Inbox app — separate from "
        "short cron status/confirmation messages."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Report or digest title (e.g. 'Weekly HN Report — Dec 6, 2026').",
            },
            "body": {
                "type": "string",
                "description": "Full report body in HTML (with inline CSS) or Markdown.",
            },
            "content_type": {
                "type": "string",
                "enum": ["markdown", "html", "text"],
                "description": "Format of body ('html' for HTML/CSS digests, 'markdown' for Markdown).",
            },
            "category": {
                "type": "string",
                "enum": ["digest", "report", "briefing", "alert", "delivery"],
                "description": "Section category in Hermes Inbox (default: 'digest' or 'report').",
            },
            "group": {
                "type": "string",
                "description": "Sender or cron job display name (e.g. 'Weekly HN Report').",
            },
            "summary": {
                "type": "string",
                "description": "Optional short plain-text summary shown in the list preview.",
            },
            "link": {
                "type": "string",
                "description": "Optional canonical source URL.",
            },
            "job_id": {
                "type": "string",
                "description": "Optional originating Hermes cron job ID.",
            },
        },
        "required": ["title", "body"],
    },
}


def _handle_deliver_tool(args: dict[str, Any], **kwargs: Any) -> str:
    title = str(args.get("title") or "").strip()
    body = str(args.get("body") or "")
    if not title and not body.strip():
        return json.dumps({"ok": False, "error": "title or body is required"})
    ctype_raw = str(args.get("content_type") or "").strip().lower()
    ctype = {
        "html": "text/html",
        "markdown": "text/markdown",
        "md": "text/markdown",
        "text": "text/plain",
    }.get(ctype_raw) or (ctype_raw if "/" in ctype_raw else None)

    payload: dict[str, Any] = {
        "title": title,
        "body": body,
        "category": args.get("category") or "report",
        "group": args.get("group") or title,
        "profile": _resolve_profile(),
        "via": "tool",
    }
    if ctype:
        payload["content_type"] = ctype
    if args.get("summary"):
        payload["summary"] = str(args["summary"])
    if args.get("link"):
        payload["link"] = str(args["link"])
    if args.get("job_id"):
        payload["job_id"] = str(args["job_id"])

    res = _post_delivery_sync(
        url=_resolve_url(),
        token=_resolve_token(),
        payload=payload,
    )
    if res.get("success"):
        return json.dumps({
            "ok": True,
            "id": res.get("message_id"),
            "category": res.get("category"),
            "title": res.get("title") or title,
        })
    return json.dumps({"ok": False, "error": res.get("error", "delivery failed")})


def register(ctx) -> None:
    """Register the ``hermes_inbox`` cron delivery platform and ``hermes_inbox_deliver`` tool."""
    ctx.register_platform(
        name=PLATFORM_NAME,
        label="Hermes Inbox",
        adapter_factory=HermesInboxAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        config_connected_fn=is_connected,
        required_env=[],
        dashboard_description=(
            "Deliver cron reports and HTML/Markdown digests directly into the Digests & Reports "
            "section of Hermes Inbox."
        ),
        dashboard_env_vars=("HERMES_INBOX_URL", "HERMES_INBOX_TOKEN", "HERMES_INBOX_HOME_CHANNEL"),
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="HERMES_INBOX_HOME_CHANNEL",
        target_ref_syntax_fn=parse_nonempty,
        standalone_send=_standalone_send_policy(),
        standalone_sender_fn=_standalone_send,
        max_message_length=0,
        emoji="📥",
        pii_safe=True,
        allow_update_command=False,
        credential_exclusive=False,
        platform_hint=(
            "You are delivering directly to Hermes Inbox. Full HTML/CSS and Markdown are rendered "
            "natively in the Digests & Reports section — produce the complete report cleanly without "
            "chat-length truncation."
        ),
    )
    ctx.register_tool(
        name="hermes_inbox_deliver",
        toolset="hermes_inbox",
        schema=_DELIVER_TOOL_SCHEMA,
        handler=_handle_deliver_tool,
        check_fn=check_requirements,
        description="Deliver an HTML or Markdown report/digest directly to Hermes Inbox.",
        emoji="📥",
    )
