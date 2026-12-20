# codex-bridge

[![tests](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](#requirements)
[![platforms](https://img.shields.io/badge/platform-macOS%20%7C%20Windows-lightgrey.svg)](#platform-notes)

**English** | [简体中文](README.zh-CN.md)

> Claude as the operator for Codex CLI: real-time review, mid-turn steering, approvals, compaction, and audit logs over the `codex app-server` protocol.

`codex-bridge` is a small, dependency-free Python driver that lets an AI supervisor
(or a human operator) control a local [Codex CLI](https://github.com/openai/codex)
session through its JSON-RPC app-server. It turns Codex from a one-shot executor into
something you can watch, steer, interrupt, approve, compact, and resume — with a
complete audit trail.

Not affiliated with OpenAI or Anthropic. This is an operator wrapper around the public
Codex CLI protocol.

---

## Why

Codex CLI executes well, but its headless paths are limited:

- `codex exec` cannot be steered mid-turn and cannot answer approval prompts programmatically.
- There is no built-in operator-grade audit log of commands, diffs, approvals, and token usage.
- Resuming a session can silently reset its sandbox policy.

`codex-bridge` adds that control plane:

| | |
|---|---|
| 🔎 **Real-time review** | Commands, file changes, reasoning summaries, and messages stream into a readable feed. |
| 🕹 **Mid-turn steering** | `turn/steer` injects guidance without starting a new turn. |
| ⏹ **Interrupt / compact** | Stop a runaway turn; compact context on demand. |
| 🛡 **Approval proxy** | Command / file-change / permission requests go to the operator; timeouts fail closed. |
| ♻️ **Policy-safe resume** | Continue a thread across processes without losing sandbox / approval settings. |
| 🧾 **Auditability** | Raw JSONL events, feed, diffs, approvals, token usage, and state files. |

## How it works

```
                    shell commands (run / steer / approve / wait ...)
  Claude / you  ──────────────────────────────────────────────┐
                                                               ▼
                                                    codex-drive.py
                                                       │  JSON-RPC over stdio
                                                       ▼
                                              codex app-server (child)
                                                       │
                                                       ▼
                                        persisted thread in ~/.codex

  runs/<thread-id>/  events.jsonl · feed.log · mailbox.jsonl
                     approvals.jsonl · state.json · pending.json
                     meta.json · turn-<id>.diff · watcher.pid
```

Each watcher process owns its own embedded `codex app-server` child. Threads are
persisted by Codex, so another process can resume them. Codex enforces a single writer
per thread, which is why control commands either go through the live watcher (mailbox)
or require it to be stopped first.

## Requirements

- Python **3.9+** (stdlib only — no pip dependencies)
- Codex CLI on `PATH` (tested with **0.177.3** on macOS and **0.179.0** on Windows 11)
- A model provider configured in `~/.codex/config.toml` (OpenAI, or any compatible
  local gateway; the driver only talks to the local app-server)
- macOS or Windows (Linux should work for the driver itself but is untested with Codex)

## Quick start

```bash
git clone https://github.com/EAnge1o/codex-bridge.git
cd codex-bridge

# start a task in a project directory; keep the watcher alive between turns
python3 codex-drive.py run \
  --cwd /path/to/project \
  --prompt "Add unit tests for utils.py and run them." \
  --name bridge/add-tests \
  --watch

# in another terminal, follow the readable event stream
tail -f runs/<thread-id>/feed.log
```

On Windows use `python` instead of `python3`. If Codex is installed through npm and the
`codex` shim is not resolved, point `CODEX_BIN` at `codex.cmd` or `codex.exe`.

Example feed:

```
THREAD created id=019... name=bridge/add-tests
TURN started id=019...
CMD start cmd=/bin/zsh -lc "pytest -q" cwd=/path/to/project
CMD end status=completed exit=0 dur=4210ms
FILE end status=completed paths=tests/test_utils.py
AGENT: All 12 tests pass.
TURN completed status=completed
```

## Commands

| Command | Purpose |
|---|---|
| `run --cwd DIR --prompt ...` | Start a new thread and one turn. |
| `run --thread ID --prompt ...` | Resume a thread and run a new turn. |
| `run ... --watch` | Keep the watcher alive after the turn for mailbox commands. |
| `steer ID "text"` | Inject input into the active turn. |
| `interrupt ID` | Cancel the active turn. |
| `compact ID` | Trigger context compaction. |
| `send ID "text"` | Start a new turn on an idle thread. |
| `status ID` | Thread state, last turn, pending approvals, watcher liveness. |
| `approvals ID [--json]` | List pending approval requests. |
| `approve ID KEY accept\|decline [--reason ...]` | Answer an approval request. |
| `wait ID --until turn_done\|approval\|idle [--timeout 600]` | Block until a condition (for agents/CI). |
| `threads [--all]` | List threads (defaults to `bridge/*`). |
| `stop ID` | Stop the watcher. |

### Key flags (for `run`)

| Flag | Default | Meaning |
|---|---|---|
| `--sandbox` | `workspace-write` (new threads) | `read-only`, `workspace-write`, `danger-full-access`. |
| `--approval` | `on-request` | Approval policy for new threads. |
| `--reviewer` | `user` | Route approvals to the operator. |
| `--model` / `--effort` | from Codex config | Model slug and reasoning effort (only advertised levels). |
| `--network` | off | Enable sandbox networking for this task only. |
| `--approval-timeout` | `120s` | Fail-closed approval timeout (`requestUserInput`: 300s). |
| `--approval-mode` | `ask` | `ask` (wait), `accept`, `deny` — `accept` is powerful, use with care. |
| `--json-events` | off | Emit NDJSON on stdout for machine consumption. |
| `--watch` | off | Stay alive after the turn. |

## Approvals

Approval requests appear as `APPROVAL_REQ` lines and can be answered via the CLI or a
small mailbox file:

```bash
python3 codex-drive.py approvals <thread-id>
python3 codex-drive.py approve <thread-id> <key> accept --reason "safe to write tests"
python3 codex-drive.py wait <thread-id> --until turn_done
```

Mailbox operations (one JSON object per line, consumed by the watcher):

```json
{"op":"approve","id":"<key>","decision":"accept|acceptForSession|decline|cancel","reason":"optional"}
{"op":"steer","text":"..."}   {"op":"interrupt"}   {"op":"compact"}
{"op":"send","text":"..."}    {"op":"status"}      {"op":"stop"}
```

Timeouts fail closed: unresolved approvals are declined after the timeout. `acceptForSession`
grants a session-wide approval and is logged with a warning.

## Events

`feed.log` uses ISO timestamps and is duplicated to stdout (`--json-events` switches stdout
to NDJSON). High-signal lines:

| Line | Meaning |
|---|---|
| `THREAD created/resumed/status=` | Thread lifecycle and resolved state. |
| `TURN started/completed status=` | Turn lifecycle (`completed` / `failed` / `interrupted`). |
| `CMD start/end cmd=... exit=...` | Command execution; failures include an output tail. |
| `FILE start/end paths=` | File changes. |
| `DIFF updated (saved turn-<id>.diff)` | Per-turn unified diff. |
| `AGENT: ...` / `REASONING ...` / `PLAN ...` | Model messages, summaries, plans. |
| `APPROVAL_REQ / APPROVAL_PENDING / APPROVAL_SENT` | Approval lifecycle (with reason). |
| `USAGE last in=... cached=... out=... total=...` | Token usage per turn. |
| `ERROR` / `WARN` / `SERVER STDERR` / `CONNECTION closed` | Diagnostics. |

Raw messages (inbound and outbound) are appended to `events.jsonl` for audit.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (last turn completed). |
| `2` | Usage error. |
| `3` | RPC error (including ctl commands). |
| `4` | Connection closed. |
| `5` | Turn failed. |
| `6` | Turn interrupted. |
| `wait` | `0` condition met, `1` timeout, `4` watcher disappeared. |

## Safety model

- **Sandbox** defaults to `workspace-write`; commands run under Codex's sandbox.
- **Network is off by default** (`--network` enables it per task). Model calls themselves
  happen outside the sandbox and are unaffected.
- **Approvals fail closed** unless explicitly auto-approved.
- **Resume restores policy** from `runs/<id>/meta.json`; explicit flags win. Codex itself
  defaults `thread/resume` to read-only when `sandbox` is omitted, so the driver sends the
  recorded policy explicitly.
- **One writer per thread.** Do not open the same thread from two Bridge processes or from
  the Codex desktop app while a watcher owns it.
- On POSIX, run directories are `0700` and files `0600`. Windows does not implement POSIX
  permission bits.

### Platform notes

| | macOS | Windows |
|---|---|---|
| Tested | codex 0.177.3 | codex 0.179.0 (npm) |
| Executable lookup | `PATH` | `shutil.which` (PATHEXT) or `CODEX_BIN` |
| Pipes | UTF-8 | UTF-8 (console `errors=replace`) |
| Shutdown | stdin EOF, then terminate | stdin EOF, then `taskkill /T /F` |
| Network flag | enforced by sandbox | **not enforced** by Codex on Windows (flag is a no-op) |

## Tests

```bash
python3 -m unittest discover -s tests -v
```

25 unit tests use in-process fakes: no real Codex process and no model calls. CI runs on
every push and pull request ([workflow](.github/workflows/tests.yml)). Windows skips the
two POSIX permission tests.

## Status and limitations

This is opinionated operator tooling, not an official Codex feature. Interfaces may change
with Codex protocol updates. Known gaps:

- No automatic reconnect; resume with `run --thread` after `CONNECTION closed`.
- No `runs/` garbage collection or log rotation yet.
- No command-level policy engine (e.g. force-review `rm -rf` / `git push`); rely on
  approvals and the operator protocol.
- Threads without a Codex rollout (e.g. created but never run) cannot be resumed.
- Native `web_search` is not available through the tested provider; use shell tools with
  `--network`, or have the operator fetch material first.

## Operator trust protocol

When using this project as an AI-supervised workflow, the operator should:

1. Write a brief (goal, constraints, acceptance criteria) and choose the workspace/sandbox.
2. Watch the high-signal feed; read `events.jsonl` when details matter.
3. Steer or interrupt as soon as work drifts.
4. Never trust the agent's self-report: re-run tests, inspect diffs, and verify artifacts.
5. Escalate sensitive operations (deletes, pushes, installs, out-of-workspace writes) to the
   human; deny by default when unattended.
6. Keep the audit logs under `runs/` for later review.

## Contributing

Issues and pull requests are welcome. Please run the test suite before sending a PR, and
keep changes small. Protocol changes should be checked against
`codex app-server generate-json-schema --out runs/schema`.

## License

[MIT](LICENSE) © 2026 EAnge1o
