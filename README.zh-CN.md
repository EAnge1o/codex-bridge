# codex-bridge

[![tests](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](#环境要求)
[![platforms](https://img.shields.io/badge/platform-macOS%20%7C%20Windows-lightgrey.svg)](#平台差异)

[English](README.md) | **简体中文**

> 让 Claude 充当 Codex CLI 的"操作员":通过 `codex app-server` 协议实时审查、中途插话、代理审批、压缩上下文,并留下完整审计日志。

`codex-bridge` 是一个零依赖的 Python 驱动器。它把本地 [Codex CLI](https://github.com/openai/codex)
的 JSON-RPC app-server 变成一个可以**看、插话、打断、审批、压缩、续跑**的受控会话,
把 Codex 从"一次性执行器"变成可监督的工作进程。

本项目与 OpenAI / Anthropic 无隶属关系,只是围绕公开 Codex CLI 协议的操作层工具。

---

## 为什么需要它

Codex CLI 执行能力很强,但无头模式限制明显:

- `codex exec` 不能中途插话,也不能用程序回答审批请求;
- 没有面向操作员的审计日志(命令、diff、审批、token 用量);
- 续跑会话可能静默重置沙箱策略。

`codex-bridge` 补上这层控制面:

| | |
|---|---|
| 🔎 **实时审查** | 命令、文件改动、推理摘要、消息实时进入可读事件流。 |
| 🕹 **中途插话** | `turn/steer` 在**同一个 turn** 内注入指令。 |
| ⏹ **中断 / 压缩** | 随时中断失控的 turn;按需触发上下文压缩。 |
| 🛡 **审批代理** | 命令/文件/权限审批交给操作员;超时默认拒绝。 |
| ♻️ **策略安全续跑** | 跨进程续跑时保留 sandbox / approval 设置。 |
| 🧾 **可审计** | 原始 JSONL 事件、feed、diff、审批、token 用量、状态文件。 |

## 工作方式

```
                     shell 命令(run / steer / approve / wait ...)
  Claude / 你  ───────────────────────────────────────────────┐
                                                              ▼
                                                   codex-drive.py
                                                      │  JSON-RPC over stdio
                                                      ▼
                                             codex app-server(子进程)
                                                      │
                                                      ▼
                                       ~/.codex 中持久化的线程

  runs/<thread-id>/  events.jsonl · feed.log · mailbox.jsonl
                     approvals.jsonl · state.json · pending.json
                     meta.json · turn-<id>.diff · watcher.pid
```

每个 watcher 进程拥有自己的嵌入式 `codex app-server` 子进程;线程由 Codex 持久化,
因此可被另一个进程续跑。Codex 对每条线程强制**单写者**:控制命令要么走存活 watcher
的 mailbox,要么先停掉 watcher。

## 环境要求

- Python **3.9+**(仅标准库,无 pip 依赖)
- `PATH` 中可用的 Codex CLI(macOS **0.177.3**、Windows 11 **0.179.0** 实测)
- 在 `~/.codex/config.toml` 中配置好模型 provider(OpenAI 或兼容的本地网关)
- macOS / Windows(Linux 未实测)

## 快速开始

```bash
git clone https://github.com/EAnge1o/codex-bridge.git
cd codex-bridge

# 在项目目录中启动任务;--watch 让 watcher 在 turn 结束后继续待命
python3 codex-drive.py run \
  --cwd /path/to/project \
  --prompt "给 utils.py 补单元测试并运行。" \
  --name bridge/add-tests \
  --watch

# 另开终端跟事件流
tail -f runs/<thread-id>/feed.log
```

Windows 用 `python`。若 Codex 由 npm 安装且 `codex` shim 解析不到,用环境变量
`CODEX_BIN` 指向 `codex.cmd` / `codex.exe`。

事件流示例:

```
THREAD created id=019... name=bridge/add-tests
TURN started id=019...
CMD start cmd=/bin/zsh -lc "pytest -q" cwd=/path/to/project
CMD end status=completed exit=0 dur=4210ms
FILE end status=completed paths=tests/test_utils.py
AGENT: 12 个测试全部通过。
TURN completed status=completed
```

## 命令

| 命令 | 用途 |
|---|---|
| `run --cwd DIR --prompt ...` | 新建线程并跑一个 turn。 |
| `run --thread ID --prompt ...` | 续跑已有线程并开新 turn。 |
| `run ... --watch` | turn 结束后保持 watcher,等待 mailbox 指令。 |
| `steer ID "文字"` | 向进行中的 turn 插话。 |
| `interrupt ID` | 中断当前 turn。 |
| `compact ID` | 触发上下文压缩。 |
| `send ID "文字"` | 向空闲线程发送新消息。 |
| `status ID` | 线程状态、最后 turn、待审批数、watcher 是否存活。 |
| `approvals ID [--json]` | 列出待审批请求。 |
| `approve ID KEY accept\|decline [--reason ...]` | 批准/拒绝审批。 |
| `wait ID --until turn_done\|approval\|idle [--timeout 600]` | 阻塞等待条件(供 agent/CI 使用)。 |
| `threads [--all]` | 列出线程(默认只看 `bridge/*`)。 |
| `stop ID` | 停止 watcher。 |

### `run` 常用参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--sandbox` | 新线程 `workspace-write` | `read-only` / `workspace-write` / `danger-full-access`。 |
| `--approval` | `on-request` | 新线程的审批策略。 |
| `--reviewer` | `user` | 审批路由给操作员。 |
| `--model` / `--effort` | 取 Codex 配置 | 模型与推理强度(仅限该模型声明的档位)。 |
| `--network` | 关 | 仅对本任务开启沙箱网络。 |
| `--approval-timeout` | `120s` | 审批超时(提问类默认 300s),超时默认拒绝。 |
| `--approval-mode` | `ask` | `ask` / `accept` / `deny`;`accept` 风险高,慎用。 |
| `--json-events` | 关 | stdout 输出 NDJSON,便于程序解析。 |
| `--watch` | 关 | turn 结束后继续保持 watcher。 |

## 审批

审批请求以 `APPROVAL_REQ` 行出现,可用 CLI 或 mailbox 回答:

```bash
python3 codex-drive.py approvals <thread-id>
python3 codex-drive.py approve <thread-id> <key> accept --reason "写测试是安全的"
python3 codex-drive.py wait <thread-id> --until turn_done
```

mailbox 操作(每行一个 JSON,watcher 消费):

```json
{"op":"approve","id":"<key>","decision":"accept|acceptForSession|decline|cancel","reason":"可选"}
{"op":"steer","text":"..."}   {"op":"interrupt"}   {"op":"compact"}
{"op":"send","text":"..."}    {"op":"status"}      {"op":"stop"}
```

超时默认拒绝;**`acceptForSession` 是会话级授权**,会打印警告,请谨慎使用。

## 事件与审计

`feed.log` 使用 ISO 时间戳,同时输出到 stdout(`--json-events` 时改为 NDJSON):

| 行 | 含义 |
|---|---|
| `THREAD created/resumed/status=` | 线程生命周期与生效策略。 |
| `TURN started/completed status=` | turn 生命周期(`completed` / `failed` / `interrupted`)。 |
| `CMD start/end cmd=... exit=...` | 命令执行;失败附输出尾部。 |
| `FILE start/end paths=` | 文件改动。 |
| `DIFF updated (saved turn-<id>.diff)` | 本轮统一 diff 已保存。 |
| `AGENT` / `REASONING` / `PLAN` | 模型消息、推理摘要、计划。 |
| `APPROVAL_REQ / APPROVAL_PENDING / APPROVAL_SENT` | 审批生命周期(带 reason)。 |
| `USAGE last in=... cached=... out=...` | 每轮 token 用量。 |
| `ERROR` / `WARN` / `SERVER STDERR` / `CONNECTION closed` | 诊断信息。 |

所有入站/出站消息都写入 `events.jsonl` 供审计。

## 退出码

| 码 | 含义 |
|---|---|
| `0` | 成功(最后一个 turn completed)。 |
| `2` | 用法错误。 |
| `3` | RPC 错误(含 ctl 命令)。 |
| `4` | 连接断开。 |
| `5` | turn failed。 |
| `6` | turn interrupted。 |
| `wait` | `0` 条件满足;`1` 超时;`4` watcher 消失。 |

## 安全模型

- **沙箱**默认 `workspace-write`,命令在 Codex 沙箱内执行。
- **网络默认关闭**;`--network` 按任务开启。模型调用本身在沙箱外,不受影响。
- **审批默认 fail-closed**,超时拒绝(除非显式自动批准)。
- **续跑恢复策略**:从 `runs/<id>/meta.json` 恢复 sandbox / approval / reviewer;
  显式参数优先。Codex 自身在省略 `sandbox` 时会把 `thread/resume` 回落为 read-only,
  驱动会显式发送记录过的策略。
- **单线程单写者**:不要同时用两个 Bridge 进程或桌面端打开正在被 watcher 持有的线程。
- POSIX 下运行目录 `0700`、文件 `0600`;Windows 不实现 POSIX 权限位。

### 平台差异

| | macOS | Windows |
|---|---|---|
| 实测 | codex 0.177.3 | codex 0.179.0(npm) |
| 可执行文件解析 | `PATH` | `shutil.which`(PATHEXT)或 `CODEX_BIN` |
| 管道编码 | UTF-8 | UTF-8(控制台 `errors=replace`) |
| 关闭方式 | 关 stdin,再 terminate | 关 stdin,再 `taskkill /T /F` |
| 网络开关 | 沙箱强制 | **Windows 上未被 Codex 强制**(`--network` 为 no-op) |

## 测试

```bash
python3 -m unittest discover -s tests -v
```

25 个单测使用进程内假连接:不启动真实 Codex、不消耗模型额度。CI 见
[workflow](.github/workflows/tests.yml);Windows 会跳过 2 个 POSIX 权限测试。

## 状态与限制

这是一个有主见的操作员工具,不是 Codex 官方功能;接口可能随 Codex 协议变化。已知缺口:

- 没有自动重连;`CONNECTION closed` 后用 `run --thread` 恢复。
- 暂无 `runs/` 垃圾回收与日志轮转。
- 没有命令级策略引擎(如强制人工审核 `rm -rf` / `git push`),依赖审批与操作协议。
- 没有 rollout 的线程(创建但从未运行)无法续跑。
- 实测 provider 下没有原生 `web_search`;检索可走 shell 命令 + `--network`,
  或由操作员先搜索并把结果落盘。

## 操作员信任协议

把本项目用于 AI 监督工作流时,操作员应:

1. 写任务简报(目标/约束/验收标准),选择工作目录与沙箱。
2. 盯高信号事件;需要细节时读 `events.jsonl`。
3. 发现跑偏立即 `steer`,危险或严重偏离立即 `interrupt`。
4. **不要相信 agent 的自述**:每轮结束独立跑测试、看 diff、验证产物。
5. 敏感操作(删除、push、装包、越界写入)转问人类;无人值守时默认拒绝。
6. 保留 `runs/` 审计日志,便于复盘。

## 贡献

欢迎 issue 和 PR。提交前请先跑测试;改动尽量小。协议相关改动请用
`codex app-server generate-json-schema --out runs/schema` 对照最新 schema。

## 许可证

[MIT](LICENSE) © 2026 EAnge1o
