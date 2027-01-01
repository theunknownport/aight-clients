"""One-click fixes, the fix ledger and the limit meter for Claude Code.

The Workspace's Optimize screen finds what fills your context and eats your
plan's limits; this is the half that runs on your machine. Each fix is one
precise edit to Claude Code's own settings, with a backup taken first and a
ledger line that records the previous value, so `--undo` reverses exactly
that edit even after other changes to the same file:

    mcp-off:<server>   ~/.claude.json  projects[<path>].disabledMcpServers
    plugin-off:<name>  ~/.claude/settings.json  enabledPlugins["<name>@…"] = false
    skills-unused      ~/.claude/settings.json  skillOverrides[<skill>] = "name-only"
    model:sonnet       ~/.claude/settings.json  model = "sonnet"

Those are the switches Claude Code's own /mcp, /plugin and /model write. The
meter is a statusline wrapper: Claude Code hands the statusline your plan's
real limit usage (rate_limits.five_hour / seven_day), which nothing else on
disk records. `aight-meter` logs it to ~/.aight/limits.jsonl and then runs
whatever statusline you had, passing its output through unchanged.

Paths are resolved from Path.home() at call time, never at import, so a test
(or a user with a moved HOME) gets the right files.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .. import __version__ as SDK_VERSION

FIX_RE = re.compile(r"^(mcp-off:.+|plugin-off:.+|skills-unused|model:sonnet|claudemd-trim|habit:.+)$")
SCAN_DAYS = 30
METER_EVERY_SECONDS = 600
LIMITS_PER_PUSH, FIXES_PER_PUSH = 5000, 500
MCP_RAW = re.compile(r"mcp__([A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*)__")
COMMAND_NAME = re.compile(r"<command-name>/?([^<\s]+)</command-name>")


class FixError(Exception):
    """A fix that can't be applied as asked. The message says what to do instead."""


def aight_dir() -> Path:
    return Path.home() / ".aight"


def settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def global_config_path() -> Path:
    return Path.home() / ".claude.json"


def ledger_path() -> Path:
    return aight_dir() / "fixes.jsonl"


def limits_path() -> Path:
    return aight_dir() / "limits.jsonl"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text() or "{}")


def _save(path: Path, data: dict) -> None:
    """Back up, then write atomically: a temp file in the same directory and
    os.replace, so a crash can't leave Claude Code a half-written config."""
    if path.exists():
        backups = aight_dir() / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        shutil.copy2(path, backups / f"{stamp}-{path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".aight-tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(temp, path)


def _append(path: Path, line: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(line, separators=(",", ":")) + "\n")


def _ledger() -> list[dict]:
    if not ledger_path().exists():
        return []
    out = []
    for line in ledger_path().read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# --- What the transcripts say -------------------------------------------------

def _recent_transcripts() -> list[Path]:
    root = Path.home() / ".claude" / "projects"
    cutoff = time.time() - SCAN_DAYS * 86400
    return [p for p in root.rglob("*.jsonl") if p.stat().st_mtime >= cutoff] if root.is_dir() else []


def scan() -> dict:
    """Raw MCP server names seen, skills listed, and skills used, over the last
    30 days of transcripts. Raw names are what Claude Code puts between `mcp__`
    and `__` in a tool name; the Workspace only knows their labels."""
    raws: set[str] = set()
    listed: set[str] = set()
    used: set[str] = set()
    connectors: set[str] = set()
    for path in _recent_transcripts():
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        raws.update(MCP_RAW.findall(text))
        used.update(COMMAND_NAME.findall(text))
        for line in text.splitlines():
            if '"skill_listing"' not in line and '"Skill"' not in line and '"mcp_instructions_delta"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            attachment = entry.get("attachment") or {}
            if attachment.get("type") == "mcp_instructions_delta":
                connectors.update(n for n in attachment.get("addedNames") or [] if isinstance(n, str) and n.startswith("claude.ai "))
            if attachment.get("type") == "skill_listing":
                listed.update(n for n in attachment.get("names") or [] if isinstance(n, str))
            content = (entry.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill":
                    skill = (block.get("input") or {}).get("skill")
                    if isinstance(skill, str):
                        used.add(skill.lstrip("/"))
    return {"raws": raws, "listed": listed, "used": used, "connectors": connectors}


def label(raw: str) -> str:
    """The server name the Workspace shows; the same rule as serverLabel in
    web/src/bill.js."""
    return re.sub(r"^plugin_[^_]+_", "", re.sub(r"^claude_ai_", "", raw)).replace("_", " ")


def _normalise(name: str) -> str:
    """Claude Code's own rule for turning a server name into a tool prefix."""
    out = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    if name.startswith("claude.ai "):
        out = re.sub(r"_+", "_", out).strip("_")
    return out


def _config_servers(config: dict) -> set[str]:
    names = set(config.get("mcpServers") or {})
    for path, entry in (config.get("projects") or {}).items():
        names.update((entry or {}).get("mcpServers") or {})
        mcp_json = Path(path) / ".mcp.json"
        try:
            names.update(json.loads(mcp_json.read_text()).get("mcpServers") or {})
        except (OSError, ValueError, AttributeError):
            pass
    return names


def resolve_server(name: str, config: dict, raws: set[str], connectors: set[str] = frozenset()) -> str:
    """The server's name as Claude Code keys it in disabledMcpServers."""
    configured = _config_servers(config)
    if name in configured:
        return name
    matches = {r for r in raws if r == name or label(r) == name}
    matches |= {_normalise(k) for k in configured if label(_normalise(k)) == name}
    if not matches:
        raise FixError(f"No MCP server called {name!r} in your Claude Code config or recent sessions.")
    raw = min(matches)
    if raw.startswith("plugin_"):
        plugin = raw.split("_")[1]
        raise FixError(f"{name!r} comes from the {plugin} plugin. Turn the plugin off instead: "
                       f"aight-collect --apply plugin-off:{plugin}")
    if raw.startswith("claude_ai_"):
        # Claude Code matches disabledMcpServers by the connector's exact name,
        # "claude.ai Ads & Co", which the tool prefix has lost the "&" from.
        return next((c for c in sorted(connectors) if _normalise(c) == raw), f"claude.ai {label(raw)}")
    for key in configured:
        if _normalise(key) == raw:
            return key
    raise FixError(f"{name!r} was used in a session but isn't in your Claude Code config any more.")


# --- Apply / undo ---------------------------------------------------------------

def _project_keys(config: dict, project: str | None, all_projects: bool) -> list[str]:
    projects = config.get("projects") or {}
    if all_projects:
        if not projects:
            raise FixError("Claude Code hasn't recorded any projects in ~/.claude.json yet.")
        return list(projects)
    path = str(Path(project or os.getcwd()).resolve())
    if path not in projects:
        raise FixError(f"Claude Code has no project entry for {path}. Open Claude Code there once, "
                       f"or pass --project with a folder it knows, or --all-projects.")
    return [path]


def _verify(path: Path, ok) -> None:
    if not ok(_load(path)):
        raise FixError(f"The change to {path} didn't stick — Claude Code rewrote the file while it ran. "
                       f"Close Claude Code and run this again.")


def apply_fix(fix: str, project: str | None = None, all_projects: bool = False) -> dict:
    """Make the edit, record it, and return the ledger event."""
    if fix.startswith("mcp-off:"):
        path = global_config_path()
        config = _load(path)
        found = scan()
        server = resolve_server(fix.split(":", 1)[1], config, found["raws"], found["connectors"])
        added = []
        for key in _project_keys(config, project, all_projects):
            entry = config["projects"][key]
            disabled = entry.setdefault("disabledMcpServers", [])
            if server not in disabled:
                disabled.append(server)
                added.append(key)
        # disabledMcpServers only reaches projects that exist today; a server
        # defined for every project would load again in the next new one. Its
        # definition is parked in the ledger instead, and --undo puts it back.
        parked = config.get("mcpServers", {}).pop(server, None) if all_projects else None
        if not added and parked is None:
            raise FixError(f"{server} is already off there.")
        _save(path, config)
        _verify(path, lambda c: all(server in c["projects"][k].get("disabledMcpServers", []) for k in added)
                and (parked is None or server not in (c.get("mcpServers") or {})))
        detail = {"server": server, "projects": added}
        if parked is not None:
            detail["parked"] = parked
            print(f"{server} was set up for every project, so new ones would load it again. Its definition is kept "
                  f"in the fix log; aight-collect --undo mcp-off:{fix.split(':', 1)[1]} puts it back.")
        elif all_projects and server.startswith("claude.ai "):
            print(f"Off in every existing project. {server} comes from your claude.ai account, so a new project "
                  "loads it again: disconnect it at claude.ai, Settings, Connectors, to turn it off everywhere.")
        scope = "all projects" if all_projects else added[0]
    elif fix.startswith("plugin-off:"):
        path = settings_path()
        settings = _load(path)
        name = fix.split(":", 1)[1]
        plugins = settings.setdefault("enabledPlugins", {})
        key = name if name in plugins else next((k for k in plugins if k.split("@")[0] == name and plugins[k]), None)
        if key is None:
            raise FixError(f"No enabled plugin called {name!r} in {path}. A plugin that comes from the Claude "
                           "app (claude.ai or Desktop) isn't listed there: switch it off in the app's plugin "
                           "settings, then record it with --log-fix plugin-off:" + name + ".")
        if plugins[key] is False:
            raise FixError(f"{key} is already off.")
        detail = {"key": key, "prev": plugins[key]}
        plugins[key] = False
        _save(path, settings)
        _verify(path, lambda s: s.get("enabledPlugins", {}).get(key) is False)
        scope = "global"
    elif fix == "skills-unused":
        path = settings_path()
        settings = _load(path)
        found = scan()
        overrides = settings.setdefault("skillOverrides", {})
        # Plugin skills (ns:skill) are left to plugin-off; ones already overridden stay as set.
        names = sorted(n for n in found["listed"] - found["used"] if ":" not in n and n not in overrides)
        if not names:
            raise FixError("Every skill listed in the last 30 days was used, or is already overridden.")
        detail = {"prev": {n: overrides.get(n) for n in names}}
        for n in names:
            overrides[n] = "name-only"
        _save(path, settings)
        _verify(path, lambda s: all(s.get("skillOverrides", {}).get(n) == "name-only" for n in names))
        scope = "global"
        print("Listed by name only now (still usable, description out of the prompt): " + ", ".join(names))
    elif fix == "model:sonnet":
        path = settings_path()
        settings = _load(path)
        detail = {"prev": settings.get("model")}
        settings["model"] = "sonnet"
        _save(path, settings)
        _verify(path, lambda s: s.get("model") == "sonnet")
        scope = "global"
    else:
        raise FixError(f"{fix!r} isn't a fix the CLI applies. Judgment fixes run as /aight-optimize in Claude Code.")
    event = {"ts": _now(), "fix": fix, "action": "apply", "scope": scope, "detail": detail}
    _append(ledger_path(), event)
    return event


def undo_fix(fix: str) -> dict:
    """Reverse the latest apply of `fix` that hasn't been undone."""
    events = _ledger()
    undone = {e["detail"].get("undoes") for e in events if e.get("action") == "undo"}
    apply = next((e for e in reversed(events) if e.get("fix") == fix and e.get("action") == "apply" and e["ts"] not in undone), None)
    if apply is None:
        raise FixError(f"Nothing to undo for {fix}.")
    d = apply["detail"]
    if fix.startswith("mcp-off:"):
        path = global_config_path()
        config = _load(path)
        for key in d["projects"]:
            disabled = (config.get("projects", {}).get(key) or {}).get("disabledMcpServers") or []
            if d["server"] in disabled:
                disabled.remove(d["server"])
        if "parked" in d:
            config.setdefault("mcpServers", {}).setdefault(d["server"], d["parked"])
    else:
        path = settings_path()
        config = _load(path)
        if fix.startswith("plugin-off:"):
            _restore(config.setdefault("enabledPlugins", {}), d["key"], d["prev"])
        elif fix == "skills-unused":
            overrides = config.setdefault("skillOverrides", {})
            for name, prev in d["prev"].items():
                _restore(overrides, name, prev)
            if not overrides:
                del config["skillOverrides"]
        elif fix == "model:sonnet":
            _restore(config, "model", d["prev"])
    _save(path, config)
    event = {"ts": _now(), "fix": fix, "action": "undo", "scope": apply.get("scope"), "detail": {"undoes": apply["ts"]}}
    _append(ledger_path(), event)
    return event


def _restore(container: dict, key: str, prev) -> None:
    if prev is None:
        container.pop(key, None)
    else:
        container[key] = prev


def log_fix(fix: str, note: str = "") -> dict:
    """Record a fix done by hand or by /aight-optimize, so the Workspace can
    check whether it held."""
    if not FIX_RE.match(fix):
        raise FixError(f"{fix!r} isn't a fix id.")
    event = {"ts": _now(), "fix": fix, "action": "log", "scope": "", "detail": {"note": note} if note else {}}
    _append(ledger_path(), event)
    return event


# --- The meter ----------------------------------------------------------------

OPTIMIZE_COMMAND = """\
---
description: Trim CLAUDE.md and memory that every turn re-reads (AIght)
---
Every turn of every session re-reads the CLAUDE.md files and memory loaded in
this project, so each line costs a share of the plan's limits all day.

1. Read every CLAUDE.md that loads here (user ~/.claude/CLAUDE.md, the project
   root's, and any in parent folders) and the auto-memory index (MEMORY.md).
2. Propose cuts, grouped by file. Only these kinds: lines duplicated in another
   loaded file; facts the code or git history already records; stale status
   (finished work, dated notes that no longer hold); long rationale that a
   one-line rule plus a doc link would carry. Never cut a rule the user wrote
   about how to work with them.
3. Show the size before and after (characters ÷ 3 ≈ tokens) and the diff.
   Change nothing until the user approves; apply only what they approve.
4. When done, run: aight-collect --log-fix claudemd-trim
"""


def _meter_state_path() -> Path:
    return aight_dir() / "meter.json"


def install_meter() -> None:
    path = settings_path()
    settings = _load(path)
    previous = settings.get("statusLine")
    if isinstance(previous, dict) and "aight-meter" in str(previous.get("command", "")):
        print("The meter is already installed.")
    else:
        aight_dir().mkdir(parents=True, exist_ok=True)
        _meter_state_path().write_text(json.dumps({"previous": previous}))
        # The script beside the running aight-collect first: a venv's bin is
        # often not on the PATH of the shell Claude Code runs the statusline in.
        sibling = Path(sys.argv[0]).resolve().with_name("aight-meter")
        command = str(sibling) if sibling.is_file() else shutil.which("aight-meter") or "aight-meter"
        settings["statusLine"] = {**(previous if isinstance(previous, dict) else {}), "type": "command", "command": command}
        _save(path, settings)
        print(f"Meter installed: your statusline now runs through {command}"
              + (" and still shows what it showed before." if previous else "."))
    commands = Path.home() / ".claude" / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "aight-optimize.md").write_text(OPTIMIZE_COMMAND)
    print("Added the /aight-optimize command to Claude Code. Both take effect in new sessions.")


def uninstall_meter() -> None:
    path = settings_path()
    settings = _load(path)
    try:
        previous = json.loads(_meter_state_path().read_text()).get("previous")
    except (OSError, ValueError):
        previous = None
    _restore(settings, "statusLine", previous)
    _save(path, settings)
    print("Meter removed; your statusline is back to what it was.")


def _previous_command() -> str | None:
    try:
        previous = json.loads(_meter_state_path().read_text()).get("previous")
    except (OSError, ValueError):
        return None
    return previous.get("command") if isinstance(previous, dict) else None


def _last_line(path: Path) -> list | None:
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 4096))
            return json.loads(f.read().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return None


def record_sample(payload: dict) -> bool:
    """Append one limits sample if a percentage moved or ten minutes passed."""
    limits = payload.get("rate_limits") or {}
    five, week = limits.get("five_hour") or {}, limits.get("seven_day") or {}
    if not five and not week:
        return False
    model = payload.get("model")
    sample = [_now(), str(payload.get("session_id") or ""),
              str(model.get("id") if isinstance(model, dict) else model or ""),
              five.get("used_percentage"), five.get("resets_at"), week.get("used_percentage"), week.get("resets_at")]
    last = _last_line(limits_path())
    if last and last[3] == sample[3] and last[5] == sample[5]:
        age = datetime.fromisoformat(sample[0]).timestamp() - datetime.fromisoformat(last[0]).timestamp()
        if age < METER_EVERY_SECONDS:
            return False
    _append(limits_path(), sample)
    return True


def meter_main() -> None:
    """Console entry point: `aight-meter`, run by Claude Code as the statusline."""
    data = sys.stdin.buffer.read()
    try:
        record_sample(json.loads(data))
    except Exception:  # noqa: BLE001, S110 — the statusline must never break over our logging
        pass
    command = _previous_command()
    if not command:
        raise SystemExit(0)
    done = subprocess.run(command, shell=True, input=data, capture_output=True, check=False)  # the user's own statusline command
    sys.stdout.buffer.write(done.stdout)
    sys.stderr.buffer.write(done.stderr)
    sys.stdout.flush()
    raise SystemExit(done.returncode)


# --- Push -----------------------------------------------------------------------

def _push_state_path() -> Path:
    return aight_dir() / "optimizer_push.json"


def _post(url: str, body: list, api_key: str, language: str) -> None:
    request = urllib.request.Request(
        url, data=json.dumps(body, separators=(",", ":")).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
                 "X-Aight-Sdk-Language": language, "X-Aight-Sdk-Version": SDK_VERSION},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        response.read()


def push_optimizer(api_key: str, ingest_url: str, language: str) -> None:
    """Send the ledger and meter lines written since the last successful push.
    Both endpoints ignore duplicates, so a retry can't double anything; the
    offsets only save re-sending. They are kept per key: a collector repointed
    at another project's key starts from the top, or every fix made before the
    move would stay in the old project. Failures cost the Optimize screen an
    update, never a span."""
    base = ingest_url.rsplit("/", 1)[0]
    try:
        all_state = json.loads(_push_state_path().read_text())
    except (OSError, ValueError):
        all_state = {}
    key = hashlib.sha256(api_key.encode()).hexdigest()[:16]  # the key itself never lands on disk
    state = all_state.get(key) if isinstance(all_state.get(key), dict) else {}
    all_state[key] = state
    for name, path, limit in (("limits", limits_path(), LIMITS_PER_PUSH), ("fixes", ledger_path(), FIXES_PER_PUSH)):
        if not path.exists():
            continue
        offset = state.get(name, 0)
        with path.open("rb") as f:
            f.seek(offset)
            chunk = f.read()
        complete = chunk[: chunk.rfind(b"\n") + 1]
        lines = []
        for raw in complete.splitlines():
            try:
                lines.append(json.loads(raw))
            except ValueError:
                continue
        try:
            for i in range(0, len(lines), limit):
                _post(f"{base}/{name}", lines[i : i + limit], api_key, language)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"Optimizer {name} rejected with {e.code}: {e.read().decode(errors='replace')}", file=sys.stderr)
            return
        except urllib.error.URLError as e:
            print(f"Could not send optimizer {name}: {e.reason}", file=sys.stderr)
            return
        state[name] = offset + len(complete)
        aight_dir().mkdir(parents=True, exist_ok=True)
        _push_state_path().write_text(json.dumps({k: v for k, v in all_state.items() if isinstance(v, dict)}))


# --- CLI ------------------------------------------------------------------------

def add_args(parser) -> None:
    group = parser.add_argument_group("optimizer (one-click fixes for Claude Code)")
    group.add_argument("--apply", metavar="FIX", help="apply a fix from the Workspace's Optimize screen, "
                       "e.g. mcp-off:Notion, plugin-off:NAME, skills-unused, model:sonnet")
    group.add_argument("--undo", metavar="FIX", help="reverse the last --apply of FIX")
    group.add_argument("--log-fix", metavar="FIX", help="record a fix you made by hand (or /aight-optimize did)")
    group.add_argument("--project", metavar="PATH", help="with --apply mcp-off: the project folder (default: here)")
    group.add_argument("--install-meter", action="store_true",
                       help="log your plan's limit usage from the statusline, and add /aight-optimize")
    group.add_argument("--uninstall-meter", action="store_true", help="put your statusline back")
    group.add_argument("--no-optimizer", action="store_true",
                       help="don't send the limit meter and fix ledger to the Workspace")


def run(args) -> int | None:
    """Handle an optimizer flag and return the exit code, or None to carry on
    with a normal collection."""
    try:
        if args.apply:
            event = apply_fix(args.apply, args.project, getattr(args, "all_projects", False))
            print(f"Applied {args.apply} ({event['scope']}). Takes effect in new sessions. "
                  f"Undo with: aight-collect --undo {_quote(args.apply)}")
            return 0
        if args.undo:
            undo_fix(args.undo)
            print(f"Undid {args.undo}. Takes effect in new sessions.")
            return 0
        if args.log_fix:
            log_fix(args.log_fix)
            print(f"Logged {args.log_fix}; the Workspace will check whether it held.")
            return 0
        if args.install_meter:
            install_meter()
            return 0
        if args.uninstall_meter:
            uninstall_meter()
            return 0
    except FixError as e:
        print(str(e), file=sys.stderr)
        return 1 if "didn't stick" in str(e) else 2
    return None


def _quote(fix: str) -> str:
    return f'"{fix}"' if " " in fix else fix
