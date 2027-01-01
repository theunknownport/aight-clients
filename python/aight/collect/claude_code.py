"""Push Claude Code transcripts into AIght as external-agent spans.

Claude Code is an agent the customer runs but did not write, so there is no
customer code on the stack for the SDK's stack-walking attribution to bind
to. Its chain is a step path instead: frame 0 is the agent, frame 1 is the
step (tool + file). It reads Claude Code's own transcripts; it instruments
nothing, and Claude Code is not asked to know it exists.

    AIGHT_API_KEY=... aight-collect --dry-run
    AIGHT_API_KEY=... aight-collect --since HEAD~3
    AIGHT_API_KEY=... aight-collect --all-projects --all-time

Installed with the SDK, so `pip install aight` is all it takes. Without
installing anything:

    AIGHT_API_KEY=... uvx --from aight aight-collect --dry-run

Pushes accumulate. The API stores calls and cost per (chain, model) and a
second push of the same call adds to them again, so pushing a directory twice
doubles everything the first push counted. Cost is frozen at receive time and
never recomputed, so there is no repair path either — the run has to be
scoped rather than re-run blind. So it resumes per transcript file: a
successful push records the newest call it sent from each file (a small
marker in ~/.aight/), and the next plain run sends only calls newer than
that. Nothing to remember, nothing re-sent — and nothing re-sent for a file
that a different root, or a run from a different directory, turns up too.

    --since <ISO date|git rev>   move that boundary by hand
    --all-time                   every call in these transcripts, however old.
                                 This is the one that re-pushes history.

A transcript file with no entry has nothing to resume from, so its first run
starts at the last 24 hours rather than at the beginning of time. The filter
is per call — each entry's own `timestamp`, not the file's mtime — so a
session file that spans the boundary contributes exactly the calls made after
it.

Three details of the transcript format are easy to get wrong and each
changes the numbers:

- Claude Code writes the same API call to the transcript more than once
  (measured: 94 duplicate rows against 51 calls in one session). Counted
  raw, every figure is 2.2-2.8x too high depending on the session, so
  calls are deduped by message.id.
- One call can emit several tool_use blocks — one bill for several
  activities — so its tokens split evenly across them. Calls with no
  tool_use block become a single "reply" step.
- Usage fields are additive: a call's total input is input_tokens plus
  cache_read_input_tokens plus cache_creation_input_tokens. That is the
  opposite of the OpenAI-shaped convention the proxy reconciles, and it is
  why this parser does no arithmetic on them.

Cost is not computed here. The platform prices every event from its own
table at receive time and that number is definitive; this collector sends
cost_usd 0.0 on every row precisely so it never offers a number of its own.

Everything that is not Claude Code's own format — the resume boundary, the
marker, the scopes, the loop, the push — lives in `base`, because all four
collectors need it identically and a second copy of the boundary arithmetic
is how a fleet gets double-billed. This module is the parser and the config
that points it at Claude Code's directory.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import struct
from pathlib import Path

from . import base, optimize, service
from .base import Call, Collector, _entry_timestamp

AGENT_ID = "claude-code"
TRANSCRIPT_ROOT = Path.home() / ".claude" / "projects"
# The marker is this collector's own — see base.MARKER_DIR for why no two
# collectors share one.
MARKER_PATH = base.MARKER_DIR / "claude_code_collect.json"
# Where the marker lived before it was keyed per file. Only its existence is
# looked at, never its contents: it recorded one boundary per root, which
# cannot be turned into one per file. An error beats silently re-windowing.
LEGACY_MARKER_PATH = Path(".aight/claude_code_collect.json")


def _transcript_dir(cwd: Path) -> Path:
    """Claude Code names each project directory by the cwd with separators
    replaced by dashes."""
    return TRANSCRIPT_ROOT / str(cwd).replace("/", "-")


def _tool_blocks(message: dict) -> list[dict]:
    return [b for b in message.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]


def _step(block: dict) -> tuple[str, str]:
    return (block.get("name") or "unknown", (block.get("input") or {}).get("file_path") or "")


def _steps_of(message: dict) -> list[tuple[str, str]]:
    return [_step(b) for b in _tool_blocks(message)] or [("reply", "")]


def calls_from_transcript(path: Path, since: float | None = None) -> list[Call]:
    """Every unique API call in one transcript file, in file order. `since`
    drops calls made at or before that Unix timestamp — git's reading of
    "since", and the one that makes a resume exact: the boundary is a call
    this run already pushed, so it must not come round again.

    The cutoff is applied to each entry's own `timestamp` rather than to the
    file (its mtime, or "does it hold anything newer"): a session file can
    span the boundary, and a file-level test would either re-push everything
    in it or drop a live session's newer calls along with its older ones."""
    seen: dict[str, Call] = {}
    # Claude Code writes a streamed message as several lines with the same id,
    # one content block each: typically thinking first, then the tool call.
    # Reading tools from the first line only put most tool spend on "reply"
    # (found 2026-12-30: 42 of 62 messages in one real transcript were split).
    # So every line's tool_use blocks count, deduped by their own id.
    tool_ids: dict[str, set[str]] = {}
    for line in path.read_text(errors="replace").split("\n"):  # not splitlines(): it also breaks on U+2028 inside a JSON string
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # a partially-written trailing line is normal in a live session
        if entry.get("type") != "assistant":
            continue
        timestamp = _entry_timestamp(entry)
        if since is not None and timestamp is not None and timestamp <= since:
            # Undated entries stay: they can't be shown to predate the cutoff,
            # and dropping calls we can't read is the worse error. ponytail:
            # that also means nothing ever filters them out, so a transcript
            # without timestamps re-pushes on every run — Claude Code writes
            # them on every entry, so this is a shape we have not seen.
            continue
        message = entry.get("message") or {}
        usage = message.get("usage") or {}
        message_id = message.get("id")
        model = message.get("model")
        if not message_id or not model or not usage:
            continue
        if not (
            usage.get("input_tokens")
            or usage.get("output_tokens")
            or usage.get("cache_read_input_tokens")
            or usage.get("cache_creation_input_tokens")
        ):
            # A placeholder entry — real transcripts carry "<synthetic>" ones —
            # with no tokens recorded was never a billed call, and its model is
            # not one the platform can price. Dropped here rather than in
            # rows_for, so it cannot bump a real (tool, file, model) call count.
            continue
        if message_id in seen:
            call = seen[message_id]
            # Early lines of a streamed message carry a partial output count.
            call.output_tokens = max(call.output_tokens, usage.get("output_tokens", 0) or 0)
            # The call is as new as its last line. The resume marker records the
            # newest call timestamp, and a marker at the first line's time let
            # the next run read the later lines as a fresh call (found by the
            # background job's second run re-sending one call).
            call.timestamp = max(call.timestamp, timestamp or 0.0)
            new = [b for b in _tool_blocks(message) if b.get("id") not in tool_ids[message_id]]
            if new:
                if call.steps == [("reply", "")]:
                    call.steps = []
                call.steps.extend(_step(b) for b in new)
                tool_ids[message_id].update(b.get("id") for b in new)
            continue
        tool_ids[message_id] = {b.get("id") for b in _tool_blocks(message)}
        creation = usage.get("cache_creation_input_tokens", 0) or 0
        seen[message_id] = Call(
            model=model,
            input_tokens=usage.get("input_tokens", 0) or 0,
            output_tokens=usage.get("output_tokens", 0) or 0,
            cache_read_tokens=usage.get("cache_read_input_tokens", 0) or 0,
            cache_creation_tokens=creation,
            steps=_steps_of(message),
            timestamp=timestamp or 0.0,
            cache_creation_1h_tokens=min((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0) or 0, creation),
        )
    return list(seen.values())


# --- Context records ---------------------------------------------------------
#
# What filled each session's context, for the Workspace's Context screen: the
# calls, every tool result and skill text with its size, the /compact cuts and
# what Claude Code recorded putting into the prompt before the first call. One
# record per transcript file, replaced server-side on every push, so sending a
# session again can never double it. The analysis runs in the browser
# (TRYMONE web/src/contextMap.js); this only extracts, by the same rules as
# /bill's parser (web/src/bill.js) — keep the two in step.

FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"}
EDIT_TOOLS = FILE_TOOLS - {"Read"}
# An image costs what the API bills for its size: scaled to fit 1568 px on the
# long edge and ~1.15 megapixels, then width x height / 750 tokens. One whose
# header can't be read counts as ~1,500, a screen-sized screenshot. A PDF is
# ~2,000 a page, its text plus an image of the page. Kept as characters, 4 to
# a token, like text.
IMAGE_CHARS = 1500 * 4
PDF_PAGE_CHARS = 2000 * 4
_PDF_PAGE = re.compile(rb"/Type\s*/Page[^s]")
TITLE_CHARS = 80


def _pdf_pages(data: str) -> int:
    # ponytail: pages counted from /Type /Page markers; a PDF that packs them into
    # compressed object streams counts as one page (an underestimate).
    try:
        return max(1, len(_PDF_PAGE.findall(base64.b64decode(data))))
    except (binascii.Error, ValueError):
        return 1


def _image_size(data: str) -> tuple[int, int] | None:
    """Width and height from a base64 PNG, GIF, JPEG or WebP header (the four
    formats the API takes), or None."""
    try:
        b = base64.b64decode(data[: 65536 - 65536 % 4])
    except (binascii.Error, ValueError):
        return None
    if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) >= 24:
        return struct.unpack(">II", b[16:24])
    if b[:6] in (b"GIF87a", b"GIF89a") and len(b) >= 10:
        return struct.unpack("<HH", b[6:10])
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP" and len(b) >= 30:
        chunk = b[12:16]
        if chunk == b"VP8X":
            return 1 + int.from_bytes(b[24:27], "little"), 1 + int.from_bytes(b[27:30], "little")
        if chunk == b"VP8 ":
            w, h = struct.unpack("<HH", b[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L":
            bits = int.from_bytes(b[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if b[:2] == b"\xff\xd8":
        i = 2
        while i + 9 <= len(b) and b[i] == 0xFF:
            marker = b[i + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", b[i + 5 : i + 9])
                return w, h
            i += 2 + struct.unpack(">H", b[i + 2 : i + 4])[0]
    return None


def _image_chars(block: dict) -> int:
    data = (block.get("source") or {}).get("data")
    size = _image_size(data) if isinstance(data, str) else None
    if not size or not all(size):
        return IMAGE_CHARS
    w, h = size
    scale = min(1.0, 1568 / max(w, h), (1_150_000 / (w * h)) ** 0.5)
    return max(1, round(w * scale * h * scale / 750)) * 4


def _chars(content) -> int:
    """Characters a message adds to the context."""
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return 0
    n = 0
    for block in content:
        if not isinstance(block, dict):
            continue
        source = block.get("source") or {}
        if block.get("type") == "image":
            n += _image_chars(block)
        elif block.get("type") == "document" and isinstance(source.get("data"), str):
            n += _pdf_pages(source["data"]) * PDF_PAGE_CHARS
        elif isinstance(block.get("text"), str):
            n += len(block["text"])
    return n


def _json_len(value) -> int:
    # The length JSON.stringify gives, so both parsers measure tool schemas alike.
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def _chars_of(value) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(len(x) if isinstance(x, str) else _json_len(x) for x in value)
    return 0


def _server_label(raw: str) -> str:
    return re.sub(r"^plugin_[^_]+_", "", re.sub(r"^claude_ai_", "", raw)).replace("_", " ")


def _hook_name(attachment: dict) -> str:
    match = re.search(r"([\w.-]+)@[\w.-]+", str(attachment.get("hookKinds") or ""))
    return match.group(1) if match else "unnamed hook"


def setup_parts(a: dict) -> list[list]:
    """[group, name, chars] for one attachment entry: what Claude Code recorded
    putting into the prompt. Older transcripts write none of these."""
    kind = a.get("type")
    if kind == "prompt_snapshot":
        tools = a.get("tools")
        if not isinstance(tools, list):
            return []  # the snapshot without tools repeats the system prompt
        by: dict[str, int] = {}
        for tool in tools:
            name = tool.get("name") if isinstance(tool, dict) else None
            server = _server_label(name.split("__")[1]) if isinstance(name, str) and name.startswith("mcp__") else "built-in"
            by[server] = by.get(server, 0) + _json_len(tool)
        return [["System prompt", "", _chars_of(a.get("systemPrompt"))]] + [["Tool definitions", n, c] for n, c in by.items()]
    if kind == "deferred_tools_delta":
        # By server, like tool definitions, so turning one off shows what it took.
        by = {}
        for line in a.get("addedLines") or []:
            if isinstance(line, str):
                server = _server_label(line.split("__")[1]) if line.startswith("mcp__") and line.count("__") >= 2 else "built-in"
                by[server] = by.get(server, 0) + len(line)
        return [["Deferred tool list", n, c] for n, c in by.items()]
    if kind == "mcp_instructions_delta":
        names = a.get("addedNames") or []
        return [["MCP instructions", _server_label(str(names[i]) if i < len(names) else "unnamed"), _chars_of(b)]
                for i, b in enumerate(a.get("addedBlocks") or [])]
    if kind == "skill_listing":
        if a.get("isInitial") is False:
            return []
        content = a.get("content")
        if not isinstance(content, str):
            return [["Skills list", "", _chars_of(content)]]
        # Split by plugin ("vercel:deploy" is vercel's, a bare name is yours), so
        # the Workspace can see which plugin fills Claude Code's skills budget.
        by: dict[str, int] = {}
        for line in re.findall(r"[^\n]*\n|[^\n]+$", content):
            match = re.match(r"- ([^\s:]+):[^\s:]", line)
            name = match.group(1) if match else ""
            by[name] = by.get(name, 0) + len(line)
        return [["Skills list", name, chars] for name, chars in by.items()]
    if kind == "agent_listing_delta":
        return [["Agent list", "", _chars_of(a.get("addedLines"))]]
    if kind == "instructions":
        return [["CLAUDE.md & memory", Path(f.get("path") or "unnamed").name, _chars_of(f.get("content"))]
                for f in a.get("files") or [] if isinstance(f, dict)]
    if kind == "hook_success":
        return [["Hooks", _hook_name(a), len(a["content"])]] if a.get("hookEvent") == "SessionStart" and isinstance(a.get("content"), str) and a["content"] else []
    if kind == "hook_additional_context":
        return [["Hooks", "unnamed hook", _chars_of(a.get("content"))]]
    return []


def _prompt_text(content) -> str:
    """A typed prompt, as a title. Skips the tags Claude Code wraps around slash
    commands and reminders."""
    text = content if isinstance(content, str) else next(
        (b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), "") if isinstance(content, list) else ""
    if not isinstance(text, str) or not text.strip() or text.lstrip().startswith("<") or re.match(r"^(Caveat:|\[Request interrupted)", text):
        return ""
    return " ".join(text.split())[:TITLE_CHARS]


def context_from(path: Path, titles: bool = False) -> dict | None:
    """One transcript's context record, or None for a subagent's transcript
    (it has its own context) or a file with no billed call. No prompt text
    unless `titles`: then the first typed prompt, cut to 80 characters."""
    if "subagents" in path.parts:
        return None
    calls: dict[str, list] = {}
    results: list[list] = []
    seen_results: set[str] = set()
    tools: dict[str, tuple[str, str, str]] = {}
    cuts: list[str] = []
    setup: list[list] = []
    # The folder the session spent most of its lines in, and the project most of
    # its calls ran in: not the first (Desktop starts in a scratch folder) and
    # not the last (a `cd web` near the end would name it after a subfolder).
    # The same rule as /bill's parser.
    cwds: dict[str, int] = {}
    call_projects: dict[str, int] = {}
    title = ""
    before_first_call, snapshot, first_message = True, True, False
    for line in path.read_text(errors="replace").split("\n"):  # not splitlines(): it also breaks on U+2028 inside a JSON string
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("isSidechain"):
            return None
        ts = entry["timestamp"] if isinstance(entry.get("timestamp"), str) else ""
        if isinstance(entry.get("cwd"), str) and entry["cwd"]:
            cwds[entry["cwd"]] = cwds.get(entry["cwd"], 0) + 1
        kind = entry.get("type")
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        if kind == "attachment" and isinstance(entry.get("attachment"), dict):
            attachment = entry["attachment"]
            # The Desktop app writes the tools snapshot just after the first call;
            # it describes that call all the same, so the first one counts.
            if snapshot and attachment.get("type") == "prompt_snapshot" and isinstance(attachment.get("tools"), list):
                snapshot = False
                setup += setup_parts(attachment)
            elif before_first_call:
                setup += setup_parts(attachment)
        elif kind == "user":
            content = message.get("content")
            meta = bool(entry.get("isMeta"))
            if before_first_call and not first_message and not meta:
                first_message = True
                setup.append(["Your first message", "", _chars(content)])
            if titles and not title and not meta:
                title = _prompt_text(content)
            if meta and entry.get("sourceToolUseID"):
                key = f"skill:{entry['sourceToolUseID']}"
                if key not in seen_results:
                    seen_results.add(key)
                    results.append([ts, "skill", entry["sourceToolUseID"], _chars(content), 0])
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") and block["tool_use_id"] not in seen_results:
                        seen_results.add(block["tool_use_id"])
                        results.append([ts, "result", block["tool_use_id"], _chars(block.get("content")), 1 if block.get("is_error") is True else 0])
        elif kind == "system" and entry.get("subtype") == "compact_boundary":
            if ts:
                cuts.append(ts)
        elif kind == "assistant":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") and block.get("name"):
                    tool_input = block.get("input") or {}
                    file_path = (tool_input.get("file_path") or tool_input.get("notebook_path") or "") if block["name"] in FILE_TOOLS else ""
                    skill = (tool_input.get("skill") or "") if block["name"] == "Skill" else ""
                    tools[block["id"]] = (block["name"], file_path, skill)
            usage = message.get("usage") or {}
            if before_first_call and usage:
                before_first_call = False
            message_id, model = message.get("id"), message.get("model")
            if not message_id or not model or not usage:
                continue
            row = [ts, model, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0),
                   int(usage.get("cache_read_input_tokens") or 0), int(usage.get("cache_creation_input_tokens") or 0),
                   min(int((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0), int(usage.get("cache_creation_input_tokens") or 0))]
            if not any(row[2:6]):
                continue
            if message_id in calls:
                # Streamed messages are written line by line; early lines carry a
                # partial output count.
                calls[message_id][3] = max(calls[message_id][3], row[3])
                continue
            calls[message_id] = row
            name = Path(entry["cwd"]).name if isinstance(entry.get("cwd"), str) and entry["cwd"] else ""
            call_projects[name] = call_projects.get(name, 0) + 1
    if not calls:
        return None
    items, sized = [], set()
    for ts, kind, tool_id, chars, error in results:
        if tool_id in tools and chars:
            name, file_path, skill = tools[tool_id]
            items.append([ts, kind, name, file_path, chars, error, skill])
            sized.add(tool_id)
    # An edit with no sized result still has to be visible, or a file read once
    # and then edited would be flagged "never edited".
    items += [["", "result", name, file_path, 0, 0, ""] for tool_id, (name, file_path, _) in tools.items()
              if name in EDIT_TOOLS and file_path and tool_id not in sized]
    record = {
        "session": path.stem,
        "project": max(call_projects, key=call_projects.get) if call_projects else "",
        "cwd": max(cwds, key=cwds.get) if cwds else "",
        "calls": sorted(calls.values(), key=lambda c: c[0]),
        "items": items,
        "cuts": cuts,
        "setup": [p for p in setup if p[2] > 0],
    }
    if title:
        record["title"] = title
    return record


def rows_for(calls: list[Call]) -> list[dict]:
    """Ingest rows for these calls, rooted at Claude Code.

    One row per (step, file, model), tokens summed; the bucketing is shared
    with every other collector and lives in base. The only thing this adds is
    the agent id frame 0 carries."""
    return base.rows_for(calls, AGENT_ID)


def _config() -> Collector:
    """This collector, as base's machinery wants it. A function rather than a
    constant so a monkeypatched MARKER_PATH here is picked up by a run — the
    marker path is read at the start of every run, never captured at import."""
    return Collector(
        agent_id=AGENT_ID,
        language=AGENT_ID,
        prog="aight-collect",
        description="Push Claude Code transcripts into AIght as external-agent spans.",
        root_help="transcript directory (default: this project's)",
        calls_from=calls_from_transcript,
        rows_for=rows_for,
        context_from=context_from,
        marker_path=MARKER_PATH,
        default_root=lambda: _transcript_dir(Path.cwd()),
        all_projects_root=lambda: TRANSCRIPT_ROOT,
        legacy_marker_path=LEGACY_MARKER_PATH,
        add_args=_add_args,
        run_early=_run_early,
        push_extra=_push_optimizer,
    )


def _add_args(parser) -> None:
    optimize.add_args(parser)
    service.add_args(parser)


def _run_early(args) -> int | None:
    code = service.run(args)
    return code if code is not None else optimize.run(args)


def _push_optimizer(args, api_key: str, url: str) -> None:
    if not args.no_optimizer:
        optimize.push_optimizer(api_key, url, AGENT_ID)


def main(argv: list[str] | None = None) -> int:
    return base.main(_config(), argv)


def cli() -> None:
    """Console entry point: `aight-collect`."""
    base.entry_point(main)


if __name__ == "__main__":
    cli()
