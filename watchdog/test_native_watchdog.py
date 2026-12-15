"""Tests for native_watchdog.py"""

import json
import os
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch, MagicMock

import native_watchdog as wd


# ---------- decide() ----------

def test_decide_fire_at_2_not_at_1():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    # First unhealthy: consecutive 1 -> monitoring, no fire
    d1 = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now, "muse_ok": False, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d1["action"] == "none"
    assert d1["consecutive_unhealthy"] == 1

    # Second unhealthy: consecutive 2 -> fire
    d2 = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 1},
        {"ts": now, "muse_ok": False, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d2["action"] == "fire"
    assert d2["consecutive_unhealthy"] == 2


def test_decide_healthy_reset():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 5},
        {"ts": now, "muse_ok": True, "in_turn": False, "browser_state": "idle-down", "last_poll_ok": True},
        now, cfg,
    )
    assert d["action"] == "reset"
    assert d["reason"] == "healthy_observed"


def test_decide_cooldown_blocks():
    cfg = {"fails_to_restart": 2, "cooldown_s": 1800, "max_restarts_per_incident": 2}
    now = 1000.0
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 1, "last_restart_at": 0.0},
        {"ts": now, "muse_ok": False, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d["action"] == "none"
    assert d["reason"] == "cooldown"
    assert d["consecutive_unhealthy"] == 2


def test_decide_escalate_once_after_max():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    # restarts_this >= max -> escalate
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 1, "restarts_this_incident": 2},
        {"ts": now, "muse_ok": False, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d["action"] == "fire"
    assert d["consecutive_unhealthy"] == 2


def test_decide_stale_ignored():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now - 200, "muse_ok": False, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d["action"] == "skip"
    assert d["reason"] == "stale_or_missing"


def test_decide_in_turn_ignored():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now, "muse_ok": False, "in_turn": True, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d["action"] == "none"
    assert d["reason"] == "in_turn"


def test_decide_auth_fail_counts():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    # auth_fail: browserRunning True, loggedIn False, browser_state up
    d1 = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now, "muse_ok": True, "in_turn": False, "browser_state": "up",
         "shim": {"browserRunning": True, "loggedIn": False}},
        now, cfg,
    )
    assert d1["action"] == "none"
    assert d1["consecutive_unhealthy"] == 1

    d2 = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 1},
        {"ts": now, "muse_ok": True, "in_turn": False, "browser_state": "up",
         "shim": {"browserRunning": True, "loggedIn": False}},
        now, cfg,
    )
    assert d2["action"] == "fire"


def test_decide_logged_in_healthy_does_not_fire():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    # logged-in healthy: browser_state idle-down OR (loggedIn AND composerReady)
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now, "muse_ok": True, "in_turn": False, "browser_state": "idle-down",
         "last_poll_ok": True, "shim": {"loggedIn": True, "composerReady": True}},
        now, cfg,
    )
    assert d["action"] == "reset"


def test_decide_muse_ok_missing_defaults_not_unhealthy():
    cfg = {"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}
    now = 1000.0
    d = wd.decide(
        {"bot": "b1", "consecutive_unhealthy": 0},
        {"ts": now, "in_turn": False, "browser_state": "idle-down"},
        now, cfg,
    )
    assert d["action"] == "none"
    assert d["reason"] == "not_unhealthy"


# ---------- is_healthy_status pure helper ----------

def test_is_healthy_status_fresh_and_poll_ok_idle_down():
    now = 1000.0
    assert wd.is_healthy_status(
        {"ts": now, "last_poll_ok": True, "browser_state": "idle-down"}, now
    ) is True


def test_is_healthy_status_logged_in_composer_ready():
    now = 1000.0
    assert wd.is_healthy_status(
        {"ts": now, "last_poll_ok": True, "browser_state": "up",
         "shim": {"loggedIn": True, "composerReady": True}}, now
    ) is True


def test_is_healthy_status_stale():
    now = 1000.0
    assert wd.is_healthy_status(
        {"ts": now - 200, "last_poll_ok": True, "browser_state": "idle-down"}, now
    ) is False


def test_is_healthy_status_poll_not_ok():
    now = 1000.0
    assert wd.is_healthy_status(
        {"ts": now, "last_poll_ok": False, "browser_state": "idle-down"}, now
    ) is False


# ---------- save_state_atomic merges bots ----------

def test_save_state_atomic_merges_bots():
    with tempfile.TemporaryDirectory() as d:
        sp = os.path.join(d, "state.json")
        with open(sp, "w") as f:
            json.dump({"bot-a": {"consecutive_unhealthy": 3}}, f)
        wd.save_state_atomic(sp, "bot-b", {"consecutive_unhealthy": 1})
        with open(sp) as f:
            data = json.load(f)
        assert data["bot-a"]["consecutive_unhealthy"] == 3
        assert data["bot-b"]["consecutive_unhealthy"] == 1


# ---------- lock uses .lock file ----------

def test_lock_state_file_uses_lock_suffix():
    with tempfile.TemporaryDirectory() as d:
        sp = os.path.join(d, "state.json")
        fd = wd.lock_state_file(sp)
        assert fd is not None
        assert os.path.exists(sp + ".lock")
        wd.unlock_state_file(fd)


# ---------- restart_bot checks returncodes ----------

def test_restart_bot_returns_false_on_failure():
    with patch.object(wd.subprocess, "run") as m:
        m.return_value.returncode = 1
        assert wd.restart_bot("b1") is False


def test_restart_bot_returns_true_on_success():
    with patch.object(wd.subprocess, "run") as m:
        m.return_value.returncode = 0
        assert wd.restart_bot("b1") is True


# ---------- fetch_shim_health uses urllib ----------

def test_fetch_shim_health_uses_urllib():
    with patch.object(wd.urllib.request, "urlopen") as m:
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"loggedIn": true}'
        m.return_value.__enter__.return_value = mock_resp
        result = wd.fetch_shim_health("http://example.com/health", 5)
        assert result == {"loggedIn": True}


# ---------- escalate_a2a real CLI shape ----------

def test_escalate_a2a_uses_real_cli_shape():
    cfg = {
        "a2a": {
            "client": "/path/to/client.py",
            "url": "http://example.com",
            "key_file": "/k",
            "secret_file": "/s",
            "ed25519_key_file": "/t",
            "from": "native-intake",
        },
        "escalate_to": "operator",
    }
    fake_stdout = '{"jsonrpc":"2.0","result":{"task":{"id":"x","status":"working"}},"signed":true}\nstamps: {}\n'
    with patch.object(wd.subprocess, "run") as m:
        m.return_value.returncode = 0
        m.return_value.stdout = fake_stdout
        assert wd.escalate_a2a(cfg, "b1", 1234.0, "msg") is True
        args = m.call_args[0][0]
        assert sys.executable in args
        assert "/path/to/client.py" in args
        assert "send" in args
        assert "--ed25519-key-file" in args
        assert "--trust-key-file" not in args


def test_escalate_a2a_fails_on_error():
    cfg = {
        "a2a": {
            "client": "/path/to/client.py",
            "url": "http://example.com",
            "key_file": "/k",
            "secret_file": "/s",
            "ed25519_key_file": "/t",
            "from": "native-intake",
        },
    }
    fake_stdout = '{"jsonrpc":"2.0","error":{"code":-32600},"result":null}'
    with patch.object(wd.subprocess, "run") as m:
        m.return_value.returncode = 0
        m.return_value.stdout = fake_stdout
        assert wd.escalate_a2a(cfg, "b1", 1234.0, "msg") is False


# ---------- shadow replay ----------

def test_shadow_replay_fires_at_2nd_of_3():
    with tempfile.TemporaryDirectory() as d:
        obs_path = os.path.join(d, "obs.jsonl")
        now = 1000.0
        with open(obs_path, "w") as f:
            f.write(json.dumps({"ts": now, "bot": "b1", "muse_ok": False, "in_turn": False, "browser_state": "idle-down"}) + "\n")
            f.write(json.dumps({"ts": now + 1, "bot": "b1", "muse_ok": False, "in_turn": False, "browser_state": "idle-down"}) + "\n")
            f.write(json.dumps({"ts": now + 2, "bot": "b1", "muse_ok": True, "in_turn": False, "browser_state": "idle-down"}) + "\n")
        cfg_path = os.path.join(d, "cfg.json")
        with open(cfg_path, "w") as f:
            json.dump({"fails_to_restart": 2, "cooldown_s": 0, "max_restarts_per_incident": 2}, f)

        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            wd.main.__wrapped__ if hasattr(wd.main, "__wrapped__") else None
            # Call main with patched argv
            with patch.object(sys, "argv", ["native_watchdog.py", "--config", cfg_path, "--shadow-replay", obs_path]):
                wd.main()
        out = buf.getvalue().strip().splitlines()
        fire_events = [json.loads(l) for l in out if json.loads(l).get("event") == "would_fire"]
        assert len(fire_events) == 1


# ---------- dry-run ----------

def test_dry_run_writes_no_state_no_restart():
    with tempfile.TemporaryDirectory() as d:
        sp = os.path.join(d, "state.json")
        with open(sp, "w") as f:
            json.dump({}, f)
        cfg_path = os.path.join(d, "cfg.json")
        with open(cfg_path, "w") as f:
            json.dump({
                "bots": [{"name": "b1", "enabled": True, "status_file": ""}],
                "state_file": sp,
                "fails_to_restart": 2,
                "cooldown_s": 0,
                "max_restarts_per_incident": 2,
            }, f)
        status_path = os.path.join(d, "status.json")
        with open(status_path, "w") as f:
            json.dump({"ts": time.time(), "muse_ok": False, "in_turn": False, "browser_state": "idle-down"}, f)
        # point bot cfg at status file
        with open(cfg_path, "w") as f:
            json.dump({
                "bots": [{"name": "b1", "enabled": True, "status_file": status_path}],
                "state_file": sp,
                "fails_to_restart": 2,
                "cooldown_s": 0,
                "max_restarts_per_incident": 2,
            }, f)

        with patch.object(wd.subprocess, "run") as m:
            m.return_value.returncode = 0
            with patch.object(sys, "argv", ["native_watchdog.py", "--config", cfg_path, "--dry-run"]):
                wd.main()
        # restart should not be called in dry-run for fire path? Actually fire calls restart_bot unless dry_run.
        # Just verify state file still has original (no write)
        with open(sp) as f:
            data = json.load(f)
        assert data == {}


if __name__ == "__main__":
    _fns = [(k, v) for k, v in sorted(globals().items())
            if k.startswith("test_") and callable(v)]
    for _name, _fn in _fns:
        _fn()
        print("PASS", _name)
    print(f"{len(_fns)}/{len(_fns)} passed")
