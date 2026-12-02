#!/usr/bin/env python3
"""Purge expired Telegram Mini App session tokens.

Deletes token files under SESSION_TOKEN_DIR that _resolve_session_token
(mcp/tg_stream.py) would reject on next access anyway: created_age >
SESSION_TTL_SECONDS (1800s sliding) or minted_age >
SESSION_MAX_AGE_SECONDS (8h), or an unreadable/invalid record.
Only files older than 60s (by mtime) are considered, so a token being
minted right now is never caught half-written. Live tokens are never
touched: a token in active use is resolved (and its `created` rewritten)
at least every 30 minutes, so its file is always fresh.

Run weekly via the session-purge timer; safe to run by hand any time.
Prints how many files were removed and how many were kept.
"""
import json
import os
import sys
import time
from datetime import datetime

TOKEN_DIR = os.environ.get(
    "TG_SESSION_TOKEN_DIR",
    os.path.join(os.environ.get("TG_SECURE_DIR", "./tg-secure"),
                 "session-tokens"))
TTL_SECONDS = 1800
MAX_AGE_SECONDS = 8 * 3600
MIN_MTIME_AGE_SECONDS = 60


def _age_seconds(iso):
    if not isinstance(iso, str):
        return None
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return time.time() - ts


def main():
    removed = kept = 0
    try:
        names = os.listdir(TOKEN_DIR)
    except OSError as exc:
        print(f"cannot list {TOKEN_DIR}: {exc}", file=sys.stderr)
        return 1
    for name in sorted(names):
        if not name.endswith(".json"):
            continue
        path = os.path.join(TOKEN_DIR, name)
        try:
            if time.time() - os.path.getmtime(path) < MIN_MTIME_AGE_SECONDS:
                kept += 1
                continue
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            # Unreadable / invalid record: _resolve deletes these too.
            try:
                os.remove(path)
                removed += 1
            except OSError:
                kept += 1
            continue
        if not isinstance(record, dict):
            try:
                os.remove(path)
                removed += 1
            except OSError:
                kept += 1
            continue
        created_age = _age_seconds(record.get("created"))
        minted_age = _age_seconds(record.get("minted"))
        expired = (
            created_age is None
            or created_age > TTL_SECONDS
            or (minted_age is not None and minted_age > MAX_AGE_SECONDS)
        )
        if expired:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                kept += 1
        else:
            kept += 1
    print(f"session-token purge: removed={removed} kept={kept}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
