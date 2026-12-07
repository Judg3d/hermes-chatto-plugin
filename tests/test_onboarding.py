import importlib.util
import sys
import types
from pathlib import Path

import pytest

KEY = "sk-secret-key-123"


@pytest.fixture
def wizard(adapter_module, monkeypatch):
    """Loads onboarding.py in the test package; returns (run, state)."""
    from chatto_plugin_test import bridge

    spec = importlib.util.spec_from_file_location(
        "chatto_plugin_test.onboarding",
        Path(__file__).resolve().parents[1] / "onboarding.py",
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)

    saved, answers = {}, []
    state = {
        "built": True,
        "fail": False,
        "login": "bot",
        "declined": False,
        "env": {},
        "removed": [],
        "checked": 0,
    }

    class FakeBridge:
        async def start(self, url, api_key, *, realtime=True):
            assert realtime is False
            state["checked"] += 1
            if state["fail"]:
                raise bridge.BridgeError("UNAUTHENTICATED")
            return {"viewer": {"login": state["login"]}}

        async def close(self):
            pass

    out = types.ModuleType("hermes_cli.cli_output")
    out.prompt = lambda question, default=None, password=False: answers.pop(0)
    out.prompt_yes_no = lambda question, default=True: answers.pop(0)
    for name in ("header", "info", "success", "warning"):
        setattr(out, f"print_{name}", lambda text: print(text))
    cfg = types.ModuleType("hermes_cli.config")
    cfg.get_env_value = lambda key: state["env"].get(key)
    cfg.remove_env_value = lambda key: state["removed"].append(key)
    cfg.save_env_value = lambda key, value: saved.__setitem__(key, value)
    gate = types.ModuleType("hermes_cli.setup_platforms")
    gate.declines_reconfigure = lambda *args: state["declined"]
    for mod in (types.ModuleType("hermes_cli"), out, cfg, gate):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(adapter_module, "check_requirements", lambda: state["built"])
    monkeypatch.setattr(bridge, "SDKBridge", FakeBridge)

    def run(*queued):
        answers[:] = queued
        module.interactive_setup()
        assert not answers, "unused answers"
        return saved

    return run, state


def test_happy_path(wizard, capsys):
    run, _ = wizard
    saved = run(" https://chat.example.com/ ", KEY, " u1, ,u2 ", " r1 ")
    assert saved == {
        "CHATTO_URL": "https://chat.example.com",
        "CHATTO_API_KEY": KEY,
        "CHATTO_ALLOWED_USERS": "u1,u2",
        "CHATTO_HOME_CHANNEL": "r1",
    }
    out = capsys.readouterr().out
    assert 'bot "bot"' in out
    assert KEY not in out


def test_declined_reconfigure_saves_nothing(wizard):
    run, state = wizard
    state["declined"] = True
    assert run() == {}


@pytest.mark.parametrize("url", ["", "chat.example.com"])
def test_bad_url_saves_nothing(wizard, url):
    run, _ = wizard
    assert run(url) == {}


@pytest.mark.parametrize(("save_anyway", "expected"), [(False, False), (True, True)])
def test_failed_check(wizard, capsys, save_anyway, expected):
    run, state = wizard
    state["fail"] = True
    saved = run("https://c.example", KEY, save_anyway, *([""] * 3 if expected else []))
    assert ("CHATTO_API_KEY" in saved) is expected
    assert KEY not in capsys.readouterr().out


def test_helper_not_built_skips_check(wizard, capsys):
    run, state = wizard
    state["built"] = False
    state["fail"] = True  # would raise if the check ran
    saved = run("https://c.example", KEY, "", False, "")
    assert saved["CHATTO_API_KEY"] == KEY
    assert "npm ci" in capsys.readouterr().out


def test_allow_all(wizard):
    run, _ = wizard
    saved = run("https://c.example", KEY, "", True, "")
    assert saved["CHATTO_ALLOW_ALL_USERS"] == "true"
    assert "CHATTO_ALLOWED_USERS" not in saved


def test_saved_allowlist_union(wizard, capsys):
    run, state = wizard
    state["env"]["CHATTO_ALLOWED_USERS"] = "u1,u2"
    saved = run("https://c.example", KEY, " u2, u3 ,u3", "")
    assert saved["CHATTO_ALLOWED_USERS"] == "u1,u2,u3"
    assert "Already allowed: u1, u2" in capsys.readouterr().out


def test_saved_allowlist_empty_answer_keeps_it(wizard, capsys):
    run, state = wizard
    state["env"]["CHATTO_ALLOWED_USERS"] = "u1"
    saved = run("https://c.example", KEY, "", "")
    assert saved["CHATTO_ALLOWED_USERS"] == "u1"
    assert "ignore everyone" not in capsys.readouterr().out


def test_no_allowlist_no_clears_saved_allow_all(wizard, capsys):
    run, state = wizard
    saved = run("https://c.example", KEY, "", False, "")
    assert state["removed"] == ["CHATTO_ALLOW_ALL_USERS"]
    assert "CHATTO_ALLOW_ALL_USERS" not in saved
    assert "ignore everyone" in capsys.readouterr().out


def test_gateway_allow_all_warns(wizard, capsys):
    run, state = wizard
    state["env"]["GATEWAY_ALLOW_ALL_USERS"] = "true"
    run("https://c.example", KEY, "", False, "")
    out = capsys.readouterr().out
    assert "GATEWAY_ALLOW_ALL_USERS" in out
    assert "ignore everyone" not in out


@pytest.mark.parametrize("url", ["http://h\\@127.0.0.1", "http://[::1", "http://a b"])
def test_unsafe_url_saves_nothing(wizard, capsys, url):
    run, state = wizard
    assert run(url) == {}
    assert state["checked"] == 0
    assert "nothing was saved" in capsys.readouterr().out


def test_plain_http_declined_saves_nothing(wizard, capsys):
    run, state = wizard
    assert run("http://chat.example.com", KEY, False) == {}
    assert state["checked"] == 0
    out = capsys.readouterr().out
    assert "plain http" in out
    assert KEY not in out


@pytest.mark.parametrize(
    "url", ["http://localhost:4000", "http://127.0.0.1", "https://chat.example.com"]
)
def test_no_http_warning(wizard, capsys, url):
    run, state = wizard
    run(url, KEY, "u1", "")
    assert state["checked"] == 1
    out = capsys.readouterr().out
    assert "plain http" not in out
    assert KEY not in out
