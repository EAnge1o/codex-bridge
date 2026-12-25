# codex-bridge

[![tests](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](#requirements)

**English** | [简体中文](README.zh-CN.md)

<p align="center"><img src="assets/poster.webp" alt="Any agent can operate Codex" width="900"></p>

> **Any agent can operate Codex.** Give it one instruction; it talks to Codex, assigns
> tasks, watches the live output, and verifies the results — round after round. Your agent
> is the brain; Codex does the work.

Most Codex wrappers send a prompt and hope. **codex-bridge is an operator layer**: any
shell-capable agent can talk to a Codex session directly — assign work, read every command
and diff as it happens, steer or interrupt, approve tool calls, check results, and correct.
Claude Code is the reference operator, but nothing is Claude-specific.

## What's different

- 🧠 **Any agent is the operator.** Claude Code, another agent, a script, or you — the same
  CLI. The agent is the brain; Codex does the work.
- 🗣 **A conversation, not a one-shot prompt.** Send tasks, watch live output, steer
  mid-turn, approve, check the result, and iterate until it is correct.
- 👀 **Live terminal view.** Watch every command, diff, and message as it happens.
- 🔑 **Bring your own provider.** Codex can point at OpenAI, a third-party
  OpenAI-compatible API key, or a local gateway in `~/.codex/config.toml`. The bridge
  never touches credentials, never calls a model API itself, and does not require an
  OpenAI login. Your supervising agent can run on any provider too.
- 🕹 **Real control.** Steer the active turn, interrupt it, compact context, approve or
  deny tool calls, and resume a thread in another process with its policy intact.
- 🧾 **Audit-ready.** Raw JSONL events, a readable feed, per-turn diffs, approvals, and
  token usage are all kept under `runs/`.

## The conversation loop

Give your agent one instruction. It then talks to Codex directly:

1. **Assign** the task to a Codex thread.
2. **Watch** commands, file changes, and messages live.
3. **Steer, interrupt, or approve** when something is off.
4. **Check** the result — inspect diffs, re-run tests.
5. **Repeat** until the work is correct.

That loop is the point: the agent supervises, Codex executes.

## Watch it live

This is the core experience: Codex works, you watch, and Claude (or you) intervenes when
needed.

```bash
# follow the most recently active thread
cd runs && tail -f "$(ls -t */feed.log | head -1)"

# or a specific thread
tail -f runs/<thread-id>/feed.log
```

Sample output:

```
THREAD created id=019... name=bridge/add-tests
CMD start cmd=/bin/zsh -lc "pytest -q" cwd=/path/to/project
CMD end status=completed exit=0 dur=4210ms
FILE end status=completed paths=tests/test_utils.py
AGENT: All 12 tests pass.
TURN completed status=completed
```

## Quick start

```bash
git clone https://github.com/EAnge1o/codex-bridge.git
cd codex-bridge

python3 codex-drive.py run \
  --cwd /path/to/project \
  --prompt "Add unit tests for utils.py and run them." \
  --name bridge/add-tests \
  --watch
```

Then open a second terminal and run the live-view command above. On Windows use `python`;
if npm Codex is not resolved, set `CODEX_BIN` to `codex.cmd` or `codex.exe`.

## Three ways to use it

### 1. You watch Codex

Run a task with `--watch`, keep `tail -f` open, and step in with `steer` / `interrupt` /
`approve` when something looks wrong.

### 2. Claude as the operator (reference workflow)

Give Claude a task brief and let it drive the CLI. A typical instruction:

```text
Use codex-bridge to complete this task: <task>.
Working directory: <path>.
Review Codex's output in real time; verify results independently.
Ask me before sensitive operations.
```

Claude then runs `run --watch`, reads `feed.log`, uses `approvals` / `approve`, `wait`,
`steer`, `interrupt`, and `compact`, and re-runs tests/diffs itself instead of trusting
Codex's self-report.

### 3. Any other agent or CI

The CLI is the interface: exit codes are meaningful (`5` failed, `6` interrupted, `3` RPC
error), `--json-events` emits NDJSON on stdout, and `wait --until turn_done|approval`
makes orchestration event-driven. Any agent that can run shell commands can operate it.

## Commands

| Command | Purpose |
|---|---|
| `run --cwd DIR --prompt ...` | New thread + one turn. |
| `run --thread ID --prompt ...` | Resume a thread; policy is restored automatically. |
| `run ... --watch` | Stay alive after the turn for further commands. |
| `steer ID "text"` | Inject input into the active turn. |
| `interrupt ID` | Cancel the active turn. |
| `compact ID` | Compact context. |
| `send ID "text"` | Start a turn on an idle thread. |
| `status ID` | Thread state, last turn, pending approvals. |
| `approvals ID [--json]` / `approve ID KEY accept\|decline` | Review approvals. |
| `wait ID --until turn_done\|approval\|idle` | Block until a condition. |
| `threads [--all]` / `stop ID` | List threads / stop the watcher. |

<details>
<summary>Common flags</summary>

`--sandbox read-only|workspace-write|danger-full-access` (new threads default to
`workspace-write`), `--approval on-request|never|untrusted`, `--reviewer user`,
`--model`, `--effort` (only levels advertised by the model), `--network` (per task),
`--approval-timeout` (120s, fail-closed; input requests 300s), `--approval-mode ask|accept|deny`,
`--json-events`, `--watch`, `--deltas`, `--stream-output`.

</details>

## Approvals

Approval requests appear as `APPROVAL_REQ` in the feed and are answered from the CLI or a
small mailbox file:

```bash
python3 codex-drive.py approvals <thread-id>
python3 codex-drive.py approve <thread-id> <key> accept --reason "safe to write tests"
```

Timeouts fail closed. `acceptForSession` grants a session-wide approval and is logged with
a warning — use it carefully.

## How it works

```
 Claude / you ── shell commands ──▶ codex-drive.py ── JSON-RPC ──▶ codex app-server
                                        │
                                        └─ runs/<thread>/  events.jsonl · feed.log
                                                           diffs · approvals · state.json
```

Each watcher owns its own embedded `codex app-server` child. Threads are persisted by
Codex, so another process can resume them. Codex allows one writer per thread, so control
commands go through the live watcher (mailbox) or require it to be stopped first.

## Model providers (including third-party API keys)

The bridge never handles model authentication. Codex uses whatever provider is configured
in `~/.codex/config.toml` — OpenAI, a third-party OpenAI-compatible API key, a local
gateway, or a proxy. With a custom provider, `codex login status` showing "not logged in"
is normal. The same is true for the supervising agent: it can run against any provider.
This is why the setup works fully offline from OpenAI, with your own keys and endpoints.

If you run a local gateway, point Codex at it in `config.toml` and start it before running
tasks. Windows notes: Codex on Windows does not enforce the sandbox `networkAccess` flag,
so `--network` is effectively a no-op there.

## Safety defaults

- Sandbox on; network off unless `--network` is passed for a task.
- Approvals fail closed; the operator can deny anything.
- Resume restores the thread's recorded sandbox/approval policy; explicit flags override.
- One writer per thread — don't open the same thread from two Bridge processes or the
  Codex desktop app while a watcher owns it.
- Audit logs stay under `runs/` (POSIX: dirs `0700`, files `0600`).

## Requirements

Python 3.9+ (stdlib only) · Codex CLI on `PATH` (tested with 0.177.3 on macOS and 0.179.0
on Windows 11) · macOS or Windows.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

25 unit tests use in-process fakes — no Codex process and no model calls. CI runs on every
push and pull request.

## Limitations

No automatic reconnect, no `runs/` garbage collection yet, no command-level policy engine
(rely on approvals), and threads created without a Codex rollout cannot be resumed.
Interfaces may change with Codex protocol updates.

## License

[MIT](LICENSE) © 2026 EAnge1o · Not affiliated with OpenAI or Anthropic.
