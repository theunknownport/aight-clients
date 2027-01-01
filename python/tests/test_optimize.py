import io
import json
import sys
import urllib.error

import pytest

from aight.collect import claude_code, optimize
from aight.collect.optimize import (
    FixError,
    apply_fix,
    log_fix,
    push_optimizer,
    record_sample,
    undo_fix,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(optimize.Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _transcript(home, lines, name="s1"):
    path = home / ".claude" / "projects" / "-Users-x-proj" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def _ledger(home):
    return [json.loads(x) for x in (home / ".aight" / "fixes.jsonl").read_text().splitlines()]


@pytest.fixture
def project(home):
    proj = home / "proj"
    proj.mkdir()
    _write_json(home / ".claude.json", {
        "mcpServers": {},
        "projects": {str(proj.resolve()): {"mcpServers": {"stripe": {"type": "http"}}}, "/other": {}},
    })
    return proj


def test_mcp_off_connector_then_undo_restores(home, project):
    _transcript(home, [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__claude_ai_Notion__search"}]}}])
    before = json.loads((home / ".claude.json").read_text())
    event = apply_fix("mcp-off:Notion", project=str(project))
    config = json.loads((home / ".claude.json").read_text())
    assert config["projects"][str(project.resolve())]["disabledMcpServers"] == ["claude.ai Notion"]
    assert event["detail"] == {"server": "claude.ai Notion", "projects": [str(project.resolve())]}
    undo_fix("mcp-off:Notion")
    after = json.loads((home / ".claude.json").read_text())
    after["projects"][str(project.resolve())].pop("disabledMcpServers")
    assert after == before
    assert [e["action"] for e in _ledger(home)] == ["apply", "undo"]
    assert list((home / ".aight" / "backups").iterdir())


def test_mcp_off_config_server_and_all_projects(home, project):
    apply_fix("mcp-off:stripe", all_projects=True)
    projects = json.loads((home / ".claude.json").read_text())["projects"]
    assert all(p["disabledMcpServers"] == ["stripe"] for p in projects.values())
    undo_fix("mcp-off:stripe")
    projects = json.loads((home / ".claude.json").read_text())["projects"]
    assert all(p.get("disabledMcpServers") == [] for p in projects.values())


def test_mcp_off_refuses_plugin_server(home, project):
    _transcript(home, [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__plugin_design_figma__get"}]}}])
    with pytest.raises(FixError, match="plugin-off:design"):
        apply_fix("mcp-off:figma", project=str(project))


def test_mcp_off_unknown_project(home, project, tmp_path):
    with pytest.raises(FixError, match="no project entry"):
        apply_fix("mcp-off:stripe", project=str(tmp_path / "nowhere"))


def test_plugin_off_and_undo(home):
    _write_json(home / ".claude" / "settings.json", {"enabledPlugins": {"superpowers@claude-plugins-official": True}})
    apply_fix("plugin-off:superpowers")
    assert json.loads((home / ".claude" / "settings.json").read_text())["enabledPlugins"] == {"superpowers@claude-plugins-official": False}
    undo_fix("plugin-off:superpowers")
    assert json.loads((home / ".claude" / "settings.json").read_text())["enabledPlugins"] == {"superpowers@claude-plugins-official": True}


def test_skills_unused_skips_used_namespaced_and_overridden(home):
    _write_json(home / ".claude" / "settings.json", {"skillOverrides": {"keep": "off"}})
    _transcript(home, [
        {"type": "attachment", "attachment": {"type": "skill_listing", "names": ["a", "b", "ns:c", "keep", "slash"]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "a"}}]}},
        {"type": "user", "message": {"content": "<command-name>/slash</command-name>"}},
    ])
    event = apply_fix("skills-unused")
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["skillOverrides"] == {"keep": "off", "b": "name-only"}
    assert event["detail"] == {"prev": {"b": None}}
    undo_fix("skills-unused")
    assert json.loads((home / ".claude" / "settings.json").read_text())["skillOverrides"] == {"keep": "off"}


def test_model_undo_keeps_unrelated_edit(home):
    _write_json(home / ".claude" / "settings.json", {"theme": "dark"})
    apply_fix("model:sonnet")
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    settings["theme"] = "light"
    _write_json(home / ".claude" / "settings.json", settings)
    undo_fix("model:sonnet")
    assert json.loads((home / ".claude" / "settings.json").read_text()) == {"theme": "light"}


def test_undo_without_apply(home):
    with pytest.raises(FixError, match="Nothing to undo"):
        undo_fix("model:sonnet")


def test_edit_that_did_not_stick(home, monkeypatch):
    _write_json(home / ".claude" / "settings.json", {})
    monkeypatch.setattr(optimize, "_load", lambda path: {})
    with pytest.raises(FixError, match="Close Claude Code"):
        apply_fix("model:sonnet")


def test_log_fix_validates(home):
    assert log_fix("claudemd-trim")["action"] == "log"
    with pytest.raises(FixError):
        log_fix("rm -rf")


def test_main_apply_skips_collection(home, monkeypatch, capsys):
    _write_json(home / ".claude" / "settings.json", {})
    monkeypatch.setattr(claude_code.base, "collect", lambda root: pytest.fail("walked transcripts"))
    assert claude_code.main(["--apply", "model:sonnet"]) == 0
    assert "Undo with: aight-collect --undo model:sonnet" in capsys.readouterr().out
    assert claude_code.main(["--undo", "model:sonnet"]) == 0
    assert claude_code.main(["--apply", "nonsense"]) == 2


# --- meter --------------------------------------------------------------------

PAYLOAD = {"session_id": "s1", "model": {"id": "claude-opus-5-5"},
           "rate_limits": {"five_hour": {"used_percentage": 42, "resets_at": 1767100000},
                           "seven_day": {"used_percentage": 12, "resets_at": 1767500000}}}


def test_record_sample_dedupes(home):
    assert record_sample(PAYLOAD)
    assert not record_sample(PAYLOAD)
    moved = json.loads(json.dumps(PAYLOAD))
    moved["rate_limits"]["five_hour"]["used_percentage"] = 43
    assert record_sample(moved)
    lines = [json.loads(x) for x in (home / ".aight" / "limits.jsonl").read_text().splitlines()]
    assert [x[3] for x in lines] == [42, 43]
    assert lines[0][1:] == ["s1", "claude-opus-5-5", 42, 1767100000, 12, 1767500000]
    assert not record_sample({"session_id": "s1"})


def _run_meter(monkeypatch, stdin: bytes):
    out, err = io.BytesIO(), io.BytesIO()
    with monkeypatch.context() as m:
        m.setattr(sys, "stdin", type("S", (), {"buffer": io.BytesIO(stdin)})())
        m.setattr(sys, "stdout", type("S", (), {"buffer": out, "flush": lambda self: None})())
        m.setattr(sys, "stderr", type("S", (), {"buffer": err})())
        with pytest.raises(SystemExit) as done:
            optimize.meter_main()
    return out.getvalue(), done.value.code


def test_install_meter_passes_previous_statusline_through(home, monkeypatch, capsys):
    _write_json(home / ".claude" / "settings.json", {"statusLine": {"type": "command", "command": "printf 'é\\n'; cat >/dev/null; exit 3", "padding": 1}})
    optimize.install_meter()
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["statusLine"]["command"].endswith("aight-meter") and settings["statusLine"]["padding"] == 1
    assert (home / ".claude" / "commands" / "aight-optimize.md").read_text().startswith("---")
    out, code = _run_meter(monkeypatch, json.dumps(PAYLOAD).encode())
    assert (out, code) == ("é\n".encode(), 3)
    assert (home / ".aight" / "limits.jsonl").exists()
    out, code = _run_meter(monkeypatch, b"not json")
    assert (out, code) == ("é\n".encode(), 3)
    optimize.uninstall_meter()
    assert json.loads((home / ".claude" / "settings.json").read_text())["statusLine"]["command"].startswith("printf")


def test_meter_without_previous_statusline(home, monkeypatch):
    _write_json(home / ".claude" / "settings.json", {})
    optimize.install_meter()
    assert _run_meter(monkeypatch, json.dumps(PAYLOAD).encode()) == (b"", 0)


# --- push ---------------------------------------------------------------------

def test_push_sends_new_lines_and_keeps_offset_on_failure(home, monkeypatch):
    record_sample(PAYLOAD)
    log_fix("claudemd-trim")
    sent = []
    monkeypatch.setattr(optimize, "_post", lambda url, body, key, lang: sent.append((url, body)))
    push_optimizer("k", "https://api.example/api/ingest/spans", "claude-code")
    assert [u for u, _ in sent] == ["https://api.example/api/ingest/limits", "https://api.example/api/ingest/fixes"]
    sent.clear()
    push_optimizer("k", "https://api.example/api/ingest/spans", "claude-code")
    assert sent == []

    log_fix("habit:clear")

    def fail(url, body, key, lang):
        raise urllib.error.URLError("down")
    monkeypatch.setattr(optimize, "_post", fail)
    push_optimizer("k", "https://api.example/api/ingest/spans", "claude-code")
    monkeypatch.setattr(optimize, "_post", lambda url, body, key, lang: sent.append((url, body)))
    push_optimizer("k", "https://api.example/api/ingest/spans", "claude-code")
    assert [b[0]["fix"] for _, b in sent] == ["habit:clear"]


def test_a_new_key_resends_the_ledger_so_a_repointed_collector_keeps_its_fixes(home, monkeypatch):
    # Offsets used to be one per machine: after switching to another project's
    # key, every fix applied earlier stayed in the old project for good.
    log_fix("mcp-off:railway")
    sent = []
    monkeypatch.setattr(optimize, "_post", lambda url, body, key, lang: sent.append((key, url, body)))
    push_optimizer("old-key", "https://api.example/api/ingest/spans", "claude-code")
    push_optimizer("new-key", "https://api.example/api/ingest/spans", "claude-code")
    assert [(k, b[0]["fix"]) for k, u, b in sent if u.endswith("/fixes")] == [("old-key", "mcp-off:railway"), ("new-key", "mcp-off:railway")]
    sent.clear()
    push_optimizer("new-key", "https://api.example/api/ingest/spans", "claude-code")
    push_optimizer("old-key", "https://api.example/api/ingest/spans", "claude-code")
    assert sent == []
    assert "new-key" not in (home / ".aight" / "optimizer_push.json").read_text()


def test_a_connector_is_switched_off_under_its_exact_name():
    # The tool prefix drops the "&"; Claude Code matches disabledMcpServers by
    # the real name, so the rebuilt one would switch nothing off.
    real = "claude.ai Adspirer Ads & Performance Marketing Agent"
    raw = "claude_ai_Adspirer_Ads_Performance_Marketing_Agent"
    assert optimize.resolve_server("Adspirer Ads Performance Marketing Agent", {}, {raw}, {real}) == real


def test_mcp_off_all_projects_parks_a_server_set_up_for_every_project(home, project):
    # disabledMcpServers only reaches projects that exist: a server defined at
    # the top of ~/.claude.json loaded again in the next new project.
    config = json.loads((home / ".claude.json").read_text())
    config["mcpServers"] = {"railway": {"type": "stdio", "command": "npx", "args": ["railway-mcp"]}}
    _write_json(home / ".claude.json", config)
    event = apply_fix("mcp-off:railway", all_projects=True)
    after = json.loads((home / ".claude.json").read_text())
    assert "railway" not in after["mcpServers"]
    assert event["detail"]["parked"] == {"type": "stdio", "command": "npx", "args": ["railway-mcp"]}
    undo_fix("mcp-off:railway")
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == config["mcpServers"]


def test_mcp_off_in_one_project_leaves_the_shared_definition(home, project):
    config = json.loads((home / ".claude.json").read_text())
    config["mcpServers"] = {"railway": {"type": "stdio"}}
    _write_json(home / ".claude.json", config)
    apply_fix("mcp-off:railway", project=str(project))
    assert "railway" in json.loads((home / ".claude.json").read_text())["mcpServers"]
