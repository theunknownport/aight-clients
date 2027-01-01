import io
import json
import time
import urllib.error
from datetime import UTC, date, datetime, timedelta

import pytest

# The collector is now a parser (claude_code) plus the machinery every
# collector shares (base). What this file patches therefore depends on which
# side of that line it sits on: `push`, `whoami` and `time.sleep` belong to the
# shared module, and patching a name onto the parser module instead would leave
# these tests calling the real network — or silently passing because a stub the
# run never consults looks exactly like a stub that did its job.
from aight.collect import base as collector
from aight.collect import claude_code as claude_code_collect
from aight.collect.base import _split_evenly, parse_since, pending
from aight.collect.claude_code import (
    calls_from_transcript,
    context_from,
    main,
    rows_for,
)

# Read at import, before any fixture patches it: the marker path the module
# really ships with, which is what tells a run from one directory from a run
# from another.
REAL_MARKER_PATH = claude_code_collect.MARKER_PATH
# The real context push, before the module-wide fixture swaps in a recorder.
REAL_PUSH_CONTEXT = collector.push_context


def _write(tmp_path, entries):
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries))
    return path


def _rows_from_stdout(out):
    """The rows --dry-run prints, past the summary line above them."""
    return json.loads(out[out.index("["):])


def _assistant(message_id, content, input_tokens=10, output_tokens=5,
               cache_read=0, cache_creation=0, model="gpt-4o",
               timestamp="2026-09-21T11:00:00Z"):
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "id": message_id,
            "model": model,
            "content": content,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            },
        },
    }


def test_split_evenly_preserves_the_total():
    assert _split_evenly(10, 1) == [10]
    assert _split_evenly(10, 2) == [5, 5]
    # The remainder lands on the first part; 10 split 3 ways must still be 10.
    assert sum(_split_evenly(10, 3)) == 10
    assert _split_evenly(11, 2) == [6, 5]
    # Edges: a zero total, and fewer tokens than parts, stay exact and
    # non-negative rather than going negative to make the parts sum.
    assert _split_evenly(0, 5) == [0, 0, 0, 0, 0]
    assert sum(_split_evenly(2, 5)) == 2
    assert min(_split_evenly(2, 5)) >= 0


def test_calls_from_transcript_dedupes_repeated_message_ids(tmp_path):
    # Claude Code writes the same call more than once; counted raw, every
    # number is 2.2-2.8x too high depending on the session.
    path = _write(tmp_path, [
        _assistant("msg_1", [{"type": "text", "text": "hi"}]),
        _assistant("msg_1", [{"type": "text", "text": "hi"}]),
        _assistant("msg_1", [{"type": "text", "text": "hi"}]),
        _assistant("msg_2", [{"type": "text", "text": "yo"}]),
    ])
    assert len(calls_from_transcript(path)) == 2


def test_calls_from_transcript_skips_partial_json_lines(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps(_assistant("msg_1", [])) + "\n{\"type\": \"assis")
    assert len(calls_from_transcript(path)) == 1


def test_a_call_with_no_tools_becomes_a_reply_step(tmp_path):
    path = _write(tmp_path, [_assistant("msg_1", [{"type": "text", "text": "hi"}])])
    rows = rows_for(calls_from_transcript(path))
    assert len(rows) == 1
    assert rows[0]["chain"][1]["function"] == "reply"
    assert rows[0]["chain"][1]["filepath"] == ""


def test_a_tool_call_carries_the_tool_and_the_file(tmp_path):
    path = _write(tmp_path, [_assistant("msg_1", [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/aight/store.py"}},
    ])])
    rows = rows_for(calls_from_transcript(path))
    assert rows[0]["chain"][1] == {"filepath": "src/aight/store.py", "lineno": 0, "function": "Edit"}


def test_a_call_with_several_tools_splits_its_tokens_between_them(tmp_path):
    path = _write(tmp_path, [_assistant("msg_1", [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
    ], input_tokens=10, output_tokens=5)])
    rows = rows_for(calls_from_transcript(path))

    assert len(rows) == 2
    # Split evenly, and — critically — still summing back to the real total.
    assert sum(r["input_tokens"] for r in rows) == 10
    assert sum(r["output_tokens"] for r in rows) == 5
    assert {r["chain"][1]["function"] for r in rows} == {"Edit", "Bash"}
    assert next(r for r in rows if r["chain"][1]["function"] == "Bash")["chain"][1]["filepath"] == ""


def test_rows_are_marked_external_and_rooted_at_the_agent(tmp_path):
    path = _write(tmp_path, [_assistant("msg_1", [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
    ], cache_read=1000)])
    rows = rows_for(calls_from_transcript(path))

    assert rows[0]["kind"] == "external"
    assert rows[0]["chain"][0]["filepath"] == "claude-code"
    assert rows[0]["cache_read_tokens"] == 1000
    assert rows[0]["model"] == "gpt-4o"
    # The money-path invariants: nothing is priced here, and the cache tokens
    # above are NOT folded into input_tokens.
    assert rows[0]["cost_usd"] == 0.0
    assert rows[0]["input_tokens"] == 10


def test_a_call_with_no_tokens_at_all_produces_no_row(tmp_path):
    # Real transcripts carry placeholder entries (model "<synthetic>") with all
    # four token counts zero. They were never billed, and the platform cannot
    # price the model. The rule is general — no tokens recorded — and it runs in
    # calls_from_transcript so a dropped call cannot bump a real bucket's count.
    path = _write(tmp_path, [
        _assistant("msg_1", [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]),
        _assistant("msg_2", [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}],
                   input_tokens=0, output_tokens=0, model="<synthetic>"),
    ])
    calls = calls_from_transcript(path)
    assert [call.model for call in calls] == ["gpt-4o"]

    rows = rows_for(calls)
    assert len(rows) == 1
    assert rows[0]["calls"] == 1


def test_same_tool_and_file_across_calls_accumulate_into_one_row(tmp_path):
    path = _write(tmp_path, [
        _assistant("msg_1", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}}]),
        _assistant("msg_2", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}}]),
    ])
    rows = rows_for(calls_from_transcript(path))
    assert len(rows) == 1
    assert rows[0]["calls"] == 2
    assert rows[0]["input_tokens"] == 20


def test_parse_since_reads_an_iso_date_or_a_git_rev():
    assert parse_since("2026-09-21T00:00:00Z") == datetime(2026, 9, 21, tzinfo=UTC).timestamp()
    # A date alone is local midnight, which is what "--since 2026-09-21" means
    # to the person typing it. mktime is that same reading spelled without a
    # naive datetime.
    assert parse_since("2026-09-21") == time.mktime(date(2026, 9, 21).timetuple())
    # Anything git can't resolve is a bad argument, not a silent "no cutoff".
    with pytest.raises(SystemExit):
        parse_since("not-a-date-and-not-a-rev-9f8e7d6c")


def test_since_excludes_calls_made_before_it(tmp_path, capsys):
    _write(tmp_path, [
        _assistant("msg_old", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "old.py"}}],
                   timestamp="2026-09-20T11:00:00Z"),
        # Exactly on the cutoff, and out — "since" is exclusive, like git's.
        # This is the resume's boundary case: the cutoff can be a call an
        # earlier run already pushed, so it must not come round again.
        _assistant("msg_edge", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "edge.py"}}],
                   timestamp="2026-09-21T00:00:00Z"),
        _assistant("msg_new", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "new.py"}}],
                   timestamp="2026-09-21T11:00:00Z"),
    ])

    assert main(["--root", str(tmp_path), "--dry-run", "--since", "2026-09-21T00:00:00Z"]) == 0

    rows = _rows_from_stdout(capsys.readouterr().out)
    assert [r["chain"][1]["filepath"] for r in rows] == ["new.py"]


def test_a_session_spanning_the_cutoff_keeps_its_newer_calls(tmp_path):
    """The filter is per call, not per file: one session file holds both, and
    a file-level test would either drop the newer call with the older one or
    re-push the whole file."""
    path = _write(tmp_path, [
        _assistant("msg_old", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "old.py"}}],
                   timestamp="2026-09-20T11:00:00Z"),
        _assistant("msg_new", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "new.py"}}],
                   timestamp="2026-09-21T11:00:00Z"),
    ])

    calls = calls_from_transcript(path, since=parse_since("2026-09-21T00:00:00Z"))

    assert len(calls) == 1
    assert calls[0].steps == [("Edit", "new.py")]


def test_the_default_run_does_not_repush_history(tmp_path, monkeypatch, capsys):
    """The plain invocation is the bounded one — and it stays bounded on the
    second run, which is the one that matters. A push of the same call adds
    again (ingest sums on conflict) and cost is frozen at receive time, so
    re-pushing history is permanent double-counting. --all-time is the only
    way to ask for it."""
    monkeypatch.setenv("AIGHT_API_KEY", "test-key")
    monkeypatch.setattr(claude_code_collect, "MARKER_PATH", tmp_path / "marker.json")
    pushed: list[list[dict]] = []
    monkeypatch.setattr(collector, "push",
                        lambda rows, key, url, language: pushed.append(rows))

    now = datetime.now(UTC)
    _write(tmp_path, [
        _assistant("msg_old", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "old.py"}}],
                   timestamp=(now - timedelta(days=3)).isoformat()),
        _assistant("msg_new", [{"type": "tool_use", "name": "Edit", "input": {"file_path": "new.py"}}],
                   timestamp=now.isoformat()),
    ])

    # First run: nothing to resume from, so it reaches a day back — the call
    # from three days ago is out, and 24h is only the first run's business.
    assert main(["--root", str(tmp_path)]) == 0
    assert [[r["chain"][1]["filepath"] for r in rows] for rows in pushed] == [["new.py"]]

    # Second run, same command: the marker says new.py was already sent.
    assert main(["--root", str(tmp_path)]) == 0
    assert len(pushed) == 1
    assert "Nothing new to push" in capsys.readouterr().out

    # --all-time is the explicit re-push, and it is the only thing that
    # reaches back past the marker.
    assert main(["--root", str(tmp_path), "--all-time"]) == 0
    assert {r["chain"][1]["filepath"] for r in pushed[1]} == {"old.py", "new.py"}


def _isolated_marker(tmp_path, monkeypatch):
    """Point both marker paths at the test's tmp dir: MARKER_PATH is the
    developer's real ~/.aight marker and LEGACY_MARKER_PATH is cwd-relative, so
    a marker left behind on this machine (or in the repo, by an older build)
    must not decide what a test does."""
    monkeypatch.setattr(claude_code_collect, "MARKER_PATH", tmp_path / "marker.json")
    monkeypatch.setattr(claude_code_collect, "LEGACY_MARKER_PATH", tmp_path / "no-legacy.json")


@pytest.fixture(autouse=True)
def _no_marker_from_this_machine(tmp_path, monkeypatch):
    """For every test in this module, not just the ones that ask for it: the
    collector consults the marker before it reads a transcript, so without this
    whether a test passes depends on what is in the developer's home directory
    and on the directory pytest was run from — the legacy path is relative, and
    the repo's own documented invocation leaves exactly that file there."""
    _isolated_marker(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """For every test in this module: `main()` asks the API which project the
    key writes to before it pushes anything, so without this every test that
    reaches a push makes a live HTTPS request to whatever the ingest URL
    resolves to.

    That is not merely a slow test — it is one whose answer changes when the
    deployment does. These passed only because production predated
    /api/ingest/whoami and answered 404, which the collector reads as "cannot
    check", so the day that endpoint shipped every one of them would have taken
    a 401 and become a `return 1`.

    None is exactly what the collector sees from a server without the endpoint:
    the check is skipped and the run proceeds, which is the path every test
    here that does not ask for something else means to exercise. The two tests
    that do want the check patch `whoami` in their own bodies, which lands
    after this and wins."""
    monkeypatch.setattr(collector, "whoami", lambda key, url: None)
    # Context records are on by default and go out after every push; recorded
    # here so no test reaches the network through them.
    monkeypatch.setattr(collector, "push_context", lambda records, key, url, language: _SENT_CONTEXT.append(records))
    # The optimizer's meter and ledger go out after every push too, read from
    # ~/.aight; nothing in this module is about them (see test_optimize.py).
    monkeypatch.setattr(claude_code_collect.optimize, "push_optimizer", lambda key, url, language: None)


_SENT_CONTEXT: list[list[dict]] = []


def _recording_push(monkeypatch):
    monkeypatch.setenv("AIGHT_API_KEY", "test-key")
    pushed: list[list[dict]] = []
    monkeypatch.setattr(collector, "push",
                        lambda rows, key, url, language: pushed.append(rows))
    return pushed


def _recent(directory):
    """One transcript file there, holding one call made just now — inside the
    24h window a file with no marker entry is read through."""
    directory.mkdir(parents=True, exist_ok=True)
    return _write(directory, [_assistant("msg_1", [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "new.py"}},
    ], timestamp=datetime.now(UTC).isoformat())])


def test_one_file_under_two_roots_is_pushed_once(tmp_path, monkeypatch, capsys):
    """Coverage belongs to the transcript file, not to the root the run
    happened to pass. --root <base> and --root <base>/transcripts find the same
    .jsonl under the same resolved path, and the second run must send nothing:
    a re-push sums on conflict and cost is frozen at receive time, so it would
    be permanently doubled."""
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base" / "transcripts")

    assert main(["--root", str(tmp_path / "base" / "transcripts")]) == 0
    assert [[r["chain"][1]["filepath"] for r in rows] for rows in pushed] == [["new.py"]]

    # The wider root discovers the same file.
    assert main(["--root", str(tmp_path / "base")]) == 0
    assert len(pushed) == 1
    assert "Nothing new to push" in capsys.readouterr().out


def test_a_relative_root_names_the_same_file(tmp_path, monkeypatch, capsys):
    """absolute vs relative is one file, so one entry — otherwise re-running
    the same command from the project directory, spelled differently, doubles
    everything."""
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base" / "transcripts")

    monkeypatch.chdir(tmp_path)
    assert main(["--root", "base/transcripts"]) == 0
    assert len(pushed) == 1

    # Same file, now named absolutely and reached from another directory.
    monkeypatch.chdir(tmp_path / "base")
    assert main(["--root", str(tmp_path / "base" / "transcripts")]) == 0
    assert len(pushed) == 1
    assert "Nothing new to push" in capsys.readouterr().out


def test_another_directory_is_not_another_first_run(tmp_path, monkeypatch, capsys):
    """The marker is not in the cwd: where the tool was run from is not part
    of what has been pushed."""
    # The fixture above points MARKER_PATH into tmp_path, which is absolute
    # whether or not the real one is — so on its own this test cannot fail for
    # a marker the module made cwd-relative, the one thing it is here to rule
    # out. Pin the shipped path.
    assert REAL_MARKER_PATH.is_absolute(), REAL_MARKER_PATH
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")

    monkeypatch.chdir(tmp_path / "base")
    assert main(["--root", str(tmp_path / "base")]) == 0
    assert len(pushed) == 1

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert main(["--root", str(tmp_path / "base")]) == 0
    assert len(pushed) == 1
    assert "Nothing new to push" in capsys.readouterr().out


def test_the_marker_is_written_whole_and_leaves_no_temp(tmp_path, monkeypatch):
    _recording_push(monkeypatch)
    track = _recent(tmp_path / "base")

    assert main(["--root", str(tmp_path / "base")]) == 0

    marker = tmp_path / "marker.json"
    state = json.loads(marker.read_text())
    assert state["version"] == 2
    assert set(state["files"]) == {str(track.resolve())}
    # The temp file it was written through is gone, not left next to it.
    assert list(tmp_path.glob("*.tmp")) == []


def test_an_unreadable_marker_stops_the_run(tmp_path, monkeypatch):
    """Read as empty, a damaged marker re-opens every file's first-run window
    at once and re-pushes calls that are already recorded — permanently. A
    loud stop costs one deletion instead."""
    _isolated_marker(tmp_path, monkeypatch)
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")

    marker = tmp_path / "marker.json"
    marker.write_text('{"version": 2, "files": {"/x": 1')  # a crash mid-write
    with pytest.raises(SystemExit):
        main(["--root", str(tmp_path / "base")])
    assert pushed == []
    assert marker.read_text() == '{"version": 2, "files": {"/x": 1'


def test_a_dangling_symlink_marker_stops_the_run(tmp_path, monkeypatch):
    """A marker that is a symlink to something gone — a dotfile manager's link,
    or ~/.aight on a volume that isn't mounted — is a marker that is there and
    unreadable, not one that is absent. Followed, it reads as "nothing pushed
    yet" and re-windows every file at 24h, the exact re-push the stop exists to
    prevent."""
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")
    marker = tmp_path / "marker.json"
    marker.symlink_to(tmp_path / "gone.json")  # target never exists

    with pytest.raises(SystemExit):
        main(["--root", str(tmp_path / "base")])

    assert pushed == []


def test_a_hand_passed_scope_overrides_an_unreadable_marker(tmp_path, monkeypatch):
    """The stop's own advice has to work. --since/--all-time decide what goes
    up by hand, so the marker is only in a plain run's way — and a run that
    could not read it writes nothing back, since replacing it with coverage
    for the files it happened to touch drops every other file's entry, and the
    next plain run reads a missing entry as a first run."""
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")
    marker = tmp_path / "marker.json"
    marker.write_text('{"version": 2, "files": {"/x": 1')  # a crash mid-write

    with pytest.raises(SystemExit):
        main(["--root", str(tmp_path / "base")])
    assert pushed == []

    assert main(["--root", str(tmp_path / "base"), "--all-time"]) == 0
    assert main(["--root", str(tmp_path / "base"), "--since", "2026-01-01"]) == 0
    assert len(pushed) == 2
    assert marker.read_text() == '{"version": 2, "files": {"/x": 1'


def test_a_dry_run_leaves_the_marker_untouched(tmp_path, monkeypatch):
    """--dry-run is a look, not a push: it must not record coverage it never
    sent, or the real run after it would find its calls already marked and
    skip them."""
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")
    marker = tmp_path / "marker.json"

    assert main(["--root", str(tmp_path / "base"), "--dry-run"]) == 0
    assert pushed == []
    assert not marker.exists()

    # Nor does it touch a marker that is already there.
    marker.write_text(json.dumps({"version": 2, "files": {"/other": 1}}))
    assert main(["--root", str(tmp_path / "base"), "--dry-run"]) == 0
    assert json.loads(marker.read_text())["files"] == {"/other": 1}


def test_a_pre_per_file_marker_stops_the_run(tmp_path, monkeypatch):
    """The old marker recorded one boundary per root, which cannot be turned
    into one per file — so it is refused rather than silently ignored, since
    ignoring it re-windows every file at 24h."""
    _recording_push(monkeypatch)
    _recent(tmp_path / "base")

    legacy = tmp_path / "old.json"
    legacy.write_text(json.dumps({str(tmp_path / "base"): time.time()}))
    monkeypatch.setattr(claude_code_collect, "MARKER_PATH", tmp_path / "absent.json")
    monkeypatch.setattr(claude_code_collect, "LEGACY_MARKER_PATH", legacy)

    with pytest.raises(SystemExit):
        main(["--root", str(tmp_path / "base")])


def test_a_key_for_another_project_refuses_instead_of_resuming(tmp_path, monkeypatch, capsys):
    """The one mistake the marker cannot catch by itself.

    A marker records that calls were *sent*, never where. So a key minted in a
    different project's settings resumes this machine's coverage, pushes
    only what is newer than it into the wrong workspace, and leaves the project
    that was meant permanently missing that window — silently, because every
    one of those pushes succeeds. Refusing is the only safe direction.
    """
    pushed = _recording_push(monkeypatch)
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "proj_other", "name": "Someone else's"}
    )
    (tmp_path / "base").mkdir()
    _recent(tmp_path / "base")
    claude_code_collect.MARKER_PATH.write_text(
        json.dumps({"version": 2, "project": {"id": "proj_wanted", "name": "The project I meant"}, "files": {}})
    )

    assert main(["--root", str(tmp_path / "base")]) == 1
    assert pushed == [], "a mismatched key must not push at all"
    err = capsys.readouterr().err
    assert "The project I meant" in err and "Someone else's" in err


def test_a_matching_key_pushes_and_names_where_it_went(tmp_path, monkeypatch, capsys):
    """The destination is both reported and recorded. Reported, because "Pushed
    N rows" reads the same whether they landed where you meant or in someone
    else's workspace; recorded, because that is what lets the next run notice a
    key change instead of resuming against the wrong one."""
    pushed = _recording_push(monkeypatch)
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "proj_1", "name": "My project"}
    )
    (tmp_path / "base").mkdir()
    _recent(tmp_path / "base")

    assert main(["--root", str(tmp_path / "base")]) == 0
    out = capsys.readouterr().out
    assert len(pushed) == 1
    assert '"My project"' in out, out
    assert json.loads(claude_code_collect.MARKER_PATH.read_text())["project"] == {
        "id": "proj_1",
        "name": "My project",
    }


# --- --watch: the loop that reports while the agent is still running --------

def _stop_after(monkeypatch, ticks):
    """Let `ticks` passes of the watch loop happen, then interrupt it the way
    Ctrl-C does.

    Patching sleep is what keeps the test instant — the loop's only wait is
    there — and raising KeyboardInterrupt from it is the real path a person's
    Ctrl-C takes, not a stand-in for one. The callback runs between ticks, so
    a test can change the world the next scan sees.
    """
    calls = {"n": 0}

    def sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= ticks:
            raise KeyboardInterrupt

    monkeypatch.setattr(collector.time, "sleep", sleep)
    return calls


def _http_error(code):
    """An HTTPError shaped enough for the loop's handler, which reads the body
    to put the server's own reason in the message."""
    return urllib.error.HTTPError(
        "https://example.invalid", code, "boom", {}, io.BytesIO(b"the server's reason")
    )


def test_watch_refuses_a_scope_it_would_re_send(tmp_path, capsys):
    """The combination that costs money. --all-time on a loop re-sends the
    whole history every interval and the API *adds* what it receives, so it is
    permanent doubling with nothing to notice and stop — worse than a mistaken
    one-shot run, which at least ends. Refused, not documented."""
    for scope in (["--all-time"], ["--since", "2026-09-21"]):
        with pytest.raises(SystemExit) as raised:
            main(["--root", str(tmp_path), "--watch", *scope])
        assert raised.value.code == 2
        assert "cannot be combined" in capsys.readouterr().err


def test_watch_refuses_to_pair_with_dry_run(tmp_path, capsys):
    """--dry-run prints and exits; --watch never exits. Together they would
    reprint the same rows until the terminal was killed."""
    (tmp_path / "t").mkdir()
    _recent(tmp_path / "t")
    with pytest.raises(SystemExit) as raised:
        main(["--root", str(tmp_path / "t"), "--watch", "--dry-run"])
    assert raised.value.code == 2
    assert "forever" in capsys.readouterr().err


def test_watch_pushes_calls_that_appear_after_it_started(tmp_path, monkeypatch, capsys):
    """The whole point of the loop: a call written *while it is running* goes up
    without anyone running anything again. The first scan sees one call and the
    second sees two, and only the new one is sent — the resume boundary the
    one-shot path uses is the same one this uses, so the calls already pushed
    are not pushed twice."""
    pushed = _recording_push(monkeypatch)
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "p1", "name": "P"}
    )
    root = tmp_path / "transcripts"
    _recent(root)

    def sleep(_seconds):
        # Between tick 1 and tick 2 the session gets another call. Rewriting
        # the file with both entries is what a real transcript looks like: the
        # old call is still there, and the filter is per call, not per file.
        if not slept:
            slept.append(1)
            now = datetime.now(UTC)
            _write(root, [
                _assistant("msg_1", [{"type": "tool_use", "name": "Edit",
                                      "input": {"file_path": "a.py"}}],
                           timestamp=(now - timedelta(minutes=1)).isoformat()),
                _assistant("msg_2", [{"type": "tool_use", "name": "Edit",
                                      "input": {"file_path": "b.py"}}],
                           timestamp=now.isoformat()),
            ])
            return
        raise KeyboardInterrupt

    slept: list[int] = []
    monkeypatch.setattr(collector.time, "sleep", sleep)

    assert main(["--root", str(root), "--watch"]) == 0
    assert len(pushed) == 2, "expected one push per tick, not one per run"
    # Tick 1 sends what was already on disk; tick 2 sends only the call that
    # arrived since. a.py is older than the boundary tick 1 recorded, so it is
    # in neither — which is the property under test.
    assert [r["chain"][1]["filepath"] for r in pushed[0]] == ["new.py"]
    assert [r["chain"][1]["filepath"] for r in pushed[1]] == ["b.py"]


def test_watch_keeps_going_through_a_transient_failure(tmp_path, monkeypatch, capsys):
    """A 503 is the server asking for patience. Everything already recorded is
    still in the transcript, so the next tick sends it — stopping would be the
    only actual mistake."""
    attempts = {"n": 0}

    def flaky(rows, key, url, language):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _http_error(503)
        return {"project": {"id": "p1", "name": "P"}}

    monkeypatch.setenv("AIGHT_API_KEY", "test-key")
    monkeypatch.setattr(collector, "push", flaky)
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "p1", "name": "P"}
    )
    root = tmp_path / "transcripts"
    _recent(root)
    _stop_after(monkeypatch, ticks=2)

    assert main(["--root", str(root), "--watch"]) == 0
    assert attempts["n"] == 2, "the failed tick should have been retried"
    assert "retrying" in capsys.readouterr().err


def test_watch_stops_on_a_rejected_key(tmp_path, monkeypatch, capsys):
    """A 401 will read the same in thirty seconds, and forever after. Repeating
    it is noise; the useful thing is to stop and say so."""
    monkeypatch.setenv("AIGHT_API_KEY", "test-key")
    monkeypatch.setattr(
        collector, "push",
        lambda rows, key, url, language: (_ for _ in ()).throw(_http_error(401))
    )
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "p1", "name": "P"}
    )
    root = tmp_path / "transcripts"
    _recent(root)
    sleeps = _stop_after(monkeypatch, ticks=99)  # never reached: it must stop first

    assert main(["--root", str(root), "--watch"]) == 1
    assert sleeps["n"] == 0, "a rejected key must not go round again"
    assert "401" in capsys.readouterr().err


def test_a_watch_run_with_nothing_to_push_still_starts(tmp_path, monkeypatch, capsys):
    """"Nothing new to push" is a one-shot result, not a watch state — it is
    what the loop looks like between ticks and before the first call of the day.
    Returning there would make --watch exit immediately on a quiet machine."""
    pushed = _recording_push(monkeypatch)
    monkeypatch.setattr(
        collector, "whoami", lambda key, url: {"id": "p1", "name": "P"}
    )
    root = tmp_path / "transcripts"
    root.mkdir()
    monkeypatch.setattr(collector, "push",
                        lambda rows, key, url, language: pushed.append(rows))
    _stop_after(monkeypatch, ticks=1)

    assert main(["--root", str(root), "--watch"]) == 0
    assert pushed == [], "there was nothing to send"
    assert "Watching" in capsys.readouterr().out


# --- pending(): the boundary arithmetic both entry points share --------------

def test_pending_falls_back_to_the_passed_scope_when_the_marker_is_unreadable(tmp_path):
    """A run given --since against a marker it could not read carries None as
    its coverage. The scope it was given has to decide every file — a bare
    .get on that None fails on the attribute instead, which is a crash where
    the documented behaviour is "use the scope you passed"."""
    path = _recent(tmp_path)
    calls, newest, fresh = pending(
        claude_code_collect._config(), [path], None, True, parse_since("2026-09-21T00:00:00Z")
    )
    assert len(calls) == 1
    assert fresh == [], "a hand-passed scope leaves nothing needing a first-run window"
    assert str(path.resolve()) in {str(k) for k in newest}


def test_pending_reports_a_file_it_has_no_boundary_for(tmp_path):
    """The caller has to be able to say "only the last day is going up" — that
    is a different message from "nothing new", and only this function knows
    which files are in the first case."""
    path = _recent(tmp_path)
    config = claude_code_collect._config()
    _, _, fresh = pending(config, [path], {}, False, None)
    assert fresh == [path]

    _, _, fresh = pending(config, [path], {str(path.resolve()): time.time()}, False, None)
    assert fresh == []


def test_push_builds_a_request_that_reports_the_installed_version(monkeypatch):
    """The one test here that reaches inside push().

    Every other test in this module patches push out, so its body never runs —
    which means a header naming a variable that does not exist, or a version
    written as a literal that has drifted from the package, passes the whole
    suite and fails on the first real push. That is not hypothetical: it
    happened while the version was being moved from a hardcoded string to the
    package's own, and the suite stayed green through it.

    No network — `urlopen` is replaced, which is also the only way to see the
    request that was actually built rather than the one we hoped for.
    """
    from aight.collect import base

    seen = {}

    class _Response:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        # urllib title-cases header names on the way out, so compare lowered.
        seen["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return _Response()

    monkeypatch.setattr(base.urllib.request, "urlopen", fake_urlopen)
    base.push([{"chain": []}], "key", "https://example.invalid", language="a-collector")

    assert seen["headers"]["x-aight-sdk-version"] == base.SDK_VERSION
    assert seen["headers"]["x-aight-sdk-language"] == "a-collector"
    assert seen["headers"]["authorization"] == "Bearer key"


def _row(step, model, calls, cache_read=0, output=0, filepath="", kind="external"):
    return {
        "chain": [{"filepath": "claude-code", "lineno": 0, "function": "claude-code"},
                  {"filepath": filepath, "lineno": 0, "function": step}],
        "kind": kind, "model": model, "calls": calls, "cost_usd": 0.0,
        "input_tokens": 0, "output_tokens": output,
        "cache_read_tokens": cache_read, "cache_creation_tokens": 0, "trace_id": "",
    }


def test_report_prices_with_the_server_rates_and_groups_tools_not_paths():
    rows = [_row("reply", "m", 10, cache_read=1_000_000),
            _row("Read", "m", 2, output=2000, filepath="/Users/someone/secret/notes.md"),
            _row("Read", "unknown", 1, output=1000)]
    out = collector.report(rows, "claude-code", {"m": {"cache_read": 0.0003, "output": 0.015}, "unknown": None})
    assert "$0.30" in out.split("By step")[0]  # 1M cache read at 0.0003/1K
    assert "$0.33" in out  # + 2K output at 0.015/1K; the unknown model is $0
    assert "/Users/someone" not in out
    assert out.count("Read") == 1
    assert "No list price yet for: unknown" in out


def test_report_falls_back_to_tokens_when_pricing_is_unreachable():
    out = collector.report([_row("reply", "m", 1, cache_read=5000)], "claude-code", None)
    assert "tokens only" in out and "5,000 tok" in out


def test_report_pushes_nothing_and_reads_all_history(tmp_path, monkeypatch, capsys):
    pushed = _recording_push(monkeypatch)
    _recent(tmp_path / "base")
    monkeypatch.setattr(collector, "fetch_prices", lambda rows, url: {})
    assert main(["--root", str(tmp_path / "base"), "--report"]) == 0
    assert pushed == []
    out = capsys.readouterr().out
    assert "Nothing was sent" in out and "go up" not in out


# --- Context records ---------------------------------------------------------

def _context_session(tmp_path, name="session.jsonl"):
    """A small session: setup attachments, a typed prompt, a Read, a failed Bash,
    an Edit of the file that was read, and a /compact."""
    path = tmp_path / name
    entries = [
        {"type": "attachment", "timestamp": "2026-12-29T10:00:00Z", "attachment": {
            "type": "hook_success", "hookEvent": "SessionStart", "content": "h" * 400,
            "hookKinds": "['OfficialPluginHookText vercel@claude-plugins-official']"}},
        {"type": "attachment", "timestamp": "2026-12-29T10:00:00Z", "attachment": {
            "type": "instructions", "files": [{"path": "/Users/x/shop/CLAUDE.md", "content": "c" * 300}]}},
        {"type": "user", "cwd": "/Users/x/shop", "timestamp": "2026-12-29T10:00:01Z",
         "message": {"content": "Fix   the failing\ntest in checkout"}},
        {**_assistant("m1", [
            {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "/Users/x/shop/a.py"}},
            {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "pytest"}},
        ], model="claude-opus-5-6", cache_read=9000, timestamp="2026-12-29T10:00:02Z"), "cwd": "/Users/x/shop"},
        {"type": "attachment", "timestamp": "2026-12-29T10:00:02Z", "attachment": {
            "type": "prompt_snapshot", "systemPrompt": ["s" * 1000], "tools": [{"name": "Read"}, {"name": "mcp__claude_ai_Gmail__search"}]}},
        {"type": "user", "timestamp": "2026-12-29T10:00:03Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "r", "content": "x" * 800},
            {"type": "tool_result", "tool_use_id": "b", "content": "boom", "is_error": True}]}},
        _assistant("m1", [], model="claude-opus-5-6", cache_read=9000, output_tokens=40, timestamp="2026-12-29T10:00:02Z"),
        _assistant("m2", [{"type": "tool_use", "id": "e", "name": "Edit", "input": {"file_path": "/Users/x/shop/a.py"}}],
                   model="claude-opus-5-6", cache_read=9500, timestamp="2026-12-29T10:00:04Z"),
        {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-29T10:00:05Z"},
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries))
    return path


def test_context_record_carries_calls_items_cuts_and_setup_but_no_prompt(tmp_path):
    record = context_from(_context_session(tmp_path))
    assert record["session"] == "session" and record["project"] == "shop" and "title" not in record
    assert [c[0] for c in record["calls"]] == ["2026-12-29T10:00:02Z", "2026-12-29T10:00:04Z"]
    assert record["calls"][0][3] == 40  # the streamed repeat's larger output count wins, still one call
    assert record["items"] == [
        ["2026-12-29T10:00:03Z", "result", "Read", "/Users/x/shop/a.py", 800, 0, ""],
        ["2026-12-29T10:00:03Z", "result", "Bash", "", 4, 1, ""],
        ["", "result", "Edit", "/Users/x/shop/a.py", 0, 0, ""],  # an edit with no result still counts as an edit
    ]
    assert record["cuts"] == ["2026-12-29T10:00:05Z"]
    assert [p[:2] for p in record["setup"]] == [
        ["Hooks", "vercel"], ["CLAUDE.md & memory", "CLAUDE.md"], ["Your first message", ""],
        ["System prompt", ""], ["Tool definitions", "built-in"], ["Tool definitions", "Gmail"],
    ]


def test_titles_are_opt_in_and_cut_to_80_characters(tmp_path):
    assert context_from(_context_session(tmp_path), titles=True)["title"] == "Fix the failing test in checkout"


def test_a_subagent_transcript_has_no_record(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    assert context_from(_context_session(sub, "agent-1.jsonl")) is None


def test_a_push_sends_context_records_and_no_context_sends_none(tmp_path, monkeypatch, capsys):
    pushed = _recording_push(monkeypatch)
    _SENT_CONTEXT.clear()
    _recent(tmp_path / "a")
    assert main(["--root", str(tmp_path / "a")]) == 0
    assert len(pushed) == 1 and len(_SENT_CONTEXT) == 1 and "title" not in _SENT_CONTEXT[0][0]
    assert "context record" in capsys.readouterr().out

    _SENT_CONTEXT.clear()
    _recent(tmp_path / "b")
    assert main(["--root", str(tmp_path / "b"), "--no-context"]) == 0
    assert _SENT_CONTEXT == []


def test_a_failed_context_push_still_exits_zero(tmp_path, monkeypatch, capsys):
    _recording_push(monkeypatch)

    def refuse(records, key, url, language):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(collector, "push_context", refuse)
    _recent(tmp_path / "a")
    assert main(["--root", str(tmp_path / "a")]) == 0
    assert "doesn't take context records yet" in capsys.readouterr().err


def test_context_batches_stay_under_the_body_cap(monkeypatch):
    sent = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(collector.urllib.request, "urlopen", lambda request, timeout: sent.append(request) or Response())
    monkeypatch.setattr(collector, "CONTEXT_BATCH_RECORDS", 2)
    REAL_PUSH_CONTEXT([{"session": str(i), "calls": []} for i in range(5)], "k", "https://x/api/ingest/spans", "claude-code")
    assert [r.full_url for r in sent] == ["https://x/api/ingest/context"] * 3
    assert [len(json.loads(r.data)) for r in sent] == [2, 2, 1]


def test_a_unicode_line_separator_inside_a_message_does_not_split_its_line(tmp_path):
    """splitlines() also breaks on U+2028, which JSON leaves unescaped inside a
    string: the call on that line was dropped from spend and its tool result
    from the context record."""
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [
        _assistant("m1", [{"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "x\u2028y"}}],
                   timestamp="2026-12-29T10:00:00Z"),
        {"type": "user", "timestamp": "2026-12-29T10:00:01Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t", "content": "a\u2028b"}]}},
    ]))
    assert len(calls_from_transcript(path)) == 1
    assert context_from(path)["items"][0][4] == 3


def test_a_session_is_named_after_the_folder_most_of_it_ran_in(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps({**_assistant(f"m{i}", [], timestamp=f"2026-12-29T10:0{i}:00Z"), "cwd": cwd})
                              for i, cwd in enumerate(["/Users/x/scratch-2026-12-29-ab12cd", "/Users/x/shop", "/Users/x/shop", "/Users/x/shop/web"])))
    record = context_from(path)
    assert record["project"] == "shop" and record["cwd"] == "/Users/x/shop"


def test_since_is_the_deliberate_re_send_the_refusal_names(tmp_path, monkeypatch, capsys):
    """The refusal tells the reader to pass --since. That has to work: a scoped
    run is not resuming the marker, so the window it guards is the one named."""
    pushed = _recording_push(monkeypatch)
    monkeypatch.setattr(collector, "whoami", lambda key, url: {"id": "proj_new", "name": "New"})
    (tmp_path / "base").mkdir()
    _recent(tmp_path / "base")
    claude_code_collect.MARKER_PATH.write_text(
        json.dumps({"version": 2, "project": {"id": "proj_old", "name": "Old"}, "files": {}})
    )

    assert main(["--root", str(tmp_path / "base"), "--since", "2020-01-01"]) == 0
    assert len(pushed) == 1
    assert json.loads(claude_code_collect.MARKER_PATH.read_text())["project"]["id"] == "proj_new"


def _streamed_line(block, output_tokens, usage_extra=None):
    usage = {"input_tokens": 10, "output_tokens": output_tokens, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 1000, **(usage_extra or {})}
    return json.dumps({"type": "assistant", "timestamp": "2026-12-30T10:00:00Z",
                       "message": {"id": "msg_split", "model": "claude-sonnet-5", "usage": usage, "content": [block]}})


def test_a_streamed_message_keeps_the_tools_on_its_later_lines(tmp_path):
    """Found 2026-12-30: Claude Code writes one message as several lines
    (thinking, then each tool call). Reading only the first line put the
    tool spend on "reply"."""
    from aight.collect.base import rows_for
    from aight.collect.claude_code import calls_from_transcript

    one_hour = {"cache_creation": {"ephemeral_1h_input_tokens": 400}}
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join([
        _streamed_line({"type": "thinking", "thinking": "..."}, 5, one_hour),
        _streamed_line({"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/a.py"}}, 40, one_hour),
        _streamed_line({"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}}, 90, one_hour),
        _streamed_line({"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}}, 90, one_hour),
    ]))
    (call,) = calls_from_transcript(path)
    assert call.steps == [("Edit", "/a.py"), ("Bash", "")]
    assert call.output_tokens == 90
    assert call.cache_creation_1h_tokens == 400
    rows = rows_for([call], "claude-code")
    assert sorted(r["chain"][1]["function"] for r in rows) == ["Bash", "Edit"]
    assert sum(r["cache_creation_1h_tokens"] for r in rows) == 400


def test_a_resume_after_a_streamed_message_sends_nothing_again(tmp_path):
    """The marker must cover a message's last line, or the next run re-sends it."""
    from aight.collect.claude_code import calls_from_transcript

    def line(block, ts):
        return json.dumps({"type": "assistant", "timestamp": ts, "message": {
            "id": "msg_x", "model": "claude-sonnet-5", "content": [block],
            "usage": {"input_tokens": 5, "output_tokens": 9, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}})

    path = tmp_path / "s.jsonl"
    path.write_text("\n".join([
        line({"type": "thinking", "thinking": "..."}, "2026-12-30T10:00:00Z"),
        line({"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}, "2026-12-30T10:00:04Z"),
    ]))
    (call,) = calls_from_transcript(path)
    assert calls_from_transcript(path, since=call.timestamp) == []


def test_an_image_counts_what_its_size_costs_not_a_flat_screenshot():
    # Two small screenshots in a first message were counted as ~1,500 tokens
    # each; the API bills them at width x height / 750, ~730 together. The
    # 3K gap moved a session's "Not broken down" by exactly that much.
    import base64
    import struct

    def png(w, h):
        return base64.b64encode(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h)).decode()

    def image(data):
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}

    chars = claude_code_collect._chars
    assert chars([image(png(466, 675))]) == round(466 * 675 / 750) * 4
    assert chars([{"type": "text", "text": "hi"}, image(png(610, 384))]) == 2 + round(610 * 384 / 750) * 4
    # Scaled like the API: a Retina screenshot lands near the 1,600 ceiling, not at 7,900.
    assert 1400 * 4 < chars([image(png(3024, 1964))]) <= 1600 * 4
    assert chars([image("not base64 at all")]) == claude_code_collect.IMAGE_CHARS


def test_the_skills_list_is_split_by_the_plugin_each_skill_comes_from():
    content = ("The following skills are available:\n\n- graphify: Turns input into a graph\n"
               "- vercel:deploy: Deploy to Vercel\n- vercel:env\n- loop\n- ponytail:ponytail: Be lazy")
    parts = claude_code_collect.setup_parts({"type": "skill_listing", "content": content})
    by = {name: chars for _, name, chars in parts}
    assert set(by) == {"", "vercel", "ponytail"}
    assert sum(by.values()) == len(content)
    assert by["vercel"] == len("- vercel:deploy: Deploy to Vercel\n- vercel:env\n")
    assert claude_code_collect.setup_parts({"type": "skill_listing", "isInitial": False, "content": content}) == []


def test_the_deferred_tool_list_is_split_by_server():
    lines = ["WebSearch", "mcp__railway__deploy", "mcp__railway__logs", "mcp__claude_ai_Notion__search"]
    parts = claude_code_collect.setup_parts({"type": "deferred_tools_delta", "addedLines": lines})
    assert {n: c for _, n, c in parts} == {"built-in": 9, "railway": 38, "Notion": 29}
