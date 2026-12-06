"""First-class delivery ingress for reports, digests, and briefings (source='delivery').

Keeps delivered reports/digests cleanly separated from cron run transcripts and
delivery confirmation messages (source='cron'). Zero third-party dependencies.
"""
from __future__ import annotations

import html as html_mod
import re
import secrets
import sqlite3
import time
from typing import Any

from . import sources, store

DELIVERY_BODY_CAP = 2_000_000  # Rich HTML/CSS digests can exceed the 300 KB cron cap.
VALID_CATEGORIES = ("digest", "report", "briefing", "alert", "delivery")

_CRON_WRAP_HEAD_RE = re.compile(
    r"^\s*Cronjob Response:\s*(?P<name>[^\r\n]+)\r?\n"
    r"\(job_id:\s*(?P<job_id>[^)\r\n]+)\)\r?\n"
    r"-{3,}\s*\r?\n\s*",
)
_CRON_WRAP_FOOT_RE = re.compile(
    r"\r?\n\s*To stop or manage this job, send me a new message[^\r\n]*\s*$",
    re.I,
)
_HTML_TAG_RE = re.compile(
    r"^\s*(?:<!DOCTYPE\s+html|<html\b|<head\b|<body\b|<style\b|<div\b|<table\b|<article\b|<section\b|<header\b|<main\b|<h[1-6]\b|<p\b|<svg\b)",
    re.I,
)
_HTML_TITLE_RE = re.compile(r"<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)>", re.I | re.S)
_STYLE_SCRIPT_RE = re.compile(r"<(?:style|script|head)\b[^>]*>.*?</(?:style|script|head)>", re.I | re.S)
_BLOCK_END_RE = re.compile(r"</(?:p|div|li|tr|h[1-6]|section|article|header|footer|blockquote)>|<br\s*/?>", re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def unwrap_cron_response(text: str) -> tuple[str | None, str | None, str]:
    """Unwrap Hermes Agent's standard cron response wrapper if present.

    Returns ``(job_name, job_id, inner_body)``. If not wrapped, returns
    ``(None, None, text)``.
    """
    m = _CRON_WRAP_HEAD_RE.match(text or "")
    if not m:
        return None, None, text
    name = m.group("name").strip() or None
    job_id = m.group("job_id").strip() or None
    inner = text[m.end():]
    inner = _CRON_WRAP_FOOT_RE.sub("", inner).strip()
    return name, job_id, inner


def detect_mime(body: str, explicit_mime: str | None = None) -> str:
    """Normalize or infer MIME type ('text/html', 'text/markdown', 'text/plain')."""
    if explicit_mime:
        low = explicit_mime.strip().lower().split(";", 1)[0].strip()
        if low in ("html", "text/html", "application/xhtml+xml"):
            return "text/html"
        if low in ("svg", "image/svg+xml"):
            return "image/svg+xml"
        if low in ("md", "markdown", "text/markdown"):
            return "text/markdown"
        if low in ("text", "plain", "text/plain"):
            return "text/plain"
        if "/" in low:
            return low
    sample = (body or "").lstrip()[:2048]
    if _HTML_TAG_RE.match(sample):
        return "text/html"
    return "text/markdown"


def strip_html_text(raw_html: str) -> str:
    """Convert HTML into clean plain text for title/summary/FTS previews."""
    cleaned = _STYLE_SCRIPT_RE.sub(" ", raw_html or "")
    cleaned = _BLOCK_END_RE.sub("\n", cleaned)
    cleaned = _ANY_TAG_RE.sub(" ", cleaned)
    cleaned = html_mod.unescape(cleaned)
    lines = [" ".join(line.split()) for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line)


def extract_title_and_summary(body: str, mime: str, fallback_text: str | None = None) -> tuple[str, str]:
    """Derive a clean (title, summary) from HTML or Markdown content."""
    if mime in ("text/html", "image/svg+xml"):
        m = _HTML_TITLE_RE.search(body or "")
        extracted_title = ""
        if m:
            extracted_title = " ".join(html_mod.unescape(_ANY_TAG_RE.sub(" ", m.group(1))).split())
        plain = fallback_text.strip() if fallback_text and fallback_text.strip() else strip_html_text(body)
        subj, prev = sources.summarize(plain, limit=240)
        title = (extracted_title or subj or "Delivered Report")[:300]
        if extracted_title and subj and subj.lower() != extracted_title.lower():
            summary = f"{subj} {prev}".strip()[:240]
        else:
            summary = (prev or subj)[:240]
        return title, summary
    subj, prev = sources.summarize(body or "", limit=240)
    return (subj or "Delivered Report")[:300], (prev or subj)[:240]


def normalize_category(raw: str | None, *, title: str = "", group: str = "") -> str:
    """Normalize category to one of VALID_CATEGORIES, inferring 'digest' when obvious."""
    low = (raw or "").strip().lower()
    if low in VALID_CATEGORIES:
        return low
    aliases = {
        "digests": "digest",
        "newsletter": "digest",
        "roundup": "digest",
        "reports": "report",
        "summary": "report",
        "brief": "briefing",
        "briefings": "briefing",
        "alerts": "alert",
        "warning": "alert",
        "error": "alert",
        "deliveries": "delivery",
    }
    if low in aliases:
        return aliases[low]
    hint = f"{title} {group}".lower()
    if any(w in hint for w in ("digest", "newsletter", "roundup")):
        return "digest"
    if any(w in hint for w in ("briefing", "brief")):
        return "briefing"
    return "report"


def ingest_delivery(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate, normalize, and insert a delivered report/digest into `items`.

    Returns ``{"id": int, "source": "delivery", "category": str, "mime": str, "title": str}``.
    Raises ``ValueError`` if both body and title are empty.
    """
    raw_html = payload.get("html")
    raw_md = payload.get("markdown")
    raw_text = payload.get("text")
    raw_body = payload.get("body")

    explicit_mime = payload.get("content_type") or payload.get("mime")
    if raw_html is not None and str(raw_html).strip():
        body = str(raw_html)
        explicit_mime = explicit_mime or "text/html"
    elif raw_md is not None and str(raw_md).strip():
        body = str(raw_md)
        explicit_mime = explicit_mime or "text/markdown"
    elif raw_body is not None:
        body = str(raw_body)
    elif raw_text is not None:
        body = str(raw_text)
        explicit_mime = explicit_mime or "text/plain"
    else:
        body = ""

    # Unwrap Hermes Agent's standard cron response wrapper if present.
    wrapped_name, wrapped_job_id, unwrapped_body = unwrap_cron_response(body)
    body = unwrapped_body[:DELIVERY_BODY_CAP]

    mime = detect_mime(body, explicit_mime)
    inferred_title, inferred_summary = extract_title_and_summary(
        body, mime, fallback_text=str(raw_text) if raw_text is not None else None
    )

    title = str(payload.get("title") or "").strip()
    if not title:
        title = wrapped_name or inferred_title
    title = title[:300]

    if not body.strip() and not title:
        raise ValueError("title or body required")

    group_label = str(payload.get("group") or payload.get("group_label") or wrapped_name or "").strip()
    job_id = str(payload.get("job_id") or wrapped_job_id or "").strip() or None
    category = normalize_category(payload.get("category"), title=title, group=group_label)

    if not group_label:
        group_label = title if len(title) <= 60 else category.title() + "s"

    raw_group_key = str(payload.get("group_key") or "").strip()
    if raw_group_key:
        group_key = raw_group_key
    elif job_id:
        group_key = job_id
    else:
        group_key = re.sub(r"[^a-z0-9]+", "-", group_label.lower()).strip("-") or category

    summary = str(payload.get("summary") or "").strip()
    if not summary:
        summary = inferred_summary
    summary = summary[:240]

    profile = str(payload.get("profile") or "default").strip() or "default"
    attention = bool(payload.get("attention")) or category == "alert"
    now = float(payload.get("ts") or time.time())
    dedup_key = str(payload.get("dedup_key") or "").strip()
    source_ref = dedup_key if dedup_key else f"{now:.6f}-{secrets.token_hex(4)}"

    extra: dict[str, Any] = {
        "mime": mime,
        "category": category,
        "via": str(payload.get("via") or "api"),
    }
    if job_id:
        extra["job_id"] = job_id
    if payload.get("sender"):
        extra["sender"] = str(payload["sender"])
    if payload.get("link"):
        extra["link"] = str(payload["link"])
    if payload.get("tags"):
        extra["tags"] = list(payload["tags"]) if isinstance(payload["tags"], (list, tuple)) else [str(payload["tags"])]
    if payload.get("attachments"):
        extra["attachments"] = list(payload["attachments"])

    item_id = store.insert_item(conn, {
        "source": "delivery",
        "source_ref": source_ref,
        "title": title,
        "summary": summary,
        "body": body,
        "status": category,
        "attention": attention,
        "noise": False,
        "group_key": group_key,
        "group_label": group_label,
        "profile": profile,
        "ts": now,
        "extra": extra,
    })
    return {
        "id": item_id,
        "source": "delivery",
        "category": category,
        "mime": mime,
        "title": title,
    }
