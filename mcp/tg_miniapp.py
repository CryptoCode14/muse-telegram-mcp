"""ASGI handler for the Telegram Mini App front end.

Serves the static Mini App bundle (index.html / app.js / app.css) out of
APP_DIR, proxies chat, media, and approval reads to the per-bot loopback shim,
exposes stream status from tg_stream, lists pending credential requests,
decides approvals, submits credentials, and hands out downloaded files from
DOWNLOADS_DIR.  Every dynamic route is gated by a session token resolved via
tg_stream._resolve_session_token; token values are never written to logs.

Entry point: handle_tg_miniapp(scope, receive, send) -> bool
    True  -> this module answered the request
    False -> foreign path, caller should keep routing
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from tg_approve_form import DECISIONS, _write_status
from tg_panel import _read_approval, _decide, _nobutton_text
from tg_secure_form import (
    ALLOWED_USER_ID,
    BOTS,
    _now,
    _read_bot_token,
    _validate_init_data,
    canonical_bot,
    find_pending_request_token,
    list_pending_requests,
    submit_credential,
)
import shim_decide
from tg_stream import SHIM_PORTS, _find_active_stream, _get_stream, _resolve_session_token

# Static bundle lives next to this module by default; override with
# TG_MINIAPP_DIR. Downloads default to ./downloads; override with
# TG_DOWNLOADS_DIR. Neither defaults to a fixed home directory.
APP_DIR = os.environ.get(
    "TG_MINIAPP_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_miniapp"))
DOWNLOADS_DIR = os.environ.get("TG_DOWNLOADS_DIR", "./downloads")

PROXY_TIMEOUT = 60.0

_STATIC_ROUTES = ("/tg-app", "/tg-app/app.js", "/tg-app/app.css", "/tg-app/bots.json")
_JSON_ROUTES = (
    "/tg-chats",
    "/tg-chat",
    "/tg-media",
    "/tg-media-file",
    "/tg-stream-status",
    "/tg-stream-active",
    "/tg-approvals",
    "/tg-approvals-decide",
    "/tg-secure-requests",
    "/tg-secure-submit-app",
)

_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

_DEFAULT_CONTENT_TYPE = "application/octet-stream"


# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------

def _log(message):
    """Write a short diagnostic line to stderr. Never pass a token here."""
    try:
        sys.stderr.write("[tg_miniapp] %s\n" % (message,))
        sys.stderr.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------
# pure helpers (exported for tests)
# --------------------------------------------------------------------------

def _is_valid_bot(bot):
    """True when bot canonicalises to a slug that has a shim port."""
    if not bot or not isinstance(bot, str):
        return False
    try:
        slug = canonical_bot(bot)
    except Exception:
        return False
    if not slug:
        return False
    return slug in SHIM_PORTS


def _proxy_url(bot, shim_path, params):
    """Build the loopback shim URL, or None when the bot is not routable."""
    if not _is_valid_bot(bot):
        return None
    slug = canonical_bot(bot)
    port = SHIM_PORTS.get(slug)
    if not port:
        return None
    clean = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        text = str(value)
        if text == "":
            continue
        clean[key] = text
    url = "http://127.0.0.1:%d%s" % (int(port), shim_path)
    if clean:
        url = url + "?" + urllib.parse.urlencode(clean)
    return url


def _safe_media_path(name):
    """Resolve a download name to an absolute path inside DOWNLOADS_DIR."""
    if not name or not isinstance(name, str):
        return None
    if "/" in name or "\\" in name:
        return None
    if name in (".", ".."):
        return None
    if "\x00" in name:
        return None
    try:
        base = os.path.realpath(DOWNLOADS_DIR)
        candidate = os.path.realpath(os.path.join(base, name))
    except Exception:
        return None
    if candidate == base:
        return None
    try:
        if os.path.commonpath([base, candidate]) != base:
            return None
    except ValueError:
        return None
    return candidate


def _content_type_for(name):
    """Map a filename extension to a response content type."""
    ext = os.path.splitext(name or "")[1].lower()
    return _CONTENT_TYPES.get(ext, _DEFAULT_CONTENT_TYPE)


# --------------------------------------------------------------------------
# internal helpers
# --------------------------------------------------------------------------

def _is_own_path(path):
    if not path:
        return False
    if path in _JSON_ROUTES:
        return True
    if path == "/tg-app" or path.startswith("/tg-app/"):
        return True
    return False


def _first(qs, key):
    values = qs.get(key)
    if not values:
        return None
    return values[0]


def _session_bot(token):
    if not token:
        return None
    try:
        bot, _user_id = _resolve_session_token(token)
    except Exception:
        return None
    return bot


def _session_user(token):
    if not token:
        return None
    try:
        _bot, user_id = _resolve_session_token(token)
    except Exception:
        return None
    return user_id


def _same_bot(left, right):
    if not left or not right:
        return False
    try:
        a = canonical_bot(left)
        b = canonical_bot(right)
    except Exception:
        a = b = None
    if a and b:
        return a == b
    return left == right


def _read_file(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _fetch(url):
    """Blocking GET against the loopback shim; returns (status, body)."""
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=PROXY_TIMEOUT) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), exc.read()
        finally:
            try:
                exc.close()
            except Exception:
                pass


def _error(message):
    return {"status": "error", "message": message}


# --------------------------------------------------------------------------
# ASGI send helpers
# --------------------------------------------------------------------------

async def _send_bytes(send, status, body, content_type, extra_headers=None, head_only=False, cache_control="no-store"):
    headers = [
        (b"content-type", content_type.encode("latin-1")),
        (b"cache-control", cache_control.encode("latin-1")),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    for key, value in (extra_headers or ()):
        headers.append((key, value))
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


# --------------------------------------------------------------------------
# perf-r7 lane-server: static-file cache (gzip + ETag + immutable caching)
#
# BEFORE (BASELINE.md): app.js (210 KB) and app.css (43 KB) were served
# uncompressed with `cache-control: no-store` and no ETag, so every Mini
# App open re-downloaded ~253 KB. Now versioned statics (?v=...) are
# served gzip-compressed (brotli is not installed on the VM) with a
# content ETag and `public, max-age=31536000, immutable`; a version bump
# changes the URL, so the cache can never serve a stale bundle. An
# unversioned static still gets an ETag and a short 1 h max-age, and
# If-None-Match answers 304. index.html keeps no-store (it carries the
# version query, so it must always be fresh). JSON/dynamic routes are
# untouched: _send_json/_send_json_raw still send no-store.
# Entries are keyed by filename and invalidated when the file's
# (mtime_ns, size) changes, so a deploy is picked up without a restart.
# --------------------------------------------------------------------------

_STATIC_CACHE = {}
_STATIC_MAX_AGE_VERSIONED = 31536000
_STATIC_MAX_AGE_UNVERSIONED = 3600


def _static_entry(filename):
    """(data, gzipped, etag) for a static file, cached by (mtime, size)."""
    full_path = os.path.join(APP_DIR, filename)
    try:
        stat = os.stat(full_path)
    except OSError:
        return None
    key = (filename, stat.st_mtime_ns, stat.st_size)
    entry = _STATIC_CACHE.get(filename)
    if entry is not None and entry[0] == key:
        return entry[1]
    data = _read_file(full_path)
    if data is None:
        return None
    etag = '"%s"' % (hashlib.sha256(data).hexdigest(),)
    try:
        gzipped = gzip.compress(data, compresslevel=6)
    except Exception:
        gzipped = None
    # Bound the cache to the files this module serves; stale keys for a
    # filename are replaced, never accumulated.
    _STATIC_CACHE[filename] = (key, (data, gzipped, etag))
    return (data, gzipped, etag)


def _client_accepts_gzip(headers):
    for name, value in (headers or ()):
        if name.lower() == b"accept-encoding" and b"gzip" in value.lower():
            return True
    return False


def _header_value(headers, wanted):
    for name, value in (headers or ()):
        if name.lower() == wanted.lower().encode("latin-1"):
            try:
                return value.decode("latin-1")
            except Exception:
                return ""
    return None


async def _send_json(send, status, payload, head_only=False):
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"pragma", b"no-cache"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


async def _send_json_raw(send, status, body, head_only=False):
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"pragma", b"no-cache"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


async def _send_text(send, status, text, head_only=False):
    body = text.encode("utf-8")
    await _send_bytes(send, status, body, "text/plain; charset=utf-8", head_only=head_only)


async def _read_json_body(receive, send):
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            break
        chunk = message.get("body") or b""
        total += len(chunk)
        if total > 64 * 1024:
            await _send_json(send, 413, _error("body too large"))
            return None
        if chunk:
            chunks.append(chunk)
        if not message.get("more_body", False):
            break
    raw = b"".join(chunks)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        await _send_json(send, 400, _error("invalid json"))
        return None
    if not isinstance(data, dict):
        await _send_json(send, 400, _error("invalid json"))
        return None
    return data


# --------------------------------------------------------------------------
# route handlers
# --------------------------------------------------------------------------

async def _serve_static(path, qs, send, head_only, headers=None):
    if path == "/tg-app/bots.json":
        # Bot display names for the Mini App, from the server-side
        # BOTS_JSON registry (single source of truth; see
        # tg_secure_form.py and mcp/bots.example.json). No auth: slugs and
        # display names are not secrets.
        payload = {"bots": {
            slug: {"display_name": (entry.get("display_name") or slug)}
            for slug, entry in BOTS.items()}}
        await _send_json(send, 200, payload, head_only=head_only)
        return
    if path == "/tg-app":
        bot = _first(qs, "bot")
        if not _is_valid_bot(bot):
            _log("static index rejected: unknown bot")
            await _send_text(send, 403, "unknown bot", head_only=head_only)
            return
        filename = "index.html"
        content_type = "text/html; charset=utf-8"
    elif path == "/tg-app/app.js":
        filename = "app.js"
        content_type = "text/javascript; charset=utf-8"
    elif path == "/tg-app/app.css":
        filename = "app.css"
        content_type = "text/css; charset=utf-8"
    else:
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return

    if filename == "index.html":
        # The index carries the ?v= bundle version: always fresh.
        data = await asyncio.to_thread(_read_file, os.path.join(APP_DIR, filename))
        if data is None:
            _log("static file missing: %s" % (filename,))
            await _send_json(send, 500, _error("static file missing"), head_only=head_only)
            return
        await _send_bytes(send, 200, data, content_type, head_only=head_only)
        return

    entry = await asyncio.to_thread(_static_entry, filename)
    if entry is None:
        _log("static file missing: %s" % (filename,))
        await _send_json(send, 500, _error("static file missing"), head_only=head_only)
        return
    data, gzipped, etag = entry
    versioned = _first(qs, "v") not in (None, "")
    cache_control = (
        "public, max-age=%d, immutable" % (_STATIC_MAX_AGE_VERSIONED,)
        if versioned
        else "public, max-age=%d, must-revalidate" % (_STATIC_MAX_AGE_UNVERSIONED,)
    )
    extra = [(b"etag", etag.encode("latin-1")), (b"vary", b"Accept-Encoding")]
    if _header_value(headers, "if-none-match") == etag:
        await _send_bytes(
            send, 304, b"", content_type,
            extra_headers=extra, head_only=head_only,
            cache_control=cache_control)
        return
    if gzipped is not None and _client_accepts_gzip(headers):
        extra = extra + [(b"content-encoding", b"gzip")]
        await _send_bytes(
            send, 200, gzipped, content_type,
            extra_headers=extra, head_only=head_only,
            cache_control=cache_control)
        return
    await _send_bytes(
        send, 200, data, content_type,
        extra_headers=extra, head_only=head_only,
        cache_control=cache_control)


async def _proxy(send, bot, shim_path, params, head_only, chats_mode=False):
    """Proxy a GET to the loopback shim, forwarding status and body.

    M6 (chats_mode, /tg-chats only): empty-success and enumeration
    failure must be distinguishable by the client. A 200 whose body
    parses and carries a chats list is annotated enumeration:"ok" (an
    empty list then genuinely means "no chats"). Any non-200 from the
    shim — e.g. the driver throwing "sidebar did not render" — is
    returned as a normalised error with code "chats_unavailable"
    instead of a raw passthrough the client could mistake for an empty
    list, and a missing/non-list chats field is a 502, not an empty
    success.
    """
    url = _proxy_url(bot, shim_path, params)
    if url is None:
        _log("proxy rejected: unknown bot")
        await _send_json(send, 403, _error("unknown bot"), head_only=head_only)
        return
    try:
        status, body = await asyncio.to_thread(_fetch, url)
    except Exception:
        _log("shim unreachable for bot %s" % (bot,))
        if chats_mode:
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "shim unreachable"}, head_only=head_only)
            return
        await _send_json(send, 502, _error("shim unreachable"), head_only=head_only)
        return
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        _log("shim returned non-JSON for bot %s" % (bot,))
        if chats_mode:
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "bad shim response"}, head_only=head_only)
            return
        await _send_json(send, 502, _error("bad shim response"), head_only=head_only)
        return
    if chats_mode:
        if status != 200:
            message = "chats unavailable"
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
                    message = err["message"]
                elif isinstance(err, str) and err:
                    message = err
                elif isinstance(parsed.get("message"), str) and parsed["message"]:
                    message = parsed["message"]
            await _send_json(send, status, {"status": "error", "code": "chats_unavailable", "message": message}, head_only=head_only)
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get("chats"), list):
            _log("shim returned no chats list for bot %s" % (bot,))
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "bad shim response"}, head_only=head_only)
            return
        parsed["enumeration"] = "ok"
        await _send_json(send, 200, parsed, head_only=head_only)
        return
    await _send_json_raw(send, status, body, head_only=head_only)


# --------------------------------------------------------------------------
# perf-r7 lane-server: /tg-chats server-side cache.
#
# BEFORE (BASELINE.md): a cold /tg-chats cost 7,760 ms — the driver
# browser goes cold on idle-close, and the first call pays re-attach +
# sidebar hydration + up to a 15 s row wait + a possible 2 s retry. That
# was the first and biggest wait on every cold open, and everything else
# queued behind it. Now the last-known thread list is served from memory
# instantly (a few ms) and refreshed in the background (single-flight per
# bot). The response is NEVER served as if fresh when it is not: a
# cached payload carries "stale": true and "cached_at", and the client
# replaces it when the background refresh lands. A list younger than
# _CHATS_CACHE_FRESH_SECONDS is served as fresh ("stale": false) with no
# refresh. The cache holds the FULL list (shim limit=100) and slices per
# request exactly like the shim's pageSlice, so limit/offset behave the
# same live or cached. A new thread invalidates the cache (see
# _serve_stream_status: a status payload carrying new_thread_url drops
# the entry), so the new-thread adoption lookup cannot sit on a stale
# list for longer than one refresh. On a live-fetch failure with no
# cache, the old 502/chats_unavailable behaviour is preserved.
# Keeping the driver browser warm instead was considered and rejected
# for this lane: the idle-close lives in the telegram daemon
# (MUSE_IDLE_TIMEOUT, default 600 s) and exists to save ~1.3 GB of RAM
# per bot; changing it is a deployment decision, not a server change.
# --------------------------------------------------------------------------

_CHATS_CACHE = {}
_CHATS_CACHE_FRESH_SECONDS = 30.0
_CHATS_CACHE_REFRESHING = set()


def _chats_cache_slice(chats, limit, offset):
    """Slice a full chat list like the shim's pageSlice (limit cap 100)."""
    items = list(chats or [])
    off = offset if isinstance(offset, int) and offset > 0 else 0
    if isinstance(limit, int) and limit > 0:
        return items[off:off + min(limit, 100)]
    return items[off:]


def _chats_cache_payload(chats, total, limit, offset, stale, cached_at, thread_url):
    payload = {
        "chats": chats,
        "total": total,
        "limit": limit,
        "offset": offset,
        "enumeration": "ok",
        "stale": bool(stale),
    }
    if cached_at:
        payload["cached_at"] = cached_at
    if thread_url:
        payload["threadUrl"] = thread_url
    return payload


def _chats_cache_iso(epoch):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except Exception:
        return ""


async def _fetch_chats_live(bot):
    """Fetch the full thread list from the shim.

    Returns (status, parsed, message): status 200 with the parsed shim
    body on success; otherwise the status to answer with and an error
    message (parsed None). Mirrors _proxy(chats_mode=True) validation:
    non-200, non-JSON, or a missing/non-list chats field is a failure,
    never an empty success.
    """
    url = _proxy_url(bot, "/v1/muse/chats", {"limit": "100", "offset": "0"})
    if url is None:
        return (403, None, "unknown bot")
    try:
        status, body = await asyncio.to_thread(_fetch, url)
    except Exception:
        _log("shim unreachable for bot %s" % (bot,))
        return (502, None, "shim unreachable")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        _log("shim returned non-JSON for bot %s" % (bot,))
        return (502, None, "bad shim response")
    if status != 200:
        message = "chats unavailable"
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
                message = err["message"]
            elif isinstance(err, str) and err:
                message = err
            elif isinstance(parsed.get("message"), str) and parsed["message"]:
                message = parsed["message"]
        return (status, None, message)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("chats"), list):
        _log("shim returned no chats list for bot %s" % (bot,))
        return (502, None, "bad shim response")
    return (200, parsed, None)


async def _refresh_chats_cache(bot):
    """Background refresh of one bot's cached thread list (single-flight)."""
    if bot in _CHATS_CACHE_REFRESHING:
        return
    _CHATS_CACHE_REFRESHING.add(bot)
    try:
        status, parsed, _message = await _fetch_chats_live(bot)
        if status == 200 and parsed is not None:
            _CHATS_CACHE[bot] = {
                "chats": list(parsed.get("chats") or []),
                "threadUrl": parsed.get("threadUrl") or "",
                "fetched_at": time.time(),
            }
    finally:
        _CHATS_CACHE_REFRESHING.discard(bot)


async def _serve_chats(send, bot, params, head_only):
    """GET /tg-chats — cached list instantly, background refresh if stale."""
    try:
        limit = int(params.get("limit")) if params.get("limit") not in (None, "") else None
    except (TypeError, ValueError):
        limit = None
    try:
        offset = int(params.get("offset")) if params.get("offset") not in (None, "") else 0
    except (TypeError, ValueError):
        offset = 0
    if isinstance(limit, int) and limit <= 0:
        limit = None
    if not isinstance(offset, int) or offset < 0:
        offset = 0

    now = time.time()
    entry = _CHATS_CACHE.get(bot)
    if entry is not None:
        age = now - entry["fetched_at"]
        cached_at = _chats_cache_iso(entry["fetched_at"])
        chats = _chats_cache_slice(entry["chats"], limit, offset)
        if age < _CHATS_CACHE_FRESH_SECONDS:
            await _send_json(send, 200, _chats_cache_payload(
                chats, len(entry["chats"]), limit, offset,
                False, cached_at, entry.get("threadUrl")), head_only=head_only)
            return
        await _send_json(send, 200, _chats_cache_payload(
            chats, len(entry["chats"]), limit, offset,
            True, cached_at, entry.get("threadUrl")), head_only=head_only)
        asyncio.create_task(_refresh_chats_cache(bot))
        return

    status, parsed, message = await _fetch_chats_live(bot)
    if status != 200 or parsed is None:
        await _send_json(send, status, {
            "status": "error", "code": "chats_unavailable",
            "message": message or "chats unavailable",
        }, head_only=head_only)
        return
    fetched_at = time.time()
    _CHATS_CACHE[bot] = {
        "chats": list(parsed.get("chats") or []),
        "threadUrl": parsed.get("threadUrl") or "",
        "fetched_at": fetched_at,
    }
    chats = _chats_cache_slice(_CHATS_CACHE[bot]["chats"], limit, offset)
    await _send_json(send, 200, _chats_cache_payload(
        chats, len(_CHATS_CACHE[bot]["chats"]), limit, offset,
        False, _chats_cache_iso(fetched_at),
        _CHATS_CACHE[bot]["threadUrl"]), head_only=head_only)


async def _serve_approvals(send, bot, head_only):
    """GET /tg-approvals — the Mini App Approvals view.

    2026-12-01 cards fix: this used to raw-proxy the shim's
    /v1/muse/approval, so the Mini App only ever saw the bare card
    text ("25 tasks need review"). It now goes through tg_panel
    ._read_approval, which merges the probed details/title/buttons
    for Review-only cards (one Review-click probe per distinct
    approval text, cached 120 s server-side) and returns
    {approval, needsApproval, threadUrl, title, details, buttons}.
    The decide path is untouched: approval_text stays the raw card
    text, which is what the changed-text guard compares against.
    """
    try:
        reachable, pending = await asyncio.to_thread(_read_approval, bot)
    except Exception:
        reachable, pending = False, None
    if not reachable:
        await _send_json(send, 502, _error("shim unreachable"), head_only=head_only)
        return
    if not pending:
        await _send_json(send, 200, {
            "approval": None,
            "needsApproval": False,
            "threadUrl": "",
        }, head_only=head_only)
        return
    await _send_json(send, 200, {
        "approval": pending.get("text"),
        "needsApproval": True,
        "threadUrl": pending.get("threadUrl") or "",
        "title": pending.get("title") or "",
        "details": pending.get("details"),
        "buttons": pending.get("buttons") or [],
    }, head_only=head_only)


async def _serve_media_file(send, qs, bot, head_only):
    name = _first(qs, "name") or ""
    resolved = _safe_media_path(name)
    if resolved is None:
        _log("media file rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("invalid name"), head_only=head_only)
        return
    if not os.path.isfile(resolved):
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return
    data = await asyncio.to_thread(_read_file, resolved)
    if data is None:
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return
    content_type = _content_type_for(name)
    quoted = urllib.parse.quote(os.path.basename(resolved))
    disposition = 'attachment; filename="%s"' % (quoted,)
    await _send_bytes(
        send,
        200,
        data,
        content_type,
        extra_headers=[(b"content-disposition", disposition.encode("latin-1"))],
        head_only=head_only,
    )


async def _serve_stream_status(send, qs, bot, user_id, head_only):
    stream_id = _first(qs, "stream_id") or ""
    record = _get_stream(stream_id)
    if record is None:
        await _send_json(send, 410, _error("stream gone"), head_only=head_only)
        return
    if not _same_bot(record.get("bot"), bot):
        _log("stream status rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another bot"), head_only=head_only)
        return
    # M5: streams are scoped per session/user, not per bot. A missing
    # user on either side never matches (None == None must not authorize).
    if record.get("user_id") != user_id:
        _log("stream status rejected for bot %s: wrong user" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another user"), head_only=head_only)
        return
    try:
        seq = int(record.get("seq") or 0)
    except Exception:
        seq = 0
    payload = {
        "status": "ok",
        "done": bool(record.get("done")),
        "error": record.get("error"),
        "seq": seq,
    }
    # Round B (New chat): status payload must carry new_thread_url/id too,
    # so a turn finishing via the status poll (dropped SSE, re-attach after
    # reopen) can still adopt the new thread. Fields live on the record
    # (tg_stream.py sets them from the shim thread event).
    new_thread_url = record.get("new_thread_url")
    if isinstance(new_thread_url, str) and new_thread_url:
        payload["new_thread_url"] = new_thread_url
        new_thread_id = record.get("new_thread_id")
        if isinstance(new_thread_id, str) and new_thread_id:
            payload["new_thread_id"] = new_thread_id
        # perf-r7: a new thread exists that the cached thread list cannot
        # know about yet — drop the cache so the next /tg-chats goes live
        # instead of serving a list without it.
        _CHATS_CACHE.pop(bot, None)
    await _send_json(send, 200, payload, head_only=head_only)


async def _serve_stream_active(send, qs, bot, user_id, head_only):
    stream_id = _find_active_stream(bot, user_id)
    if stream_id is None:
        await _send_json(send, 200, {"status": "ok", "active": False}, head_only=head_only)
        return
    record = _get_stream(stream_id)
    if record is None:
        await _send_json(send, 200, {"status": "ok", "active": False}, head_only=head_only)
        return
    if not _same_bot(record.get("bot"), bot):
        _log("stream active rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another bot"), head_only=head_only)
        return
    await _send_json(send, 200, {"status": "ok", "active": True, "stream_id": stream_id, "chat": record.get("chat")}, head_only=head_only)


async def _handle_approve_decide(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return

    token = body.get("token")
    try:
        bot, user_id = _resolve_session_token(token)
    except Exception:
        bot, user_id = None, None
    if not bot:
        await _send_json(send, 403, _error("invalid session"))
        return
    if bot not in SHIM_PORTS:
        await _send_json(send, 403, _error("unknown bot"))
        return

    raw_decision = body.get("decision")
    decision = shim_decide.normalize_decision(raw_decision) if isinstance(raw_decision, str) else None
    if decision is None:
        if isinstance(raw_decision, str) and shim_decide.is_review_decision(raw_decision):
            await _send_json(send, 400, _error(
                "Review isn't a decision — choose Approve once, Always approve, or Deny."))
        else:
            await _send_json(send, 400, _error("unknown decision"))
        return

    approval_text = body.get("approval_text")
    seen = approval_text if isinstance(approval_text, str) and approval_text else None

    try:
        reachable, pending = await asyncio.to_thread(_read_approval, bot)
    except Exception:
        reachable, pending = False, None

    # Evidence (2026-12-01 Always audit): Mini App decides used to leave
    # NO trace — no status file, no log line — so an Always tap that
    # failed with nobutton was indistinguishable from one that worked.
    # Every outcome below now writes an approve-status record (same dir
    # and format as the Web App form) and a log line. Token values are
    # never written to either.
    def _record(status, extra=None):
        key = "miniapp-%s-%s-%s" % (
            bot, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            secrets.token_hex(4))
        rec = {"status": status, "at": _now(), "user_id": user_id,
               "bot": bot, "decision": decision,
               "label": DECISIONS[decision]["label"]}
        if extra:
            rec.update(extra)
        try:
            _write_status(key, rec)
        except Exception:
            pass
        try:
            _log("miniapp decide bot=%s decision=%s status=%s" % (
                bot, decision, status))
        except Exception:
            pass

    if reachable and pending is None:
        _record("expired")
        await _send_json(send, 200, {
            "status": "expired",
            "message": shim_decide.expired_message(bot),
        })
        return

    pending_text = pending.get("text") if isinstance(pending, dict) else None
    # "Changed" is judged on the STABLE signature, not the raw text
    # (2026-12-01): a "25 tasks need review" card becomes "24 tasks need
    # review" when one task is decided, and the old exact-text compare
    # dropped the owner's next tap as "changed" even though it was the
    # same approval type. Only a genuinely different approval re-prompts.
    if (seen is not None and pending_text is not None
            and shim_decide.approval_signature(pending_text)
            != shim_decide.approval_signature(seen)):
        _record("changed")
        await _send_json(send, 200, {
            "status": "changed",
            "message": "That approval changed while you were looking — please refresh.",
        })
        return

    card_text = pending_text or seen or ""
    # Probed details (title + full request) when _read_approval already
    # fetched them: the button list alone may hide the permission rows,
    # so the always-allow record/match is scoped
    # on the details text too. Empty when the card carries no details.
    extra_labels = ""
    if isinstance(pending, dict):
        extra_labels = "\n".join(
            str(pending.get(k)) for k in ("title", "details")
            if isinstance(pending.get(k), str) and pending.get(k).strip())
    spec = DECISIONS[decision]
    if decision == shim_decide.APPROVE_ALWAYS:
        # Always goes through the shared fallback (see shim_decide):
        # Muse's scheduled-task review dialog has no Always button, so
        # a bare always decide would fail nobutton and decide nothing.
        # The helper records the always-allow and decides the current
        # card once instead, so one tap stops the repeats.
        _ok2, kind, detail, info = await asyncio.to_thread(
            shim_decide.decide_user_always,
            bot, card_text,
            lambda a, al: _decide(bot, a, al),
            user_id, "miniapp", extra_labels)
    else:
        _ok2, kind, detail = await asyncio.to_thread(
            _decide, bot, spec["approve"], spec["always"]
        )
        info = {"fallback_once": False, "note": ""}

    if kind == "ok":
        followup = []
        try:
            followup = await asyncio.to_thread(
                shim_decide.followup_read,
                "http://127.0.0.1:%d/v1/muse/read" % SHIM_PORTS[bot],
                timeout=10,
                settle_seconds=1,
            )
        except Exception:
            followup = []
        payload = {
            "status": "ok",
            "decision": decision,
            "label": spec["label"],
        }
        if info.get("note"):
            payload["note"] = info["note"]
        if info.get("fallback_once"):
            payload["fallback_once"] = True
        if followup:
            payload["followup"] = followup
        _record("ok", {"fallback_once": bool(info.get("fallback_once")),
                       "note": info.get("note", ""),
                       "task": info.get("task")})
        await _send_json(send, 200, payload)
        return

    if kind == "expired":
        _record("expired")
        await _send_json(send, 200, {
            "status": "expired",
            "message": shim_decide.expired_message(bot),
        })
        return

    if kind == "nobutton":
        _record("nobutton", {"reason": detail})
        await _send_json(send, 200, {
            "status": "nobutton",
            "message": _nobutton_text(detail),
        })
        return

    _record("error", {"reason": detail})
    await _send_json(send, 502, {
        "status": "error",
        "message": shim_decide.error_message(detail),
    })


async def _handle_secure_submit_app(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return

    token = body.get("token")
    try:
        session_bot, user_id = _resolve_session_token(token)
    except Exception:
        session_bot, user_id = None, None
    if not session_bot:
        await _send_json(send, 403, _error("invalid session"))
        return

    bot_raw = body.get("bot")
    try:
        bot = canonical_bot(bot_raw)
    except Exception:
        bot = None
    if not bot or bot != session_bot:
        await _send_json(send, 400, _error("unknown bot"))
        return

    purpose = body.get("purpose")
    created = body.get("created")
    if (
        not isinstance(purpose, str)
        or not purpose
        or not isinstance(created, str)
        or not created
    ):
        await _send_json(send, 400, _error("unknown request"))
        return

    site = body.get("site")
    username = body.get("username")
    password = body.get("password")
    site = site.strip() if isinstance(site, str) else ""
    username = username.strip() if isinstance(username, str) else ""
    password = password if isinstance(password, str) else ""  # never strip: the form saves the password verbatim

    if not site:
        await _send_json(send, 400, {"status": "error", "error": "no site received"})
        return
    if not username:
        await _send_json(send, 400, {"status": "error", "error": "no username received"})
        return
    if not password:
        await _send_json(send, 400, {"status": "error", "error": "no password received"})
        return

    init_data = body.get("initData")
    try:
        ok, init_user_id, err = _validate_init_data(init_data, _read_bot_token(bot))
    except Exception:
        ok, init_user_id, err = False, None, None
    if not ok or init_user_id != ALLOWED_USER_ID:
        await _send_json(send, 403, {
            "status": "error",
            "error": err or "not authorised",
        })
        return

    try:
        setup, ferr = find_pending_request_token(bot, purpose, created)
    except Exception:
        setup, ferr = None, "none"

    if ferr == "none":
        await _send_json(send, 403, {
            "status": "error",
            "error": "invalid or expired link",
        })
        return
    if ferr == "ambiguous":
        await _send_json(send, 400, {
            "status": "error",
            "error": "ambiguous request",
        })
        return
    if ferr is not None or not setup:
        await _send_json(send, 403, {
            "status": "error",
            "error": "invalid or expired link",
        })
        return

    status, payload = submit_credential(
        setup, bot, purpose, False, site, username, password, init_user_id
    )
    _log("secure submit for bot %s -> %s" % (bot, status))
    await _send_json(send, status, payload)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

async def handle_tg_miniapp(scope, receive, send):
    try:
        if scope.get("type") != "http":
            return False
        path = scope.get("path") or ""
        owned = _is_own_path(path)
    except Exception:
        return False

    if not owned:
        return False

    try:
        method = (scope.get("method") or "GET").upper()
        if method == "POST":
            if path not in ("/tg-approvals-decide", "/tg-secure-submit-app"):
                await _send_json(send, 405, _error("method not allowed"), head_only=False)
                return True
            head_only = False
        elif method in ("GET", "HEAD"):
            if path in ("/tg-approvals-decide", "/tg-secure-submit-app"):
                await _send_json(send, 405, _error("method not allowed"), head_only=False)
                return True
            head_only = method == "HEAD"
        else:
            await _send_json(send, 405, _error("method not allowed"), head_only=False)
            return True

        raw_query = scope.get("query_string") or b""
        if isinstance(raw_query, bytes):
            raw_query = raw_query.decode("latin-1")
        qs = urllib.parse.parse_qs(raw_query, keep_blank_values=True)

        if path == "/tg-app" or path.startswith("/tg-app/"):
            await _serve_static(path, qs, send, head_only, headers=scope.get("headers"))
            return True

        if path == "/tg-approvals-decide":
            await _handle_approve_decide(receive, send)
            return True

        if path == "/tg-secure-submit-app":
            await _handle_secure_submit_app(receive, send)
            return True

        token = _first(qs, "token")
        bot = _session_bot(token)
        if not bot:
            await _send_json(send, 403, _error("invalid session"), head_only=head_only)
            return True

        if path == "/tg-chats":
            params = {}
            for key in ("limit", "offset"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            await _serve_chats(send, bot, params, head_only)
            return True

        if path == "/tg-chat":
            params = {}
            for key in ("target", "max", "offset"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            # perf-r7: first page (offset 0) defaults to the driver's
            # cheap first-page read (paint from the DOM window, capped
            # scroll sweep); an explicit first_page=0 opts back into the
            # full sweep. Older pages keep the full sweep.
            first_page = _first(qs, "first_page")
            offset_value = params.get("offset")
            if first_page is not None and first_page != "":
                params["first_page"] = first_page
            elif offset_value is None or offset_value == "0":
                params["first_page"] = "1"
            await _proxy(send, bot, "/v1/muse/chat", params, head_only)
            return True

        if path == "/tg-media":
            params = {}
            for key in ("target", "download"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            await _proxy(send, bot, "/v1/muse/media", params, head_only)
            return True

        if path == "/tg-media-file":
            await _serve_media_file(send, qs, bot, head_only)
            return True

        if path == "/tg-stream-status":
            await _serve_stream_status(send, qs, bot, _session_user(token), head_only)
            return True

        if path == "/tg-stream-active":
            await _serve_stream_active(send, qs, bot, _session_user(token), head_only)
            return True

        if path == "/tg-approvals":
            await _serve_approvals(send, bot, head_only)
            return True

        if path == "/tg-secure-requests":
            await _send_json(send, 200, {
                "status": "ok",
                "requests": list_pending_requests(),
            }, head_only)
            return True

        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return True

    except Exception:
        _log("internal error while handling request")
        try:
            await _send_json(send, 500, _error("internal error"), head_only=False)
        except Exception:
            pass
        return True