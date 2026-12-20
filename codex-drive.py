#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
codex-drive — Claude 操作员桥:通过 codex app-server daemon 实时操控 Codex。

用法速览:
  python3 codex-drive.py run --cwd DIR --prompt "..." [--name bridge/task] [--watch]
  python3 codex-drive.py run --thread ID --prompt "..."            # 续跑已有会话
  python3 codex-drive.py steer THREAD "text"                       # 运行中插话
  python3 codex-drive.py interrupt THREAD                          # 中断当前 turn
  python3 codex-drive.py compact THREAD                            # 手动压缩上下文
  python3 codex-drive.py status THREAD
  python3 codex-drive.py threads [--all]
  python3 codex-drive.py stop THREAD

协议:codex app-server (0.177.x) JSON-RPC v2,嵌入式 `codex app-server --listen stdio://`。

事件流:
  - 所有原始消息追加到 runs/<thread>/events.jsonl
  - 可读事件行:stdout 与 runs/<thread>/feed.log
  - 审批请求:stdout 打印 APPROVAL_REQ;通过 mailbox 回复
    runs/<thread>/mailbox.jsonl,每行一个 JSON:
      {"op":"approve","id":"<dump的approval key>","decision":"accept|decline|cancel|acceptForSession"}
      {"op":"steer","text":"..."}  {"op":"interrupt"}  {"op":"compact"}
      {"op":"send","text":"..."}   {"op":"stop"}
"""

import argparse
import collections
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
RUNS_DIR = BRIDGE_DIR / "runs"
CLIENT_NAME = "codex-bridge"
CLIENT_VERSION = "0.1.0"

EXIT_OK, EXIT_USAGE, EXIT_RPC, EXIT_EOF, EXIT_TURN_FAILED, EXIT_TURN_INTERRUPTED = 0, 2, 3, 4, 5, 6

# 桥能按协议回答的 server request 方法;其余一律回 -32601,避免把非审批请求
# (如 account/chatgptAuthTokens/refresh、attestation/generate)错当成审批回 decision。
APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
    "applyPatchApproval",
    "execCommandApproval",
}


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _sanitize_text(s):
    """清洗控制字符/ANSI;多行文本给续行加前缀,防止伪造 feed 行。"""
    if s is None:
        return ""
    s = ANSI_RE.sub("", str(s))
    s = "".join(ch for ch in s if ch in ("\n", "\t") or ord(ch) >= 32)
    parts = s.split("\n")
    if len(parts) > 1:
        s = parts[0] + "\n" + "\n".join("  | " + p for p in parts[1:])
    return s


def _write_secure(path, text):
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


THREAD_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def safe_thread_id(tid):
    """ctl 命令拼路径前校验 thread id,防止路径穿越。"""
    if not isinstance(tid, str) or not THREAD_ID_RE.match(tid):
        raise SystemExit("非法 thread id: %r" % (tid,))
    return tid.lower()


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


class RpcError(RuntimeError):
    def __init__(self, err):
        super().__init__(str(err))
        self.err = err


def codex_command():
    """定位 codex 可执行文件:CODEX_BIN 优先,其次 PATH。

    Windows 上 codex 是 .cmd 包装(npm shim),裸名字不会被 CreateProcess 解析,
    必须用 shutil.which(遵循 PATHEXT)拿到完整路径。
    """
    exe = os.environ.get("CODEX_BIN")
    if exe:
        return [exe]
    found = shutil.which("codex")
    return [found] if found else ["codex"]


class Conn:
    """与 app-server 的 JSON-RPC 连接。

    默认使用嵌入式 `codex app-server --listen stdio://`(实测 proxy 不转发 JSONL)。
    线程持久化在 CODEX_HOME,跨进程可用 thread/resume 续跑。
    """

    def __init__(self):
        cmd = codex_command() + ["app-server", "--listen", "stdio://"]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            bufsize=1,
        )
        self._next_id = 1
        self._waiters = {}          # id -> queue.Queue
        self._lock = threading.Lock()
        self.notifications = queue.Queue()
        self.server_requests = queue.Queue()
        self.stderr_lines = collections.deque(maxlen=400)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        try:
            for raw in self.proc.stdout:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    self.notifications.put({"method": "__bad_json__", "params": {"raw": raw}})
                    continue
                if "method" in msg:
                    if "id" in msg:
                        self.server_requests.put(msg)
                    else:
                        self.notifications.put(msg)
                else:
                    rid = msg.get("id")
                    with self._lock:
                        q = self._waiters.pop(rid, None)
                    if q is not None:
                        q.put(msg)
                    else:
                        self.notifications.put({"method": "__orphan__", "params": msg})
        finally:
            self.notifications.put({"method": "__eof__", "params": {}})

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                self.stderr_lines.append(line.rstrip())
        except Exception:
            pass

    def stderr_tail(self, n=20):
        return list(self.stderr_lines)[-n:]

    def _send(self, obj):
        data = json.dumps(obj, ensure_ascii=False)
        with self._lock:
            self.proc.stdin.write(data + "\n")
            self.proc.stdin.flush()

    def request(self, method, params=None, timeout=60):
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            q = queue.Queue()
            self._waiters[rid] = q
        self._send({"id": rid, "method": method, "params": params or {}})
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._waiters.pop(rid, None)
            raise RpcError("%s: timeout after %ss" % (method, timeout))
        if "error" in msg:
            raise RpcError("%s: %s" % (method, json.dumps(msg["error"], ensure_ascii=False)))
        return msg.get("result")

    def notify_server_request(self, rpc_id, payload):
        """回应服务端请求(审批等)。"""
        self._send({"id": rpc_id, "result": payload})

    def fail_server_request(self, rpc_id, code=-32601, message="unsupported by bridge"):
        self._send({"id": rpc_id, "error": {"code": code, "message": message}})

    def initialize(self):
        res = self.request("initialize", {
            "clientInfo": {"name": CLIENT_NAME, "title": "Claude operator bridge",
                           "version": CLIENT_VERSION},
            "capabilities": None,
        }, timeout=60)
        self._send({"method": "initialized"})
        return res

    def close(self):
        # 先关 stdin 让 app-server 优雅退出:强杀会留下 "already has an active writer"
        # 的陈旧锁,该线程之后 thread/resume 全部失败(Windows 实测)。
        try:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=10)
                return
            except subprocess.TimeoutExpired:
                pass
            if os.name == "nt":
                # npm shim 是 cmd.exe -> node -> codex.exe 的进程树,terminate 只杀 shim,
                # 必须按进程树终止,否则 app-server 子进程会成为孤儿。
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                               capture_output=True, text=True, timeout=10)
            else:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class Feed:
    """可读事件行:stdout + feed.log(持有文件句柄,逐行 flush)。"""

    def __init__(self, thread_dir=None, json_events=False):
        self.thread_dir = thread_dir
        self.log_path = (thread_dir / "feed.log") if thread_dir else None
        self.json_events = json_events
        self._fh = None

    def set_thread_dir(self, thread_dir):
        self.thread_dir = thread_dir
        self.log_path = thread_dir / "feed.log"
        self._fh = None

    def _ensure_fh(self):
        if self._fh is None and self.log_path:
            try:
                self._fh = open(self.log_path, "a", encoding="utf-8")
                os.chmod(self.log_path, 0o600)
            except OSError:
                self._fh = None
        return self._fh

    def line(self, text):
        text = _sanitize_text(text)
        iso = now_iso()
        stamped = "[%s] %s" % (iso, text)
        if self.json_events:
            print(json.dumps({"ts": iso, "ts_epoch": time.time(), "text": text},
                             ensure_ascii=False), flush=True)
        else:
            print(stamped, flush=True)
        fh = self._ensure_fh()
        if fh:
            try:
                fh.write(stamped + "\n")
                fh.flush()
            except OSError:
                pass

    def close(self):
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def _short(s, n=400):
    if s is None:
        return ""
    s = str(s).replace("\n", "\\n")
    return s if len(s) <= n else s[:n] + "...(%d chars)" % len(str(s))


def _thread_status_type(status):
    if isinstance(status, dict):
        return status.get("type", "?")
    return str(status)


def _append_jsonl(path, obj):
    try:
        existed = path.exists()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        if not existed:
            os.chmod(path, 0o600)
    except OSError:
        pass


class RunSession:
    """一次 run:负责事件流、审批、mailbox。"""

    def __init__(self, conn, args):
        self.conn = conn
        self.args = args
        self.thread_id = None
        self.thread_dir = None
        self.feed = Feed(json_events=bool(getattr(args, "json_events", False)))
        self.last_usage = None
        self._usage_turn = None
        self.current_turn_id = None
        self.turn_active = False
        self.turn_done = False
        self.last_turn = None
        self.pending = {}       # key -> dict(rpc_id, method, params, deadline, printed)
        self.mailbox_path = None
        self.mailbox_pos = 0
        self.stopping = False
        self.exit_code = EXIT_OK
        self.auto_mode = getattr(args, "approval_mode", "ask")

    # ---------- 路径与元数据 ----------

    def bind_thread(self, thread_id, extra_meta=None):
        self.thread_id = thread_id
        self.thread_dir = RUNS_DIR / thread_id
        self.thread_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.thread_dir, 0o700)
        except OSError:
            pass
        self.feed.set_thread_dir(self.thread_dir)
        self.mailbox_path = self.thread_dir / "mailbox.jsonl"
        self.mailbox_path.touch(exist_ok=True)
        try:
            os.chmod(self.mailbox_path, 0o600)
        except OSError:
            pass
        self.mailbox_pos = self.mailbox_path.stat().st_size
        self.state_path = self.thread_dir / "state.json"
        self.pending_path = self.thread_dir / "pending.json"
        _write_secure(self.thread_dir / "watcher.pid", str(os.getpid()))

        meta_path = self.thread_dir / "meta.json"
        existing = {}
        try:
            existing = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        now = time.time()
        resuming = bool(extra_meta and extra_meta.get("resumed"))
        network = bool(getattr(self.args, "network", False))
        fresh = {
            "thread_id": thread_id,
            "cwd": getattr(self.args, "cwd", None),
            "sandbox": getattr(self.args, "sandbox", None),
            "approval_policy": getattr(self.args, "approval", None),
            "approvals_reviewer": getattr(self.args, "reviewer", None),
            "model": getattr(self.args, "model", None),
            "effort": getattr(self.args, "effort", None),
            "network": True if network else (None if resuming else False),
            "name": getattr(self.args, "name", None),
            "pid": os.getpid(),
        }
        merged = dict(existing)
        for k, v in fresh.items():
            if v is not None:
                merged[k] = v
        if extra_meta:
            extra = dict(extra_meta)
            prompt = extra.pop("prompt", None)
            if prompt is not None and "prompt" not in merged:
                merged["prompt"] = prompt
            merged.update({k: v for k, v in extra.items() if v is not None})
        merged.setdefault("first_started_at", existing.get("started_at") or now)
        merged["last_started_at"] = now
        merged["starts"] = int(existing.get("starts") or 0) + 1
        _write_secure(meta_path, json.dumps(merged, ensure_ascii=False, indent=1))
        self.write_state()

    def write_raw(self, method, params, direction="in"):
        if self.thread_dir:
            _append_jsonl(self.thread_dir / "events.jsonl",
                          {"ts": time.time(), "dir": direction, "method": method, "params": params})

    def log_out(self, method, params):
        """记录出站请求(审计用)。"""
        self.write_raw(method, params, direction="out")

    def _pending_view(self, entry, full=False):
        view = {
            "key": entry.get("key"),
            "method": entry.get("method"),
            "requested_at": entry.get("requested_at"),
            "deadline": entry.get("deadline"),
        }
        if full:
            view["params"] = entry.get("params") or {}
        else:
            view["summary"] = _short(json.dumps(entry.get("params") or {}, ensure_ascii=False), 300)
        return view

    def write_state(self):
        """写 state.json / pending.json,供 status/approvals/wait 读取。"""
        if not getattr(self, "state_path", None):
            return
        state = {
            "thread_id": self.thread_id,
            "updated_at": time.time(),
            "updated_at_iso": now_iso(),
            "watcher_pid": os.getpid(),
            "watching": bool(getattr(self.args, "watch", False)),
            "turn_active": self.turn_active,
            "turn_done": self.turn_done,
            "current_turn_id": self.current_turn_id,
            "last_turn_status": (self.last_turn or {}).get("status"),
            "exit_code": self.exit_code,
            "pending_approvals": [self._pending_view(e) for e in self.pending.values()],
        }
        try:
            _write_secure(self.state_path, json.dumps(state, ensure_ascii=False, indent=1))
        except OSError:
            pass
        try:
            pending = [self._pending_view(e, full=True) for e in self.pending.values()]
            _write_secure(self.pending_path, json.dumps(pending, ensure_ascii=False, indent=1))
        except OSError:
            pass

    # ---------- 事件格式化 ----------

    def handle_notification(self, method, params):
        self.write_raw(method, params)
        if method == "__eof__":
            tail = self.conn.stderr_tail(15)
            for line in tail:
                self.feed.line("SERVER STDERR %s" % line)
            if tail and self.thread_dir:
                try:
                    _write_secure(self.thread_dir / "stderr.log",
                                  "\n".join(self.conn.stderr_tail(400)) + "\n")
                except OSError:
                    pass
            self.feed.line("CONNECTION closed (app-server EOF)")
            self.exit_code = EXIT_EOF
            self.stopping = True
            self.write_state()
            return
        if method in ("__bad_json__", "__orphan__"):
            if self.args.verbose:
                self.feed.line("DEBUG %s %s" % (method, _short(json.dumps(params), 300)))
            return

        if method == "thread/started":
            th = params.get("thread", {})
            self.feed.line("THREAD id=%s name=%s cwd=%s model=%s status=%s" % (
                th.get("id"), th.get("name"), th.get("cwd"),
                th.get("model"), _thread_status_type(th.get("status"))))
        elif method == "thread/status/changed":
            self.feed.line("THREAD status=%s" % _thread_status_type(params.get("status")))
        elif method == "thread/compacted":
            self.feed.line("COMPACTED thread=%s turn=%s" % (
                params.get("threadId"), params.get("turnId")))
        elif method == "turn/started":
            turn = params.get("turn", {})
            self.current_turn_id = turn.get("id")
            self.turn_active = True
            self.turn_done = False
            self.feed.line("TURN started id=%s" % turn.get("id"))
            self.write_state()
        elif method == "turn/completed":
            turn = params.get("turn", {})
            self.current_turn_id = turn.get("id")
            self.turn_active = False
            self.turn_done = True
            self.last_turn = turn
            err = turn.get("error")
            err_s = ""
            if err:
                if isinstance(err, dict):
                    err_s = " error=%s" % _short(err.get("message") or json.dumps(err, ensure_ascii=False), 300)
                else:
                    err_s = " error=%s" % _short(err, 300)
            status = turn.get("status")
            if status == "failed":
                self.exit_code = EXIT_TURN_FAILED
            elif status == "interrupted":
                self.exit_code = EXIT_TURN_INTERRUPTED
            elif status == "completed":
                self.exit_code = EXIT_OK
            self.feed.line("TURN completed id=%s status=%s%s" % (
                turn.get("id"), status, err_s))
            self.write_state()
        elif method == "turn/diff/updated":
            diff = params.get("diff") or ""
            if self.thread_dir:
                p = self.thread_dir / ("turn-%s.diff" % params.get("turnId", "unknown"))
                try:
                    _write_secure(p, diff)
                except OSError:
                    pass
            self.feed.line("DIFF updated %d chars (saved turn-%s.diff)" % (
                len(diff), params.get("turnId", "?")))
        elif method == "turn/plan/updated":
            steps = []
            for s in params.get("plan") or []:
                if isinstance(s, dict):
                    steps.append(s.get("step") or s.get("title") or json.dumps(s, ensure_ascii=False)[:60])
                else:
                    steps.append(str(s))
            if steps:
                self.feed.line("PLAN %s" % " | ".join(_short(x, 80) for x in steps))
        elif method == "item/started":
            item = params.get("item", {})
            t = item.get("type")
            if t == "commandExecution":
                self.feed.line("CMD start cmd=%s cwd=%s" % (
                    _short(item.get("command"), 300), item.get("cwd")))
            elif t == "fileChange":
                paths = self._change_paths(item.get("changes"))
                self.feed.line("FILE start paths=%s" % paths)
            elif t == "mcpToolCall":
                self.feed.line("MCP start server=%s tool=%s" % (item.get("server"), item.get("tool")))
            elif t == "webSearch":
                self.feed.line("WEBSEARCH q=%s" % _short(item.get("query"), 200))
            elif t == "agentMessage":
                self.feed.line("AGENT start item=%s" % item.get("id"))
            elif t == "plan":
                self.feed.line("PLAN start item=%s" % item.get("id"))
            elif t == "reasoning":
                pass
            elif t and t not in ("userMessage",):
                if self.args.verbose:
                    self.feed.line("ITEM start type=%s" % t)
        elif method == "item/completed":
            item = params.get("item", {})
            t = item.get("type")
            if t == "agentMessage":
                self.feed.line("AGENT: %s" % (item.get("text") or ""))
            elif t == "commandExecution":
                out = item.get("aggregatedOutput") or ""
                line = "CMD end status=%s exit=%s dur=%sms out=%dB" % (
                    item.get("status"), item.get("exitCode"),
                    item.get("durationMs"), len(out))
                self.feed.line(line)
                if item.get("status") in ("failed", "declined") or (item.get("exitCode") not in (None, 0)):
                    tail = out[-800:] if len(out) > 800 else out
                    if tail:
                        self.feed.line("CMD output tail:\n%s" % tail)
            elif t == "fileChange":
                self.feed.line("FILE end status=%s paths=%s" % (
                    item.get("status"), self._change_paths(item.get("changes"))))
                if self.args.verbose:
                    self.feed.line("FILE changes %s" % _short(json.dumps(item.get("changes"), ensure_ascii=False), 800))
            elif t == "reasoning":
                summary = item.get("summary") or []
                if summary:
                    self.feed.line("REASONING %s" % _short(" / ".join(str(x) for x in summary), 600))
            elif t == "plan":
                self.feed.line("PLAN: %s" % _short(item.get("text"), 800))
            elif t == "webSearch":
                res = item.get("results")
                n = len(res) if isinstance(res, list) else "?"
                self.feed.line("WEBSEARCH done q=%s results=%s" % (_short(item.get("query"), 200), n))
            elif t == "mcpToolCall":
                status = item.get("status")
                extra = ""
                if status not in ("completed", None):
                    extra = " error=%s" % _short(json.dumps(item.get("error"), ensure_ascii=False), 300)
                self.feed.line("MCP end server=%s tool=%s status=%s%s" % (
                    item.get("server"), item.get("tool"), status, extra))
            elif t == "contextCompaction":
                self.feed.line("CONTEXT compacted item=%s" % item.get("id"))
            elif t and t not in ("userMessage",):
                if self.args.verbose:
                    self.feed.line("ITEM end type=%s" % t)
        elif method == "item/agentMessage/delta":
            if self.args.deltas:
                sys.stderr.write(params.get("delta") or "")
                sys.stderr.flush()
        elif method == "item/commandExecution/outputDelta":
            if self.args.stream_output:
                sys.stderr.write(params.get("delta") or "")
                sys.stderr.flush()
        elif method == "item/reasoning/summaryTextDelta":
            if self.args.deltas:
                sys.stderr.write(params.get("delta") or "")
                sys.stderr.flush()
        elif method == "error":
            err = params.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            self.feed.line("ERROR thread=%s turn=%s willRetry=%s %s" % (
                params.get("threadId"), params.get("turnId"),
                params.get("willRetry"), _short(msg or json.dumps(err, ensure_ascii=False), 500)))
        elif method == "warning":
            self.feed.line("WARN %s" % _short(json.dumps(params, ensure_ascii=False), 400))
        elif method in ("configWarning", "deprecationNotice", "guardianWarning"):
            if self.args.verbose:
                self.feed.line("NOTE %s %s" % (method, _short(json.dumps(params, ensure_ascii=False), 300)))
        elif method == "serverRequest/resolved":
            self.feed.line("APPROVAL resolved id=%s" % params.get("requestId"))
            for k in list(self.pending):
                if self.pending[k].get("rpc_id") == params.get("requestId"):
                    self.pending.pop(k, None)
        elif method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage") or {}
            last = tu.get("last") or {}
            total = tu.get("total") or {}
            self.last_usage = tu
            key = params.get("turnId")
            if key != self._usage_turn:
                self._usage_turn = key
                self.feed.line(
                    "USAGE last in=%s cached=%s out=%s reason=%s total=%s | cumulative in=%s out=%s" % (
                        last.get("inputTokens"), last.get("cachedInputTokens"),
                        last.get("outputTokens"), last.get("reasoningOutputTokens"),
                        last.get("totalTokens"), total.get("inputTokens"),
                        total.get("outputTokens")))
            self.write_state()
        else:
            if self.args.verbose:
                self.feed.line("EVENT %s %s" % (method, _short(json.dumps(params, ensure_ascii=False), 300)))

    @staticmethod
    def _change_paths(changes):
        out = []
        for ch in changes or []:
            if isinstance(ch, dict):
                out.append(ch.get("path") or ch.get("file") or ch.get("filename") or "?")
            else:
                out.append(str(ch))
        return ",".join(out) if out else "-"

    # ---------- 审批 ----------

    def handle_server_request(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        rpc_id = msg.get("id")
        self.write_raw(method, params, direction="server-request")

        if method == "item/tool/call":
            # 动态工具由 host 提供,桥不支持
            self.conn.fail_server_request(rpc_id, -32601, "dynamic tool calls unsupported by bridge")
            self.feed.line("TOOLCALL unsupported name=%s" % params.get("tool"))
            return
        if method not in APPROVAL_METHODS:
            self.conn.fail_server_request(rpc_id, -32601, "unsupported server request: %s" % method)
            self.feed.line("SERVER_REQUEST unsupported method=%s -> -32601" % method)
            return

        key = params.get("approvalId") or params.get("itemId") or str(rpc_id)
        now = time.time()
        timeout = self.args.approval_timeout
        if method in ("item/tool/requestUserInput", "mcpServer/elicitation/request"):
            timeout = getattr(self.args, "approval_timeout_input", 300.0)
        entry = {
            "rpc_id": rpc_id, "method": method, "params": params, "key": key,
            "requested_at": now, "reminded_at": 0.0,
            "deadline": now + timeout, "timeout": timeout,
        }
        self.pending[key] = entry
        self.write_state()
        if self.thread_dir:
            _append_jsonl(self.thread_dir / "approvals.jsonl",
                          {"ts": time.time(), "event": "request", "key": key,
                           "method": method, "params": params})

        if method == "item/commandExecution/requestApproval":
            self.feed.line("APPROVAL_REQ key=%s method=%s cmd=%s cwd=%s kind=%s reason=%s" % (
                key, method, _short(params.get("command"), 300), params.get("cwd"),
                params.get("kind"), _short(params.get("reason"), 200)))
        elif method == "item/fileChange/requestApproval":
            self.feed.line("APPROVAL_REQ key=%s method=%s grantRoot=%s reason=%s" % (
                key, method, params.get("grantRoot"), _short(params.get("reason"), 200)))
        elif method == "item/permissions/requestApproval":
            self.feed.line("APPROVAL_REQ key=%s method=%s cwd=%s perms=%s reason=%s" % (
                key, method, params.get("cwd"),
                _short(json.dumps(params.get("permissions"), ensure_ascii=False), 400),
                _short(params.get("reason"), 200)))
        elif method == "item/tool/requestUserInput":
            qs = params.get("questions") or []
            parts = []
            for q in qs:
                if isinstance(q, dict):
                    opts = ",".join(str(o.get("label") if isinstance(o, dict) else o)
                                    for o in (q.get("options") or []))
                    parts.append("%s: %s [%s]" % (q.get("header"), q.get("question"), opts))
            self.feed.line("APPROVAL_REQ key=%s method=%s questions=%s" % (
                key, method, _short(" || ".join(parts), 600)))
        elif method == "mcpServer/elicitation/request":
            self.feed.line("APPROVAL_REQ key=%s method=%s server=%s" % (
                key, method, params.get("serverName")))
        elif method in ("applyPatchApproval", "execCommandApproval"):
            self.feed.line("APPROVAL_REQ key=%s method=%s reason=%s" % (
                key, method, _short(params.get("reason"), 200)))
        else:
            self.feed.line("APPROVAL_REQ key=%s method=%s (unknown type)" % (key, method))

        if self.auto_mode == "accept":
            self.resolve_approval(key, "accept")
        elif self.auto_mode == "deny":
            self.resolve_approval(key, "decline")

    def resolve_approval(self, key, decision, answers=None, reason=None):
        entry = self.pending.pop(key, None)
        if not entry:
            self.feed.line("APPROVAL_STALE key=%s decision=%s (not pending)" % (key, decision))
            return
        method = entry["method"]
        params = entry["params"]
        rpc_id = entry["rpc_id"]
        if decision == "acceptForSession":
            self.feed.line("WARN acceptForSession grants session-wide approval (key=%s)" % key)
        self.log_out("approval/respond", {
            "key": key, "method": method, "decision": decision,
            "answers": answers, "reason": reason})
        try:
            if method in ("item/commandExecution/requestApproval",
                          "item/fileChange/requestApproval",
                          "applyPatchApproval", "execCommandApproval"):
                if decision not in ("accept", "acceptForSession", "decline", "cancel"):
                    decision = "decline"
                self.conn.notify_server_request(rpc_id, {"decision": decision})
            elif method == "item/permissions/requestApproval":
                if decision in ("accept", "acceptForSession"):
                    payload = {"permissions": params.get("permissions") or {}}
                else:
                    payload = {"permissions": {}}
                self.conn.notify_server_request(rpc_id, payload)
            elif method == "item/tool/requestUserInput":
                if decision in ("accept", "acceptForSession") and isinstance(answers, dict):
                    self.conn.notify_server_request(rpc_id, {"answers": answers})
                else:
                    self.conn.notify_server_request(rpc_id, {"answers": {}})
            elif method == "mcpServer/elicitation/request":
                action = "accept" if decision in ("accept", "acceptForSession") else (
                    "cancel" if decision == "cancel" else "decline")
                payload = {"action": action}
                if action == "accept" and isinstance(answers, dict):
                    payload["content"] = answers
                self.conn.notify_server_request(rpc_id, payload)
            else:
                self.conn.notify_server_request(rpc_id, {"decision": "decline"})
        except Exception as e:  # noqa: BLE001
            eprint("[drive] 审批回复失败:", e)
        self.feed.line("APPROVAL_SENT key=%s decision=%s method=%s%s" % (
            key, decision, method, (" reason=%s" % _short(reason, 200)) if reason else ""))
        if self.thread_dir:
            _append_jsonl(self.thread_dir / "approvals.jsonl",
                          {"ts": time.time(), "event": "decision", "key": key,
                           "method": method, "decision": decision,
                           "answers": answers, "reason": reason})
        self.write_state()

    def expire_approvals(self):
        now = time.time()
        for key, entry in list(self.pending.items()):
            if now >= entry["deadline"]:
                self.feed.line("APPROVAL_TIMEOUT key=%s method=%s -> decline" % (key, entry["method"]))
                self.resolve_approval(key, "decline")
                continue
            requested_at = entry.get("requested_at") or now
            if now - requested_at >= 60 and now - entry.get("reminded_at", 0.0) >= 60:
                entry["reminded_at"] = now
                self.feed.line("APPROVAL_PENDING key=%s method=%s age=%ds deadline_in=%ds" % (
                    key, entry["method"], int(now - requested_at),
                    int(entry["deadline"] - now)))

    # ---------- mailbox ----------

    def poll_mailbox(self):
        if not self.mailbox_path or not self.mailbox_path.exists():
            return
        try:
            size = self.mailbox_path.stat().st_size
            if size < self.mailbox_pos:
                self.mailbox_pos = 0
            if size == self.mailbox_pos:
                return
            with open(self.mailbox_path, "rb") as f:
                f.seek(self.mailbox_pos)
                data = f.read()
        except OSError:
            return
        cut = data.rfind(b"\n")
        if cut < 0:
            return  # 只有半行,等写入方补完再消费
        complete = data[:cut + 1]
        self.mailbox_pos += len(complete)
        for raw in complete.splitlines():
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                op = json.loads(line)
            except Exception:
                self.feed.line("MAILBOX bad json: %s" % _short(line, 200))
                continue
            try:
                self.handle_mailbox_op(op)
            except RpcError as e:
                self.feed.line("MAILBOX op=%s failed: %s" % (op.get("op"), e))

    def handle_mailbox_op(self, op):
        kind = op.get("op")
        if kind == "approve":
            self.resolve_approval(op.get("id"), op.get("decision", "decline"),
                                  answers=op.get("answers"), reason=op.get("reason"))
        elif kind == "steer":
            if not self.turn_active or not self.current_turn_id:
                self.feed.line("MAILBOX steer rejected: no active turn (use send)")
                return
            params = {
                "threadId": self.thread_id,
                "expectedTurnId": self.current_turn_id,
                "input": [{"type": "text", "text": op.get("text", "")}],
            }
            self.log_out("turn/steer", params)
            res = self.conn.request("turn/steer", params)
            self.feed.line("STEER accepted turn=%s" % (res or {}).get("turnId"))
            self.write_state()
        elif kind == "interrupt":
            if not self.current_turn_id:
                self.feed.line("MAILBOX interrupt ignored: no turn")
                return
            params = {"threadId": self.thread_id, "turnId": self.current_turn_id}
            self.log_out("turn/interrupt", params)
            self.conn.request("turn/interrupt", params)
            self.feed.line("INTERRUPT requested turn=%s" % self.current_turn_id)
            self.write_state()
        elif kind == "compact":
            params = {"threadId": self.thread_id}
            self.log_out("thread/compact/start", params)
            self.conn.request("thread/compact/start", params)
            self.feed.line("COMPACT requested")
            self.write_state()
        elif kind == "send":
            if self.turn_active:
                self.feed.line("MAILBOX send rejected: turn active (use steer)")
                return
            params = {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": op.get("text", "")}],
            }
            self.log_out("turn/start", params)
            res = self.conn.request("turn/start", params)
            turn = (res or {}).get("turn") or {}
            self.current_turn_id = turn.get("id")
            self.turn_active = True
            self.turn_done = False
            self.feed.line("SEND started turn=%s" % self.current_turn_id)
            self.write_state()
        elif kind == "status":
            self.feed.line("STATUS thread=%s turn=%s active=%s pending_approvals=%s" % (
                self.thread_id, self.current_turn_id, self.turn_active, list(self.pending)))
            self.write_state()
        elif kind == "stop":
            self.feed.line("STOP requested")
            self.stopping = True
            self.write_state()
        else:
            self.feed.line("MAILBOX unknown op: %s" % _short(json.dumps(op, ensure_ascii=False), 200))

    # ---------- 主循环 ----------

    def loop(self):
        done_since = None
        while not self.stopping:
            drained = 0
            while drained < 200:
                msg = None
                try:
                    msg = self.conn.notifications.get_nowait()
                except queue.Empty:
                    break
                self.handle_notification(msg.get("method"), msg.get("params") or {})
                drained += 1
            while drained < 400:
                try:
                    req = self.conn.server_requests.get_nowait()
                except queue.Empty:
                    break
                self.handle_server_request(req)
                drained += 1
            self.poll_mailbox()
            self.expire_approvals()
            if not drained:
                time.sleep(0.05)
            if not self.args.watch:
                # 没有 --watch:turn 结束后留 0.5s 排空剩余消息再退出
                if not self.turn_active and self.turn_done:
                    if done_since is None:
                        done_since = time.time()
                    elif time.time() - done_since > 0.5:
                        break
                else:
                    done_since = None

    def cleanup(self):
        for key in list(self.pending):
            try:
                self.resolve_approval(key, "decline")
            except Exception:
                pass
        if self.thread_dir:
            try:
                (self.thread_dir / "watcher.pid").unlink()
            except OSError:
                pass
        try:
            self.write_state()
        except Exception:
            pass
        self.feed.close()


def network_sandbox_policy(base):
    """复制线程现有 sandbox 策略,仅把 networkAccess 翻成 true。"""
    if isinstance(base, dict) and base.get("type") in ("workspaceWrite", "readOnly"):
        p = dict(base)
        p["networkAccess"] = True
        return p
    return {"type": "workspaceWrite", "networkAccess": True}


SANDBOX_MODE_BY_TYPE = {
    "workspaceWrite": "workspace-write",
    "readOnly": "read-only",
    "dangerFullAccess": "danger-full-access",
}


def policy_mode(policy):
    if isinstance(policy, dict):
        return SANDBOX_MODE_BY_TYPE.get(policy.get("type"))
    return None


def resume_policy_params(thread_id):
    """从 runs/<id>/meta.json 恢复上次生效的策略。

    codex 的 thread/resume 在省略 sandbox 时会回落到 read-only,
    因此续跑时必须显式发送记录过的策略,否则 workspace-write 线程会被降级。
    返回 (thread_resume_params, turn_sandbox_policy, has_meta)。
    """
    if not isinstance(thread_id, str) or not THREAD_ID_RE.match(thread_id):
        return {}, None, False
    meta = _read_json(RUNS_DIR / thread_id.lower() / "meta.json") or {}
    eff = meta.get("effective_sandbox")
    params = {}
    mode = policy_mode(eff)
    if mode:
        params["sandbox"] = mode
    if meta.get("effective_approval_policy"):
        params["approvalPolicy"] = meta["effective_approval_policy"]
    if meta.get("effective_approvals_reviewer"):
        params["approvalsReviewer"] = meta["effective_approvals_reviewer"]
    turn_policy = None
    wants_network = bool(meta.get("network")) or bool(
        isinstance(eff, dict) and eff.get("networkAccess"))
    if wants_network:
        base = eff if isinstance(eff, dict) else {"type": "workspaceWrite"}
        turn_policy = network_sandbox_policy(base)
    return params, turn_policy, bool(eff is not None)


def fill_missing(params, defaults):
    """只填充用户没有显式指定的字段(显式参数优先)。"""
    for k, v in defaults.items():
        if k not in params:
            params[k] = v
    return params


def build_thread_params(args, for_resume=False):
    """构造 thread/start|resume 参数。

    新线程:未指定时套默认 workspace-write / on-request / user。
    续跑:只发送用户显式指定的字段,避免静默覆盖线程已有策略。
    """
    params = {}
    if args.cwd:
        params["cwd"] = str(Path(args.cwd).expanduser().resolve())
    sandbox = args.sandbox if args.sandbox is not None else (None if for_resume else "workspace-write")
    approval = args.approval if args.approval is not None else (None if for_resume else "on-request")
    reviewer = args.reviewer if args.reviewer is not None else (None if for_resume else "user")
    if sandbox is not None:
        params["sandbox"] = sandbox
    if approval is not None:
        params["approvalPolicy"] = approval
    if reviewer is not None:
        params["approvalsReviewer"] = reviewer
    if args.model:
        params["model"] = args.model
    return params


def cmd_run(args):
    prompt = args.prompt
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt:
        raise SystemExit("需要 --prompt 或 --prompt-file")

    if not args.thread:
        if not args.cwd:
            raise SystemExit("新会话需要 --cwd")
        cwd = Path(args.cwd).expanduser()
        if not cwd.is_dir():
            raise SystemExit("cwd 不存在: %s" % cwd)

    conn = Conn()
    session = RunSession(conn, args)

    def on_signal(signum, frame):  # noqa: ARG001
        session.stopping = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    try:
        session.feed.line("INIT %s v%s" % (CLIENT_NAME, CLIENT_VERSION))
        conn.initialize()

        restored_turn_policy = None
        if args.thread:
            overrides = []
            if args.sandbox is not None:
                overrides.append("sandbox=%s" % args.sandbox)
            if args.approval is not None:
                overrides.append("approval=%s" % args.approval)
            if args.reviewer is not None:
                overrides.append("reviewer=%s" % args.reviewer)
            if overrides:
                session.feed.line("WARN explicit policy overrides on resume: %s" %
                                  ", ".join(overrides))
            params = build_thread_params(args, for_resume=True)
            restored, restored_turn_policy, has_meta = resume_policy_params(args.thread)
            fill_missing(params, restored)
            if restored:
                session.feed.line("POLICY restored from meta: %s" %
                                  json.dumps(restored, ensure_ascii=False))
            else:
                session.feed.line(
                    "WARN no recorded policy in meta; codex defaults resume to read-only")
            params["threadId"] = args.thread
            res = conn.request("thread/resume", params, timeout=120)
            thread = (res or {}).get("thread") or {}
            thread_id = thread.get("id") or args.thread
            session.bind_thread(thread_id, {
                "resumed": True,
                "effective_sandbox": (res or {}).get("sandbox"),
                "effective_approval_policy": (res or {}).get("approvalPolicy"),
                "effective_approvals_reviewer": (res or {}).get("approvalsReviewer"),
            })
            session.log_out("thread/resume", params)
            session.feed.line("THREAD resumed id=%s name=%s effort=%s status=%s" % (
                thread_id, thread.get("name"),
                res.get("reasoningEffort") or thread.get("reasoningEffort"),
                _thread_status_type(thread.get("status"))))
            # 如果线程里已有进行中的 turn,继续订阅它
            for t in reversed(thread.get("turns") or []):
                if t.get("status") == "inProgress":
                    session.current_turn_id = t.get("id")
                    session.turn_active = True
                    break
        else:
            thread_params = build_thread_params(args)
            res = conn.request("thread/start", thread_params, timeout=120)
            thread = (res or {}).get("thread") or {}
            thread_id = thread.get("id")
            if not thread_id:
                raise RpcError("thread/start 未返回 thread.id")
            session.bind_thread(thread_id, {
                "effective_sandbox": (res or {}).get("sandbox"),
                "effective_approval_policy": (res or {}).get("approvalPolicy"),
                "effective_approvals_reviewer": (res or {}).get("approvalsReviewer"),
                "prompt": prompt,
            })
            session.log_out("thread/start", thread_params)
            name = args.name or ("bridge/%s" % Path(args.cwd).expanduser().name)
            name_params = {"threadId": thread_id, "name": name}
            session.log_out("thread/name/set", name_params)
            try:
                conn.request("thread/name/set", name_params)
            except RpcError as e:
                session.feed.line("WARN thread/name/set failed: %s" % e)
            session.feed.line("THREAD created id=%s name=%s model=%s provider=%s effort=%s sandbox=%s" % (
                thread_id, name, res.get("model"), res.get("modelProvider"),
                res.get("reasoningEffort"), res.get("sandbox")))

        if session.turn_active:
            raise SystemExit("线程已有进行中的 turn;请用 steer 插话,或等它结束后再 send")

        turn_params = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if args.effort:
            turn_params["effort"] = args.effort
        if args.network:
            turn_params["sandboxPolicy"] = network_sandbox_policy((res or {}).get("sandbox"))
            session.feed.line("NETWORK enabled sandboxPolicy=%s" %
                              json.dumps(turn_params["sandboxPolicy"], ensure_ascii=False))
        elif restored_turn_policy:
            turn_params["sandboxPolicy"] = restored_turn_policy
            session.feed.line("NETWORK preserved from meta sandboxPolicy=%s" %
                              json.dumps(restored_turn_policy, ensure_ascii=False))
        session.log_out("turn/start", turn_params)
        res = conn.request("turn/start", turn_params, timeout=120)
        turn = (res or {}).get("turn") or {}
        session.current_turn_id = turn.get("id")
        session.turn_active = True
        session.turn_done = False
        session.feed.line("TURN start requested id=%s effort=%s" % (
            session.current_turn_id, args.effort or "(thread default)"))

        session.loop()
    except RpcError as e:
        session.feed.line("RPC_ERROR %s" % e)
        session.exit_code = EXIT_RPC
    finally:
        session.cleanup()
        conn.close()
    return session.exit_code


# ---------------- ctl:一次性连接执行控制命令 ----------------

def pid_alive(pid):
    """跨平台进程存活检查。

    Windows 上不能用 os.kill(pid, 0):os.kill 对任意 pid 直接调 TerminateProcess,
    会把"检查"变成"杀死"。改用 OpenProcess + GetExitCodeProcess。
    """
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def watcher_alive(thread_id):
    thread_id = safe_thread_id(thread_id)
    pid_file = RUNS_DIR / thread_id / "watcher.pid"
    try:
        pid = int(pid_file.read_text().strip())
        return pid if pid_alive(pid) else None
    except (OSError, ValueError):
        return None


def queue_mailbox(thread_id, op):
    thread_id = safe_thread_id(thread_id)
    d = RUNS_DIR / thread_id
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    mb = d / "mailbox.jsonl"
    existed = mb.exists()
    with open(mb, "a", encoding="utf-8") as f:
        f.write(json.dumps(op, ensure_ascii=False) + "\n")
    if not existed:
        try:
            os.chmod(mb, 0o600)
        except OSError:
            pass


def log_out_event(thread_id, method, params):
    """ctl 直连路径的审计记录(线程目录存在时)。"""
    thread_id = safe_thread_id(thread_id)
    d = RUNS_DIR / thread_id
    if d.is_dir():
        _append_jsonl(d / "events.jsonl",
                      {"ts": time.time(), "dir": "out", "method": method, "params": params})


def ctl_connect():
    conn = Conn()
    conn.initialize()
    return conn


def guard_thread(conn, thread_id, force):
    res = conn.request("thread/read", {"threadId": thread_id})
    th = (res or {}).get("thread") or {}
    name = th.get("name") or ""
    if not force and not name.startswith("bridge/"):
        raise SystemExit("拒绝操作非本桥线程 %s (name=%r);如确需操作请加 --force" % (thread_id, name))
    return th


def guard_with_conn(thread_id, force):
    """一次性连接做权限检查并确保关闭。"""
    conn = ctl_connect()
    try:
        return guard_thread(conn, thread_id, force)
    finally:
        conn.close()


def active_turn_id(conn, thread_id):
    res = conn.request("thread/read", {"threadId": thread_id, "includeTurns": True}, timeout=120)
    th = (res or {}).get("thread") or {}
    for t in reversed(th.get("turns") or []):
        if t.get("status") == "inProgress":
            return t.get("id")
    return None


def cmd_steer(args):
    pid = watcher_alive(args.thread)
    if pid and not args.direct:
        guard_with_conn(args.thread, args.force)
        queue_mailbox(args.thread, {"op": "steer", "text": args.text})
        print("queued steer -> watcher pid=%s" % pid)
        return EXIT_OK
    conn = ctl_connect()
    try:
        guard_thread(conn, args.thread, args.force)
        tid = active_turn_id(conn, args.thread)
        if not tid:
            raise SystemExit("该线程当前没有进行中的 turn(用 run --thread 发送新消息)")
        params = {"threadId": args.thread, "expectedTurnId": tid,
                  "input": [{"type": "text", "text": args.text}]}
        log_out_event(args.thread, "turn/steer", params)
        res = conn.request("turn/steer", params)
        print("steer accepted turn=%s" % (res or {}).get("turnId"))
    finally:
        conn.close()
    return EXIT_OK


def cmd_interrupt(args):
    pid = watcher_alive(args.thread)
    if pid and not args.direct:
        guard_with_conn(args.thread, args.force)
        queue_mailbox(args.thread, {"op": "interrupt"})
        print("queued interrupt -> watcher pid=%s" % pid)
        return EXIT_OK
    conn = ctl_connect()
    try:
        guard_thread(conn, args.thread, args.force)
        tid = active_turn_id(conn, args.thread)
        if not tid:
            print("no active turn")
            return EXIT_OK
        params = {"threadId": args.thread, "turnId": tid}
        log_out_event(args.thread, "turn/interrupt", params)
        conn.request("turn/interrupt", params)
        print("interrupt requested turn=%s" % tid)
    finally:
        conn.close()
    return EXIT_OK


def cmd_compact(args):
    pid = watcher_alive(args.thread)
    if pid and not args.direct:
        guard_with_conn(args.thread, args.force)
        queue_mailbox(args.thread, {"op": "compact"})
        print("queued compact -> watcher pid=%s" % pid)
        return EXIT_OK
    conn = ctl_connect()
    try:
        guard_thread(conn, args.thread, args.force)
        # thread/compact/start 要求线程已加载进当前 app-server;新起的嵌入式实例里
        # 线程只是磁盘记录(codex 0.179 返回 "thread not found"),先 resume 加载。
        log_out_event(args.thread, "thread/resume", {"threadId": args.thread})
        conn.request("thread/resume", {"threadId": args.thread}, timeout=120)
        params = {"threadId": args.thread}
        log_out_event(args.thread, "thread/compact/start", params)
        conn.request("thread/compact/start", params)
        # 等 compaction turn 结束再关闭连接,否则关 stdin 会中止压缩
        deadline = time.time() + 180
        while time.time() < deadline:
            try:
                msg = conn.notifications.get(timeout=1)
            except queue.Empty:
                continue
            if msg.get("method") in ("thread/compacted", "turn/completed", "__eof__"):
                break
        print("compact requested")
    finally:
        conn.close()
    return EXIT_OK


def cmd_send(args):
    pid = watcher_alive(args.thread)
    if not pid:
        raise SystemExit("no live watcher; use: run --thread %s --prompt ..." % args.thread)
    guard_with_conn(args.thread, args.force)
    queue_mailbox(args.thread, {"op": "send", "text": args.text})
    print("queued send -> watcher pid=%s" % pid)
    return EXIT_OK


def cmd_status(args):
    tid = safe_thread_id(args.thread)
    st = _read_json(RUNS_DIR / tid / "state.json") or {}
    conn = ctl_connect()
    try:
        res = conn.request("thread/read", {"threadId": tid})
        th = (res or {}).get("thread") or {}
        print(json.dumps({
            "id": th.get("id"), "name": th.get("name"), "cwd": th.get("cwd"),
            "model": th.get("model"), "modelProvider": th.get("modelProvider"),
            "reasoningEffort": th.get("reasoningEffort"),
            "status": th.get("status"),
            "updatedAt": th.get("updatedAt"),
            "watcher_alive": watcher_alive(tid),
            "last_turn_status": st.get("last_turn_status"),
            "pending_approvals": len(st.get("pending_approvals") or []),
        }, ensure_ascii=False, indent=1))
    finally:
        conn.close()
    return EXIT_OK


def cmd_threads(args):
    conn = ctl_connect()
    try:
        res = conn.request("thread/list", {"limit": args.limit})
        data = (res or {}).get("data") or []
        for th in data:
            name = th.get("name") or ""
            if not args.all and not name.startswith("bridge/"):
                continue
            print("%s  %-10s %-32s %-6s %s" % (
                th.get("id"), _thread_status_type(th.get("status")),
                _short(name, 32), th.get("model") or "-", th.get("cwd") or "-"))
    finally:
        conn.close()
    return EXIT_OK


def cmd_stop(args):
    pid = watcher_alive(args.thread)
    if not pid:
        print("no live watcher for %s" % args.thread)
        return EXIT_OK
    queue_mailbox(args.thread, {"op": "stop"})
    print("stop queued -> watcher pid=%s" % pid)
    return EXIT_OK


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cmd_approvals(args):
    tid = safe_thread_id(args.thread)
    data = _read_json(RUNS_DIR / tid / "pending.json")
    if args.json:
        print(json.dumps(data if data is not None else [], ensure_ascii=False, indent=1))
        return EXIT_OK
    if not data:
        print("no pending approvals")
        return EXIT_OK
    now = time.time()
    for e in data:
        requested = e.get("requested_at") or now
        deadline = e.get("deadline") or now
        print("%s  %-44s age=%ds deadline_in=%ds" % (
            e.get("key"), e.get("method"), int(now - requested), int(deadline - now)))
    return EXIT_OK


def cmd_approve(args):
    tid = safe_thread_id(args.thread)
    pid = watcher_alive(tid)
    if not pid:
        raise SystemExit("no live watcher for %s" % tid)
    answers = None
    if args.answers:
        try:
            answers = json.loads(args.answers)
        except ValueError as e:
            raise SystemExit("--answers 需要合法 JSON: %s" % e)
    op = {"op": "approve", "id": args.key, "decision": args.decision}
    if args.reason:
        op["reason"] = args.reason
    if answers is not None:
        op["answers"] = answers
    queue_mailbox(tid, op)
    print("queued approve key=%s decision=%s -> watcher pid=%s" % (
        args.key, args.decision, pid))
    return EXIT_OK


def cmd_wait(args):
    tid = safe_thread_id(args.thread)
    if not watcher_alive(tid):
        raise SystemExit("no live watcher for %s" % tid)
    deadline = time.time() + args.timeout
    while True:
        st = _read_json(RUNS_DIR / tid / "state.json") or {}
        pending = st.get("pending_approvals") or []
        if args.until == "approval":
            met = bool(pending)
        elif args.until == "idle":
            met = (not st.get("turn_active")) and bool(st.get("turn_done"))
        else:
            met = bool(st.get("turn_done")) and not st.get("turn_active")
        if met:
            print(json.dumps(st, ensure_ascii=False, indent=1))
            return EXIT_OK
        if not watcher_alive(tid):
            print("watcher disappeared")
            return EXIT_EOF
        if time.time() >= deadline:
            print("TIMEOUT waiting for %s" % args.until)
            return 1
        time.sleep(0.5)


def main(argv=None):
    if os.name == "nt":
        # 中文 Windows 的默认管道编码是 cp936,agent 输出含 emoji 时 print 会抛
        # UnicodeEncodeError;feed.log/events 本身始终以 UTF-8 落盘。
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(prog="codex-drive.py", description="Claude operator bridge for Codex app-server")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="启动/续跑一个 turn 并流式输出事件")
    r.add_argument("--thread", help="已有线程 id(续跑)")
    r.add_argument("--cwd", help="新线程工作目录")
    r.add_argument("--sandbox", choices=["read-only", "workspace-write", "danger-full-access"],
                   help="新线程默认 workspace-write;续跑时仅在显式指定时覆盖")
    r.add_argument("--approval", choices=["untrusted", "on-request", "never"],
                   help="新线程默认 on-request;续跑时仅在显式指定时覆盖")
    r.add_argument("--reviewer", choices=["user", "auto_review", "guardian_subagent"],
                   help="新线程默认 user;续跑时仅在显式指定时覆盖")
    r.add_argument("--model")
    r.add_argument("--effort")
    r.add_argument("--network", action="store_true",
                   help="为本 turn 及后续 turn 的沙箱开启网络(默认关闭;只影响该任务)")
    r.add_argument("--name", help="线程名,默认 bridge/<cwd名>")
    r.add_argument("--prompt")
    r.add_argument("--prompt-file")
    r.add_argument("--watch", action="store_true", help="turn 结束后保持 watcher,接受 mailbox 指令")
    r.add_argument("--deltas", action="store_true", help="打印 agent/reasoning 增量文本")
    r.add_argument("--stream-output", action="store_true", help="打印命令输出增量")
    r.add_argument("--approval-timeout", type=float, default=120.0)
    r.add_argument("--approval-mode", default="ask", choices=["ask", "accept", "deny"])
    r.add_argument("--json-events", action="store_true",
                   help="stdout 输出 NDJSON(供程序解析);feed.log 仍为可读格式")
    r.add_argument("--approval-timeout-input", type=float, default=300.0,
                   help="requestUserInput/elicitation 的审批超时秒数(默认 300)")
    r.add_argument("--verbose", action="store_true")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("steer", help="向进行中的 turn 插话")
    s.add_argument("thread")
    s.add_argument("text")
    s.add_argument("--direct", action="store_true", help="绕过 watcher,用嵌入式 app-server 直接执行")
    s.add_argument("--force", action="store_true", help="允许操作非 bridge/ 线程")
    s.set_defaults(func=cmd_steer)

    i = sub.add_parser("interrupt", help="中断当前 turn")
    i.add_argument("thread")
    i.add_argument("--direct", action="store_true")
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_interrupt)

    c = sub.add_parser("compact", help="手动压缩线程上下文")
    c.add_argument("thread")
    c.add_argument("--direct", action="store_true")
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=cmd_compact)

    sd = sub.add_parser("send", help="向空闲线程发送新消息(watcher 存活时)")
    sd.add_argument("thread")
    sd.add_argument("text")
    sd.add_argument("--force", action="store_true")
    sd.set_defaults(func=cmd_send)

    st = sub.add_parser("status", help="查看线程状态")
    st.add_argument("thread")
    st.set_defaults(func=cmd_status)

    t = sub.add_parser("threads", help="列出线程")
    t.add_argument("--limit", type=int, default=30)
    t.add_argument("--all", action="store_true", help="包含非 bridge/ 线程")
    t.set_defaults(func=cmd_threads)

    sp = sub.add_parser("stop", help="停止 watcher")
    sp.add_argument("thread")
    sp.set_defaults(func=cmd_stop)

    av = sub.add_parser("approvals", help="列出待审批请求")
    av.add_argument("thread")
    av.add_argument("--json", action="store_true")
    av.set_defaults(func=cmd_approvals)

    apv = sub.add_parser("approve", help="批准/拒绝待审批请求")
    apv.add_argument("thread")
    apv.add_argument("key", help="APPROVAL_REQ 或 approvals 输出的 key")
    apv.add_argument("decision", choices=["accept", "acceptForSession", "decline", "cancel"])
    apv.add_argument("--reason")
    apv.add_argument("--answers", help="requestUserInput 的 answers JSON")
    apv.set_defaults(func=cmd_approve)

    w = sub.add_parser("wait", help="等待 turn 结束/出现审批/空闲")
    w.add_argument("thread")
    w.add_argument("--until", choices=["turn_done", "approval", "idle"], default="turn_done")
    w.add_argument("--timeout", type=float, default=600.0)
    w.set_defaults(func=cmd_wait)

    args = ap.parse_args(argv)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(RUNS_DIR, 0o700)
    except OSError:
        pass
    try:
        return args.func(args)
    except RpcError as e:
        eprint("RPC_ERROR %s" % e)
        return EXIT_RPC


if __name__ == "__main__":
    sys.exit(main())
