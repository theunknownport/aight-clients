"""`aight-collect --install-service`: keep the Workspace current in the background.

One command installs a job for this machine's scheduler that runs the
collectors every few minutes and at login:

    macOS    a LaunchAgent in ~/Library/LaunchAgents
    Linux    a systemd user timer, or a crontab line where systemd is missing
    Windows  a Task Scheduler task

Each run is a plain resume of `aight-collect --all-projects` (plus Codex and
Gemini CLI when their folders exist), so it only ever sends calls newer than
the last push. The key lives in ~/.aight/collect.env, readable by you alone;
the job definition holds no secret, only the command to run.

The first run happens during the install. With no resume marker a plain run
sends just the last day, so `--since` sets where that first run starts: the
Workspace's setup passes 30 days back (what Claude Code keeps), and /bill passes
the newest call it already imported, so nothing is sent twice.
"""
import os
import platform
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

LABEL = "studio.aight.collector"
DEFAULT_INTERVAL_MINUTES = 10


def env_path() -> Path:
    return Path.home() / ".aight" / "collect.env"


def log_path() -> Path:
    return Path.home() / ".aight" / "collector.log"


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _systemd_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


# --- what a run does ---------------------------------------------------------

def _load_env() -> None:
    """Read ~/.aight/collect.env into the environment; anything already set wins."""
    try:
        lines = env_path().read_text().splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())


def _collectors(titles: bool) -> list[tuple[str, object, list[str]]]:
    """(name, main, argv) for every agent whose record exists on this machine."""
    from . import (  # here, not at the top: claude_code imports this module
        claude_code,
        codex,
        gemini,
    )

    out = [("claude-code", claude_code.main, ["--all-projects", *(["--titles"] if titles else [])])]
    for name, module in (("codex", codex), ("gemini", gemini)):
        config = module._config()
        root = (config.all_projects_root or config.default_root)()
        if root is not None and Path(root).exists():
            out.append((name, module.main, ["--all-projects"] if config.all_projects_root else []))
    return out


def run_once(since: str | None = None) -> int:
    """One collection pass, as the scheduler runs it. A failing collector is
    logged and skipped so it cannot cost the others their run."""
    _load_env()
    titles = os.environ.get("AIGHT_TITLES") == "1"
    worst = 0
    for name, main, argv in _collectors(titles):
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {name}", flush=True)
        try:
            code = main([*argv, *(["--since", since] if since else [])])
        except SystemExit as e:  # argparse and the collectors' own refusals
            code = e.code if isinstance(e.code, int) else 1
        except Exception as e:  # noqa: BLE001 - one broken agent must not stop the rest
            print(f"{name} failed: {e}", file=sys.stderr, flush=True)
            code = 1
        worst = max(worst, code or 0)
    return worst


# --- installing --------------------------------------------------------------

def _command() -> list[str]:
    """How the scheduler starts a run: this Python, this package."""
    return [sys.executable, "-m", "aight.collect.service", "run"]


def _is_temporary_install() -> bool:
    """uvx and pipx-run live in a cache the job could outlive."""
    exe = str(Path(sys.executable).resolve())
    return any(part in exe for part in ("/.cache/uv/", "\\uv\\cache\\", "/archive-v0/", "/pipx/.cache/"))


def _write_env(api_key: str, titles: bool) -> None:
    path = env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"AIGHT_API_KEY={api_key}"]
    if os.environ.get("AIGHT_INGEST_URL"):
        lines.append(f"AIGHT_INGEST_URL={os.environ['AIGHT_INGEST_URL']}")
    if titles:
        lines.append("AIGHT_TITLES=1")
    # Created 600 from the start, not chmod-ed after, so the key is never readable by others.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)


def _plist(interval_minutes: int) -> str:
    args = "".join(f"\n    <string>{a}</string>" for a in _command())
    log = log_path()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>{args}
  </array>
  <key>StartInterval</key>
  <integer>{interval_minutes * 60}</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>{log}</string>
  <key>StandardErrorPath</key>
  <string>{log}</string>
</dict>
</plist>
"""


def _install_macos(interval: int) -> str:
    path = _plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
    path.write_text(_plist(interval))
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True, capture_output=True)
    return f"a LaunchAgent ({path})"


def _install_linux(interval: int) -> str:
    command = " ".join(shlex.quote(a) for a in _command())
    if shutil.which("systemctl"):
        unit_dir = _systemd_dir()
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / "aight-collector.service").write_text(
            f"[Unit]\nDescription=AIght collector\n\n[Service]\nType=oneshot\nExecStart={command}\n"
            f"StandardOutput=append:{log_path()}\nStandardError=append:{log_path()}\n")
        (unit_dir / "aight-collector.timer").write_text(
            f"[Unit]\nDescription=Run the AIght collector every {interval} minutes\n\n"
            f"[Timer]\nOnBootSec=2min\nOnUnitActiveSec={interval}min\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n")
        ok = subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False).returncode == 0
        ok = ok and subprocess.run(["systemctl", "--user", "enable", "--now", "aight-collector.timer"],
                                   capture_output=True, check=False).returncode == 0
        if ok:
            return "a systemd user timer (aight-collector.timer)"
    line = f"*/{interval} * * * * {command} >> {shlex.quote(str(log_path()))} 2>&1 # {LABEL}"
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    kept = [x for x in (current.stdout if current.returncode == 0 else "").splitlines() if LABEL not in x]
    subprocess.run(["crontab", "-"], input="\n".join([*kept, line]) + "\n", text=True, check=True)
    return "a crontab entry"


def _install_windows(interval: int) -> str:
    command = subprocess.list2cmdline(_command())
    subprocess.run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(interval),
                    "/TN", "AIght collector", "/TR", command], check=True, capture_output=True)
    return "a Task Scheduler task (AIght collector)"


def install(interval: int, since: str | None, titles: bool) -> int:
    api_key = os.environ.get("AIGHT_API_KEY")
    if not api_key:
        print("Set AIGHT_API_KEY first: AIGHT_API_KEY=aight_... aight-collect --install-service\n"
              "Your key is in Project settings in the AIght Workspace.", file=sys.stderr)
        return 2
    if _is_temporary_install():
        print("This aight runs from a temporary cache (uvx), which the background job would outlive.\n"
              "Install it for good first, then run this again:\n"
              "  pip install -U aight        or        uv tool install aight", file=sys.stderr)
        return 2
    interval = max(1, int(interval))
    _write_env(api_key, titles)
    # First run now, in the foreground, so a bad key shows up here and not in a log.
    print("Sending your sessions now…" + (f" (from {since})" if since else ""))
    code = run_once(since)
    if code:
        print("The first run failed; nothing was installed. Fix the error above and run this again.", file=sys.stderr)
        return code
    system = platform.system()
    try:
        where = {"Darwin": _install_macos, "Linux": _install_linux, "Windows": _install_windows}[system](interval)
    except KeyError:
        print(f"No scheduler support for {system} yet. Run `aight-collect --all-projects --watch` instead.", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"Couldn't register the background job: {e}", file=sys.stderr)
        return 1
    print(f"Installed {where}: it sends new sessions every {interval} minutes and at login.\n"
          f"Key stored in {env_path()} (readable only by you). Log: {log_path()}\n"
          "Check it: aight-collect --service-status    Remove it: aight-collect --uninstall-service")
    return 0


def uninstall() -> int:
    system = platform.system()
    if system == "Darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False)
        _plist_path().unlink(missing_ok=True)
    elif system == "Linux":
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", "aight-collector.timer"], capture_output=True, check=False)
            for name in ("aight-collector.service", "aight-collector.timer"):
                (_systemd_dir() / name).unlink(missing_ok=True)
        current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
        if current.returncode == 0 and LABEL in current.stdout:
            kept = [x for x in current.stdout.splitlines() if LABEL not in x]
            subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, check=False)
    elif system == "Windows":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", "AIght collector"], capture_output=True, check=False)
    env_path().unlink(missing_ok=True)
    print("Background job removed, and the stored key deleted.")
    return 0


def status() -> int:
    system = platform.system()
    installed = {
        "Darwin": lambda: _plist_path().exists(),
        "Linux": lambda: (_systemd_dir() / "aight-collector.timer").exists()
        or LABEL in subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False).stdout,
        "Windows": lambda: subprocess.run(["schtasks", "/Query", "/TN", "AIght collector"],
                                          capture_output=True, check=False).returncode == 0,
    }.get(system, lambda: False)()
    print(f"Background job: {'installed' if installed else 'not installed'}")
    print(f"Stored key: {'yes' if env_path().exists() else 'no'} ({env_path()})")
    try:
        last = log_path().stat().st_mtime
        print(f"Last run: {time.strftime('%Y-%m-%d %H:%M', time.localtime(last))} (log: {log_path()})")
    except OSError:
        print("Last run: never logged yet")
    return 0 if installed else 1


# --- flags on aight-collect --------------------------------------------------

def add_args(parser) -> None:
    group = parser.add_argument_group("background job (keeps the Workspace current)")
    group.add_argument("--install-service", action="store_true",
                       help="run the collectors in the background every few minutes and at login")
    group.add_argument("--uninstall-service", action="store_true", help="remove the background job and its stored key")
    group.add_argument("--service-status", action="store_true", help="show whether the background job is installed")
    group.add_argument("--every", type=int, default=DEFAULT_INTERVAL_MINUTES, metavar="MINUTES",
                       help=f"with --install-service: minutes between runs (default: {DEFAULT_INTERVAL_MINUTES})")


def run(args) -> int | None:
    """Handle a service flag and return the exit code, or None to carry on."""
    if getattr(args, "install_service", False):
        return install(args.every, args.since, getattr(args, "titles", False))
    if getattr(args, "uninstall_service", False):
        return uninstall()
    if getattr(args, "service_status", False):
        return status()
    return None


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        raise SystemExit(run_once())
    print("usage: python -m aight.collect.service run", file=sys.stderr)
    raise SystemExit(2)
