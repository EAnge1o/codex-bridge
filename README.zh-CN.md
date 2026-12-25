# codex-bridge

[![tests](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/EAnge1o/codex-bridge/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](#环境要求)

[English](README.md) | **简体中文**

<p align="center"><img src="assets/poster.webp" alt="Any agent can operate Codex" width="900"></p>

> **任何 agent 都能操控 Codex。** 给它一句指令,它就能直接和 Codex 对话:派任务、看实时输出、检查结果、反复验证——Agent 是大脑,Codex 干活。

大多数 Codex 封装只是"发一个 prompt 就等结果"。**codex-bridge 是一层操作员(operator)**:
任何能执行 shell 的 agent 都能直接和一个 Codex 会话对话——派活、实时看每条命令和 diff、
中途插话或打断、代理审批、检查结果并纠正。Claude Code 是参考操作员,但没有任何 Claude
专属依赖。

## 特色

- 🧠 **任何 agent 都能当操作员。** Claude Code、其他 agent、脚本或你本人,用的都是同一套
  CLI。Agent 是大脑,Codex 干活。
- 🗣 **是对话,不是一次性 prompt。** 派任务、看实时输出、中途插话、审批、检查结果,直到
  结果正确。
- 👀 **终端实时观看。** 每条命令、diff 和消息都实时可见。
- 🔑 **自带 provider。** Codex 可以在 `~/.codex/config.toml` 里指向 OpenAI、第三方
  OpenAI 兼容 API Key、本地网关或代理。桥不接触任何凭据、自己不调用模型 API,也不要求
  OpenAI 登录;监督它的 agent 同样可以跑在任意 provider 上。
- 🕹 **真正的控制。** 插话、中断、压缩上下文、批准/拒绝工具调用,并能在另一个进程里带着
  原策略续跑线程。
- 🧾 **可审计。** 原始 JSONL 事件、可读 feed、逐轮 diff、审批、token 用量都在 `runs/` 下。

## 对话循环

给它一句指令,它就会直接和 Codex 对话:

1. **派活**:把任务交给一个 Codex 线程。
2. **盯输出**:实时看命令、文件改动和消息。
3. **介入**:跑偏时 steer、interrupt 或审批。
4. **验收**:检查 diff、重跑测试。
5. **迭代**:直到结果正确。

这个循环才是重点:agent 监督,Codex 执行。

## 实时观看

这是核心体验:Codex 干活,你盯着,需要时由 Claude(或你)介入。

```bash
# 跟随最近活跃的线程
cd runs && tail -f "$(ls -t */feed.log | head -1)"

# 或指定线程
tail -f runs/<thread-id>/feed.log
```

输出示例:

```
THREAD created id=019... name=bridge/add-tests
CMD start cmd=/bin/zsh -lc "pytest -q" cwd=/path/to/project
CMD end status=completed exit=0 dur=4210ms
FILE end status=completed paths=tests/test_utils.py
AGENT: 12 个测试全部通过。
TURN completed status=completed
```

## 快速开始

```bash
git clone https://github.com/EAnge1o/codex-bridge.git
cd codex-bridge

python3 codex-drive.py run \
  --cwd /path/to/project \
  --prompt "给 utils.py 补单元测试并运行。" \
  --name bridge/add-tests \
  --watch
```

另开一个终端跑上面的实时观看命令。Windows 用 `python`;若 npm 安装的 Codex 解析不到,
用 `CODEX_BIN` 指向 `codex.cmd` / `codex.exe`。

## 三种用法

### 1. 你自己盯着

用 `--watch` 启动任务,开着 `tail -f`,发现不对就用 `steer` / `interrupt` / `approve`
介入。

### 2. Claude 当操作员(参考工作流)

把任务简报交给 Claude,由它驱动 CLI。典型指令:

```text
用 codex-bridge 完成这个任务:<任务>。
工作目录:<路径>。
全程实时审查 Codex 的输出,独立验证结果;敏感操作先问我。
```

Claude 会自己执行 `run --watch`,读 `feed.log`,使用 `approvals` / `approve`、`wait`、
`steer`、`interrupt`、`compact`,并在每轮结束后自己重跑测试、看 diff,而不是相信 Codex
的自述。

### 3. 其他 agent / CI

CLI 就是接口:退出码有意义(`5` failed、`6` interrupted、`3` RPC 错误),
`--json-events` 在 stdout 输出 NDJSON,`wait --until turn_done|approval` 让编排变成
事件驱动。任何能执行 shell 的 agent 都能用。

## 命令

| 命令 | 用途 |
|---|---|
| `run --cwd DIR --prompt ...` | 新建线程并跑一个 turn。 |
| `run --thread ID --prompt ...` | 续跑线程,自动恢复策略。 |
| `run ... --watch` | turn 结束后保持 watcher,继续接受指令。 |
| `steer ID "文字"` | 向进行中的 turn 插话。 |
| `interrupt ID` | 中断当前 turn。 |
| `compact ID` | 压缩上下文。 |
| `send ID "文字"` | 向空闲线程发新消息。 |
| `status ID` | 线程状态、最后 turn、待审批数。 |
| `approvals ID [--json]` / `approve ID KEY accept\|decline` | 审批。 |
| `wait ID --until turn_done\|approval\|idle` | 阻塞等待条件。 |
| `threads [--all]` / `stop ID` | 列线程 / 停 watcher。 |

<details>
<summary>常用参数</summary>

`--sandbox read-only|workspace-write|danger-full-access`(新线程默认 `workspace-write`)、
`--approval on-request|never|untrusted`、`--reviewer user`、`--model`、`--effort`
(仅限模型声明的档位)、`--network`(按任务开启)、`--approval-timeout`(120s,超时拒绝;
提问类 300s)、`--approval-mode ask|accept|deny`、`--json-events`、`--watch`、`--deltas`、
`--stream-output`。

</details>

## 审批

审批请求在 feed 里以 `APPROVAL_REQ` 出现,可用 CLI 或 mailbox 回答:

```bash
python3 codex-drive.py approvals <thread-id>
python3 codex-drive.py approve <thread-id> <key> accept --reason "写测试是安全的"
```

超时默认拒绝。`acceptForSession` 是会话级授权,会打印警告,慎用。

## 工作方式

```
 Claude / 你 ── shell 命令 ──▶ codex-drive.py ── JSON-RPC ──▶ codex app-server
                                    │
                                    └─ runs/<thread>/  events.jsonl · feed.log
                                                        diff · 审批 · state.json
```

每个 watcher 拥有自己的嵌入式 `codex app-server` 子进程;线程由 Codex 持久化,所以另一个
进程可以续跑。Codex 对每条线程只允许一个写者,因此控制命令要么走存活 watcher 的 mailbox,
要么先停掉 watcher。

## 模型 provider(含第三方 API Key)

桥不处理模型认证。Codex 使用 `~/.codex/config.toml` 里配置的 provider——OpenAI、第三方
OpenAI 兼容 API Key、本地网关或代理都行。使用自定义 provider 时,`codex login status`
显示 "not logged in" 是正常的。监督它的 agent 同理,可以跑在任意 provider 上。所以整套
流程可以完全脱离 OpenAI,用自己的 Key 和端点运行。

如果使用本地网关,先在 `config.toml` 指向它并启动网关再跑任务。Windows 注意:Codex 在
Windows 上不强制沙箱的 `networkAccess`,因此 `--network` 实际是 no-op。

## 安全默认值

- 默认开沙箱;**网络默认关闭**,需要时按任务加 `--network`。
- 审批默认 fail-closed;操作员可以拒绝任何请求。
- 续跑自动恢复线程记录的 sandbox/approval 策略;显式参数优先。
- 单线程单写者——watcher 持有线程时,别用第二个 Bridge 进程或桌面端再打开同一条。
- 审计日志在 `runs/`(POSIX:目录 `0700`、文件 `0600`)。

## 环境要求

Python 3.9+(仅标准库)· `PATH` 中的 Codex CLI(macOS 0.177.3、Windows 11 0.179.0 实测)·
macOS 或 Windows。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

25 个单测使用进程内假连接,不启动 Codex、不消耗模型额度;CI 在每次 push/PR 时运行。

## 限制

暂无自动重连、`runs/` 垃圾回收与命令级策略引擎(依赖审批);没有 Codex rollout 的线程
无法续跑;接口可能随 Codex 协议变化。

## 许可证

[MIT](LICENSE) © 2026 EAnge1o · 与 OpenAI / Anthropic 无隶属关系。
