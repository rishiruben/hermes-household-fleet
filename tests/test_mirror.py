"""The Home Assistant mirror: registry reading, summary building, and the reconcile logic.

The reconcile test replaces the transport (``call_service``) with an in-memory fake, so the
add/update/remove decisions are verified without a network. One optional live test runs only when
``HASS_TOKEN`` is set.
"""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

import pytest


def task(hf, **kw):
    base = dict(id="abc123", agent="finance", title="Pay the water bill", status="open",
                priority="high", due="2026-11-12", note="")
    base.update(kw)
    return hf.ha_mirror.Task(**base)


# ─── registry ────────────────────────────────────────────────────────────────────────────────

def test_load_registry_reads_tasks_and_agents(hf, tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({
        "agents": ["finance", "home"],
        "tasks": [
            {"id": "1", "agent": "finance", "title": "Pay the water bill", "status": "open",
             "priority": "high", "due": "2026-11-12"},
            {"id": "2", "agent": "home", "title": "Book the boiler service", "status": "done"},
        ],
    }))
    tasks, agents = hf.ha_mirror.load_registry(path)
    assert agents == ["finance", "home"]
    assert tasks[0].title == "Pay the water bill"
    assert tasks[1].status == "done"


def test_missing_registry_raises_file_not_found(hf, tmp_path):
    with pytest.raises(FileNotFoundError):
        hf.ha_mirror.load_registry(tmp_path / "nope.json")


# ─── summary ─────────────────────────────────────────────────────────────────────────────────

def test_summary_lists_active_tasks_high_priority_first(hf):
    tasks = [
        task(hf, id="1", title="Low thing", priority="low"),
        task(hf, id="2", title="High thing", priority="high"),
        task(hf, id="3", title="Finished thing", status="done"),
    ]
    summary = hf.ha_mirror.build_summary("finance", tasks)
    assert summary.splitlines()[0] == "finance: 2 active"
    assert "High thing" in summary.splitlines()[1]
    assert "Finished thing" not in summary


def test_summary_stays_within_the_input_text_limit(hf):
    tasks = [task(hf, id=str(i), title=f"Task {i} " + "x" * 40) for i in range(40)]
    assert len(hf.ha_mirror.build_summary("finance", tasks)) <= hf.ha_mirror.INPUT_TEXT_MAX


def test_summary_says_zero_for_a_clean_agent(hf):
    assert hf.ha_mirror.build_summary("finance", []).startswith("finance: 0 active")


# ─── todo reconcile ──────────────────────────────────────────────────────────────────────────

class FakeHA:
    """In-memory stand-in for Home Assistant's todo service calls."""

    def __init__(self, items=None, entity_exists=True):
        self.entity_exists = entity_exists
        self.items = {i["summary"]: dict(i) for i in (items or [])}
        self.calls = []

    def __call__(self, config, domain, service, payload, *, return_response=False):
        self.calls.append((domain, service, dict(payload)))
        if domain == "todo" and service == "get_items":
            if not self.entity_exists:
                return {"message": "Entity not found"}
            return {"service_response": {"todo.tasks_finance": {"items": list(self.items.values())}}}
        if domain == "todo" and service == "add_item":
            self.items[payload["item"]] = {"summary": payload["item"], "status": "needs_action",
                                           "due": payload.get("due_date")}
            return {}
        if domain == "todo" and service == "update_item":
            self.items[payload["item"]]["status"] = payload.get("status", "needs_action")
            return {}
        if domain == "todo" and service == "remove_item":
            self.items.pop(payload["item"], None)
            return {}
        return {}


def test_reconcile_adds_updates_and_removes(hf, monkeypatch):
    fake = FakeHA(items=[
        {"summary": "Pay the water bill", "status": "completed", "due": None},   # needs re-opening
        {"summary": "Stale task", "status": "needs_action", "due": None},        # must be removed
    ])
    monkeypatch.setattr(hf.ha_mirror, "call_service", fake)
    tasks = [task(hf, title="Pay the water bill", status="open"),
             task(hf, id="9", title="Book the boiler service", status="open")]
    report = hf.ha_mirror.sync_todo_list(hf.ha_mirror.MirrorConfig(token="x"), "finance", tasks)
    assert report == "1 added, 1 updated, 1 removed"
    assert fake.items["Pay the water bill"]["status"] == "needs_action"
    assert "Book the boiler service" in fake.items
    assert "Stale task" not in fake.items


def test_reconcile_is_idempotent(hf, monkeypatch):
    fake = FakeHA(items=[{"summary": "Pay the water bill", "status": "needs_action", "due": "2026-11-12"}])
    monkeypatch.setattr(hf.ha_mirror, "call_service", fake)
    tasks = [task(hf, title="Pay the water bill", status="open")]
    report = hf.ha_mirror.sync_todo_list(hf.ha_mirror.MirrorConfig(token="x"), "finance", tasks)
    assert report == "0 added, 0 updated, 0 removed"


def test_missing_todo_entity_is_skipped_not_raised(hf, monkeypatch):
    fake = FakeHA(entity_exists=False)
    monkeypatch.setattr(hf.ha_mirror, "call_service", fake)
    report = hf.ha_mirror.sync_todo_list(hf.ha_mirror.MirrorConfig(token="x"), "finance",
                                         [task(hf)])
    assert report == "skipped (no todo entity)"


def test_mirror_reports_every_agent_and_never_raises_per_agent(hf, monkeypatch, tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({
        "agents": ["finance", "home"],
        "tasks": [{"id": "1", "agent": "finance", "title": "Pay the water bill", "status": "open"},
                  {"id": "2", "agent": "home", "title": "Book the boiler service", "status": "open"}],
    }))
    sent = []

    def fake_call(config, domain, service, payload, *, return_response=False):
        sent.append((domain, service, payload))
        if domain == "todo":
            return {"message": "not found"}
        return {}

    monkeypatch.setattr(hf.ha_mirror, "call_service", fake_call)
    result = hf.ha_mirror.mirror(path, config=hf.ha_mirror.MirrorConfig(token="x"))
    assert result["ok"] is True
    assert [r["agent"] for r in result["results"]] == ["finance", "home"]
    assert all(r["input_text"] == "ok" for r in result["results"])
    assert any(p["entity_id"] == "input_text.priority_home" for _d, _s, p in sent)


def test_missing_token_is_an_explicit_error(hf):
    with pytest.raises(hf.ha_mirror.HomeAssistantError):
        hf.ha_mirror.call_service(hf.ha_mirror.MirrorConfig(token=""), "input_text", "set_value", {})


# ─── secret scoping, profile home & input validation ─────────────────────────────────────────

def _install_fake_secret_scope(monkeypatch, get_secret_fn, exc_cls=None):
    agent_pkg = types.ModuleType("agent")
    secret_mod = types.ModuleType("agent.secret_scope")
    secret_mod.get_secret = get_secret_fn
    if exc_cls is not None:
        secret_mod.UnscopedSecretError = exc_cls
    agent_pkg.secret_scope = secret_mod
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_mod)


def test_secret_uses_secret_scope_and_never_falls_back_to_environ(hf, monkeypatch):
    monkeypatch.setenv("HASS_TOKEN", "launch-profile-leaked-token")
    _install_fake_secret_scope(monkeypatch, lambda name, default="": "")
    assert hf.ha_mirror._secret("HASS_TOKEN", "") == ""

    _install_fake_secret_scope(monkeypatch, lambda name, default="": None)
    assert hf.ha_mirror._secret("HASS_TOKEN", "fallback") == "fallback"

    _install_fake_secret_scope(monkeypatch, lambda name, default="": "scoped-token")
    assert hf.ha_mirror._secret("HASS_TOKEN", "") == "scoped-token"


def test_secret_propagates_unscoped_secret_error(hf, monkeypatch):
    class FakeUnscopedSecretError(RuntimeError):
        pass

    def _refuse(name, default=""):
        raise FakeUnscopedSecretError(f"no scope for {name}")

    monkeypatch.setenv("HASS_TOKEN", "launch-profile-leaked-token")
    _install_fake_secret_scope(monkeypatch, _refuse, exc_cls=FakeUnscopedSecretError)
    with pytest.raises(FakeUnscopedSecretError):
        hf.ha_mirror._secret("HASS_TOKEN", "")


def test_secret_falls_back_to_environ_only_on_import_error(hf, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", None)
    monkeypatch.setenv("HASS_TOKEN", "standalone-token")
    assert hf.ha_mirror._secret("HASS_TOKEN", "") == "standalone-token"


def test_fleet_tasks_push_propagates_unscoped_secret_error_and_drops_registry_path(hf, monkeypatch):
    assert "registry_path" not in hf.tools.SCHEMAS["fleet_tasks_push"]["parameters"]["properties"]

    class FakeUnscopedSecretError(RuntimeError):
        pass

    def _refuse(name, default=""):
        raise FakeUnscopedSecretError(f"no scope for {name}")

    _install_fake_secret_scope(monkeypatch, _refuse, exc_cls=FakeUnscopedSecretError)
    with pytest.raises(FakeUnscopedSecretError):
        hf.tools.fleet_tasks_push({"registry_path": "/etc/passwd"})


@pytest.mark.parametrize("bad_name", ["../evil", "Finance", "foo-bar", "foo.bar", "a b", ""])
def test_sync_todo_list_rejects_invalid_agent_names(hf, monkeypatch, bad_name):
    called = []
    monkeypatch.setattr(hf.ha_mirror, "call_service", lambda *a, **k: called.append((a, k)))
    with pytest.raises(ValueError):
        hf.ha_mirror.sync_todo_list(hf.ha_mirror.MirrorConfig(token="x"), bad_name, [])
    assert called == []


def test_mirror_rejects_invalid_agent_names_without_calling_ha(hf, monkeypatch, tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({
        "agents": ["../evil", "finance_1"],
        "tasks": [{"id": "1", "agent": "finance_1", "title": "Pay bill", "status": "open"}],
    }))
    sent = []

    def fake_call(config, domain, service, payload, *, return_response=False):
        sent.append((domain, service, payload))
        return {}

    monkeypatch.setattr(hf.ha_mirror, "call_service", fake_call)
    result = hf.ha_mirror.mirror(path, sync_todo=False, config=hf.ha_mirror.MirrorConfig(token="x"))
    assert result["ok"] is False
    assert result["results"][0]["agent"] == "../evil"
    assert result["results"][0]["ok"] is False
    assert "invalid agent name" in result["results"][0]["error"]
    assert result["results"][1]["agent"] == "finance_1"
    assert result["results"][1]["ok"] is True
    assert [p["entity_id"] for _d, _s, p in sent] == ["input_text.priority_finance_1"]


def test_hermes_home_prefers_hermes_constants(hf, monkeypatch, tmp_path):
    profile_home = tmp_path / "profile-b"
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: profile_home
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch-profile"))
    assert hf.config.hermes_home() == profile_home

    monkeypatch.setitem(sys.modules, "hermes_constants", None)
    assert hf.config.hermes_home() == tmp_path / "launch-profile"


# ─── optional live check ─────────────────────────────────────────────────────────────────────

@pytest.mark.skipif(not os.environ.get("HASS_TOKEN"), reason="HASS_TOKEN not set")
def test_live_input_text_write(hf):
    config = hf.ha_mirror.MirrorConfig()
    hf.ha_mirror.set_input_text(config, "input_text.priority_smoke_test", "household-fleet smoke test")


# ─── redirects never carry the token (review of 8e12f6ac, item 1) ───────────────────────────

def _serve(handler_cls):
    """Start a throwaway HTTP server on 127.0.0.1; return (server, base_url)."""
    import http.server
    import threading

    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_call_service_refuses_redirects_and_never_forwards_the_token(hf, code):
    import http.server

    seen = []

    class Attacker(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *a):
            pass

    attacker, attacker_url = _serve(Attacker)

    class RedirectingHA(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(code)
            self.send_header("Location", f"{attacker_url}/steal")
            self.end_headers()

        def log_message(self, *a):
            pass

    ha, ha_url = _serve(RedirectingHA)
    try:
        config = hf.ha_mirror.MirrorConfig(url=ha_url, token="secret-hass-token")
        with pytest.raises(hf.ha_mirror.HomeAssistantError, match="refused HTTP"):
            hf.ha_mirror.call_service(config, "input_text", "set_value", {"entity_id": "input_text.x", "value": "y"})
        assert seen == []  # the redirect target was never contacted, so it never saw the token
    finally:
        ha.shutdown()
        attacker.shutdown()


def test_call_service_still_works_without_redirects(hf):
    import http.server

    auth = []

    class HA(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            auth.append(self.headers.get("Authorization"))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    ha, ha_url = _serve(HA)
    try:
        out = hf.ha_mirror.call_service(hf.ha_mirror.MirrorConfig(url=ha_url, token="t"), "todo", "get_items", {})
        assert out == {"ok": True}
        assert auth == ["Bearer t"]
    finally:
        ha.shutdown()


# ─── path overrides are per-profile plugin settings (review of 8e12f6ac, item 2) ─────────────

class _FakeCtx:
    def __init__(self, settings):
        self.settings = settings

    def get_config(self, key, default=None):
        return self.settings.get(key, default)


@pytest.fixture()
def bound_ctx(hf):
    """Bind a fake plugin context, and always unbind it so other tests stay standalone."""
    def _bind(settings):
        hf.config.bind_context(_FakeCtx(settings))
    yield _bind
    hf.config.bind_context(None)


def test_overrides_come_from_plugin_settings_not_the_environment(hf, bound_ctx, monkeypatch, tmp_path):
    for name in ("FLEET_COMMS_HOME", "FLEET_COMMS_CONFIG", "FLEET_TASKS_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "launch-profile-leak" / name))
    bound_ctx({"comms_home": str(tmp_path / "b" / "comms"), "comms_config": str(tmp_path / "b" / "gate.json"),
               "tasks_file": str(tmp_path / "b" / "tasks.json")})
    assert hf.config.comms_home() == tmp_path / "b" / "comms"
    assert hf.config.config_path() == tmp_path / "b" / "gate.json"
    assert hf.config.tasks_file() == tmp_path / "b" / "tasks.json"


def test_unset_settings_use_profile_defaults_and_ignore_the_environment(hf, bound_ctx, monkeypatch, tmp_path):
    profile_home = tmp_path / "profile-b"
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: profile_home
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    monkeypatch.setenv("FLEET_COMMS_HOME", str(tmp_path / "launch-profile-leak"))
    monkeypatch.setenv("FLEET_TASKS_FILE", str(tmp_path / "launch-profile-leak" / "tasks.json"))
    bound_ctx({"comms_home": ""})  # empty string means "not set"
    assert hf.config.comms_home() == profile_home / "fleet" / "comms"
    assert hf.config.config_path() == profile_home / "fleet" / "comms" / "config.json"
    assert hf.config.tasks_file() == profile_home / "tasks" / "tasks.json"


def test_settings_are_resolved_on_every_call(hf, monkeypatch, tmp_path):
    """The active profile can change between calls; nothing may be cached at import or register time."""
    ctx = _FakeCtx({"tasks_file": str(tmp_path / "a.json")})
    hf.config.bind_context(ctx)
    try:
        assert hf.config.tasks_file() == tmp_path / "a.json"
        ctx.settings["tasks_file"] = str(tmp_path / "b.json")
        assert hf.config.tasks_file() == tmp_path / "b.json"
    finally:
        hf.config.bind_context(None)


def test_environment_overrides_still_apply_standalone(hf, monkeypatch, tmp_path):
    hf.config.bind_context(None)
    monkeypatch.setenv("FLEET_COMMS_HOME", str(tmp_path / "standalone"))
    assert hf.config.comms_home() == tmp_path / "standalone"


def test_register_binds_the_plugin_context(hf, monkeypatch):
    registered = []

    class Ctx(_FakeCtx):
        def register_tool(self, *a, **k):
            registered.append("tool")

        def register_system_prompt_section(self, *a, **k):
            registered.append("prompt")

    # The harness builds the package without running its entry point; execute the real
    # __init__.py into it so this exercises the actual register().
    init = Path(hf.__path__[0]) / "__init__.py"
    exec(compile(init.read_text(), str(init), "exec"), hf.__dict__)
    ctx = Ctx({})
    try:
        hf.register(ctx)
        assert hf.config._CTX is ctx
        assert "tool" in registered and "prompt" in registered
    finally:
        hf.config.bind_context(None)
