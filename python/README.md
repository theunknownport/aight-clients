# aight (Python SDK)

Attributes LLM spend to the exact source line that issued it, and pushes it
to your [aight.studio](https://aight.studio) AIght Workspace.

No price table ships in this SDK, by design. The SDK sends the model and the
token counts; **the platform prices them** — it recomputes `cost_usd` for
every row at receive time — so the dollar figures in the AIght Workspace are
always the platform's current prices, never a snapshot frozen at install
time. `traced_llm_call` therefore returns `None`, not a cost.

## Install

```bash
pip install aight
```

That is the whole install, and it also puts the collectors on your path — 
`aight-collect` for Claude Code, three more for other agents, and `aight-proxy`
for anything none of them can read. They are a separate thing from the SDK and
are described under [External agents](#external-agents) below.

## Deploy with your AI coding agent

Paste this into Claude Code, Cursor, or any other coding agent, in whatever
project you want traced:

> Run `pip install "aight[openai,anthropic]"`, then read the `AGENTS.md` file
> next to the installed `aight` package and follow it to wire up cost
> attribution for this project.

`AGENTS.md` ships inside the package (`python -c "import aight, pathlib; print(pathlib.Path(aight.__file__).parent / 'AGENTS.md')"`)
so the agent has the full integration recipe locally — no extra fetch, and
nothing it has to be able to reach over the network.

## Use

```python
from aight.tracing import traced_llm_call, COST_PROCESSOR
from aight.remote import push

traced_llm_call("gpt-4o-mini", input_tokens=180, output_tokens=60)
# ...wrap every LLM call your agent makes the same way...

push(COST_PROCESSOR.buckets)  # reads AIGHT_API_KEY from the environment
```

Get an API key from Project settings in your AIght Workspace, then:

```bash
export AIGHT_API_KEY="aight_..."
```

`traced_llm_call` walks the call stack past known framework packages
(LangGraph, LangChain) to attribute the span to your code, not theirs.

### Latency is yours to measure

This SDK does not time the LLM call. It is called *after* your call returns,
not around it, so a duration taken here would measure the cost of recording
rather than the cost of the model. Time the call yourself and pass it:

```python
import time
from aight.tracing import traced_llm_call

started = time.perf_counter()
response = client.chat.completions.create(...)
elapsed_ms = (time.perf_counter() - started) * 1000

traced_llm_call(model, input_tokens, output_tokens, latency_ms=elapsed_ms)
```

Leave `latency_ms` out and no latency is claimed — the Workspace shows "—" on
that agent's Speed axis rather than an impossibly fast number. The
auto-instrumented path cannot measure it either, so rows it records carry
none: if you want Speed for a call, wrap that call by hand.

## Auto-instrument (no manual wrapping)

```bash
pip install "aight[openai]"   # or aight[anthropic]
```

```python
from aight.auto import auto_instrument
from aight.remote import push
from aight.tracing import COST_PROCESSOR

auto_instrument()
# ...call the OpenAI/Anthropic client exactly as you normally would...

push(COST_PROCESSOR.buckets)
```

`auto_instrument()` silently skips any provider whose instrumentor package
isn't installed, so it's safe to call unconditionally. It patches the provider
client, not the call, so the rows it records carry no latency — see above.

## Spent vs earned

Report the value your agent generates alongside its spend, to power the
AIght Workspace's spent-vs-earned view:

```python
from aight.tracing import report_value, VALUE_BY_FILE
from aight.remote import push_value

report_value(49.0)  # a closed deal, a resolved ticket — whatever you count
push_value(VALUE_BY_FILE)
```

`push_value` sends what has accumulated and clears it once the server has
acknowledged — so calling it every flush sends each earning once, and a failed
push keeps the total for the retry instead of losing it.

It takes that map as an argument rather than reading a global, which makes it
also the way to report value for an agent you did not write — pass the agent id
the collector uses as the filepath. See [External
agents](#external-agents) below.

## Matching business events to agents

Report a business event (a checkout, a signup, a ticket closed) with
`push_event`, and give the server something to tie it to the agent that
produced it. Tag the work with the business keys you already have, and declare
the agent:

```python
import os
import aight.tracing as aight
from aight.remote import push_event

AGENT = os.path.abspath(__file__)  # must equal chain[0] on this agent's rows — see 2. below

with aight.tags(order_id=order.id, user_id=user.id):
    aight.traced_llm_call(model, input_tokens=..., output_tokens=...)  # rows carry the tags
    push_event("checkout.completed", value=49.0, agent=AGENT)        # so does the event
```

The server tries four signals, strongest first, and the first one that points
at exactly one agent wins. The result's `match_type` says which:

1. `trace_id` (`EXPLICIT`): the event names a trace id that one agent's spans
   also carry.
2. Declared agent (`DECLARED`): the event names its `agent`, which is the
   same string as the first chain frame's `filepath` on that agent's span rows
   and the `filepath` `push_value` uses. In this SDK the first frame is the
   *outermost* of up to five user-code frames on the stack, so check the path
   on a pushed row (or `COST_PROCESSOR.buckets`) instead of assuming it is the
   file you're in.
3. Shared tag (`TAGGED`): the event carries a tag whose exact `key=value` also
   sits on span rows, and every span carrying it belongs to one agent.
4. Time window (`IMPLICIT`), on the Scale plan only: the one agent that ran in
   the 15 minutes before the event. It is a guess, and its confidence drops as
   the gap grows.

Otherwise the event is stored `UNMATCHED`. Collected (external) agents are
never matched by any of these signals. Their value is reported, not matched.

Tags only help when the same `key=value` appears on **both** a span and the
event: a tag on the event alone, or only on spans, matches nothing. A tag that
two agents' spans both carry (a `user_id` both of them served) is ambiguous and
is not matched. It says nothing about which agent earned the event, so the
server falls through to the next signal. Values are strings (numbers are
stringified). The limits are 16 tags, keys up to 64 characters, values up to
256, and no empty keys. Tags outside them are dropped with a one-time warning
and never raised into your code. The SDK sends calls on the same line under
different tags as separate rows, but the server keeps spend per line, not per
tag. A tag says which agent ran a unit of work, not what that unit cost.

`push_event` sends `agent` and `tags` only when set. `tags=` replaces the
scope's tags for that event; leave it out and the active `with aight.tags(...)`
scope is used. `with TraceContext(...)` supplies `trace_id`.
`aight.tags` nests and merges (inner wins) and is contextvars-based, so it
follows async tasks; auto-instrumented spans take the scope they were opened in.

## Local-only mode

Skip `push()` and call `COST_PROCESSOR.report()` instead — a plain-text
calls-and-tokens-by-line report with no network calls, useful for local
debugging or fully offline use. It has no dollar figure: pricing is the
platform's, so spend only appears in the AIght Workspace once you push.

```
examples/snippet_check.py:19 (plan_step) [gpt-4o-mini] = 3 call(s), 540 in / 180 out
```

## External agents

Everything above is for an agent *you wrote*: the SDK walks your call stack to
find the line that issued the call. An agent you run but did not write has no
line of yours on the stack, so there is nothing to instrument and no library to
import. AIght traces those by reading the agent's own transcripts instead.

`pip install aight` also installs `aight-collect`. To see what your Claude Code
history would cost at API list prices, with no account and nothing sent:

```bash
pip install aight && aight-collect --report --all-projects
```

That prints a breakdown by token type, step and model. Only the model names go
out, to fetch their rates from AIght's price table; drop `--all-projects` for
just this directory, add `--since 2026-10-01` to narrow it. To push to your
Workspace instead:

```bash
export AIGHT_API_KEY="aight_..."

aight-collect --dry-run   # print the rows instead of sending them
aight-collect             # push them
```

It reads Claude Code's transcripts under `~/.claude/projects` and pushes one
row per step the agent took, under an external agent called `claude-code`. Cost
lands on the step — the tool it called and the file it touched — rather than on
a source line, because no source line of yours is involved.

Each push also sends a **context record** per session that changed: what filled
its context. That covers each call's token counts, every tool result and skill
with its size, file and error flag, the `/compact` points, and what Claude Code
put into the prompt before you typed (system prompt, tool definitions, skills
list, MCP instructions, CLAUDE.md, plugin hooks). It feeds the Workspace's
Context screen. A record replaces what that session sent before, so re-sending
one never doubles anything. No prompt text goes up unless you ask for it:

```bash
aight-collect --titles       # also name sessions by their first prompt (first 80 characters)
aight-collect --no-context   # spans only, no context records
```

### Optimize: one-click fixes and your real limits

The Workspace's Optimize screen names what eats your plan's limits and gives one
command for each fix. The fix is an edit to Claude Code's own switches: the ones
`/mcp`, `/plugin` and `/model` write. A backup of the file is taken first, and
`--undo` reverses exactly that edit:

```bash
aight-collect --apply "mcp-off:Google Drive" --all-projects  # or --project PATH (default: here)
aight-collect --apply plugin-off:NAME
aight-collect --apply skills-unused   # skills unused in 30 days: listed by name only, still invocable
aight-collect --apply model:sonnet
aight-collect --undo model:sonnet
aight-collect --log-fix claudemd-trim # record a fix made by hand
```

Changes take effect in new sessions. Claude Code rewrites `~/.claude.json` while
it runs, so if an edit there doesn't stick, the CLI says so. Close Claude Code and
run it again.

Which plan you need comes from your real limit usage, which Claude Code shows
only to its statusline. The meter logs it to `~/.aight/limits.jsonl` and then
runs your existing statusline, so what you see doesn't change:

```bash
aight-collect --install-meter     # also adds /aight-optimize (Claude trims CLAUDE.md, with your approval)
aight-collect --uninstall-meter
aight-collect --no-optimizer      # don't send the meter and the fix ledger
```

That is the spend side. **Earnings you report yourself** — a collector reads
token counts, not what the work was worth, and no SDK can infer it. Push them
against the agent's id:

```python
from aight.remote import push_value

push_value({"claude-code": 49.0})  # the id the collector roots its rows at
```

The Workspace shows that on `claude-code` exactly as it shows an agent of your
own: the earned total, the net, the ratio, and the earning-or-burning status
that goes with them. What an external agent never gets is a **matched** figure
— the matching engine's time-window fallback excludes external rows outright,
because a collector pushes no timestamp and an external row would always be the
newest thing in the window and win the guess by default. Reported, yes; guessed,
no.

### Keep it current in the background

One command installs a job that runs the collectors every 10 minutes and at
login, so new sessions reach the Workspace without a terminal open:

```bash
pip install -U aight     # or: uv tool install aight (not uvx: its cache is temporary)
AIGHT_API_KEY=aight_... aight-collect --install-service --since 2026-11-30
aight-collect --service-status       # installed? last run?
aight-collect --uninstall-service    # removes the job and the stored key
```

- macOS: a LaunchAgent; Linux: a systemd user timer, or a crontab line without
  systemd; Windows: a Task Scheduler task. `--every MINUTES` changes the interval.
- Each run sends new Claude Code sessions, plus Codex CLI and Gemini CLI if
  `~/.codex/sessions` or `~/.gemini/tmp` exist, with context records and the
  limit meter and fix ledger. Aider is not included.
- `--since` applies to the first run only (without it a first run sends the last
  day). Pass 30 days back for your full Claude Code history, or the newest call
  you already saved from aight.studio/bill so nothing is counted twice.
- The key is stored in `~/.aight/collect.env`, readable only by you; the job
  definition holds no secret. Each run logs to `~/.aight/collector.log`.

Or keep it in the foreground and the spend appears as you work:

```bash
aight-collect --watch              # re-scan every 30s, until Ctrl-C
aight-collect --watch --interval 10
```

`--watch` cannot be combined with `--since` or `--all-time`. Those name a scope
to re-send, and a loop would re-send it every interval — which the API *adds* to
what it already holds, so the second tick would double the first. Run them once
to catch up, then start the watcher.

Three things are worth knowing before the first run:

- **A plain run resumes.** It records the newest call it pushed for each
  transcript file in `~/.aight/`, so a second run sends only what is new.
  Running it repeatedly is the intended use.
- **`--all-time` does not resume.** It re-sends the whole history, and the API
  *adds* what it receives to what it already holds — so pushing the same calls
  twice doubles the recorded spend permanently. Cost is frozen at receive time
  and there is no repair path. Reach for it only on a transcript that has never
  been pushed.
- **The key alone decides the destination.** A run prints the project its rows
  landed in and stops rather than resuming when that differs from the project
  its earlier pushes went to. A key copied out of another project's settings
  otherwise reads exactly like success, and fills a workspace nobody is
  looking at.

Without installing anything:

```bash
uvx --from aight aight-collect --dry-run
```

The same machinery covers three more agents, each as its own command:

| Command | Reads | Needs |
|---|---|---|
| `aight-collect` | Claude Code — `~/.claude/projects` | nothing |
| `aight-collect-codex` | Codex CLI — `~/.codex/sessions` (`CODEX_HOME` respected) | nothing |
| `aight-collect-gemini` | Gemini CLI — `~/.gemini/tmp` | nothing |
| `aight-collect-aider` | Aider's `--analytics-log` file | **you must pass the path** |

Everything above applies to all four — the resume marker, `--since`/`--all-time`,
`--watch`, and the destination check — because they share one implementation of
it rather than one copy each.

Aider is the odd one and the command says so when it has nothing to read: it
writes a per-call log **only** if it was started with `--analytics-log FILE`,
and there is no default location. A session that already ran without that flag
cannot be collected, because Aider recorded nothing for it. Start Aider with
the flag, then point this at the same file.

The proxy below is the fallback for an agent none of these cover — including
the ones whose records are not readable at all.

## Any other agent (the proxy)

The collector above reads Claude Code's own transcripts, which means one parser
per agent — and several agents keep no readable per-call record at all. Cursor
keeps no token counts on disk; Amp emits no model name anywhere. So for those
there is nothing to parse, and the answer is not another parser.

`aight-proxy` stands between the agent and the API instead. It sees the request
and the response, so it does not need to know what the agent is:

```bash
aight-proxy                                  # 127.0.0.1:8787
export OPENAI_BASE_URL=http://127.0.0.1:8787/openai
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787/anthropic
```

The path prefix picks the upstream, because both APIs live under `/v1/` and
`/v1/messages` would otherwise be ambiguous. Everything after the prefix is
forwarded unchanged, including your `Authorization` header — the proxy holds no
credentials of its own and stores nothing from the request or the response.

It works for anything that lets you point its base URL somewhere else, which is
most agents. Name them so several through one proxy stay distinct:

```bash
AIGHT_PROXY_AGENT=codex aight-proxy
```

Four things worth knowing:

- **It measures latency**, which the SDKs cannot. They record after the call
  returns, so a duration taken there would time the recording; the proxy sits
  around the call, so `latency_ms` is real.
- **OpenAI's cached tokens are subtracted.** `prompt_tokens` counts the cached
  prefix and AIght's `input_tokens` does not, so sending the inclusive number
  would bill those tokens twice — permanently, since cost is frozen at receive
  time. Anthropic reports the split itself and nothing is subtracted there.
- **Streaming OpenAI requests get `stream_options.include_usage` added.** That
  is a change to your request, not a passive read: without it a streaming call
  carries no usage at all, and most calls stream. Anthropic needs no equivalent.
- **Nothing is priced here.** Rows go up with `cost_usd` 0.0 and the platform
  prices them from its own table at receive time.

## Example

`examples/langgraph_spike.py` traces a 3-node LangGraph agent and prints the
attribution report (also pushes it, if `AIGHT_API_KEY` is set). It ships in the
repo rather than in the wheel, so run it from a clone:

```bash
cd /path/to/aight-clients/python
pip install ".[examples]"     # langgraph; ".[dev,examples]" adds pytest and ruff
python -m examples.langgraph_spike
```
