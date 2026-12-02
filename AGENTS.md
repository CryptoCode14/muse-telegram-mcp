# AGENTS.md — Muse Telegram MCP

Guidance for AI coding agents working in this repository.

## What this is

MCP server + OpenAI-compatible HTTP shim that expose Meta Muse (`muse.ai`, "Hatch") by
driving a real, logged-in Chrome with Playwright, plus a Telegram front-end for it.
See `README.md` for usage and `DESIGN.md` for why this fork exists.

## Map

- `muse-driver.mjs` — browser driver (selectors, `_run`/`chat`/`chatStream`, `_serial`).
- `muse-server.mjs` — MCP stdio server (22 tools) + shim bootstrap; `--self-test`,
  `--dump-dom`, `--serve-only`.
- `muse-openai-shim.mjs` — OpenAI shim (`/v1/models`, `/v1/chat/completions`).
- `muse-cli.mjs` — CLI over the shim.
- `muse-speech.mjs` — speech generation (voice clip via Playwright Play-click → blob fetch), voice catalog.
- `muse-media.mjs` — media extraction/download from chats.
- `muse-approvals.mjs` — approval handling (`muse_get_approval`, `muse_get_approval_details`, `muse_decide_approval`).
- `telegram/telegram-daemon.py` — Telegram daemon (polls the Bot API, routes messages to the shim, voice/image/approval commands).
- `telegram/speak.mjs` — fallback speech helper (own Chrome, Playwright).
- `mcp/tg_miniapp/` — Telegram Mini App front-end (approvals view); served by `mcp/tg_miniapp.py`.
- `mcp/tg_secure_form.py` — one-time, owner-only secure form for collecting a credential a bot needs.
- `mcp/tg_stream.py`, `mcp/tg_approve_form.py`, `mcp/tg_panel.py` — Telegram streaming / approval-form / panel helpers.
- `watchdog/` — approval-block watchdog + intake-silence watch (systemd service + timer).
- `docs/index.html` — GitHub Pages landing page.

## Invariants (do not break)

- CDP-attached sessions **disconnect only** on close — never kill the user's browser.
- All browser work is serialized through `driver._serial`.
- Streaming emits only **monotonic, stability-quieted** text; exactly one `finish_reason`.
- Tool calling is **decision-only** (Muse must not actually execute the tool).
- Prompts are sent **verbatim** — never add `### USER/### ASSISTANT` roleplay markers or a
  "continue the conversation" wrapper; Muse flags those as prompt-injection and refuses.
- Attachments go on the hidden composer `input[type="file"]` via `setInputFiles`.
- Approvals are the owner's decision: `muse_decide_approval` only runs after the owner has
  chosen approve or deny for that specific approval.
- **Never** commit secrets: no `.muse-profile/`, no `*.har`, no tokens, no `.env`.

## Verify changes

```bash
npm run selftest
node muse-cli.mjs "Say hello in three words."
```
