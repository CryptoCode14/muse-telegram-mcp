"""tg_panel.py — Telegram Web App control panel for the configured Muse bots.

Mounted by the MCP server on /tg-panel, /tg-panel-state and /tg-panel-decide.

Panel tokens are SHORT-LIVED (30 minutes from creation) and NOT one-shot:
one token authorises the page load, every state poll and every decide call
for the life of the session.  That is deliberate — the owner works through
several approvals from a single panel — and it is the opposite of the
one-shot tokens issued by tg_secure_form / tg_approve_form.

Reused, unchanged, from the sibling modules:
  tg_secure_form  : ALLOWED_USER_ID, _now, _read_bot_token,
                    _validate_init_data, canonical_bot
  tg_approve_form : SHIM_PORTS, DECISIONS, _call_shim_decide, _nobutton_message
"""

import asyncio
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from tg_secure_form import (
    ALLOWED_USER_ID,
    BASE_DIR,
    _now,
    _read_bot_token,
    _validate_init_data,
    canonical_bot,
)
import tg_approve_form
from tg_approve_form import (
    DECISIONS,
    SHIM_PORTS,
    _call_shim_decide,
    _nobutton_message,
)
import shim_decide  # ONE decide classification + wording (see shim_decide.py)

# --------------------------------------------------------------------------
# Constants — all overridable by tests
# --------------------------------------------------------------------------

# (BASE_DIR is imported from tg_secure_form; see the import above.)
PANEL_TOKEN_DIR = os.path.join(BASE_DIR, "panel-tokens")
PANEL_STATUS_DIR = os.path.join(BASE_DIR, "panel-status")
SECURE_TOKEN_DIR = os.path.join(BASE_DIR, "tokens")

PANEL_TTL_SECONDS = 30 * 60          # 30 minutes, then the link is dead
SHIM_READ_TIMEOUT = 10               # seconds, per bot, best effort
DECIDE_TIMEOUT = 60

# Bots polled by the panel, in registry order (BOTS_JSON; see
# tg_secure_form.py, example in mcp/bots.example.json).
BOT_ORDER = tuple(SHIM_PORTS)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,200}$")
_JSON_CT = "application/json; charset=utf-8"
_TEXT_CT = "text/plain; charset=utf-8"
_HTML_CT = "text/html; charset=utf-8"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _json(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _parse_iso(value):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _ensure_dir(path):
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Panel tokens
# --------------------------------------------------------------------------

def new_panel_token(bot):
    """Mint a 30-minute panel token for `bot`.  Returns "" on any failure.

    `bot` is the bot whose button launches the panel; it must canonicalise
    to one of the configured shim bots.
    """
    canonical = canonical_bot(bot)
    if not canonical or canonical not in SHIM_PORTS:
        return ""
    if not _ensure_dir(PANEL_TOKEN_DIR):
        return ""

    token = secrets.token_urlsafe(32)
    record = {"bot": canonical, "created": _now()}
    path = os.path.join(PANEL_TOKEN_DIR, token + ".json")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False)
        os.chmod(path, 0o600)
    except OSError:
        _unlink(path)
        return ""
    return token


def _panel_record(setup):
    """Resolve a panel token to (bot, created_iso), or (None, None).

    Rejects traversal-shaped input, deletes and rejects expired records.
    """
    if not isinstance(setup, str) or not _TOKEN_RE.match(setup):
        return (None, None)

    root = os.path.realpath(PANEL_TOKEN_DIR)
    path = os.path.join(root, setup + ".json")
    if os.path.dirname(os.path.realpath(path)) != root:
        return (None, None)

    try:
        with open(path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return (None, None)
    if not isinstance(record, dict):
        return (None, None)

    created = _parse_iso(record.get("created"))
    if created is None:
        _unlink(path)
        return (None, None)

    age = (datetime.now(timezone.utc) - created).total_seconds()
    if age > PANEL_TTL_SECONDS:
        _unlink(path)
        return (None, None)

    bot = canonical_bot(record.get("bot"))
    if not bot or bot not in SHIM_PORTS:
        return (None, None)
    return (bot, record.get("created"))


def _write_status(setup, record):
    """Write <TG_SECURE_DIR>/panel-status/<setup>.json (0600)."""
    if not isinstance(setup, str) or not _TOKEN_RE.match(setup):
        return False
    if not _ensure_dir(PANEL_STATUS_DIR):
        return False
    path = os.path.join(PANEL_STATUS_DIR, setup + ".json")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False)
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Shim reads (server side only, short timeout, per-bot best effort)
# --------------------------------------------------------------------------

def _read_approval(bot, timeout=SHIM_READ_TIMEOUT):
    """Return (reachable, approval_or_None) for one bot.

    reachable=False means the shim did not answer — the caller must not
    mistake that for "nothing pending".

    The payload is {bot, text, threadUrl, title, details, buttons}:
    title/details/buttons come from the shim's /v1/muse/approval read
    when the card carries its own content (single-action cards). For a
    grouped Review-only card ("25 tasks need review") the light read
    has details=None, so this fetches /v1/muse/approval-details once
    per distinct approval text (cached 120 s — that endpoint CLICKS
    Review in the bot's browser, so it must never run on every poll)
    and merges the revealed content in. When the probe fails or the
    shim is old, details stays None and callers show the card text
    with an honest "open the thread" note instead of inventing content.
    """
    port = SHIM_PORTS.get(bot)
    if not port:
        return (False, None)
    url = "http://127.0.0.1:%d/v1/muse/approval" % int(port)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except Exception:
        return (False, None)

    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return (False, None)
    if not isinstance(data, dict):
        return (False, None)
    if not data.get("needsApproval"):
        return (True, None)

    text = data.get("approval")
    if not isinstance(text, str) or not text.strip():
        return (True, None)

    thread_url = data.get("threadUrl")
    buttons = data.get("buttons")
    if not isinstance(buttons, list):
        buttons = []
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        title = text.strip().split("\n")[0].strip()
    details = data.get("details")
    if not isinstance(details, str) or not details.strip():
        details = None
    if details is None and _is_review_only(buttons, text):
        probed = _approval_details(bot, text)
        if isinstance(probed, dict):
            if isinstance(probed.get("title"), str) and probed["title"].strip():
                title = probed["title"].strip()
            if isinstance(probed.get("details"), str) and probed["details"].strip():
                details = probed["details"].strip()
            if isinstance(probed.get("buttons"), list) and probed["buttons"]:
                buttons = probed["buttons"]
    return (True, {
        "bot": bot,
        "text": text,
        "threadUrl": thread_url if isinstance(thread_url, str) else "",
        "title": title,
        "details": details,
        "buttons": buttons,
    })


def _is_review_only(buttons, text):
    """True when the card offers no decision button — only a Review
    gateway — so its content is unknown without the details probe.
    With no button list (old shim), fall back to the grouped-summary
    wording ("N tasks need review" / "A task needs review").
    """
    kinds = []
    for label in buttons or []:
        if not isinstance(label, str):
            continue
        if shim_decide.is_review_decision(label):
            kinds.append("review")
        elif shim_decide.normalize_decision(label) is not None:
            kinds.append("decision")
    if kinds:
        return "decision" not in kinds and "review" in kinds
    return bool(re.search(r"tasks?\s+needs?\s+review", text or "", re.IGNORECASE))


# Details-probe cache (2026-12-01 cards fix): the approval-details
# endpoint clicks Review in the bot's browser, so it runs at most once
# per distinct (bot, approval text) per TTL, never on every poll.
_APPROVAL_DETAILS_CACHE = {}
_APPROVAL_DETAILS_TTL_S = 120


def _approval_details(bot, text, timeout=SHIM_READ_TIMEOUT):
    """GET /v1/muse/approval-details for one bot. Returns the parsed
    dict, or None on any failure (never raises). Only the details
    payload is cached, and only when it actually carries details."""
    key = (bot, text)
    now = time.time()
    hit = _APPROVAL_DETAILS_CACHE.get(key)
    if hit and now - hit[0] < _APPROVAL_DETAILS_TTL_S:
        return hit[1]
    port = SHIM_PORTS.get(bot)
    if not port:
        return None
    url = "http://127.0.0.1:%d/v1/muse/approval-details" % int(port)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("details"), str) \
            and payload["details"].strip():
        _APPROVAL_DETAILS_CACHE[key] = (now, payload)
        return payload
    return None


async def _collect_approvals():
    """Poll every shim in parallel; a down bot is simply absent."""
    tasks = [asyncio.to_thread(_read_approval, bot) for bot in BOT_ORDER]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    approvals = []
    for result in results:
        if isinstance(result, BaseException):
            continue
        reachable, payload = result
        if reachable and payload:
            approvals.append(payload)
    return approvals


def _secure_requests():
    """Outstanding secure-form tokens, reduced to {bot, purpose, created}.

    Never returns the token value and never returns any other field.
    """
    out = []
    try:
        names = sorted(os.listdir(SECURE_TOKEN_DIR))
    except OSError:
        return out

    now = datetime.now(timezone.utc)
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(SECURE_TOKEN_DIR, name), "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue

        bot = record.get("bot")
        if not isinstance(bot, str) or not bot:
            continue

        expires = _parse_iso(record.get("expires") or record.get("expires_at"))
        if expires is not None and expires <= now:
            continue

        purpose = record.get("purpose")
        created = record.get("created")
        out.append({
            "bot": bot,
            "purpose": purpose if isinstance(purpose, str) else "",
            "created": created if isinstance(created, str) else "",
        })

    out.sort(key=lambda item: item.get("created") or "")
    return out


async def _state_payload():
    return {
        "status": "ok",
        "approvals": await _collect_approvals(),
        "secure_requests": _secure_requests(),
        "generated_at": _now(),
    }


# --------------------------------------------------------------------------
# Decide
# --------------------------------------------------------------------------

def _decide(bot, approve, always, timeout=DECIDE_TIMEOUT):
    """Delegate to tg_approve_form._call_shim_decide, honouring our ports.

    The sibling resolves ports from its own module global; we point that at
    this module's copy for the duration of the call so SHIM_PORTS has a
    single, test-overridable source of truth.
    """
    previous = getattr(tg_approve_form, "SHIM_PORTS", None)
    try:
        tg_approve_form.SHIM_PORTS = SHIM_PORTS
        return _call_shim_decide(bot, approve, always, timeout=timeout)
    finally:
        if previous is not None:
            tg_approve_form.SHIM_PORTS = previous


def _nobutton_text(detail):
    """Human message for a nobutton 409: the card is still pending."""
    base = (_nobutton_message(detail) or "").strip()
    message = "This approval is still waiting — the card has no Approve button."
    if base and "still waiting" not in base.lower():
        return message + " " + base
    return base or message


async def _handle_decide(receive, send):
    raw = await _read_body(receive)
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        await _send(send, 400, _json({"status": "error", "message": "Malformed request body."}), _JSON_CT)
        return
    if not isinstance(payload, dict):
        await _send(send, 400, _json({"status": "error", "message": "Malformed request body."}), _JSON_CT)
        return

    # 1. panel token
    setup = payload.get("setup_token")
    setup = setup if isinstance(setup, str) else ""
    panel_bot, _created = _panel_record(setup)
    if not panel_bot:
        await _send(send, 403, _json({"status": "error", "message": "Invalid or expired link."}), _JSON_CT)
        return

    # 2. target bot
    bot_raw = payload.get("bot")
    target = canonical_bot(bot_raw) if isinstance(bot_raw, str) else None
    if not target or target not in SHIM_PORTS:
        await _send(send, 400, _json({"status": "error", "message": "Unknown bot."}), _JSON_CT)
        return

    # 3. decision — normalised (2026-11-30): any wording maps to the
    # canonical approve_once / approve_always / deny.
    raw_decision = payload.get("decision")
    decision = shim_decide.normalize_decision(raw_decision) if isinstance(raw_decision, str) else None
    spec = DECISIONS.get(decision) if decision else None
    if not spec:
        if isinstance(raw_decision, str) and shim_decide.is_review_decision(raw_decision):
            message = ("Review isn't a decision — choose Approve once, "
                       "Always approve, or Deny.")
        else:
            message = "Unknown decision."
        await _send(send, 400, _json({"status": "error", "message": message}), _JSON_CT)
        return

    # 4. initData against the LAUNCHING bot, and the user must be the owner
    init_data = payload.get("initData")
    if not isinstance(init_data, str) or not init_data:
        await _send(send, 403, _json({"status": "error", "message": "Missing Telegram initData."}), _JSON_CT)
        return
    try:
        launch_token = _read_bot_token(panel_bot)
    except Exception:
        launch_token = ""
    if not launch_token:
        await _send(send, 403, _json({"status": "error", "message": "Panel bot token unavailable."}), _JSON_CT)
        return
    ok, user_id, err = _validate_init_data(init_data, launch_token)
    if not ok or user_id != ALLOWED_USER_ID:
        await _send(send, 403, _json({"status": "error", "message": err or "Not authorised."}), _JSON_CT)
        return

    # 5. re-read the TARGET bot right now
    reachable, pending = await asyncio.to_thread(_read_approval, target)
    if reachable and pending is None:
        message = shim_decide.expired_message(target)
        _write_status(setup, {
            "status": "expired",
            "at": _now(),
            "user_id": user_id,
            "panel_bot": panel_bot,
            "bot": target,
            "decision": decision,
            "label": "Expired",
        })
        await _send(send, 200, _json({"status": "expired", "message": message}), _JSON_CT)
        return

    seen = payload.get("approval_text")
    # "Changed" is judged on the STABLE signature, not the raw text
    # (2026-12-01): a "25 tasks need review" card becomes "24 tasks need
    # review" when one task is decided, and the old exact-text compare
    # dropped the owner's next tap as "changed" even though it was the
    # same approval type.
    pending_text = pending.get("text") if isinstance(pending, dict) else None
    if (isinstance(seen, str) and seen and pending is not None
            and pending_text is not None
            and shim_decide.approval_signature(pending_text)
            != shim_decide.approval_signature(seen)):
        message = "That approval changed while you were looking — please refresh."
        _write_status(setup, {
            "status": "changed",
            "at": _now(),
            "user_id": user_id,
            "panel_bot": panel_bot,
            "bot": target,
            "decision": decision,
            "label": "Changed",
        })
        await _send(send, 200, _json({"status": "changed", "message": message}), _JSON_CT)
        return

    # 6. decide
    card_text = pending_text or (seen if isinstance(seen, str) else "") or ""
    # Probed details when _read_approval already fetched them (see
    # miniapp: the button list alone may hide the permission rows).
    extra_labels = ""
    if isinstance(pending, dict):
        extra_labels = "\n".join(
            str(pending.get(k)) for k in ("title", "details")
            if isinstance(pending.get(k), str) and pending.get(k).strip())
    if decision == shim_decide.APPROVE_ALWAYS:
        # Always goes through the shared fallback (see shim_decide):
        # Muse's scheduled-task review dialog has no Always button, so
        # a bare always decide would fail nobutton and decide nothing.
        ok2, kind, detail, info = await asyncio.to_thread(
            shim_decide.decide_user_always,
            target, card_text,
            lambda a, al: _decide(target, a, al),
            user_id, "panel", extra_labels)
    else:
        ok2, kind, detail = await asyncio.to_thread(
            _decide, target, spec["approve"], spec["always"]
        )
        info = {"fallback_once": False, "note": ""}

    if kind == "ok":
        label = spec["label"]
        # Muse resumes after a decision; fetch what it says next and surface
        # it, matching the daemon command path. A failed/empty read never
        # undoes the decide.
        followup = await asyncio.to_thread(
            shim_decide.followup_read,
            "http://127.0.0.1:%d/v1/muse/read" % SHIM_PORTS[target],
            timeout=10, settle_seconds=1)
        _write_status(setup, {
            "status": "ok",
            "at": _now(),
            "user_id": user_id,
            "panel_bot": panel_bot,
            "bot": target,
            "decision": decision,
            "label": label,
            "fallback_once": bool(info.get("fallback_once")),
            "note": info.get("note", ""),
            "task": info.get("task"),
            "followup": followup,
        })
        payload = {"status": "ok", "decision": decision, "label": label}
        if info.get("note"):
            payload["note"] = info["note"]
        if info.get("fallback_once"):
            payload["fallback_once"] = True
        if followup:
            payload["followup"] = followup
        await _send(send, 200, _json(payload), _JSON_CT)
        return

    if kind == "expired":
        message = shim_decide.expired_message(target)
        _write_status(setup, {
            "status": "expired",
            "at": _now(),
            "user_id": user_id,
            "panel_bot": panel_bot,
            "bot": target,
            "decision": decision,
            "label": "Expired",
        })
        await _send(send, 200, _json({"status": "expired", "message": message}), _JSON_CT)
        return

    if kind == "nobutton":
        message = _nobutton_text(detail)
        _write_status(setup, {
            "status": "nobutton",
            "at": _now(),
            "user_id": user_id,
            "panel_bot": panel_bot,
            "bot": target,
            "decision": decision,
            "label": "Still pending",
        })
        await _send(send, 200, _json({"status": "nobutton", "message": message}), _JSON_CT)
        return

    await _send(send, 502, _json({
        "status": "error",
        "message": shim_decide.error_message(detail),
    }), _JSON_CT)


# --------------------------------------------------------------------------
# ASGI plumbing (same shape as tg_approve_form)
# --------------------------------------------------------------------------

async def _send(send, status, body, ctype=_JSON_CT):
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = [
        (b"content-type", ctype.encode("latin-1")),
        (b"cache-control", b"no-store, max-age=0"),
        (b"pragma", b"no-cache"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive):
    body = b""
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            break
        body += message.get("body", b"") or b""
        if not message.get("more_body"):
            break
    return body


async def handle_tg_panel(scope, receive, send):
    """ASGI entry point.  Returns True when this module handled the request."""
    if scope.get("type") != "http":
        return False

    path = scope.get("path") or ""
    if path not in ("/tg-panel", "/tg-panel-state", "/tg-panel-decide"):
        return False

    method = (scope.get("method") or "GET").upper()
    query = urllib.parse.parse_qs(
        (scope.get("query_string") or b"").decode("latin-1"),
        keep_blank_values=True,
    )
    setup = (query.get("setup") or [""])[0]

    if path == "/tg-panel":
        if method not in ("GET", "HEAD"):
            await _send(send, 405, _json({"status": "error", "message": "Method not allowed."}), _JSON_CT)
            return True
        bot, _created = _panel_record(setup)
        if not bot:
            await _send(send, 403, b"Invalid or expired link.", _TEXT_CT)
            return True
        await _send(send, 200, _render_page(setup), _HTML_CT)
        return True

    if path == "/tg-panel-state":
        if method not in ("GET", "HEAD"):
            await _send(send, 405, _json({"status": "error", "message": "Method not allowed."}), _JSON_CT)
            return True
        bot, _created = _panel_record(setup)
        if not bot:
            await _send(send, 403, _json({"status": "error", "message": "Invalid or expired link."}), _JSON_CT)
            return True
        await _send(send, 200, _json(await _state_payload()), _JSON_CT)
        return True

    # /tg-panel-decide
    if method != "POST":
        await _send(send, 405, _json({"status": "error", "message": "Method not allowed."}), _JSON_CT)
        return True
    await _handle_decide(receive, send)
    return True


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------

_PAGE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>Control panel</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {
    --bg: var(--tg-theme-bg-color, #ffffff);
    --fg: var(--tg-theme-text-color, #101114);
    --hint: var(--tg-theme-hint-color, #707579);
    --link: var(--tg-theme-link-color, #2481cc);
    --btn: var(--tg-theme-button-color, #2481cc);
    --btn-fg: var(--tg-theme-button-text-color, #ffffff);
    --card: var(--tg-theme-secondary-bg-color, #f2f3f5);
    --line: rgba(128, 128, 128, .28);
    --ok: #1f9d63;
    --warn: #b07b16;
    --bad: #cf3b3b;
  }
  @media (prefers-color-scheme: dark) {
    :root { --card: var(--tg-theme-secondary-bg-color, #1c1d21); }
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--fg);
    font: 16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    max-width: 560px;
    margin: 0 auto;
    padding: 16px 16px calc(24px + env(safe-area-inset-bottom, 0px));
    -webkit-text-size-adjust: 100%;
  }
  header { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  h1 { font-size: 20px; line-height: 1.2; margin: 0 0 2px; }
  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .05em; color: var(--hint); margin: 22px 0 8px; }
  .meta { display: flex; align-items: center; gap: 10px; color: var(--hint); font-size: 13px; }
  .ghost { background: transparent; color: var(--link); border: 1px solid var(--line); border-radius: 999px; padding: 5px 12px; font-size: 13px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px; margin: 0 0 10px; }
  .card.done { opacity: .7; }
  .bot { font-weight: 600; font-size: 14px; }
  .approval-title { font-weight: 700; font-size: 15px; margin: 6px 0 2px; }
  .approval-note { color: var(--hint); font-size: 13px; margin: 4px 0 10px; }
  .approval-details { margin: 0 0 10px; }
  .approval-details summary { color: var(--link); font-size: 14px; cursor: pointer; }
  .text { white-space: pre-wrap; word-break: break-word; font: 14px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace; margin: 8px 0 10px; }
  .purpose { font-size: 14px; margin-top: 4px; word-break: break-word; }
  .hint { color: var(--hint); font-size: 12px; margin-top: 4px; }
  .thread { display: inline-block; font-size: 13px; color: var(--link); margin-bottom: 10px; text-decoration: none; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; }
  .btn { flex: 1 1 auto; min-width: 96px; min-height: 44px; border-radius: 10px; border: 1px solid transparent; font-size: 15px; font-weight: 600; padding: 10px 12px; }
  .btn:disabled { opacity: .45; }
  .btn.primary { background: var(--btn); color: var(--btn-fg); }
  .btn.secondary { background: transparent; color: var(--btn); border-color: var(--btn); }
  .btn.danger { background: transparent; color: var(--bad); border-color: var(--bad); }
  .result { font-size: 13px; margin-top: 10px; }
  .result.good { color: var(--ok); }
  .result.warn { color: var(--warn); }
  .result.bad { color: var(--bad); }
  .msg { border-radius: 12px; padding: 10px 12px; font-size: 13px; margin: 12px 0; border: 1px solid var(--line); }
  .msg.bad { color: var(--bad); border-color: var(--bad); }
  .msg.warn { color: var(--warn); border-color: var(--warn); }
  .empty { color: var(--hint); text-align: center; padding: 44px 12px; font-size: 15px; }
</style>
</head>
<body>
  <header>
    <h1>Approvals &amp; requests</h1>
    <div class="meta">
      <span id="refreshed">Loading&hellip;</span>
      <button type="button" id="refresh" class="ghost">Refresh</button>
    </div>
  </header>

  <div id="msg" class="msg" hidden></div>

  <section id="approvals-section" hidden>
    <h2>Approvals</h2>
    <div id="approvals"></div>
  </section>

  <section id="creds-section" hidden>
    <h2>Credential requests</h2>
    <div id="creds"></div>
  </section>

  <div id="empty" class="empty" hidden>Nothing waiting right now.</div>

<script>
(function () {
  "use strict";

  var STATE_URL = "/tg-panel-state?setup=__SETUP__";
  var SETUP = STATE_URL.split("?setup=")[1] || "";
  var DECIDE_URL = "/tg-panel-decide";
  var POLL_MS = 5000;

  var tg = (window.Telegram && window.Telegram.WebApp) || null;
  if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
  var INIT_DATA = (tg && tg.initData) || "";

  var decided = Object.create(null);
  var busy = false;
  var timer = null;

  function $(id) { return document.getElementById(id); }

  function showMsg(text, kind) {
    var box = $("msg");
    box.textContent = text || "";
    box.className = "msg" + (kind ? " " + kind : "");
    box.hidden = !text;
  }

  function clearMsg() { showMsg("", ""); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function fmtTime(iso) {
    if (!iso) { return ""; }
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return ""; }
    try {
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch (e) {
      return d.toISOString().slice(11, 19);
    }
  }

  function button(label, cls, handler) {
    var b = el("button", "btn " + cls, label);
    b.type = "button";
    b.addEventListener("click", handler);
    return b;
  }

  function renderApproval(item) {
    var card = el("div", "card");
    card.appendChild(el("div", "bot", item.bot));

    // 2026-12-01 cards fix: title = what is being asked; body = the
    // full Muse text, with a "See details" expander when it is long.
    // item.details is the probed content for Review-only cards; when
    // it is missing the card text is all Muse exposes, and the note
    // says so instead of inventing content.
    var title = item.title || (item.text || "").split("\n")[0] || "";
    if (title) card.appendChild(el("div", "approval-title", title));
    var full = item.details || item.text || "";
    var lines = full.split("\n");
    var preview = lines.slice(0, 3).join("\n");
    var pre = el("pre", "text", preview);
    card.appendChild(pre);
    if (full.length > 300 || lines.length > 3) {
      var det = document.createElement("details");
      det.className = "approval-details";
      var sum = document.createElement("summary");
      sum.textContent = "See details";
      det.appendChild(sum);
      det.appendChild(el("pre", "text", full));
      det.addEventListener("toggle", function () {
        pre.hidden = det.open;
        sum.textContent = det.open ? "Hide details" : "See details";
      });
      card.appendChild(det);
    }
    if (!item.details && /tasks?\\s+needs?\\s+review/i.test(item.text || "")) {
      card.appendChild(el("div", "approval-note",
        "Muse only shows a summary for this one — open the thread to see the full list."));
    }

    if (item.threadUrl) {
      var link = el("a", "thread", "Open thread");
      link.href = item.threadUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      card.appendChild(link);
    }

    var row = el("div", "row");
    var result = el("div", "result", "");
    var btns = [
      button("Approve once", "primary", function () { decide(item.bot, "approve_once", card, btns, result, item.text); }),
      button("Always approve", "secondary", function () { decide(item.bot, "approve_always", card, btns, result, item.text); }),
      button("Deny", "danger", function () { decide(item.bot, "deny", card, btns, result, item.text); })
    ];
    // MERGE 2026-12-01: no "always" option on this card in Muse
    // (grouped review offers Allow once + Deny only), but the button
    // stays ENABLED — tapping Always goes through the shared
    // decide_user_always fallback (records always-allow, approves once).
    // normalizeDecision is defined below; function declarations hoist.
    var labels = Array.isArray(item.buttons) ? item.buttons : [];
    if (labels.length && labels.every(function (l) { return normalizeDecision(l) !== "approve_always"; })) {
      btns[1].title = "Muse offers no Always button for this one — tapping Always saves it as always-allow and approves this one; repeats like it auto-approve.";
    }
    btns.forEach(function (b) { row.appendChild(b); });
    card.appendChild(row);
    card.appendChild(result);

    if (decided[item.bot]) {
      btns.forEach(function (b) { b.disabled = true; });
      card.classList.add("done");
      var f = decided[item.bot + '__followup'];
      if (f && f.length) {
        var fp = el("pre", "text", f.join('\\n'));
        card.appendChild(fp);
      }
      result.className = "result good";
      result.textContent = decided[item.bot];
    }
    return card;
  }

  // Client-side mirror of shim_decide.normalize_decision (2026-11-30):
  // any wording maps to a canonical decision before it is sent.
  function normalizeDecision(raw) {
    var t = String(raw || '').replace(/([a-z])([A-Z])/g, '$1 $2').toLowerCase()
      .replace(/[_-]+/g, ' ').replace(/[^a-z0-9' ]+/g, ' ').replace(/\\s+/g, ' ').trim();
    if (!t) return null;
    var words = t.split(' '), first = words[0];
    function has(w) { return words.indexOf(w) !== -1; }
    if (first === 'review' || ['details', 'view details', 'show details', 'see details'].indexOf(t) !== -1) return null;
    if (['deny', 'decline', 'reject', 'refuse'].indexOf(first) !== -1
        || ["don't allow", 'dont allow', 'do not allow', 'never allow',
            "don't approve", 'do not approve', 'never approve',
            'no', 'no thanks', 'not now'].indexOf(t) !== -1
        || t.indexOf("don't allow") === 0 || t.indexOf('do not allow') === 0
        || t.indexOf('never allow') === 0) return 'deny';
    if ((has('always') || has('forever')) && (has('allow') || has('approve'))) return 'approve_always';
    if (t === 'always') return 'approve_always';
    if (['approve', 'allow', 'confirm', 'yes', 'continue', 'ok'].indexOf(first) !== -1
        || ['once', 'just once', 'this once', 'one time'].indexOf(t) !== -1) return 'approve_once';
    return null;
  }

  async function decide(bot, decision, card, btns, result, approvalText) {
    if (busy) { return; }
    decision = normalizeDecision(decision);
    if (!decision) {
      result.className = "result bad";
      result.textContent = "Unknown decision — choose Approve once, Always approve, or Deny.";
      return;
    }
    busy = true;
    btns.forEach(function (b) { b.disabled = true; });
    result.className = "result";
    result.textContent = "Sending\u2026";
    clearMsg();

    try {
      var res = await fetch(DECIDE_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          setup_token: SETUP,
          bot: bot,
          decision: decision,
          initData: INIT_DATA,
          approval_text: approvalText
        })
      });
      var data = {};
      try { data = await res.json(); } catch (e) { data = {}; }
      handleResult(bot, res.status, data || {}, card, btns, result);
    } catch (e) {
      result.className = "result bad";
      result.textContent = "Network error \u2014 tap again.";
      btns.forEach(function (b) { b.disabled = false; });
    } finally {
      busy = false;
    }
  }

  function handleResult(bot, httpStatus, data, card, btns, result) {
    var status = data.status || "";
    var message = data.message || "";
    var followup = data.followup;

    if (status === "ok") {
      var line = (data.label || "Done") + ". You can close this.";
      decided[bot] = line;
      if (Array.isArray(followup) && followup.length) { decided[bot + '__followup'] = followup; }
      card.classList.add("done");
      result.className = "result good";
      result.textContent = line;
      btns.forEach(function (b) { b.disabled = true; });
      if (Array.isArray(followup) && followup.length) {
        followup.forEach(function (msg) {
          if (typeof msg !== "string" || !msg) { return; }
          card.appendChild(el("pre", "text", msg));
        });
      }
      return;
    }

    if (status === "expired") {
      if (card.parentNode) { card.parentNode.removeChild(card); }
      showMsg(message || ("No approval waiting for " + bot + "."), "warn");
      refresh();
      return;
    }

    if (status === "changed") {
      if (card.parentNode) { card.parentNode.removeChild(card); }
      showMsg(message, "warn");
      refresh();
      return;
    }

    if (status === "nobutton") {
      result.className = "result warn";
      result.textContent = message || "This approval is still waiting, but the card has no Approve button.";
      btns.forEach(function (b) { b.disabled = false; });
      return;
    }

    if (status === "error") {
      result.className = "result bad";
      result.textContent = message || ("Could not reach Muse (" + httpStatus + ").");
      btns.forEach(function (b) { b.disabled = false; });
      return;
    }

    result.className = "result bad";
    result.textContent = message || ("Request failed (" + httpStatus + ").");
    btns.forEach(function (b) { b.disabled = false; });
  }

  function render(data) {
    var approvals = data.approvals || [];
    var creds = data.secure_requests || [];

    var apRoot = $("approvals");
    apRoot.textContent = "";
    approvals.forEach(function (item) { apRoot.appendChild(renderApproval(item)); });
    $("approvals-section").hidden = approvals.length === 0;

    var cRoot = $("creds");
    cRoot.textContent = "";
    creds.forEach(function (item) {
      var card = el("div", "card");
      card.appendChild(el("div", "bot", item.bot));
      if (item.purpose) { card.appendChild(el("div", "purpose", item.purpose)); }
      if (item.created) {
        card.appendChild(el("div", "hint", "Requested " + (fmtTime(item.created) || item.created)));
      }
      cRoot.appendChild(card);
    });
    $("creds-section").hidden = creds.length === 0;

    $("empty").hidden = !(approvals.length === 0 && creds.length === 0);
    $("refreshed").textContent = "Refreshed " + (fmtTime(data.generated_at) || "just now");
  }

  async function refresh() {
    try {
      var res = await fetch(STATE_URL, { cache: "no-store" });
      if (res.status === 403) {
        showMsg("This panel link has expired. Ask for a new one.", "bad");
        if (timer) { clearInterval(timer); timer = null; }
        return;
      }
      if (!res.ok) {
        showMsg("Could not load the panel (" + res.status + ").", "bad");
        return;
      }
      var data = await res.json();
      render(data || {});
      if (!busy && $("msg").classList.contains("bad")) { clearMsg(); }
    } catch (e) {
      showMsg("Network error \u2014 retrying.", "bad");
    }
  }

  $("refresh").addEventListener("click", function () { refresh(); });
  if (tg && tg.onEvent) {
    try { tg.onEvent("activated", function () { refresh(); }); } catch (e) {}
  }

  refresh();
  timer = setInterval(refresh, POLL_MS);
})();
</script>
</body>
</html>
"""


def _render_page(setup):
    return _PAGE_TEMPLATE.replace("__SETUP__", setup).encode("utf-8")
