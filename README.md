# codex-bridge — Claude 操作员操控 Codex

`codex-drive.py` 通过 **codex app-server JSON-RPC 协议(v2)** 实时操控本机 Codex CLI。
Claude 扮演"用户/操作员":看实时事件流、中途插话、中断、触发压缩、代理审批,
每轮结果独立验证后才算数。

已验证环境:codex-cli 0.177.3(macOS x86_64),model provider 为本地 magpie 网关
(`http://127.0.0.1:3425`,provider 配置在 `~/.codex/config.toml`)。
Windows 11 + codex-cli 0.179.0 亦已实测通过(2026-12-20),差异见文末「Windows 部署」。

## 架构

- 每个 watcher 进程 spawn 一个 `codex app-server --listen stdio://` 子进程,
  以换行分隔的 JSON-RPC 通信。线程持久化在 `~/.codex`,`thread/resume` 可跨进程续跑。
- 运行目录 `runs/<thread-id>/`:
  - `events.jsonl` — 全部原始消息(审计用)
  - `feed.log` — 可读事件行(stdout 同款)
  - `mailbox.jsonl` — 操作指令(Claude 追加,watcher 消费)
  - `approvals.jsonl` — 审批请求与决定
  - `watcher.pid` / `meta.json` / `turn-<id>.diff`
- 注意:`codex app-server proxy` 实测不转发 JSONL,所以用嵌入式 `--listen stdio://`;
  不需要依赖共享 daemon(`app-server daemon` 是桌面端/TUI 用的)。

## 命令速查

```bash
# 新线程 + 一个 turn(前台流式,结束退出)
python3 codex-drive.py run --cwd DIR --prompt "..." --name bridge/<task>

# 常驻 watcher(turn 结束后仍接受 mailbox 指令)
python3 codex-drive.py run --cwd DIR --prompt "..." --name bridge/<task> --watch

# 跨进程续跑已有线程
python3 codex-drive.py run --thread <id> --prompt "..."

# 运行中控制(watcher 存活时经 mailbox,否则用嵌入式 app-server 直接执行)
python3 codex-drive.py steer <id> "文字"      # 同一 turn 内插话
python3 codex-drive.py interrupt <id>          # 中断当前 turn
python3 codex-drive.py compact <id>            # 手动压缩上下文
python3 codex-drive.py send <id> "文字"        # 空闲线程开新 turn
python3 codex-drive.py status <id>             # 线程状态
python3 codex-drive.py approvals <id> [--json] # 待审批列表
python3 codex-drive.py approve <id> <key> accept|decline [--reason ...]
python3 codex-drive.py wait <id> --until turn_done|approval|idle [--timeout 600]
python3 codex-drive.py threads [--all]         # 列出线程(默认只看 bridge/)
python3 codex-drive.py stop <id>               # 停 watcher
```

常用参数:`--sandbox read-only|workspace-write|danger-full-access`(新线程默认 workspace-write)、
`--approval on-request|never|untrusted`(新线程默认 on-request)、`--reviewer user`(新线程默认 user)、
`--model`、`--effort`、`--network`、`--approval-timeout`(默认 120s,超时默认拒绝)、
`--approval-mode ask|accept|deny`、`--json-events`(stdout 输出 NDJSON)、
`--approval-timeout-input`(requestUserInput 超时,默认 300s)、`--verbose`、`--deltas`、`--stream-output`。

## 续跑与退出码

- 续跑策略:`run --thread` 默认从 `runs/<id>/meta.json` 的 `effective_*` **恢复**线程上次生效的
  sandbox / approval / reviewer;显式传 `--sandbox`/`--approval`/`--reviewer` 会覆盖并打印 `WARN ...`。
  若 meta 缺失会打印 WARN——此时 codex 会把 resume 默认成 read-only。
- `--network` 状态也会随 meta 恢复(networkAccess=true 时自动加 turn 级 `sandboxPolicy`);
  显式 `--network` 优先。
- 退出码:`0` 正常;`2` 用法错误;`3` RPC 错误;`4` 连接中断;`5` turn failed;`6` turn interrupted。
  `--watch` 模式以最后一个 turn 的状态为准。
- `wait` 退出码:`0` 条件满足;`1` 超时;`4` watcher 消失。

## 指定模型与推理强度

- `--model <slug>`:指定模型(默认为 config.toml 中的 `hack/deepseek-v4-1-flash-261017`)。
- `--effort <level>`:指定推理强度;不传时沿用 config(CLI 与 app-server 实测默认 `max`)。
- 只能用 magpie 模型目录为该模型声明的档位:v4.1-flash 为 **low / high / max / ultra**,
  **没有 medium**(想要"中间档"用 high);`codex debug models` 可查任意模型的档位。
- 续跑同样可指定:`run --thread <id> --model ... --effort ...`(对下一轮生效)。
- mailbox 的 `send`/`steer` **不会**改强度;要换强度须停掉 watcher 后重新 `run --thread`。

用户对 Claude 的固定说法(可直接复制):

    用 codex-bridge 操控 codex 做这个任务:<任务>。
    工作目录:<路径>。
    这次用模型 <slug>,推理强度用 <low|high|max|ultra>。
    全程实时审查,按 README 的信任协议来。

## 网络沙箱(--network)

- 默认线程沙箱 `networkAccess=False`:codex 执行的 shell 命令**无法联网**(含 127.0.0.1),
  所以下载数据集、pip 安装、调用本地网关(127.0.0.1:3425)会失败或触发审批请求。
- 模型调用本身不受影响(发生在沙箱外,codex 与 magpie 的通信照常)。
- 需要联网的任务:启动时加 `--network`。驱动会复制该线程当前的 sandbox 策略,
  仅把 `networkAccess` 翻成 true,作为 turn 级 `sandboxPolicy` 传给 `turn/start`——
  **只对本任务生效**,不改 config.toml,不影响 TUI/桌面端或其他线程。
- 开启后普通联网命令不再逐一审批;越界写入等其余沙箱规则仍然有效。
- **操作约定**:检索、下载论文/数据集、调本地网关、跑实验这类需要联网的任务,
  由 Claude 在启动时自动加 `--network`,用户无需指定;纯写作/本地任务保持断网。
- 注:实测 app-server 线程**没有原生 `web_search` 工具**(模型回复 `NO-SEARCH-TOOL`,
  magpie 目录的 `supports_search_tool=true` 未真正接通)。codex 的检索需通过 shell 命令
  (curl 等)+ `--network`;或由 Claude 用自己的 WebSearch 检索后把结果存成本地文件交给 codex。

## mailbox 指令(每行一个 JSON)

```json
{"op":"approve","id":"<APPROVAL_REQ 里的 key>","decision":"accept|acceptForSession|decline|cancel","reason":"可选"}
{"op":"approve","id":"...","decision":"accept","answers":{"<questionId>":"..."}}
{"op":"steer","text":"..."}
{"op":"interrupt"}
{"op":"compact"}
{"op":"send","text":"..."}
{"op":"status"}
{"op":"stop"}
```

## feed.log 事件速查

时间戳为 ISO 格式(含日期,跨天可对齐)。`--json-events` 时 stdout 输出 NDJSON。

| 行 | 含义 |
|---|---|
| `THREAD created/resumed/status=` | 线程生命周期 |
| `TURN started/completed status=` | turn 生命周期(completed/failed/interrupted) |
| `CMD start cmd=... cwd=...` / `CMD end status= exit= dur=` | 命令执行(失败时附输出 tail) |
| `FILE start/end paths=` + `FILE changes`(verbose) | 文件改动 |
| `DIFF updated ... (saved turn-<id>.diff)` | 本轮累计 diff 已保存 |
| `AGENT: ...` | codex 最终/中间消息全文 |
| `REASONING ...` | 推理摘要(截断 600 字符) |
| `PLAN ...` | 计划更新 |
| `APPROVAL_REQ key=... method=...` | 待审批请求(见下) |
| `APPROVAL_PENDING ... age= deadline_in=` | 审批超过 60s 的提醒 |
| `APPROVAL_SENT key=... decision=...` / `APPROVAL_TIMEOUT` | 审批结果(可带 reason) |
| `USAGE last in=... cached=... out=... total=...` | 每轮 token 用量(按 turn 去重) |
| `SERVER STDERR ...` | 连接断开时 app-server stderr 尾部 |
| `COMPACT requested` / `CONTEXT compacted` / `COMPACTED` | 压缩 |
| `STEER accepted turn=` / `INTERRUPT requested` | 插话/中断 |
| `ERROR willRetry=` / `WARN` | 错误与警告 |
| `CONNECTION closed` | app-server 子进程退出(用 `run --thread` 恢复) |

## 操作员信任协议(Claude 执行)

1. 任务简报:目标 / 约束 / 验收标准;选 `--cwd` 与 sandbox;产物目录遵循
   `~/.codex/AGENTS.md`(`/Users/mac/codex projects/<任务名>/{work,outputs}/`)。
2. 后台启动 watcher,盯高信号事件:命令执行、文件改动、审批请求、错误、turn 完成;
   需要细节时读 `events.jsonl`。
3. 审查每一步:命令是否偏离任务、diff 是否合理;跑偏 `steer`,危险/严重偏离 `interrupt`。
4. 上下文变长 `compact`;Claude 自己也按需压缩自己的上下文。
5. **不信任 codex 自述**:每轮结束独立跑 `git diff`、测试、读产物验证;不通过 `send` 下一轮。
6. 敏感操作(删除关键文件、git push、装包、越界写入、网络提权)转问用户;
   用户不在场默认拒绝。`danger-full-access` 仅在用户明确要求时使用。
7. 收尾汇报:做了什么 / 亲自验证了什么 / 哪些没验证;保留 `runs/` 审计日志。

## 回退:无 daemon 的无头模式

```bash
codex exec --json --sandbox workspace-write -C DIR "任务"          # JSONL 事件流
codex exec resume <session-id> "纠正/继续"                          # 续跑(不能中途插话)
codex exec review                                                  # 代码审查
```

事件:`thread.started` / `turn.started` / `item.started|completed` / `turn.completed` /
`turn.failed` / `error`。此模式不支持 steer/interrupt/compact/审批代理。

## 故障排查

- **magpie 网关**:`lsof -nP -iTCP:3425 -sTCP:LISTEN`;挂了先恢复网关,codex 的每次模型调用都走它。
- `codex login status` 显示 Not logged in 是正常的(自定义 provider 用 bearer token)。
- `thread/resume` 的 "Full-history hydration is deprecated" 提示无害(仅 verbose 显示)。
- app-server 子进程崩溃:feed 出现 `CONNECTION closed`,直接 `run --thread <id>` 恢复。
- 协议参考:`runs/schema/`(`codex app-server generate-json-schema` 生成)。

## 已验证(2026-12-13)

- 冒烟:`run` 实时事件流 + 文件创建 + turn 完成
- `steer`:20s 长任务中插话,同一 turn 被采纳(创建了两个文件)
- `interrupt`:`sleep 30` 中中断,turn status=interrupted,后续文件未创建
- `compact`:触发 compaction turn,`contextCompaction` item 完成
- 审批:fileChange 拒绝/放行、命令提权拒绝、重复请求全部生效;拒绝后文件未创建、放行后文件创建
- `send`/`status`/`threads`/`stop`:正常
- 跨进程 `run --thread` 恢复并正确更新文件
- 网络沙箱:`--network` 下沙箱内 `curl 127.0.0.1:3425` 返回 HTTP 200;不开时同一命令 EXIT=7(连本地网关也拦截)
- 模型/强度:CLI 与 app-server 新建会话默认 `max`;显式 `--effort` 覆盖生效(一次误传 high 的案例已复盘)
- 审计修复(2026-12-20):`run --thread` 不再静默覆盖策略;turn failed/interrupted → exit 5/6
  (interrupt 场景实测 `WATCHER_EXIT=6`);未知 server request → `-32601`
- P1 补全(2026-12-20):出站请求/prompt/usage 进入审计;meta 合并保留原始信息;
  `approvals/approve/wait` CLI 与 `--json-events`;mailbox 半行安全、stderr 落盘、
  thread-id 校验、runs 根目录与线程目录 700、文件(含 diff)600;审批 CLI 端到端实测通过(
  `wait --until approval` → `approve accept` → `wait --until turn_done` → exit 0)
- 审计复核第二轮(2026-12-20):`main` 兜底 RpcError(所有 ctl 命令 exit 3,不再裸 traceback);
  `turn-*.diff` 走安全写;直连 `steer/interrupt/compact` 也记出站审计;`status` 不再输出 preview;
  `tests/` 与 GitHub Actions 落地
- resume 策略保持(2026-12-20):确认 codex resume 省略 sandbox 会回落 read-only
  (macOS 0.177.3 + Windows 0.179 实测);驱动改为从 meta 的 `effective_*` 恢复
  sandbox/approval/reviewer 与 `--network`,真实线程 `turn_context` 实测出现 5 个 write entry

## Windows 部署(2026-12-20 实测)

环境:Windows 11(Python 3.13.5)+ npm 全局 `@openai/codex@0.179.0` + Codex 桌面端共存,
provider 仍是 magpie 网关(`http://127.0.0.1:3425`)。

- **codex 可执行文件解析**:Windows 上 `codex` 是 npm 生成的 `codex.cmd`,裸名字不会被
  CreateProcess(Popen)找到。驱动用 `shutil.which("codex")`(遵循 PATHEXT)解析;
  也可用环境变量 `CODEX_BIN` 指定任意可执行文件。
- **npm 安装修复**:若 `codex --version` 报 `Missing optional dependency @openai/codex-win32-x64`,
  重装: `npm install -g @openai/codex@0.179.0`。
- **管道编码**:JSON-RPC 管道固定 UTF-8(中文 Windows 默认 cp936 会破坏中文输出);
  控制台输出用 `errors=replace`,避免 emoji 导致 print 崩溃。
- **必须优雅关闭 app-server**:先关 stdin,最多等 10s,超时才 `taskkill /T /F`。
  实测强杀会留下 `already has an active writer` 陈旧锁,该线程之后 `thread/resume` 永久失败;
  优雅关闭后跨进程续跑正常(空闲和 turn 中途 stop 两种场景都验证过)。
  若继承到这种线程:换新线程,或重启占用它的 Codex 进程,锁不会自己过期。
- **watcher 存活检查**:不能用 `os.kill(pid, 0)`——Windows 上它会直接 TerminateProcess 杀掉 watcher;
  改用 `OpenProcess` + `GetExitCodeProcess`。

Windows 上的行为差异:

- codex 的 `thread/resume` 在省略 sandbox 时会回落到 **read-only**(macOS 0.177.3 与 Windows 0.179 均实测)。
  驱动会从 `runs/<id>/meta.json` 自动恢复上次策略;若 meta 缺失会打印 WARN,
  此时请显式传 `--sandbox workspace-write` 续跑。
- 沙箱的文件限制生效(工作目录外写入触发审批),但 **networkAccess 在 Windows 未强制**:
  不开 `--network` 也能访问 127.0.0.1 和外网(实测 example.com HTTP 200),`--network` 目前是 no-op。
- POSIX 权限位(目录 700 / 文件 600)在 Windows 不生效,对应的 2 个单测自动跳过。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试使用进程内假连接,不启动真实 codex、不消耗模型额度;CI 见 `.github/workflows/tests.yml`。
Windows 上会跳过 2 个 POSIX 权限测试(其余测试跨平台)。
