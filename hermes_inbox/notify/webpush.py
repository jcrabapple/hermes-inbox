"""RFC 8291 (aes128gcm) encrypted UnifiedPush sender with stdlib HMAC wake-tickle fallback.

Zero-dependency invariant:
- `cryptography` is NEVER imported at module import time.
- When `cryptography>=42` is installed (`hermes-inbox[push]`), Tier A encrypts
  self-contained display payloads using RFC 8291 + RFC 8188 with fixed-bucket
  trailing zero padding (512 / 1024 / 2048 / 3993 bytes).
- When `cryptography` is absent, Tier B emits an opaque 49-byte stdlib HMAC-SHA256
  wake-tickle frame (never plaintext).
- Never sends cleartext Title / Tags / Priority / Click headers to relays.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger("hermes_inbox.notify.webpush")

_WEBPUSH_INFO_PREFIX = b"WebPush: info\x00"
_CEK_INFO = b"Content-Encoding: aes128gcm\x00"
_NONCE_INFO = b"Content-Encoding: nonce\x00"
_WAKE_LABEL = b"hermes-inbox-wake-v1"
_DEFAULT_RECORD_SIZE = 4096
_DEFAULT_TTL_SECONDS = 86400
_DEFAULT_TIMEOUT_SECONDS = 10.0
_PAD_BUCKETS = (512, 1024, 2048, 3993)
_BACKOFF_SCHEDULE_S = (30, 120, 600)
_MAX_ATTEMPTS = 4
_MAX_MEMBER_IDS = 25


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on HTTP 3xx redirects so push bodies never leak to redirected hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"Redirect refused ({code})", headers, fp,
        )


def has_cryptography() -> bool:
    """Return True if the optional [push] extra (`cryptography`) is importable."""
    try:
        from cryptography.hazmat.primitives.asymmetric import ec  # noqa: F401
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except Exception:
        return False


def active_crypto_mode() -> str:
    return "aes128gcm" if has_cryptography() else "tickle_hmac"


def _decode_b64url(raw: str) -> bytes:
    cleaned = (raw or "").strip()
    padded = cleaned + "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _encode_b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def pad_rfc8188_record(plaintext: bytes, *, bucket_pad: bool = True) -> bytes:
    """Append RFC 8188 final-record delimiter 0x02 and optional fixed-bucket zero padding."""
    raw = plaintext + b"\x02"
    if not bucket_pad:
        return raw
    target = next((b for b in _PAD_BUCKETS if b >= len(raw)), len(raw))
    return raw + b"\x00" * (target - len(raw))


def encrypt_aes128gcm(
    plaintext: bytes,
    *,
    p256dh: str,
    auth: str,
    salt: bytes | None = None,
    server_private_key=None,
    record_size: int = _DEFAULT_RECORD_SIZE,
    bucket_pad: bool = True,
) -> bytes:
    """Encrypt *plaintext* according to RFC 8291 + RFC 8188 (`aes128gcm`)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    ua_public_bytes = _decode_b64url(p256dh)
    if len(ua_public_bytes) != 65 or ua_public_bytes[0] != 0x04:
        raise ValueError("p256dh must be a 65-byte uncompressed P-256 point")
    auth_secret = _decode_b64url(auth)
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")

    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public_bytes)
    as_private_key = server_private_key or ec.generate_private_key(ec.SECP256R1())
    as_public_bytes = as_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )

    content_salt = salt if salt is not None else secrets.token_bytes(16)
    if len(content_salt) != 16:
        raise ValueError("salt must be 16 bytes")

    def _hkdf(ikm: bytes, s: bytes, info: bytes, length: int) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=length, salt=s, info=info).derive(ikm)

    ecdh_secret = as_private_key.exchange(ec.ECDH(), ua_public_key)
    key_info = _WEBPUSH_INFO_PREFIX + ua_public_bytes + as_public_bytes
    ikm = _hkdf(ecdh_secret, auth_secret, key_info, 32)
    cek = _hkdf(ikm, content_salt, _CEK_INFO, 16)
    nonce = _hkdf(ikm, content_salt, _NONCE_INFO, 12)

    padded_record = pad_rfc8188_record(plaintext, bucket_pad=bucket_pad)
    min_rs = len(padded_record) + 16
    effective_rs = max(int(record_size), min_rs)
    ciphertext = AESGCM(cek).encrypt(nonce, padded_record, b"")

    header = content_salt + struct.pack("!IB", effective_rs, len(as_public_bytes)) + as_public_bytes
    return header + ciphertext


def decrypt_aes128gcm(body: bytes, *, client_private_key, auth: str) -> bytes:
    """Decrypt an RFC 8291 `aes128gcm` message using the subscriber's P-256 private key."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    if len(body) < 16 + 4 + 1 + 65 + 17:
        raise ValueError("aes128gcm body too short")
    content_salt = body[:16]
    id_len = body[20]
    if id_len != 65:
        raise ValueError(f"Unsupported aes128gcm keyid length: {id_len}")
    as_public_bytes = body[21:21 + id_len]
    ciphertext = body[21 + id_len:]

    ua_public_bytes = client_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = _decode_b64url(auth)
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")

    def _hkdf(ikm: bytes, s: bytes, info: bytes, length: int) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=length, salt=s, info=info).derive(ikm)

    as_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public_bytes)
    ecdh_secret = client_private_key.exchange(ec.ECDH(), as_public_key)
    key_info = _WEBPUSH_INFO_PREFIX + ua_public_bytes + as_public_bytes
    ikm = _hkdf(ecdh_secret, auth_secret, key_info, 32)
    cek = _hkdf(ikm, content_salt, _CEK_INFO, 16)
    nonce = _hkdf(ikm, content_salt, _NONCE_INFO, 12)

    padded_record = AESGCM(cek).decrypt(nonce, ciphertext, b"")
    stripped = padded_record.rstrip(b"\x00")
    if not stripped or stripped[-1] != 0x02:
        raise ValueError("Invalid RFC 8188 record delimiter")
    return stripped[:-1]


def build_tickle_hmac(delivery_id: int, auth: str, *, nonce: bytes | None = None) -> bytes:
    """Build 49-byte opaque stdlib HMAC wake-tickle frame (zero cleartext leakage).

    Wire format: 0x01 || nonce (16B) || delivery_id (uint64 BE, 8B) || HMAC-SHA256[:24]
    """
    auth_secret = _decode_b64url(auth)
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")
    n = nonce if nonce is not None else secrets.token_bytes(16)
    if len(n) != 16:
        raise ValueError("nonce must be 16 bytes")
    id_be = struct.pack("!Q", int(delivery_id))
    tag = hmac.new(auth_secret, _WAKE_LABEL + n + id_be, hashlib.sha256).digest()[:24]
    return b"\x01" + n + id_be + tag


def verify_tickle_hmac(frame: bytes, auth: str) -> int | None:
    """Verify a 49-byte wake-tickle frame in constant time; returns delivery_id or None."""
    if not isinstance(frame, (bytes, bytearray)) or len(frame) != 49 or frame[0] != 0x01:
        return None
    try:
        auth_secret = _decode_b64url(auth)
    except Exception:
        return None
    if len(auth_secret) != 16:
        return None
    nonce = bytes(frame[1:17])
    id_be = bytes(frame[17:25])
    tag = bytes(frame[25:49])
    expected = hmac.new(auth_secret, _WAKE_LABEL + nonce + id_be, hashlib.sha256).digest()[:24]
    if not hmac.compare_digest(tag, expected):
        return None
    return struct.unpack("!Q", id_be)[0]


def _actions_for_event(channel: str, kind: str) -> list[str]:
    if channel == "digests" or kind in ("digest", "summary"):
        return ["mark_all_read", "archive_all", "open_digest"]
    if channel == "alerts_failures":
        return ["read", "snooze1h", "mute4h"]
    if channel == "cron_results":
        return ["read", "archive", "mute4h"]
    return ["read", "archive"]


def build_push_payload(conn: sqlite3.Connection, event: sqlite3.Row | dict) -> dict[str, Any]:
    """Build self-contained display payload <= 700 bytes (plain text only, no URLs/bodies)."""
    ev = dict(event)
    ev_id = int(ev["id"])
    kind = str(ev["kind"])
    channel = str(ev["channel"])
    job_obj = None
    grp = f"src:{ev['source']}"
    if ev.get("job_id"):
        prof = ev.get("profile") or "default"
        cat = conn.execute(
            "SELECT name FROM job_catalog WHERE profile=? AND job_id=?",
            (prof, ev["job_id"]),
        ).fetchone()
        job_name = (cat["name"] if cat else ev["job_id"])[:60]
        job_obj = {"p": prof, "id": ev["job_id"], "n": job_name}
        grp = f"job:{prof}:{ev['job_id']}"

    member_item_ids: list[int] = []
    batch_id = ev_id if kind in ("digest", "summary") else None
    if batch_id is not None:
        rows = conn.execute(
            "SELECT DISTINCT item_id FROM notification_events WHERE batch_id=? AND item_id IS NOT NULL ORDER BY id LIMIT ?",
            (ev_id, _MAX_MEMBER_IDS),
        ).fetchall()
        member_item_ids = [int(r[0]) for r in rows]

    payload: dict[str, Any] = {
        "v": 1,
        "id": ev_id,
        "ts": int(ev["created_at"]),
        "kind": kind,
        "sev": ev["severity"],
        "ch": channel,
        "title": str(ev["title"])[:140],
        "text": str(ev.get("text") or "")[:240],
        "job": job_obj,
        "item": ev.get("item_id"),
        "grp": grp,
        "batch": batch_id,
        "actions": _actions_for_event(channel, kind),
    }
    if member_item_ids:
        payload["member_item_ids"] = member_item_ids

    # Ensure encoded UTF-8 stays well within 700 bytes by clipping text if needed.
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > 700 and payload["text"]:
        over = len(encoded) - 680
        payload["text"] = payload["text"][: max(0, len(payload["text"]) - over - 2)].rstrip() + "…"
    return payload


def send_unifiedpush(
    endpoint: str,
    body: bytes,
    *,
    is_aes128gcm: bool,
    ttl: int = _DEFAULT_TTL_SECONDS,
    urgency: str = "high",
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    opener: urllib.request.OpenerDirector | None = None,
) -> tuple[int, str | None]:
    """POST opaque ciphertext or tickle frame to UnifiedPush relay (zero cleartext headers)."""
    headers = {
        "Content-Type": "application/octet-stream",
        "TTL": str(int(ttl)),
        "Urgency": urgency,
    }
    if is_aes128gcm:
        headers["Content-Encoding"] = "aes128gcm"
    req = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
    http_opener = opener or urllib.request.build_opener(_NoRedirectHandler())
    try:
        with http_opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), None
    except urllib.error.HTTPError as exc:
        return int(exc.code), str(exc.reason or exc)[:200]
    except Exception as exc:
        return 0, str(exc)[:200]


def dispatch_pending(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
    sender: Callable[..., tuple[int, str | None]] | None = None,
) -> dict[str, int]:
    """Dispatch due UnifiedPush deliveries with Tier A (RFC 8291) or Tier B (tickle_hmac)."""
    t_now = time.time() if now_ts is None else now_ts
    rows = conn.execute(
        """SELECT d.id AS deliv_id, d.event_id, d.device_id, d.attempts,
                  dev.push_endpoint, dev.push_p256dh, dev.push_auth, dev.push_state, dev.revoked_at
           FROM notification_deliveries d
           JOIN devices dev ON dev.id = d.device_id
           WHERE d.transport = 'unifiedpush'
             AND d.state = 'pending'
             AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
           ORDER BY d.id ASC
           LIMIT 50""",
        (t_now,),
    ).fetchall()
    stats = {"sent": 0, "retried": 0, "failed": 0, "gone": 0}
    if not rows:
        return stats

    use_aes = has_cryptography()
    send_fn = sender or send_unifiedpush

    for r in rows:
        deliv_id = r["deliv_id"]
        if r["revoked_at"] is not None or not r["push_endpoint"] or r["push_state"] == "gone":
            conn.execute(
                "UPDATE notification_deliveries SET state='expired', last_error='device_unavailable' WHERE id=?",
                (deliv_id,),
            )
            continue

        ev = conn.execute("SELECT * FROM notification_events WHERE id=?", (r["event_id"],)).fetchone()
        if ev is None:
            conn.execute("UPDATE notification_deliveries SET state='expired' WHERE id=?", (deliv_id,))
            continue

        try:
            if use_aes:
                payload = build_push_payload(conn, ev)
                plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                body = encrypt_aes128gcm(plaintext, p256dh=r["push_p256dh"], auth=r["push_auth"])
            else:
                body = build_tickle_hmac(deliv_id, r["push_auth"])
        except Exception as exc:
            conn.execute(
                "UPDATE notification_deliveries SET state='failed', last_error=? WHERE id=?",
                (f"encrypt_error: {exc}"[:200], deliv_id),
            )
            stats["failed"] += 1
            continue

        urgency = "high" if ev["channel"] in ("alerts_failures", "cron_results") else "normal"
        status, err = send_fn(r["push_endpoint"], body, is_aes128gcm=use_aes, urgency=urgency)
        attempts = int(r["attempts"] or 0) + 1

        if 200 <= status < 300:
            conn.execute(
                "UPDATE notification_deliveries SET state='sent', attempts=?, sent_at=?, last_error=NULL WHERE id=?",
                (attempts, t_now, deliv_id),
            )
            conn.execute(
                "UPDATE devices SET push_state='ok', last_push_at=? WHERE id=?",
                (t_now, r["device_id"]),
            )
            stats["sent"] += 1
        elif status in (404, 410):
            conn.execute(
                "UPDATE notification_deliveries SET state='failed', attempts=?, last_error=? WHERE id=?",
                (attempts, f"HTTP {status} gone", deliv_id),
            )
            conn.execute(
                "UPDATE devices SET push_state='gone', push_endpoint=NULL WHERE id=?",
                (r["device_id"],),
            )
            stats["gone"] += 1
        else:
            if attempts >= _MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE notification_deliveries SET state='failed', attempts=?, last_error=? WHERE id=?",
                    (attempts, f"HTTP {status}: {err or 'error'}"[:200], deliv_id),
                )
                conn.execute("UPDATE devices SET push_state='failing' WHERE id=?", (r["device_id"],))
                stats["failed"] += 1
            else:
                delay = _BACKOFF_SCHEDULE_S[min(attempts - 1, len(_BACKOFF_SCHEDULE_S) - 1)]
                conn.execute(
                    "UPDATE notification_deliveries SET attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                    (attempts, t_now + delay, f"HTTP {status}: {err or 'retry'}"[:200], deliv_id),
                )
                stats["retried"] += 1
    return stats
