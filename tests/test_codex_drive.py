# -*- coding: utf-8 -*-
"""codex-bridge 单元测试(不启动真实 codex,不消耗模型额度)。

运行:python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("codex_drive", ROOT / "codex-drive.py")
cd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cd)

TID = "01234567-89ab-cdef-0123-456789abcdef"


def make_args(**kw):
    d = dict(cwd=None, sandbox=None, approval=None, reviewer=None, model=None, effort=None,
             network=False, name=None, approval_timeout=1.0, approval_timeout_input=2.0,
             approval_mode="ask", verbose=False, deltas=False, stream_output=False,
             watch=True, json_events=False)
    d.update(kw)
    return types.SimpleNamespace(**d)


class FakeConn:
    def __init__(self):
        self.calls = []

    def initialize(self):
        pass

    def close(self):
        pass

    def fail_server_request(self, rid, code, msg):
        self.calls.append(("fail", rid, code, msg))

    def notify_server_request(self, rid, payload):
        self.calls.append(("notify", rid, payload))

    def request(self, method, params=None, timeout=60):
        self.calls.append(("request", method, params))
        return {}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codex-bridge-test-")
        self._old_runs = cd.RUNS_DIR
        cd.RUNS_DIR = Path(self.tmp)
        self._buf = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self._buf)
        self._redirect.__enter__()

    def tearDown(self):
        self._redirect.__exit__(None, None, None)
        cd.RUNS_DIR = self._old_runs
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, *parts):
        return cd.RUNS_DIR.joinpath(*parts)

    def mode(self, p):
        return oct(os.stat(p).st_mode & 0o777)

    def bind(self, **kw):
        s = cd.RunSession(FakeConn(), make_args(**kw))
        s.bind_thread(TID, {"prompt": "hello"})
        self.addCleanup(s.feed.close)
        return s


class ThreadParamsTests(Base):
    def test_new_thread_defaults(self):
        p = cd.build_thread_params(make_args(), for_resume=False)
        self.assertEqual(p, {"sandbox": "workspace-write",
                             "approvalPolicy": "on-request",
                             "approvalsReviewer": "user"})

    def test_resume_omits_unspecified(self):
        self.assertEqual(cd.build_thread_params(make_args(), for_resume=True), {})

    def test_resume_explicit_override_only(self):
        p = cd.build_thread_params(make_args(sandbox="read-only"), for_resume=True)
        self.assertEqual(p, {"sandbox": "read-only"})


class ResumePolicyTests(Base):
    def _meta(self, **fields):
        self.path(TID).mkdir(parents=True)
        self.path(TID, "meta.json").write_text(json.dumps(fields))

    def test_policy_mode_mapping(self):
        self.assertEqual(cd.policy_mode({"type": "workspaceWrite"}), "workspace-write")
        self.assertEqual(cd.policy_mode({"type": "readOnly"}), "read-only")
        self.assertEqual(cd.policy_mode({"type": "dangerFullAccess"}), "danger-full-access")
        self.assertIsNone(cd.policy_mode({}))

    def test_restore_from_meta(self):
        self._meta(effective_sandbox={"type": "workspaceWrite", "networkAccess": True},
                   effective_approval_policy="never",
                   effective_approvals_reviewer="auto_review",
                   network=True)
        params, turn_policy, has_meta = cd.resume_policy_params(TID)
        self.assertEqual(params, {"sandbox": "workspace-write",
                                  "approvalPolicy": "never",
                                  "approvalsReviewer": "auto_review"})
        self.assertTrue(has_meta)
        self.assertEqual(turn_policy.get("type"), "workspaceWrite")
        self.assertTrue(turn_policy.get("networkAccess"))

    def test_no_meta(self):
        self.assertEqual(cd.resume_policy_params(TID), ({}, None, False))

    def test_invalid_thread_id_skips_meta(self):
        self.assertEqual(cd.resume_policy_params("../evil"), ({}, None, False))

    def test_explicit_flags_win(self):
        merged = cd.fill_missing({"sandbox": "read-only"},
                                 {"sandbox": "workspace-write",
                                  "approvalPolicy": "never"})
        self.assertEqual(merged, {"sandbox": "read-only", "approvalPolicy": "never"})


class ExitCodeTests(Base):
    def test_turn_status_mapping(self):
        s = cd.RunSession(FakeConn(), make_args())
        for status, code in (("completed", 0), ("failed", 5), ("interrupted", 6)):
            s.handle_notification("turn/completed", {"turn": {"id": "t", "status": status}})
            self.assertEqual(s.exit_code, code)

    def test_main_catches_rpc_error(self):
        class BadConn(FakeConn):
            def initialize(self):
                raise cd.RpcError("boom")

        old = cd.Conn
        cd.Conn = BadConn
        try:
            code = cd.main(["status", TID])
        finally:
            cd.Conn = old
        self.assertEqual(code, cd.EXIT_RPC)


class ServerRequestTests(Base):
    def test_unknown_request_gets_32601(self):
        fc = FakeConn()
        s = cd.RunSession(fc, make_args())
        s.handle_server_request({"id": 7,
                                 "method": "account/chatgptAuthTokens/refresh",
                                 "params": {}})
        self.assertEqual(fc.calls, [("fail", 7, -32601,
                                     "unsupported server request: account/chatgptAuthTokens/refresh")])

    def test_known_approval_roundtrip_with_reason(self):
        fc = FakeConn()
        s = cd.RunSession(fc, make_args())
        s.handle_server_request({"id": 8,
                                 "method": "item/commandExecution/requestApproval",
                                 "params": {"itemId": "k1", "command": "ls"}})
        self.assertIn("k1", s.pending)
        s.resolve_approval("k1", "accept", reason="ok")
        self.assertEqual(fc.calls[-1][0], "notify")
        self.assertEqual(fc.calls[-1][-1], {"decision": "accept"})


class AuditTests(Base):
    def test_meta_merge_keeps_prompt_and_first_start(self):
        s1 = cd.RunSession(FakeConn(), make_args())
        s1.bind_thread(TID, {"prompt": "first prompt"})
        s2 = cd.RunSession(FakeConn(), make_args())
        s2.bind_thread(TID, {"resumed": True})
        m = json.loads(self.path(TID, "meta.json").read_text())
        self.assertEqual(m["starts"], 2)
        self.assertEqual(m["prompt"], "first prompt")
        self.assertIn("first_started_at", m)

    def test_outbound_logging_from_direct_steer(self):
        cd.queue_mailbox(TID, {"op": "status"})

        class SteerConn(FakeConn):
            def request(self, method, params=None, timeout=60):
                if method == "thread/read":
                    if (params or {}).get("includeTurns"):
                        return {"thread": {"turns": [{"id": "turn1", "status": "inProgress"}]}}
                    return {"thread": {"name": "bridge/test"}}
                if method == "turn/steer":
                    return {"turnId": "turn1"}
                raise AssertionError(method)

        old = cd.Conn
        cd.Conn = SteerConn
        try:
            code = cd.cmd_steer(make_args(thread=TID, text="hi", direct=True, force=False))
        finally:
            cd.Conn = old
        self.assertEqual(code, cd.EXIT_OK)
        events = [json.loads(line) for line in
                  self.path(TID, "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(e.get("dir") == "out" and e.get("method") == "turn/steer"
                            for e in events))


@unittest.skipIf(os.name == "nt", "Windows 不实现 POSIX 权限位(chmod 只切换只读位)")
class PermissionTests(Base):
    def test_thread_dir_and_files(self):
        s = self.bind()
        base = self.path(TID)
        self.assertEqual(self.mode(base), "0o700")
        for name in ("meta.json", "state.json", "pending.json"):
            self.assertEqual(self.mode(base / name), "0o600")
        s.feed.line("x")
        self.assertEqual(self.mode(base / "feed.log"), "0o600")
        s.handle_notification("turn/diff/updated",
                              {"threadId": TID, "turnId": "t1", "diff": "+a\n"})
        self.assertEqual(self.mode(base / "turn-t1.diff"), "0o600")

    def test_queue_mailbox_perms(self):
        cd.queue_mailbox(TID, {"op": "status"})
        self.assertEqual(self.mode(self.path(TID)), "0o700")
        self.assertEqual(self.mode(self.path(TID, "mailbox.jsonl")), "0o600")


class MailboxTests(Base):
    def test_partial_line_not_consumed(self):
        s = self.bind()
        mb = self.path(TID, "mailbox.jsonl")
        with open(mb, "ab") as f:
            f.write(b'{"op":"status"')
        s.poll_mailbox()
        self.assertFalse(self.path(TID, "feed.log").exists())
        with open(mb, "ab") as f:
            f.write(b'}\n')
        s.poll_mailbox()
        self.assertIn("STATUS thread=", self.path(TID, "feed.log").read_text())


class SafetyTests(Base):
    def test_thread_id_validation(self):
        self.assertEqual(cd.safe_thread_id(TID), TID)
        for bad in ("../evil", "abc", "x/../y", "/etc/passwd"):
            with self.assertRaises(SystemExit):
                cd.safe_thread_id(bad)

    def test_json_events_and_sanitize(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            f = cd.Feed(self.path("feedtest"), json_events=True)
            f.line("a\x1b[31mb\nc")
            f.close()
        obj = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual(obj["text"], "ab\n  | c")
        self.assertIn("ts", obj)


class RuntimeTests(Base):
    def test_pid_alive_self(self):
        self.assertTrue(cd.pid_alive(os.getpid()))

    def test_pid_alive_bogus(self):
        self.assertFalse(cd.pid_alive(2 ** 31 - 1))

    def test_codex_command_env_override(self):
        old = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = r"C:\fake\codex.exe"
        try:
            self.assertEqual(cd.codex_command(), [r"C:\fake\codex.exe"])
        finally:
            if old is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old

    def test_codex_command_uses_which(self):
        old = os.environ.pop("CODEX_BIN", None)
        try:
            found = cd.shutil.which("codex")
            self.assertEqual(cd.codex_command(), [found] if found else ["codex"])
        finally:
            if old is not None:
                os.environ["CODEX_BIN"] = old


class CliTests(Base):
    def test_approvals_json(self):
        self.path(TID).mkdir(parents=True)
        pending = [{"key": "k1", "method": "m", "requested_at": time.time(),
                    "deadline": time.time() + 60, "params": {}}]
        self.path(TID, "pending.json").write_text(json.dumps(pending))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cd.cmd_approvals(make_args(thread=TID, json=True))
        self.assertEqual(code, cd.EXIT_OK)
        self.assertEqual(json.loads(buf.getvalue())[0]["key"], "k1")

    def test_wait_turn_done(self):
        self.path(TID).mkdir(parents=True)
        self.path(TID, "watcher.pid").write_text(str(os.getpid()))
        self.path(TID, "state.json").write_text(json.dumps(
            {"turn_active": False, "turn_done": True, "pending_approvals": []}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cd.cmd_wait(make_args(thread=TID, until="turn_done", timeout=0.5))
        self.assertEqual(code, cd.EXIT_OK)


if __name__ == "__main__":
    unittest.main()
