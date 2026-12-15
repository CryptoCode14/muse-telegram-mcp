#!/usr/bin/env python3
"""Native watchdog: one-cycle check, decide, restart, verify, state management."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def load_config(cfg_path: str) -> Dict[str, Any]:
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def now_ts() -> float:
    return time.time()


def load_state(state_path: str, bot_name: str) -> Dict[str, Any]:
    default = {
        "consecutive_unhealthy": 0,
        "last_restart_at": 0.0,
        "restarts_this_incident": 0,
        "incident_start": 0.0,
        "escalated": False,
        "last_seen_ts": 0.0,
    }
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get(bot_name, default)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state_atomic(state_path: str, bot_name: str, data: Dict[str, Any], locked: bool = False) -> None:
    """Load whole state dict, merge bot entry, write whole state atomically."""
    lock_path = state_path + ".lock"
    lock_fd = None
    try:
        if not locked:
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                all_state = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            all_state = {}
        if not isinstance(all_state, dict):
            all_state = {}
        all_state[bot_name] = data
        tmp = state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(all_state, f, indent=2)
        os.replace(tmp, state_path)
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except (OSError, IOError):
                pass


def lock_state_file(state_path: str) -> Optional[int]:
    """Lock a separate .lock file, not the state file itself."""
    lock_path = state_path + ".lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (OSError, IOError):
        return None


def unlock_state_file(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    except (OSError, IOError):
        pass


def fetch_shim_health(url: str, timeout_s: int) -> Dict[str, Any]:
    """Use urllib.request instead of curl subprocess."""
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read().decode("utf-8")
        return json.loads(body)
    except Exception:
        return {}


def is_healthy_status(status: Dict[str, Any], now: float) -> bool:
    """Pure helper: healthy = fresh ts AND last_poll_ok AND (browser_state=="idle-down" OR (loggedIn AND composerReady))."""
    ts = status.get("ts", 0.0)
    if now - ts > 180 or ts == 0.0:
        return False
    if not status.get("last_poll_ok", False):
        return False
    browser_state = status.get("browser_state", "idle-down")
    shim = status.get("shim", {})
    logged_in = shim.get("loggedIn", False)
    composer_ready = shim.get("composerReady", False)
    if browser_state == "idle-down":
        return True
    if logged_in and composer_ready:
        return True
    return False


def decide(
    obs_history_state: Dict[str, Any],
    status: Dict[str, Any],
    now: float,
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Pure decision function.
    Returns dict with keys: action (none/restart/escalate), reason, etc.
    """
    bot = obs_history_state.get("bot", "unknown")
    consecutive = obs_history_state.get("consecutive_unhealthy", 0)
    last_restart = obs_history_state.get("last_restart_at", 0.0)
    restarts_this = obs_history_state.get("restarts_this_incident", 0)
    max_restarts = cfg.get("max_restarts_per_incident", 2)
    fails_to = cfg.get("fails_to_restart", 2)
    cooldown = cfg.get("cooldown_s", 1800)

    # Missing/stale status: skip
    ts = status.get("ts", 0.0)
    if now - ts > 180 or ts == 0.0:
        return {"action": "skip", "reason": "stale_or_missing"}

    in_turn = status.get("in_turn", False)
    if in_turn:
        return {"action": "none", "reason": "in_turn"}
    muse_ok = status.get("muse_ok", True)
    browser_state = status.get("browser_state", "idle-down")
    shim = status.get("shim", {})
    logged_in = shim.get("loggedIn", False)
    browser_running = shim.get("browserRunning", False)

    # Auth-fail condition: browserRunning True AND loggedIn False AND browser_state=="up"
    auth_fail = (
        browser_running is True
        and logged_in is False
        and browser_state == "up"
    )
    status["_auth_fail"] = auth_fail

    # Unhealthy definitions
    is_unhealthy = False
    if not in_turn and not muse_ok:
        is_unhealthy = True
    if auth_fail:
        is_unhealthy = True

    # Healthy reset requires muse_ok not False and no auth fail (sustained-false pattern)
    if muse_ok is not False and not auth_fail and is_healthy_status(status, now):
        return {"action": "reset", "reason": "healthy_observed"}

    # Fire conditions
    if not is_unhealthy:
        return {"action": "none", "reason": "not_unhealthy"}

    consecutive_unhealthy = consecutive + 1 if is_unhealthy else 1

    # Check fire
    # restarts max handled by caller (escalate), must not block fire
    should_fire = (
        consecutive_unhealthy >= fails_to
        and (now - last_restart) >= cooldown
    )

    if should_fire:
        return {
            "action": "fire",
            "reason": "consecutive_unhealthy_met",
            "consecutive_unhealthy": consecutive_unhealthy,
        }

    if consecutive_unhealthy >= fails_to and (now - last_restart) < cooldown:
        return {
            "action": "none",
            "reason": "cooldown",
            "consecutive_unhealthy": consecutive_unhealthy,
        }

    # Update consecutive count for next cycle
    return {
        "action": "none",
        "reason": "monitoring",
        "consecutive_unhealthy": consecutive_unhealthy,
    }


def atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _systemctl_restart(unit: str, timeout: int) -> bool:
    # System units usually need privilege; try passwordless sudo first,
    # then plain systemctl (polkit / root-run deployments).
    for cmd in (["sudo", "-n", "systemctl", "restart", unit],
                ["systemctl", "restart", unit]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except Exception:
            continue
        if r.returncode == 0:
            return True
    return False


def restart_bot(bot_name: str, timeout: int = 60) -> bool:
    """Restart both services; return False if either fails."""
    return (_systemctl_restart(f"muse-mcp@{bot_name}", timeout)
            and _systemctl_restart(f"telegram-daemon@{bot_name}", timeout))


def verify_healthy(status_file: str, timeout_s: int, min_ts: float = 0.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with open(status_file, "r", encoding="utf-8") as f:
                status = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(5)
            continue
        # min_ts: only a status written after the restart began counts,
        # so a fresh-looking pre-restart status cannot false-verify.
        if status.get("ts", 0.0) >= min_ts and is_healthy_status(status, now_ts()):
            return True
        time.sleep(5)
    return False


def escalate_a2a(cfg: Dict[str, Any], bot: str, incident_start_ts: float, msg: str) -> bool:
    a2a = cfg.get("a2a", {})
    if not a2a:
        return False
    client = a2a.get("client", "")
    url = a2a.get("url", "")
    key_file = a2a.get("key_file", "")
    secret_file = a2a.get("secret_file", "")
    ed25519_key_file = a2a.get("ed25519_key_file", "")
    frm = a2a.get("from", "")

    payload = json.dumps(
        {
            "message": msg,
            "originator": "native-watchdog",
        }
    )
    args = [
        sys.executable,
        client,
        "--url", url,
        "--key-file", key_file,
        "send",
        "--from", frm,
        "--to", cfg.get("escalate_to", "operator"),
        "--type", "inform",
        "--task", f"native-watchdog-{bot}-{int(incident_start_ts)}",
        "--secret-file", secret_file,
        "--ed25519-key-file", ed25519_key_file,
        "--payload", payload,
    ]

    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return False
        # Success = rc0 and first JSON object has result and no error
        first = _first_json_object(result.stdout)
        if not isinstance(first, dict):
            return False
        if first.get("error") is not None:
            return False
        if not first.get("result"):
            return False
        return True
    except Exception:
        return False


def _first_json_object(text: str) -> Any:
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
            return obj
        except json.JSONDecodeError:
            idx += 1
    return None


def _decide_for_obs(obs: Dict[str, Any], state: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Run decide() against a single observation with carried state."""
    ts = obs.get("ts", 0.0)
    status = {
        "ts": ts,
        "muse_ok": obs.get("muse_ok", False),
        "in_turn": obs.get("in_turn", False),
        "browser_state": obs.get("browser_state", "idle-down"),
        "shim": obs.get("shim", {}),
    }
    obs_state = {
        "bot": obs.get("bot", "unknown"),
        "consecutive_unhealthy": state.get("consecutive_unhealthy", 0),
        "last_restart_at": state.get("last_restart_at", 0.0),
        "restarts_this_incident": state.get("restarts_this_incident", 0),
    }
    decision = decide(obs_state, status, ts, cfg)
    return decision


def _apply_decision_state(state: Dict[str, Any], decision: Dict[str, Any], ts: float, cfg: Dict[str, Any]) -> None:
    """Simulate state mutation after a decision."""
    reason = decision.get("reason")
    action = decision.get("action")
    if action == "reset" or reason == "healthy_observed":
        state["consecutive_unhealthy"] = 0
        state["last_restart_at"] = 0.0
        state["restarts_this_incident"] = 0
        state["escalated"] = False
        state["incident_start"] = 0.0
    elif action == "fire" or reason == "consecutive_unhealthy_met":
        state["last_restart_at"] = ts
        state["restarts_this_incident"] = state.get("restarts_this_incident", 0) + 1
        state["consecutive_unhealthy"] = 0
    elif reason == "cooldown":
        state["consecutive_unhealthy"] = decision.get("consecutive_unhealthy", state.get("consecutive_unhealthy", 0))
    elif reason == "monitoring":
        state["consecutive_unhealthy"] = decision.get("consecutive_unhealthy", state.get("consecutive_unhealthy", 0))


def main() -> None:
    parser = argparse.ArgumentParser(description="Native watchdog")
    parser.add_argument("--config", default="./native-watchdog.json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--shadow-replay", type=str, default=None)
    parser.add_argument("--force-restart", type=str, default=None)
    args = parser.parse_args()

    cfg = load_config(args.config)
    bots = cfg.get("bots", [])
    state_file = cfg.get("state_file", "watchdog_state.json")
    log_file = cfg.get("log_file", "watchdog.log")
    cooldown = cfg.get("cooldown_s", 1800)
    max_restarts = cfg.get("max_restarts_per_incident", 2)
    fails_to = cfg.get("fails_to_restart", 2)
    verify_timeout = cfg.get("verify_timeout_s", 120)

    # Shadow replay mode
    if args.shadow_replay:
        observations: List[Dict[str, Any]] = []
        try:
            with open(args.shadow_replay, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        observations.append(json.loads(line))
        except FileNotFoundError:
            observations = []

        state: Dict[str, Dict[str, Any]] = {}
        for obs in observations:
            ts = obs.get("ts", 0.0)
            bot = obs.get("bot", "unknown")

            if bot not in state:
                state[bot] = {
                    "consecutive_unhealthy": 0,
                    "last_restart_at": 0.0,
                    "restarts_this_incident": 0,
                    "incident_start": ts,
                    "escalated": False,
                    "last_seen_ts": ts,
                }
            obs_state = state[bot]
            obs_state["last_seen_ts"] = ts

            decision = _decide_for_obs(obs, obs_state, cfg)

            if decision.get("action") == "fire":
                print(json.dumps({"ts": ts, "bot": bot, "event": "would_fire", "reason": decision.get("reason")}))
            if decision.get("action") == "escalate":
                print(json.dumps({"ts": ts, "bot": bot, "event": "escalate", "reason": decision.get("reason")}))

            _apply_decision_state(obs_state, decision, ts, cfg)

        return

    # Normal mode: one check cycle
    force_bot = args.force_restart
    if force_bot:
        bot_cfg = None
        for b in bots:
            if b.get("name") == force_bot:
                bot_cfg = b
                break
        if not bot_cfg:
            print(json.dumps({"error": f"bot {force_bot} not found in config"}))
            sys.exit(1)

        fd = lock_state_file(state_file)
        if fd is None:
            print(json.dumps({"error": "another instance running"}))
            sys.exit(1)

        try:
            restart_started = now_ts()
            restarted = restart_bot(force_bot, timeout=60)
            status_file = bot_cfg.get("status_file", "")
            if status_file:
                healthy = verify_healthy(status_file, verify_timeout, min_ts=restart_started)
            else:
                healthy = False

            result = {"bot": force_bot, "restarted": restarted, "healthy_after_restart": healthy}
            log_entry = {"ts": now_ts(), "bot": force_bot, "event": "force_restart", **result}
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(log_entry) + "\n")
            print(json.dumps(log_entry))

            state_data = {
                "consecutive_unhealthy": 0,
                "last_restart_at": now_ts(),
                "restarts_this_incident": 1,
                "incident_start": now_ts(),
                "escalated": False,
                "last_seen_ts": now_ts(),
            }
            save_state_atomic(state_file, force_bot, state_data, locked=True)
        finally:
            unlock_state_file(fd)
        return

    # Normal cycle: process all enabled bots
    for bot_cfg in bots:
        if not bot_cfg.get("enabled", True):
            continue

        bot_name = bot_cfg.get("name", "unknown")
        status_file = bot_cfg.get("status_file", "")
        shim_health_url = bot_cfg.get("shim_health_url", "")

        fd = None if args.dry_run else lock_state_file(state_file)
        if fd is None and not args.dry_run:
            print(json.dumps({"bot": bot_name, "event": "skip", "reason": "another_instance"}))
            continue

        try:
            obs_state = load_state(state_file, bot_name)

            status: Dict[str, Any] = {"ts": now_ts(), "_auth_fail": False}
            if shim_health_url:
                fetched = fetch_shim_health(shim_health_url, cfg.get("verify_timeout_s", 120))
                status.update(fetched)

            if status_file and os.path.exists(status_file):
                try:
                    with open(status_file, "r", encoding="utf-8") as f:
                        file_status = json.load(f)
                    status.update(file_status)
                except (json.JSONDecodeError, FileNotFoundError):
                    pass

            obs_state["last_seen_ts"] = now_ts()

            decision = decide(
                {**obs_state, "bot": bot_name},
                status,
                now_ts(),
                cfg,
            )
            if args.dry_run:
                print(json.dumps({"bot": bot_name, "event": "dry_run", "decision": decision}))
                continue

            ts = now_ts()

            if decision["action"] == "skip":
                log_entry = {"ts": ts, "bot": bot_name, "event": "skip", "reason": decision["reason"]}
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(log_entry) + "\n")
                print(json.dumps(log_entry))
                continue

            if decision["action"] == "reset":
                obs_state["consecutive_unhealthy"] = 0
                obs_state["last_restart_at"] = 0.0
                obs_state["restarts_this_incident"] = 0
                obs_state["escalated"] = False
                obs_state["incident_start"] = 0.0
                log_entry = {"ts": ts, "bot": bot_name, "event": "healthy_reset", "reason": decision.get("reason")}
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(log_entry) + "\n")
                print(json.dumps(log_entry))
                save_state_atomic(state_file, bot_name, obs_state, locked=True)
                continue

            if decision["action"] == "fire":
                consecutive = decision.get("consecutive_unhealthy", 0)
                escalated = obs_state.get("escalated", False)
                restarts_this = obs_state.get("restarts_this_incident", 0)
                max_r = cfg.get("max_restarts_per_incident", 2)

                if restarts_this >= max_r and not escalated:
                    msg = (
                        f"Native watchdog incident started at {obs_state.get('incident_start', ts)} "
                        f"for bot {bot_name}. Consecutive unhealthy: {consecutive}. "
                        f"Escalating to {cfg.get('escalate_to', 'operator')}."
                    )
                    escalated_flag = escalate_a2a(cfg, bot_name, obs_state.get("incident_start", ts), msg)
                    obs_state["escalated"] = True
                    log_entry = {
                        "ts": ts,
                        "bot": bot_name,
                        "event": "escalated",
                        "reason": "max_restarts_reached",
                        "escalated": escalated_flag,
                    }
                    with open(log_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    print(json.dumps(log_entry))
                    save_state_atomic(state_file, bot_name, obs_state, locked=True)
                    continue

                if not args.dry_run:
                    restart_started = now_ts()
                    restarted = restart_bot(bot_name, timeout=60)
                    if status_file and os.path.exists(status_file):
                        healthy = verify_healthy(status_file, verify_timeout, min_ts=restart_started)
                    else:
                        healthy = False
                else:
                    restarted = True
                    healthy = False

                obs_state["last_restart_at"] = now_ts()
                obs_state["restarts_this_incident"] = obs_state.get("restarts_this_incident", 0) + 1
                log_entry = {
                    "ts": ts,
                    "bot": bot_name,
                    "event": "restart_initiated",
                    "restarted": restarted,
                    "healthy_after_restart": healthy,
                    "reason": decision.get("reason"),
                }
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(log_entry) + "\n")
                print(json.dumps(log_entry))

                save_state_atomic(state_file, bot_name, obs_state, locked=True)
                continue

            consecutive_now = decision.get("consecutive_unhealthy", obs_state.get("consecutive_unhealthy", 0))
            obs_state["consecutive_unhealthy"] = consecutive_now
            save_state_atomic(state_file, bot_name, obs_state, locked=True)

        finally:
            unlock_state_file(fd)


if __name__ == "__main__":
    main()
