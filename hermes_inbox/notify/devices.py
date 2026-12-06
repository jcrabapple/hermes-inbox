"""Paired device management, single-use pairing codes, and scoped per-device tokens."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import urllib.parse
import uuid

from . import CHANNELS, SEVERITY_ORDER

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{4,64}$")
PAIR_CODE_TTL_S = 300
LAST_SEEN_THROTTLE_S = 60.0


def _decode_b64url(raw: str) -> bytes:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("empty base64url value")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _hash_secret(salt_hex: str, secret: str) -> str:
    return hmac.new(bytes.fromhex(salt_hex), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def _hash_pair_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def get_or_create_server_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT v FROM meta WHERE k='server_id'").fetchone()
    if row:
        try:
            val = json.loads(row["v"])
            if isinstance(val, str) and val:
                return val
        except ValueError:
            pass
    sid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO meta(k, v) VALUES('server_id', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (json.dumps(sid),),
    )
    return sid


def create_pair_code(conn: sqlite3.Connection, *, ttl_s: int = PAIR_CODE_TTL_S, now_ts: float | None = None) -> dict:
    """Create a 5-minute single-use pairing code; raw code returned once."""
    t_now = time.time() if now_ts is None else now_ts
    code = "hp_" + secrets.token_urlsafe(24)
    chash = _hash_pair_code(code)
    expires = t_now + max(30, min(int(ttl_s), 900))
    conn.execute(
        "INSERT INTO pair_codes(code_hash, created_at, expires_at) VALUES (?, ?, ?)",
        (chash, t_now, expires),
    )
    return {"pair_code": code, "expires_at": expires, "ttl_s": int(expires - t_now)}


def consume_pair_code(conn: sqlite3.Connection, code: str, device_id: str, *, now_ts: float | None = None) -> bool:
    """Atomically consume a valid, unexpired, unused pairing code."""
    if not isinstance(code, str) or not code.strip():
        return False
    t_now = time.time() if now_ts is None else now_ts
    chash = _hash_pair_code(code)
    row = conn.execute(
        "SELECT 1 FROM pair_codes WHERE code_hash = ? AND consumed_at IS NULL AND expires_at > ?",
        (chash, t_now),
    ).fetchone()
    if row is None:
        return False
    cur = conn.execute(
        """UPDATE pair_codes
           SET consumed_at = ?, device_id = ?
           WHERE code_hash = ? AND consumed_at IS NULL AND expires_at > ?""",
        (t_now, device_id, chash, t_now),
    )
    return cur.rowcount == 1


def register_device(
    conn: sqlite3.Connection,
    *,
    device_id: str | None = None,
    name: str,
    platform: str = "android",
    app_version: str | None = None,
    tz: str | None = None,
    now_ts: float | None = None,
) -> dict:
    """Register or re-pair a device and mint a scoped revocable token `hi_<id>_<secret>`."""
    t_now = time.time() if now_ts is None else now_ts
    did = (device_id or "").strip() or str(uuid.uuid4())
    if not DEVICE_ID_RE.fullmatch(did):
        raise ValueError("invalid device id")
    clean_name = str(name or "").strip()[:80]
    if not clean_name:
        raise ValueError("device name required")

    salt_hex = secrets.token_hex(16)
    secret = secrets.token_urlsafe(32)
    token_hash = _hash_secret(salt_hex, secret)
    baseline_item_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM items").fetchone()[0])

    conn.execute(
        """INSERT INTO devices (
               id, name, platform, app_version, tz, token_salt, token_hash,
               baseline_item_id, created_at, last_seen_at, revoked_at, settings
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '{}')
           ON CONFLICT(id) DO UPDATE SET
               name=excluded.name,
               platform=excluded.platform,
               app_version=excluded.app_version,
               tz=excluded.tz,
               token_salt=excluded.token_salt,
               token_hash=excluded.token_hash,
               baseline_item_id=excluded.baseline_item_id,
               last_seen_at=excluded.last_seen_at,
               revoked_at=NULL""",
        (did, clean_name, str(platform or "android")[:32], app_version, tz,
         salt_hex, token_hash, baseline_item_id, t_now, t_now),
    )
    return {
        "id": did,
        "device_token": f"hi_{did}_{secret}",
        "server_id": get_or_create_server_id(conn),
        "baseline_item_id": baseline_item_id,
    }


def verify_device_token(conn: sqlite3.Connection, bearer: str, *, now_ts: float | None = None) -> str | None:
    """Verify `hi_<device_id>_<secret>` in constant time; returns device_id or None."""
    if not bearer or not bearer.startswith("hi_"):
        return None
    rest = bearer[3:]
    sep = rest.find("_")
    if sep <= 0:
        return None
    did, secret = rest[:sep], rest[sep + 1:]
    if not did or not secret or not DEVICE_ID_RE.fullmatch(did):
        return None

    row = conn.execute(
        "SELECT id, token_salt, token_hash, revoked_at, last_seen_at FROM devices WHERE id=?",
        (did,),
    ).fetchone()
    if row is None or row["revoked_at"] is not None:
        # Dummy compare to equalize timing for unknown/revoked ids.
        hmac.compare_digest(_hash_secret("00" * 16, secret), "00" * 32)
        return None

    calc = _hash_secret(row["token_salt"], secret)
    if not hmac.compare_digest(calc, row["token_hash"]):
        return None

    t_now = time.time() if now_ts is None else now_ts
    last_seen = float(row["last_seen_at"] or 0.0)
    if t_now - last_seen > LAST_SEEN_THROTTLE_S:
        try:
            conn.execute("UPDATE devices SET last_seen_at=? WHERE id=?", (t_now, did))
            conn.commit()
        except sqlite3.Error:
            pass
    return did


def validate_push_registration(push: dict) -> dict:
    """Validate UnifiedPush registration payload; raises ValueError if invalid."""
    if not isinstance(push, dict):
        raise ValueError("push must be an object or null")
    transport = str(push.get("transport") or "").strip().lower()
    if transport != "unifiedpush":
        raise ValueError("push.transport must be 'unifiedpush'")

    endpoint = str(push.get("endpoint") or "").strip()
    if not endpoint or len(endpoint) > 1000:
        raise ValueError("push.endpoint must be 1..1000 chars")
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("push.endpoint must be a valid https:// URL")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("push.endpoint must not include credentials or fragments")

    p256dh = str(push.get("p256dh") or "").strip()
    auth = str(push.get("auth") or "").strip()
    try:
        pub_bytes = _decode_b64url(p256dh)
        auth_bytes = _decode_b64url(auth)
    except Exception as exc:
        raise ValueError("push.p256dh and push.auth must be valid base64url") from exc
    if len(pub_bytes) != 65 or pub_bytes[0] != 0x04:
        raise ValueError("push.p256dh must decode to a 65-byte uncompressed P-256 point")
    if len(auth_bytes) != 16:
        raise ValueError("push.auth must decode to 16 bytes")

    return {
        "transport": "unifiedpush",
        "endpoint": endpoint,
        "p256dh": p256dh,
        "auth": auth,
    }


def update_device(conn: sqlite3.Connection, device_id: str, data: dict) -> bool:
    """Update mutable device properties and push registration (or push: null to disable)."""
    row = conn.execute("SELECT * FROM devices WHERE id=? AND revoked_at IS NULL", (device_id,)).fetchone()
    if row is None:
        return False

    sets: list[str] = []
    vals: list = []

    if "name" in data and data["name"] is not None:
        n = str(data["name"]).strip()[:80]
        if not n:
            raise ValueError("name cannot be empty")
        sets.append("name=?")
        vals.append(n)
    if "tz" in data:
        sets.append("tz=?")
        vals.append(str(data["tz"]).strip()[:64] if data["tz"] else None)
    if "app_version" in data:
        sets.append("app_version=?")
        vals.append(str(data["app_version"]).strip()[:32] if data["app_version"] else None)

    if "settings" in data and isinstance(data["settings"], dict):
        try:
            cur_settings = json.loads(row["settings"] or "{}")
        except ValueError:
            cur_settings = {}
        inc = data["settings"]
        if "push_enabled" in inc:
            cur_settings["push_enabled"] = bool(inc["push_enabled"])
        if "min_severity" in inc:
            ms = str(inc["min_severity"])
            if ms not in SEVERITY_ORDER:
                raise ValueError(f"invalid min_severity: {ms!r}")
            cur_settings["min_severity"] = ms
        if "channels_off" in inc:
            if not isinstance(inc["channels_off"], list):
                raise ValueError("channels_off must be a list")
            cur_settings["channels_off"] = [str(c) for c in inc["channels_off"] if str(c) in CHANNELS]
        if "channel_state" in inc and isinstance(inc["channel_state"], dict):
            cur_settings["channel_state"] = {
                str(k): str(v)[:32] for k, v in inc["channel_state"].items() if str(k) in CHANNELS
            }
        sets.append("settings=?")
        vals.append(json.dumps(cur_settings))

    if "push" in data:
        if data["push"] is None:
            sets.extend([
                "push_transport=NULL",
                "push_endpoint=NULL",
                "push_p256dh=NULL",
                "push_auth=NULL",
                "push_state='disabled'",
            ])
        else:
            p = validate_push_registration(data["push"])
            sets.extend([
                "push_transport=?",
                "push_endpoint=?",
                "push_p256dh=?",
                "push_auth=?",
                "push_state='ok'",
            ])
            vals.extend([p["transport"], p["endpoint"], p["p256dh"], p["auth"]])

    if not sets:
        return True
    conn.execute(f"UPDATE devices SET {', '.join(sets)} WHERE id=?", (*vals, device_id))
    return True


def revoke_device(conn: sqlite3.Connection, device_id: str, *, now_ts: float | None = None) -> float | None:
    t_now = time.time() if now_ts is None else now_ts
    cur = conn.execute(
        """UPDATE devices
           SET revoked_at=COALESCE(revoked_at, ?),
               push_transport=NULL, push_endpoint=NULL, push_p256dh=NULL, push_auth=NULL, push_state='disabled'
           WHERE id=?""",
        (t_now, device_id),
    )
    return t_now if cur.rowcount else None


def list_devices(conn: sqlite3.Connection) -> list[dict]:
    """Return redacted device metadata — NEVER returns push_endpoint, push_p256dh, push_auth, or token hashes."""
    out = []
    for r in conn.execute("SELECT * FROM devices ORDER BY created_at DESC"):
        try:
            settings = json.loads(r["settings"] or "{}")
        except ValueError:
            settings = {}
        out.append({
            "id": r["id"],
            "name": r["name"],
            "platform": r["platform"],
            "app_version": r["app_version"],
            "tz": r["tz"],
            "created_at": r["created_at"],
            "last_seen_at": r["last_seen_at"],
            "revoked_at": r["revoked_at"],
            "push_transport": r["push_transport"],
            "push_registered": bool(r["push_endpoint"]),
            "push_state": r["push_state"],
            "last_push_at": r["last_push_at"],
            "last_ack_at": r["last_ack_at"],
            "settings": settings,
        })
    return out
