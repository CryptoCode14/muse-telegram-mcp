# Muse Telegram MCP — Design

**Status:** Built and live. Phase 1 (speech, voices, images, approvals, send/wait/read, task review) is implemented and running; see [README.md](README.md) for usage.

## Why this fork exists

Muse has no public API, so the base project ([fierzone/MUSE_MCP](https://github.com/fierzone/MUSE_MCP), MIT) drives a real logged-in Chrome with Playwright and exposes Muse as MCP tools and an OpenAI-compatible HTTP shim. That covers a desktop MCP client — but not a phone. This fork adds a Telegram front-end to the same driver, so the owner can talk to Muse from Telegram: chat, voice replies, generated images, and answering Muse's approval prompts, plus a review surface for tasks that need a human decision.

## What the Telegram bridge does

- **Chat from Telegram.** The daemon (`telegram/telegram-daemon.py`) polls the Telegram Bot API, forwards messages to Muse through the bot's own shim, and posts replies back. Text, voice notes (transcribed first), photos, and documents are all supported.
- **Voice.** Muse's own text-to-speech generates a voice clip (`muse_generate_speech`, 1,202-voice catalog via `muse_list_voices`); the daemon sends it back as a Telegram voice message. `/voice` toggles it per chat, `/voices` searches the catalog.
- **Images and video.** `muse_generate_image` / `muse_generate_video` prompt Muse, wait for the media, and download it; the daemon sends images back as Telegram photos. Video is experimental and behind a feature flag.
- **Approvals.** When Muse asks for permission mid-reply, the daemon surfaces the approval in Telegram (`/review`, `/approve`, `/deny`, `/always-allow`), backed by `muse_get_approval`, `muse_get_approval_details`, and `muse_decide_approval`. The Mini App (`mcp/tg_miniapp/`) shows the same approvals in a tap-to-decide view.
- **Task review.** Tasks needing a human decision surface in Telegram as review cards with approve/deny.
- **Watchdog.** A pending approval blocks a bot's Muse from answering anything, so a bot can go silent with no visible cause. `watchdog/approval-block-watch.py` polls each bot's shim and notifies the owner with a fresh one-time approval button when one is blocked.

## How the pieces fit

```
Telegram
   |
   v
telegram-daemon.py (Python, one instance per bot)
   |  polls Bot API, routes DMs/mentions, sends voice/images/approvals
   v
muse-telegram-mcp (Node, this repo) — one process per bot
   |  Playwright driver (chat, media, speech, approvals)
   |  OpenAI shim (/v1/chat/completions, /v1/muse/*) + MCP server (22 tools)
   |  Mini App + secure form (mcp/tg_miniapp.py, mcp/tg_secure_form.py)
   v
Muse (muse.ai, headless Chrome, the owner's login)
```

One process per bot: each bot gets its own shim, driver, Chrome profile, and port, configured entirely from the environment (`TELEGRAM_BOT_TOKEN`, `OWNER_ID`, `BOTS_JSON`, `MUSE_SHIM_URL` — see `.env.example`). No bot identity is baked into the code.

## Design decisions

- **Keep the browser driver.** Muse's chat is an encrypted WebSocket; driving the real browser is the only robust option short of re-implementing the Noise protocol (a possible future step, keeping the browser driver as fallback).
- **Split send/wait/read.** One blocking ask is a poor fit for a chat front-end; `muse_send` / `muse_wait` / `muse_read` (delta) let the daemon stay responsive and surface partial progress.
- **Approvals are the owner's decision, always.** `muse_decide_approval` only runs after the owner has chosen approve or deny for that specific approval; it fails loudly when there is no card or no matching button.
- **No secrets in the repo.** Tokens, bot tokens, and the Chrome profile all come from the environment. The secure form mints one-time, owner-only tokens for collecting a credential a bot needs.
- **Selectors are centralized** in the driver (`SELECTORS` in `muse-driver.mjs`); `muse_dump_dom` is the escape hatch when a Muse UI change breaks them.
- **Media is validated, not trusted.** Generated/downloaded media is checked (MIME, size) before it is sent on, and filenames are sanitized.

## Not in scope

- **Live two-way voice calls.** The Telegram Bot API has no call methods, and Muse's realtime voice has no public API — a true live Telegram-to-Muse call is not feasible via this bridge. The half-duplex voice replies (`/voice`) are the supported path.
- **Video calls.** Muse voice mode is voice-only.
- **A headless Noise client.** On the roadmap as a future transport, with the browser driver kept as fallback.
