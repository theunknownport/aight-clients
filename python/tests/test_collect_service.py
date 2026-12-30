"""aight-collect --install-service: the background job, without touching the real scheduler."""
import os
import stat

import pytest

from aight.collect import claude_code, codex, service


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AIGHT_API_KEY", raising=False)
    monkeypatch.delenv("AIGHT_TITLES", raising=False)
    return tmp_path


def test_the_key_file_is_readable_only_by_its_owner(home):
    service._write_env("aight_secret", titles=True)
    path = service.env_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "AIGHT_API_KEY=aight_secret\nAIGHT_TITLES=1\n"


def test_loading_the_env_never_overrides_what_is_set(home, monkeypatch):
    service._write_env("from_file", titles=False)
    monkeypatch.setenv("AIGHT_API_KEY", "from_shell")
    service._load_env()
    assert os.environ["AIGHT_API_KEY"] == "from_shell"


def test_codex_and_gemini_run_only_when_their_folders_exist(home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))

    def names():
        return [name for name, _, _ in service._collectors(titles=False)]

    assert names()[0] == "claude-code"
    assert "codex" not in names()
    config = codex._config()
    (config.all_projects_root or config.default_root)().mkdir(parents=True)
    assert "codex" in names()


def test_the_plist_holds_the_command_and_interval_but_no_key(home, monkeypatch):
    monkeypatch.setenv("AIGHT_API_KEY", "aight_secret")
    text = service._plist(15)
    assert "<integer>900</integer>" in text and "<true/>" in text
    assert service.LABEL in text and "aight.collect.service" in text
    assert "aight_secret" not in text


def test_install_refuses_without_a_key(home, capsys):
    assert service.install(10, None, False) == 2
    assert "AIGHT_API_KEY" in capsys.readouterr().err
    assert not service.env_path().exists()


def test_install_refuses_from_a_temporary_uvx_cache(home, monkeypatch, capsys):
    monkeypatch.setenv("AIGHT_API_KEY", "aight_k")
    monkeypatch.setattr(service.sys, "executable", "/Users/x/.cache/uv/archive-v0/abc/bin/python")
    assert service.install(10, None, False) == 2
    assert "uv tool install aight" in capsys.readouterr().err


def test_a_failing_first_run_installs_nothing(home, monkeypatch):
    monkeypatch.setenv("AIGHT_API_KEY", "aight_k")
    monkeypatch.setattr(service, "_is_temporary_install", lambda: False)
    monkeypatch.setattr(service, "run_once", lambda since=None: 1)
    called = []
    monkeypatch.setattr(service, "_install_macos", lambda interval: called.append(interval))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    assert service.install(10, None, False) == 1
    assert called == []


def test_install_runs_once_from_since_then_registers_the_job(home, monkeypatch):
    monkeypatch.setenv("AIGHT_API_KEY", "aight_k")
    monkeypatch.setattr(service, "_is_temporary_install", lambda: False)
    runs = []
    monkeypatch.setattr(service, "run_once", lambda since=None: runs.append(since) or 0)
    monkeypatch.setattr(service, "_install_macos", lambda interval: f"a LaunchAgent every {interval}")
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    assert service.install(5, "2026-11-30", False) == 0
    assert runs == ["2026-11-30"]


def test_the_flags_reach_install_through_aight_collect(home, monkeypatch):
    seen = {}
    monkeypatch.setattr(service, "install", lambda every, since, titles: seen.update(every=every, since=since, titles=titles) or 0)
    code = claude_code.main(["--install-service", "--every", "5", "--since", "2026-12-30T11:42:10Z", "--titles"])
    assert code == 0
    assert seen == {"every": 5, "since": "2026-12-30T11:42:10Z", "titles": True}
