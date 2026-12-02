"""One-time Telegram Web App approval flow (three buttons), mounted on the
MCP server (port 8443).

Why this exists: the daemon's text commands (/approve, /always-allow, /deny)
confuse the owner — /always is not a command, and /approve on a Muse-runtime
card (not a daemon approval) fails with the shim's raw "p is not defined"
JS error (HTTP 409, no pending approval). This Web App shows the pending
approval text with three clear buttons: Approve once / Deny / Always Approve.
Decisions are normalised (shim_decide.normalize_decision) so any wording
— "Allow once", "Always allow", "allowOnce", ... — maps to the canonical
approve_once / approve_always / deny; "review" is not a decision, the
driver opens the card's Review step and still resolves the decision.

Routes (public, guarded by a one-time token + Telegram initData validation):
  GET  /tg-approve?setup=<token>   -> Telegram Web App HTML with the
                                       pending approval text + 3 buttons
  POST /tg-approve-decide          -> validate setup token + Telegram
                                       initData (HMAC-SHA256, owner only),
                                       call that bot's Muse shim
                                       POST /v1/muse/decide
                                       {"approve": bool, "always": bool},
                                       invalidate the token, return result

One-time tokens are per-approval: <TG_SECURE_DIR>/approve-tokens/
<token>.json (0600) {"bot": "<bot>", "text": "<approval text>",
"created": "<iso>"}. The bot/text used for validation and the decide call
come from the token record server-side, never from the client.

Shim ports come from the BOTS_JSON registry (see tg_secure_form.py;
example in mcp/bots.example.json). A bot with no shim port cannot use this
flow (new_approve_token rejects it).

initData validation is reused from tg_secure_form (do NOT regress it):
secret = HMAC-SHA256(key="WebAppData", msg=bot_token). SHA256(bot_token)
as the secret is WRONG (the 2026-11-18 "bad initData signature" bug).

A decide with no pending approval returns HTTP 409 from the shim
("no approval card on the page"). That maps to "expired". A 409 with
"no matching <action> button ... (buttons: ...)" is different: the card
IS still pending, it just has different buttons (e.g. a Review-only
card). That maps to "nobutton" — the real reason is surfaced and the
one-time token is left valid, never reported as "expired".
"""
import asyncio
import html as html_lib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import shim_decide  # ONE decide classification + wording (see shim_decide.py)

from tg_secure_form import (
    ALLOWED_USER_ID,
    BASE_DIR,
    SHIM_PORTS,
    _now,
    _read_bot_token,
    _token_age_seconds,
    _validate_init_data,
    canonical_bot,
)

APPROVE_TOKEN_DIR = os.path.join(BASE_DIR, "approve-tokens")
APPROVE_STATUS_DIR = os.path.join(BASE_DIR, "approve-status")

# SECURITY (fullpass 2026-11-30, F4): cap on request bodies read by
# _read_body (tg_stream/tg_miniapp already cap at 64 KiB).
MAX_BODY_BYTES = 64 * 1024
# SECURITY (fullpass 2026-11-30, F5): one-time approval tokens never
# expired (live: a token file >24h old was still valid). 2h bounds a
# leaked link; the daemon re-sends the approval button with a fresh
# token when the card goes stale.
TOKEN_TTL_S = 2 * 3600

# Bot slug -> Muse shim port, from the BOTS_JSON registry
# (see tg_secure_form.py; example in mcp/bots.example.json).
# (SHIM_PORTS is imported from tg_secure_form; see the import above.)

DECISIONS = dict(shim_decide.DECISION_SPECS)
# Legacy + wording aliases (2026-11-30 fix): every surface used to send
# only these three keys, and any other wording 400'd with "unknown
# decision". Handlers now normalise through shim_decide.normalize_decision
# first, so these aliases only matter to callers that look DECISIONS up
# directly (tg_panel._handle_decide used to). Canonical keys are
# approve_once / approve_always / deny.
DECISIONS.update({
    "approve": DECISIONS["approve_once"],
    "always": DECISIONS["approve_always"],
    "allow": DECISIONS["approve_once"],
    "allow_once": DECISIONS["approve_once"],
    "approve_once": DECISIONS["approve_once"],
    "always_allow": DECISIONS["approve_always"],
    "always-allow": DECISIONS["approve_always"],
    "always_approve": DECISIONS["approve_always"],
    "always-approve": DECISIONS["approve_always"],
})


def new_approve_token(bot, text):
    """Create a one-time token scoped to (bot, approval text). Returns the
    token string, or '' on failure (unknown bot, no shim, empty text)."""
    bot = canonical_bot(bot)
    if not bot or bot not in SHIM_PORTS:
        return ""
    text = (text or "").strip()
    if not text:
        return ""
    token = secrets.token_urlsafe(24)
    try:
        os.makedirs(APPROVE_TOKEN_DIR, exist_ok=True)
        os.chmod(APPROVE_TOKEN_DIR, 0o700)
        rec = {"bot": bot, "text": text,
               "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        path = os.path.join(APPROVE_TOKEN_DIR, token + ".json")
        with open(path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        os.chmod(path, 0o600)
        return token
    except Exception:
        return ""


def _token_record(setup):
    """Look up a one-time approval token. Returns (bot, text) or (None, None)."""
    if not setup:
        return None, None
    setup = setup.strip()
    if "/" in setup or "\\" in setup or setup in (".", ".."):
        return None, None
    try:
        with open(os.path.join(APPROVE_TOKEN_DIR, setup + ".json"), "r") as f:
            rec = json.loads(f.read())
        bot = canonical_bot(rec.get("bot", ""))
        text = (rec.get("text") or "").strip()
        # SECURITY (F5): one-time tokens expire.
        age = _token_age_seconds(rec.get("created"))
        if age is not None and age > TOKEN_TTL_S:
            return None, None
        if bot and bot in SHIM_PORTS and text:
            return bot, text
    except Exception:
        pass
    return None, None


def _invalidate_token(setup):
    try:
        os.remove(os.path.join(APPROVE_TOKEN_DIR, setup.strip() + ".json"))
    except Exception:
        pass


def _write_status(setup, obj):
    try:
        os.makedirs(APPROVE_STATUS_DIR, exist_ok=True)
        os.chmod(APPROVE_STATUS_DIR, 0o700)
        path = os.path.join(APPROVE_STATUS_DIR, setup.strip() + ".json")
        with open(path, "w") as f:
            f.write(json.dumps(obj, indent=2) + "\n")
        os.chmod(path, 0o600)
    except Exception:
        pass


def _approval_details_text(bot):
    """Probed approval content (title + details) for one bot, or "".

    Best-effort: the decide probe's button list may hide the permission
    rows, so the always-allow record is also scoped
    on the details text. A failed probe just means the record judges on
    the button list alone, exactly as before. Never raises.
    """
    port = SHIM_PORTS.get(bot)
    if not port:
        return ""
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/muse/approval-details" % port,
            headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=40) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = []
        for key in ("title", "details"):
            v = (data or {}).get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
        return "\n".join(parts)
    except Exception:
        return ""


def _call_shim_decide(bot, approve, always, timeout=60):
    """POST /v1/muse/decide on the bot's shim.

    Returns (ok, kind, detail):
      (True, "ok", "")            — decided.
      (False, "expired", "")      — HTTP 409 'no approval card on the page':
                                    the approval is genuinely gone.
      (False, "nobutton", reason) — HTTP 409 'no matching <action> button
                                    ... (buttons: ...)': the card IS still
                                    pending, it just has different buttons
                                    (e.g. a Review-only card). NOT expired —
                                    the caller must surface the reason and
                                    must NOT invalidate the one-time token.
      (False, "error", message)   — anything else (shim HTTP error, or the
                                    shim unreachable). The message is the
                                    shim's own reason where available.

    Thin wrapper over the shared shim_decide module (ONE classification
    for the daemon command, this form, and the control panel).
    """
    port = SHIM_PORTS.get(bot)
    if not port:
        return False, "error", "no Muse shim for this bot"
    return shim_decide.call_shim_decide(
        "http://127.0.0.1:%d/v1/muse/decide" % port, approve, always, timeout=timeout)


def _nobutton_message(reason):
    """Human-readable message for a 'no matching button' 409: the card is
    still waiting, its buttons are listed, and the user is told what to
    do instead of being told it expired.

    Thin wrapper over the shared shim_decide module (ONE wording for the
    daemon command, this form, and the control panel).
    """
    return shim_decide.nobutton_message(reason)


def _form_html(bot, text, token):
    bot_esc = html_lib.escape(bot)
    text_esc = html_lib.escape(text)
    return """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Approval &mdash; __BOT__</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
body{font-family:sans-serif;max-width:520px;margin:32px auto;padding:0 16px;
  background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#222)}
pre{white-space:pre-wrap;word-wrap:break-word;font-family:inherit;font-size:15px;
  background:var(--tg-theme-secondary-bg-color,#f4f4f4);padding:12px;border-radius:6px}
button{display:block;width:100%;padding:13px 20px;font-size:16px;border:0;border-radius:6px;margin:10px 0}
#approve{background:#1f9d55;color:#fff}
#always{background:var(--tg-theme-button-color,#0b6efa);color:var(--tg-theme-button-text-color,#fff)}
#deny{background:#d33;color:#fff}
button:disabled{opacity:.5}
.note{color:var(--tg-theme-hint-color,#555);font-size:14px}
#msg{margin-top:12px;font-size:15px}
</style></head>
<body>
<h2>Approval &mdash; __BOT__</h2>
<p class="note">Muse is asking for approval. Choose one:</p>
<pre>__TEXT__</pre>
<button id="approve" type="button">Approve once</button>
<button id="always" type="button">Always approve</button>
<button id="deny" type="button">Deny</button>
<p id="msg" class="note"></p>
<script>
(function(){
  var tg = window.Telegram && window.Telegram.WebApp;
  if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
  var msg = document.getElementById('msg');
  var btns = ['approve', 'always', 'deny'].map(function(id){ return document.getElementById(id); });
  // Client-side mirror of shim_decide.normalize_decision (2026-11-30):
  // any wording maps to a canonical decision before it is sent, so the
  // server never sees "allow once" / "always allow" as unknown.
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
  function decide(which){
    var canonical = normalizeDecision(which);
    if (!canonical) { msg.textContent = 'Unknown decision: ' + which; return; }
    which = canonical;
    btns.forEach(function(b){ b.disabled = true; });
    msg.textContent = 'Sending...';
    var initData = (tg && tg.initData) ? tg.initData : '';
    fetch('/tg-approve-decide', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({setup_token: '__TOKEN__', decision: which, initData: initData})
    }).then(function(r){ return r.json().then(function(j){ return {ok: r.ok, j: j}; }); })
    .then(function(res){
      if (res.ok && res.j && res.j.status === 'ok') {
        msg.textContent = (res.j.label || 'Done') + '. You can close this.'
          + ((res.j.note) ? ' ' + res.j.note : '');
        var followup = res.j.followup;
        if (Array.isArray(followup) && followup.length > 0) {
          var pre = document.createElement('pre');
          pre.textContent = followup.join('\\n');
          msg.parentNode.insertBefore(pre, msg.nextSibling);
        } else if (tg) {
          setTimeout(function(){ try { tg.close(); } catch (e) {} }, 1200);
        }
      } else {
        msg.textContent = 'Failed: ' + ((res.j && res.j.message) || (res.j && res.j.error) || ('HTTP ' + res.status));
        btns.forEach(function(b){ b.disabled = false; });
      }
    }).catch(function(e){ msg.textContent = 'Network error: ' + e; btns.forEach(function(b){ b.disabled = false; }); });
  }
  document.getElementById('approve').addEventListener('click', function(){ decide('approve_once'); });
  document.getElementById('always').addEventListener('click', function(){ decide('approve_always'); });
  document.getElementById('deny').addEventListener('click', function(){ decide('deny'); });
})();
</script>
</body></html>""".replace("__BOT__", bot_esc).replace("__TEXT__", text_esc).replace("__TOKEN__", token)


async def _send(send, status, body, ctype="text/html"):
    if isinstance(body, str):
        body = body.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", ctype.encode()),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive):
    """Read the full request body, or None if it exceeds MAX_BODY_BYTES.

    SECURITY (F4): this used to accumulate unboundedly, so one huge POST
    could OOM the server. Callers send 413 when this returns None.
    """
    raw = b""
    total = 0
    while True:
        msg = await receive()
        if msg["type"] != "http.request":
            break
        chunk = msg.get("body", b"") or b""
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return None
        raw += chunk
        if not msg.get("more_body", False):
            break
    return raw


async def handle_tg_approve(scope, receive, send):
    """Return True if this request was handled (caller should return)."""
    path = scope.get("path", "")
    method = scope.get("method", "")
    qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode(errors="replace"))
    # NOTE (2026-11-18 401 fix): do NOT early-return when no tokens exist.
    # The old `if not _any_token_exists(): return False` guard made a second
    # tap on an already-consumed one-time token fall through to the
    # middleware Bearer check, which answered 401 "Bearer token required"
    # to the Web App. With the guard gone, a consumed/unknown token reaches
    # _token_record below and gets the handler's own 403 "invalid or
    # expired link".

    if method == "GET" and path == "/tg-approve":
        setup = qs.get("setup", [""])[0]
        bot, text = _token_record(setup)
        if not bot:
            await _send(send, 403, "<p>Invalid or expired link.</p>")
            return True
        html = _form_html(bot, text, setup)
        await _send(send, 200, html)
        return True

    if method == "POST" and path == "/tg-approve-decide":
        raw = await _read_body(receive)
        if raw is None:
            await _send(send, 413, json.dumps({"status": "error", "error": "body too large"}), "application/json")
            return True
        data = {}
        ctype = ""
        for k, v in scope.get("headers", []):
            if k.decode(errors="replace").lower() == "content-type":
                ctype = v.decode(errors="replace")
        try:
            if "application/json" in ctype:
                data = json.loads(raw.decode(errors="replace") or "{}")
            else:
                form = urllib.parse.parse_qs(raw.decode(errors="replace"))
                data = {k: v[0] for k, v in form.items()}
        except Exception:
            await _send(send, 400, json.dumps({"status": "error", "error": "bad request", "message": "Bad request."}), "application/json")
            return True
        setup = data.get("setup_token", "")
        # Authoritative bot/text come from the token record, never the client.
        bot, text = _token_record(setup)
        if not bot:
            await _send(send, 403, json.dumps({"status": "error", "error": "invalid or expired link", "message": "Invalid or expired link."}), "application/json")
            return True
        raw_decision = (data.get("decision", "") or "")
        decision = shim_decide.normalize_decision(raw_decision)
        if decision is None:
            if shim_decide.is_review_decision(raw_decision):
                msg = ("Review isn't a decision — choose Approve once, "
                       "Always approve, or Deny. (The card's Review step "
                       "is opened automatically when the approval is decided.)")
            else:
                msg = "Unknown decision."
            await _send(send, 400, json.dumps({"status": "error", "error": "bad decision", "message": msg}), "application/json")
            return True
        ok, user_id, err = _validate_init_data(data.get("initData", ""), _read_bot_token(bot))
        if not ok:
            await _send(send, 403, json.dumps({"status": "error", "error": err, "message": "Failed: " + err}), "application/json")
            return True
        spec = DECISIONS[decision]
        if decision == shim_decide.APPROVE_ALWAYS:
            # Always goes through the shared fallback (see shim_decide):
            # Muse's scheduled-task review dialog has no Always button,
            # so a bare always decide would fail nobutton and decide
            # nothing. The helper records the always-allow and decides
            # the current card once instead, so one tap stops the repeats.
            extra_labels = await asyncio.to_thread(_approval_details_text, bot)
            ok, kind, detail, info = await asyncio.to_thread(
                shim_decide.decide_user_always,
                bot, text,
                lambda a, al: _call_shim_decide(bot, a, al),
                user_id, "form", extra_labels)
        else:
            ok, kind, detail = _call_shim_decide(bot, spec["approve"], spec["always"])
            info = {"fallback_once": False, "note": ""}
        if not ok:
            if kind == "expired":
                # Approval is gone; the token is useless now.
                _invalidate_token(setup)
                _write_status(setup, {"status": "expired", "at": _now(),
                                      "user_id": user_id, "bot": bot,
                                      "decision": decision})
                await _send(send, 200, json.dumps({"status": "expired", "message": shim_decide.expired_message()}), "application/json")
                return True
            if kind == "nobutton":
                # The card is STILL pending — it just has different buttons
                # (e.g. Review-only). Do NOT invalidate the token: the
                # approval is untouched and the user may retry once the
                # card changes. Surface the real reason, not "expired".
                _write_status(setup, {"status": "nobutton", "at": _now(),
                                      "user_id": user_id, "bot": bot,
                                      "decision": decision, "reason": detail})
                await _send(send, 200, json.dumps({"status": "nobutton", "message": _nobutton_message(detail)}), "application/json")
                return True
            await _send(send, 502, json.dumps({"status": "error", "error": "shim failed", "message": shim_decide.error_message(detail)}), "application/json")
            return True
        _invalidate_token(setup)
        # Muse resumes after a decision; fetch what it says next and surface
        # it, matching the daemon command path. A failed/empty read never
        # undoes the decide.
        followup = []
        port = SHIM_PORTS.get(bot)
        if port:
            followup = await asyncio.to_thread(
                shim_decide.followup_read,
                "http://127.0.0.1:%d/v1/muse/read" % port,
                timeout=10, settle_seconds=1)
        _write_status(setup, {"status": "ok", "at": _now(),
                              "user_id": user_id, "bot": bot,
                              "decision": decision, "label": spec["label"],
                              "fallback_once": bool(info.get("fallback_once")),
                              "note": info.get("note", ""),
                              "task": info.get("task"),
                              "followup": followup})
        payload = {"status": "ok", "decision": decision, "label": spec["label"]}
        if info.get("note"):
            payload["note"] = info["note"]
        if info.get("fallback_once"):
            payload["fallback_once"] = True
        if followup:
            payload["followup"] = followup
        await _send(send, 200, json.dumps(payload), "application/json")
        return True

    return False
