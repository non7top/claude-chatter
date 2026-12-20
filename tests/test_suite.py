#!/usr/bin/env python3
"""
Comprehensive Test Suite for Claude Code Peer Messaging Protocol and Client Library (claude-chatter)
"""
import os
import re
import sys
import json
import socket
import time
import uuid
import hashlib
import asyncio
import tempfile
import atexit
import unittest
from unittest import mock
import subprocess
import io

# Isolate host-native test runs from real ~/.claude/chatter-messages.db
_suite_tmp_db_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("CHATTER_DB_PATH", os.path.join(_suite_tmp_db_dir.name, "test_suite_default.db"))
atexit.register(_suite_tmp_db_dir.cleanup)

# Ensure repo directory is in path and subprocess environment
_repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _repo_dir)
_curr_pythonpath = os.environ.get("PYTHONPATH", "")
os.environ["PYTHONPATH"] = f"{_repo_dir}:{_curr_pythonpath}" if _curr_pythonpath else _repo_dir
from claude_chatter import (
    AmbiguousSessionError,
    ClaudeClient,
    ClaudeMessagingProtocol,
    ClaudeWire,
    SessionNameInUseError,
    StorageError,
)
from claude_chatter.storage import MessageStore


class TestBridgeSessionManagement(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_session_mgmt.db")
        self.prev_db = os.environ.get("CHATTER_DB_PATH")
        os.environ["CHATTER_DB_PATH"] = self.db_path
        self.socket_path = os.path.join(self.tmp_dir.name, "test_session_mgmt.sock")
        self.bridge = ClaudeMessagingProtocol(bridge_socket_path=self.socket_path, db_path=self.db_path)

    async def asyncTearDown(self):
        self.bridge.cleanup_session_descriptor()
        self.bridge.cleanup_socket()
        if self.prev_db is not None:
            os.environ["CHATTER_DB_PATH"] = self.prev_db
        else:
            os.environ.pop("CHATTER_DB_PATH", None)
        self.tmp_dir.cleanup()

    async def test_session_descriptor_registration(self):
        """Verify session descriptor and key file creation & cleanup."""
        self.bridge.register_session_descriptor(session_name="test-bridge-suite")

        # Check files exist
        self.assertTrue(os.path.exists(self.bridge.session_json_path))
        self.assertTrue(os.path.exists(self.bridge.session_key_path))

        # Claude Code finds a peer's key as <pid>.<sha256 of the socket path>.key
        digest = hashlib.sha256(self.socket_path.encode("utf-8")).hexdigest()
        self.assertEqual(os.path.basename(self.bridge.session_key_path), f"{self.bridge.pid}.{digest}.key")

        # Check json content
        with open(self.bridge.session_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(data["name"], "test-bridge-suite")
            self.assertEqual(data["messagingSocketPath"], self.socket_path)

        # Check key content
        with open(self.bridge.session_key_path, "r", encoding="utf-8") as f:
            key_data = json.load(f)
            self.assertEqual(key_data["peerToken"], self.bridge.registered_token)

        # Cleanup
        self.bridge.cleanup_session_descriptor()
        self.assertFalse(os.path.exists(self.bridge.session_json_path))
        self.assertFalse(os.path.exists(self.bridge.session_key_path))

    async def test_session_descriptor_pid_fields_match_real_kernel_values(self):
        """Verify pidDomain/procStart are the real kernel-reported values a
        native Claude Code session writes (machine-id + PID-namespace inode;
        /proc/<pid>/stat's starttime field), not placeholders derived from
        the literal pid - a real session's descriptor was observed to reject
        cross-session delivery to a bridge using the old placeholder shape."""
        self.bridge.register_session_descriptor(session_name="test-pid-fields")
        try:
            with open(self.bridge.session_json_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            try:
                with open("/etc/machine-id", "r", encoding="utf-8") as f:
                    machine_id = f.read().strip()
            except OSError:
                machine_id = "local"  # e.g. inside this project's own minimal test container
            ns_part = os.readlink(f"/proc/{os.getpid()}/ns/pid").split(":", 1)[1]
            self.assertEqual(data["pidDomain"], f"linux:{machine_id}:pid:{ns_part}")

            with open(f"/proc/{os.getpid()}/stat", "r", encoding="utf-8") as f:
                expected_proc_start = f.read().rsplit(")", 1)[1].split()[19]
            self.assertEqual(data["procStart"], expected_proc_start)
            self.assertNotEqual(data["procStart"], str(os.getpid()))

            with open(self.bridge.session_key_path, "r", encoding="utf-8") as f:
                key_data = json.load(f)
            self.assertEqual(key_data["procStart"], data["procStart"])
        finally:
            self.bridge.cleanup_session_descriptor()

    def _name_file(self, project_path):
        digest = hashlib.sha1(project_path.encode("utf-8")).hexdigest()[:8]
        return os.path.expanduser(f"~/.claude/chatter-session-names/{digest}.name")

    def _client(self, **kwargs):
        client = ClaudeMessagingProtocol(**kwargs)
        self.addCleanup(client.store.close)
        return client

    async def test_default_name_is_basename_plus_two_random_chars_and_persisted(self):
        workspace = tempfile.mkdtemp(prefix="persist_name_test_")
        old_cwd = os.getcwd()
        os.chdir(workspace)
        try:
            first = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "p1.sock"))
            self.assertRegex(first.session_name, rf"^{re.escape(os.path.basename(workspace))}-[a-z0-9]{{2}}$")
            with open(self._name_file(workspace), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), first.session_name)

            second = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "p2.sock"))
            self.assertEqual(second.session_name, first.session_name)
        finally:
            os.chdir(old_cwd)
            if os.path.exists(self._name_file(workspace)):
                os.remove(self._name_file(workspace))

    async def test_rename_overwrites_the_persisted_name(self):
        workspace = tempfile.mkdtemp(prefix="persist_name_test_")
        old_cwd = os.getcwd()
        os.chdir(workspace)
        try:
            first = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "p1.sock"))
            first.persist_default_session_name("gwen")
            second = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "p2.sock"))
            self.assertEqual(second.session_name, "gwen")
        finally:
            os.chdir(old_cwd)
            if os.path.exists(self._name_file(workspace)):
                os.remove(self._name_file(workspace))

    async def test_project_path_comes_from_env_or_explicit(self):
        project = tempfile.mkdtemp(prefix="project_")
        try:
            with mock.patch.dict(os.environ, {"CHATTER_PROJECT_PATH": project}):
                protocol = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "a.sock"))
            self.assertRegex(protocol.session_name, rf"^{re.escape(os.path.basename(project))}-[a-z0-9]{{2}}$")
            self.assertTrue(os.path.exists(self._name_file(project)))
        finally:
            if os.path.exists(self._name_file(project)):
                os.remove(self._name_file(project))

    async def test_stored_name_in_use_by_a_live_session_gets_a_fresh_unpersisted_suffix(self):
        workspace = tempfile.mkdtemp(prefix="name_clash_test_")
        old_cwd = os.getcwd()
        os.chdir(workspace)
        sessions_dir = self.bridge.sessions_dir
        os.makedirs(sessions_dir, exist_ok=True)
        other = subprocess.Popen(["sleep", "30"])
        other_json = os.path.join(sessions_dir, f"{other.pid}.clash-test.json")
        try:
            first = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "c1.sock"))
            stored = first.session_name
            with open(other_json, "w", encoding="utf-8") as f:
                json.dump({"pid": other.pid, "name": stored}, f)
            clashing = self._client(bridge_socket_path=os.path.join(self.tmp_dir.name, "c2.sock"))
            self.assertNotEqual(clashing.session_name, stored)
            with open(self._name_file(workspace), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), stored)
        finally:
            other.kill()
            other.wait()
            os.chdir(old_cwd)
            for path in (other_json, self._name_file(workspace)):
                if os.path.exists(path):
                    os.remove(path)

    async def test_dead_session_purging(self):
        """Verify purging of dead session descriptors and key files."""
        sessions_dir = self.bridge.sessions_dir
        os.makedirs(sessions_dir, exist_ok=True)

        fake_pid = 9999999
        fake_json = os.path.join(sessions_dir, f"{fake_pid}.json")
        fake_key = os.path.join(sessions_dir, f"{fake_pid}.abcd1234key.key")

        with open(fake_json, "w", encoding="utf-8") as f:
            json.dump({"pid": fake_pid, "messagingSocketPath": "/tmp/fake.sock", "name": "dead-session"}, f)

        with open(fake_key, "w", encoding="utf-8") as f:
            json.dump({"peerToken": "fake_token", "procStart": str(fake_pid)}, f)

        self.assertTrue(os.path.exists(fake_json))
        self.assertTrue(os.path.exists(fake_key))

        # Run verification and purging
        await self.bridge.verify_and_purge_sessions()

        self.assertFalse(os.path.exists(fake_json))
        self.assertFalse(os.path.exists(fake_key))


class TestUnreadMessages(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "unread_test.db")
        self.bridge = ClaudeMessagingProtocol(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "test.sock"),
            db_path=self.db_path
        )

    async def asyncTearDown(self):
        self.bridge.cleanup_socket()
        self.tmp_dir.cleanup()

    async def test_get_unread_messages_marks_read_and_excludes_outbound(self):
        """Verify get_unread_messages returns only unread inbound entries, marks
        them read by default, and never surfaces our own outbound dispatch
        confirmations (which share the same response_store but aren't inbox
        items)."""
        self.bridge.response_store["out_1"] = {
            "direction": "outbound", "status": "dispatched", "content": "hi"
        }
        self.bridge.response_store["in_1"] = {
            "direction": "inbound", "read": False, "sender": "peer-a",
            "content": "first", "timestamp": 1.0
        }
        self.bridge.response_store["in_2"] = {
            "direction": "inbound", "read": False, "sender": "peer-b",
            "content": "second", "timestamp": 2.0
        }

        unread = self.bridge.get_unread_messages()
        self.assertEqual(list(unread.keys()), ["in_1", "in_2"])
        self.assertTrue(self.bridge.response_store["in_1"]["read"])
        self.assertTrue(self.bridge.response_store["in_2"]["read"])

        # A second call should now return nothing - already marked read.
        self.assertEqual(self.bridge.get_unread_messages(), {})

    async def test_get_unread_messages_peek_without_consuming(self):
        """Verify mark_read=False lets a caller peek without consuming."""
        self.bridge.response_store["in_1"] = {
            "direction": "inbound", "read": False, "sender": "peer-a",
            "content": "first", "timestamp": 1.0
        }
        unread = self.bridge.get_unread_messages(mark_read=False)
        self.assertEqual(list(unread.keys()), ["in_1"])
        self.assertFalse(self.bridge.response_store["in_1"]["read"])
        # still there on the next real read
        self.assertEqual(list(self.bridge.get_unread_messages().keys()), ["in_1"])


class TestMessagePersistenceAndSQLite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_messages.db")
        self.sock_path = os.path.join(self.tmp_dir.name, "test_bridge.sock")
        self.session_name = "test-session-persist"

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_inbound_message_persists_across_bridge_restart(self):
        bridge1 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        server_task = asyncio.create_task(bridge1.start_bridge_listener())
        await asyncio.sleep(0.1)

        reader, writer = await asyncio.open_unix_connection(self.sock_path)
        msg_id = "persist_in_1"
        frame = {
            "msgV": 1,
            "msg_id": msg_id,
            "type": "user",
            "message": {
                "role": "user",
                "content": "Hello from peer"
            },
            "sender": "sender_session"
        }
        writer.write((json.dumps(frame) + "\n").encode("utf-8"))
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.close()
        await writer.wait_closed()

        self.assertIn(msg_id, bridge1.response_store)
        self.assertFalse(bridge1.response_store[msg_id]["read"])

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass
        bridge1.cleanup_socket()

        bridge2 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        self.assertIn(msg_id, bridge2.response_store)
        unread = bridge2.get_unread_messages(mark_read=False)
        self.assertIn(msg_id, unread)
        self.assertEqual(unread[msg_id]["content"], "Hello from peer")
        self.assertEqual(unread[msg_id]["sender"], "sender_session")
        self.assertFalse(unread[msg_id]["read"])

        consumed = bridge2.get_unread_messages(mark_read=True)
        self.assertIn(msg_id, consumed)
        self.assertTrue(bridge2.response_store[msg_id]["read"])
        bridge2.cleanup_socket()

        bridge3 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        self.assertEqual(bridge3.get_unread_messages(), {})
        self.assertIn(msg_id, bridge3.response_store)
        self.assertTrue(bridge3.response_store[msg_id]["read"])
        bridge3.cleanup_socket()

    async def test_outbound_message_persists_across_restart(self):
        bridge1 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        bridge1.response_store["out_persist_1"] = {
            "direction": "outbound",
            "status": "dispatched",
            "content": "outbound message test",
            "timestamp": time.time()
        }
        bridge1.cleanup_socket()

        bridge2 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        self.assertIn("out_persist_1", bridge2.response_store)
        self.assertEqual(bridge2.response_store["out_persist_1"]["content"], "outbound message test")
        self.assertEqual(bridge2.get_unread_messages(), {})
        bridge2.cleanup_socket()

    async def test_session_isolation(self):
        bridge_a = ClaudeMessagingProtocol(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "a.sock"),
            session_name="session-a",
            db_path=self.db_path
        )
        bridge_a.response_store["msg_a"] = {
            "direction": "inbound",
            "read": False,
            "content": "message for A",
            "timestamp": time.time()
        }
        bridge_a.cleanup_socket()

        bridge_b = ClaudeMessagingProtocol(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "b.sock"),
            session_name="session-b",
            db_path=self.db_path
        )
        self.assertNotIn("msg_a", bridge_b.response_store)
        self.assertEqual(bridge_b.get_unread_messages(), {})
        bridge_b.cleanup_socket()

    async def test_rename_session_migrates_persisted_messages(self):
        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name="old-name",
            db_path=self.db_path
        )
        bridge.response_store["renamed_msg"] = {
            "direction": "inbound",
            "read": False,
            "content": "rename test",
            "timestamp": time.time()
        }
        bridge.rename_session_in_store("old-name", "new-name")
        bridge.cleanup_socket()

        bridge_restarted = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name="new-name",
            db_path=self.db_path
        )
        self.assertIn("renamed_msg", bridge_restarted.response_store)
        self.assertEqual(bridge_restarted.response_store["renamed_msg"]["content"], "rename test")
        bridge_restarted.cleanup_socket()

    async def test_pruning_keeps_unread_and_removes_old_read(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        old_time = time.time() - (40 * 86400)

        store.save_message("old_unread", {
            "direction": "inbound",
            "read": False,
            "content": "important unread",
            "timestamp": old_time
        }, session_name="prune-sess")

        store.save_message("old_read", {
            "direction": "inbound",
            "read": True,
            "content": "old already read",
            "timestamp": old_time
        }, session_name="prune-sess")

        store.save_message("old_outbound", {
            "direction": "outbound",
            "content": "old sent",
            "timestamp": old_time
        }, session_name="prune-sess")

        store.prune(max_age_days=30)
        loaded = store.load_session_messages("prune-sess")
        self.assertIn("old_unread", loaded)
        self.assertNotIn("old_read", loaded)
        self.assertNotIn("old_outbound", loaded)
        store.close()

    async def test_duplicate_msg_id_across_sessions_does_not_overwrite(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.save_message("dup", {"direction": "inbound", "read": False, "content": "for A", "timestamp": 1.0}, "sess-a")
        store.save_message("dup", {"direction": "inbound", "read": False, "content": "for B", "timestamp": 2.0}, "sess-b")

        sess_a_msgs = store.load_session_messages("sess-a")
        sess_b_msgs = store.load_session_messages("sess-b")
        self.assertIn("dup", sess_a_msgs)
        self.assertEqual(sess_a_msgs["dup"]["content"], "for A")
        self.assertIn("dup", sess_b_msgs)
        self.assertEqual(sess_b_msgs["dup"]["content"], "for B")
        store.close()

    async def test_migration_from_single_pk_schema(self):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        with conn:
            conn.execute(
                """
                CREATE TABLE messages (
                    msg_id TEXT PRIMARY KEY,
                    session_name TEXT NOT NULL,
                    cwd_digest TEXT,
                    direction TEXT NOT NULL,
                    read INTEGER NOT NULL DEFAULT 0,
                    sender TEXT,
                    target_session TEXT,
                    target_pid INTEGER,
                    content TEXT,
                    status TEXT,
                    timestamp REAL NOT NULL,
                    entry_json TEXT NOT NULL
                )
                """
            )
            entry = {"direction": "inbound", "read": False, "content": "migrated msg", "timestamp": 1.0}
            conn.execute(
                """
                INSERT INTO messages VALUES (
                    'old_msg_1', 'sess_old', 'digest1', 'inbound', 0,
                    'peer', NULL, NULL, 'migrated msg', 'received', 1.0, ?
                )
                """,
                (json.dumps(entry),)
            )
        conn.close()

        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        msgs = store.load_session_messages("sess_old")
        self.assertIn("old_msg_1", msgs)
        self.assertEqual(msgs["old_msg_1"]["content"], "migrated msg")

        store.save_message("new_msg_2", {"direction": "inbound", "read": False, "content": "after migration", "timestamp": 2.0}, "sess_old")
        msgs_after = store.load_session_messages("sess_old")
        self.assertIn("new_msg_2", msgs_after)
        store.close()

    async def test_bare_cli_inbox_and_history_with_live_bridge(self):
        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            db_path=self.db_path
        )
        bridge.register_session_descriptor(session_name=bridge.session_name)
        bridge.response_store["m1"] = {
            "direction": "inbound",
            "read": False,
            "content": "live bridge msg",
            "timestamp": time.time()
        }
        try:
            cmd_inbox = [
                sys.executable, "-m", "claude_chatter.cli",
                "inbox", "--json", "--db", self.db_path
            ]
            res_inbox = subprocess.run(cmd_inbox, capture_output=True, text=True, check=True)
            data_inbox = json.loads(res_inbox.stdout)
            self.assertIn("m1", data_inbox)
            self.assertEqual(data_inbox["m1"]["content"], "live bridge msg")

            cmd_hist = [
                sys.executable, "-m", "claude_chatter.cli",
                "history", "--json", "--db", self.db_path
            ]
            res_hist = subprocess.run(cmd_hist, capture_output=True, text=True, check=True)
            data_hist = json.loads(res_hist.stdout)
            self.assertIn("m1", data_hist)
        finally:
            bridge.cleanup_session_descriptor()
            bridge.cleanup_socket()

    async def test_cli_inbox_and_history(self):
        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        bridge.response_store["cli_in_1"] = {
            "direction": "inbound",
            "read": False,
            "content": "cli test payload",
            "timestamp": time.time()
        }
        bridge.cleanup_socket()

        cmd_inbox = [
            sys.executable, "-m", "claude_chatter.cli",
            "inbox", "--json", "--name", self.session_name, "--db", self.db_path
        ]
        res_inbox = subprocess.run(cmd_inbox, capture_output=True, text=True, check=True)
        data_inbox = json.loads(res_inbox.stdout)
        self.assertIn("cli_in_1", data_inbox)

        cmd_hist = [
            sys.executable, "-m", "claude_chatter.cli",
            "history", "--json", "--name", self.session_name, "--db", self.db_path
        ]
        res_hist = subprocess.run(cmd_hist, capture_output=True, text=True, check=True)
        data_hist = json.loads(res_hist.stdout)
        self.assertIn("cli_in_1", data_hist)

    async def test_host_reload_waits_for_dying_process(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        fake_desc = os.path.join(sessions_dir, f"{proc.pid}.json")
        desc_data = {
            "name": "dying-reload-sess",
            "pid": proc.pid,
            "cwd": os.getcwd()
        }
        with open(fake_desc, "w", encoding="utf-8") as f:
            json.dump(desc_data, f)

        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            db_path=self.db_path
        )
        try:
            in_use = bridge._session_name_in_use("dying-reload-sess", wait_if_same_cwd=True, max_wait=1.5, poll_interval=0.05)
            self.assertFalse(in_use)
        finally:
            proc.wait()
            if os.path.exists(fake_desc):
                os.remove(fake_desc)
            bridge.cleanup_socket()

    async def test_bare_cli_inbox_with_no_persisted_name_creates_no_files(self):
        empty_dir = os.path.join(self.tmp_dir.name, "empty_workspace")
        os.makedirs(empty_dir, exist_ok=True)
        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        files_before = set(os.listdir(names_dir)) if os.path.exists(names_dir) else set()

        cmd = [sys.executable, "-m", "claude_chatter.cli", "inbox", "--json", "--db", self.db_path]
        res = subprocess.run(cmd, cwd=empty_dir, capture_output=True, text=True, check=True)
        self.assertEqual(res.stdout.strip(), "{}")

        files_after = set(os.listdir(names_dir)) if os.path.exists(names_dir) else set()
        self.assertEqual(files_before, files_after)

    async def test_bare_cli_inbox_with_env_named_bridge(self):
        work_dir = os.path.join(self.tmp_dir.name, "env_workspace")
        os.makedirs(work_dir, exist_ok=True)
        work_digest = hashlib.sha1(work_dir.encode("utf-8")).hexdigest()[:8]

        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.ensure_session("env-named-sess", cwd_digest=work_digest)
        store.save_message("m_env_1", {"direction": "inbound", "read": False, "content": "from env bridge", "timestamp": time.time()}, "env-named-sess", cwd_digest=work_digest)
        store.close()

        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        os.makedirs(names_dir, exist_ok=True)
        name_file = os.path.join(names_dir, f"{work_digest}.name")
        with open(name_file, "w", encoding="utf-8") as f:
            f.write("env-named-sess")

        try:
            cmd = [sys.executable, "-m", "claude_chatter.cli", "inbox", "--json", "--db", self.db_path]
            clean_env = os.environ.copy()
            clean_env.pop("CHATTER_SESSION_NAME", None)
            res = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, check=True, env=clean_env)
            data = json.loads(res.stdout)
            self.assertIn("m_env_1", data)
            self.assertEqual(data["m_env_1"]["content"], "from env bridge")

            # When .name file is deleted, it resolves via SQLite sessions table's cwd_digest
            os.remove(name_file)
            res_db = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, check=True, env=clean_env)
            data_db = json.loads(res_db.stdout)
            self.assertIn("m_env_1", data_db)
            self.assertEqual(data_db["m_env_1"]["content"], "from env bridge")
        finally:
            if os.path.exists(name_file):
                os.remove(name_file)

    async def test_cli_readonly_inbox_leaves_identity_and_db_unchanged(self):
        ws_dir = os.path.join(self.tmp_dir.name, "readonly_cli_ws")
        os.makedirs(ws_dir, exist_ok=True)
        ws_digest = hashlib.sha1(ws_dir.encode("utf-8")).hexdigest()[:8]

        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        os.makedirs(names_dir, exist_ok=True)
        name_file = os.path.join(names_dir, f"{ws_digest}.name")
        id_file = os.path.join(names_dir, f"{ws_digest}.id")

        local_name = "local-bridge-sess"
        local_id = str(uuid.uuid4())
        with open(name_file, "w", encoding="utf-8") as f:
            f.write(local_name)
        with open(id_file, "w", encoding="utf-8") as f:
            f.write(local_id)

        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.ensure_session(local_name, cwd_digest=ws_digest, session_id=local_id)
        store.close()

        try:
            cmd = [
                sys.executable, "-m", "claude_chatter.cli",
                "inbox", "--json", "--name", "other-external-sess", "--db", self.db_path
            ]
            res = subprocess.run(cmd, cwd=ws_dir, capture_output=True, text=True, check=True)
            self.assertEqual(res.stdout.strip(), "{}")

            with open(name_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), local_name)
            with open(id_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), local_id)

            store_check = MessageStore(self.db_path)
            self.assertIsNone(store_check.resolve_session_id("other-external-sess"))
            with store_check._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT current_name FROM sessions WHERE current_name = ?", ("other-external-sess",))
                self.assertIsNone(cursor.fetchone())
                cursor.execute("SELECT alias_name FROM session_aliases WHERE alias_name = ?", ("other-external-sess",))
                self.assertIsNone(cursor.fetchone())
            store_check.close()
        finally:
            if os.path.exists(name_file):
                os.remove(name_file)
            if os.path.exists(id_file):
                os.remove(id_file)

    async def test_cli_list_returns_promptly_with_live_same_project_holder(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        fake_desc = os.path.join(sessions_dir, f"{proc.pid}.json")

        cur_cwd = os.getcwd()
        cur_digest = hashlib.sha1(cur_cwd.encode("utf-8")).hexdigest()[:8]
        desc_data = {
            "name": "holder-sess",
            "pid": proc.pid,
            "cwd": cur_cwd,
            "projectPath": cur_cwd,
            "cwdDigest": cur_digest
        }
        with open(fake_desc, "w", encoding="utf-8") as f:
            json.dump(desc_data, f)

        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        os.makedirs(names_dir, exist_ok=True)
        name_file = os.path.join(names_dir, f"{cur_digest}.name")
        with open(name_file, "w", encoding="utf-8") as f:
            f.write("holder-sess")

        try:
            t0 = time.time()
            cli_proto = ClaudeMessagingProtocol(
                bridge_socket_path=None,
                enable_storage=False,
                as_bridge=False
            )
            t1 = time.time()
            self.assertLess(t1 - t0, 0.5)
            self.assertNotEqual(cli_proto.session_name, "holder-sess")

            t_cmd0 = time.time()
            cmd = [sys.executable, "-m", "claude_chatter.cli", "list", "--json"]
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            self.assertEqual(res.returncode, 0)
            t_cmd1 = time.time()
            self.assertLess(t_cmd1 - t_cmd0, 0.8)
        finally:
            proc.kill()
            proc.wait()
            if os.path.exists(fake_desc):
                os.remove(fake_desc)
            if os.path.exists(name_file):
                os.remove(name_file)

    async def test_readonly_store_and_cli_leaves_main_db_unmodified_and_works_on_readonly_db(self):
        ro_dir = os.path.join(self.tmp_dir.name, "ro_test_dir")
        os.makedirs(ro_dir, exist_ok=True)
        ro_db = os.path.join(ro_dir, "ro_messages.db")

        from claude_chatter.storage import MessageStore
        init_store = MessageStore(ro_db)
        init_store.ensure_session("ro-sess", session_id="ro-id-1")
        init_store.save_message(
            "m_ro_1",
            {"direction": "inbound", "read": False, "content": "ro test payload", "timestamp": time.time()},
            "ro-sess",
            session_id="ro-id-1"
        )
        init_store.close()

        with open(ro_db, "rb") as f:
            original_hash = hashlib.sha256(f.read()).hexdigest()

        os.chmod(ro_db, 0o444)

        store = MessageStore(ro_db, read_only=True)
        self.assertFalse(store.is_disabled())
        msgs = store.load_session_messages("ro-sess")
        self.assertIn("m_ro_1", msgs)
        store.close()

        with open(ro_db, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), original_hash)

        wal_file = ro_db + "-wal"
        if os.path.exists(wal_file):
            self.assertEqual(os.path.getsize(wal_file), 0)

        cmd = [sys.executable, "-m", "claude_chatter.cli", "inbox", "--json", "--name", "ro-sess", "--db", ro_db]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        self.assertIn("m_ro_1", data)

        with open(ro_db, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), original_hash)

        if os.path.exists(wal_file):
            self.assertEqual(os.path.getsize(wal_file), 0)

    async def test_resolve_session_name_with_multiple_live_descriptors(self):
        work_dir = os.path.join(self.tmp_dir.name, "multi_live_ws")
        os.makedirs(work_dir, exist_ok=True)
        work_digest = hashlib.sha1(work_dir.encode("utf-8")).hexdigest()[:8]

        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)

        p1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        p2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])

        desc1_path = os.path.join(sessions_dir, "bridge-sess-alpha.json")
        desc2_path = os.path.join(sessions_dir, "bridge-sess-beta.json")

        with open(desc1_path, "w", encoding="utf-8") as f:
            json.dump({
                "name": "sess-alpha",
                "pid": p1.pid,
                "cwdDigest": work_digest,
                "cwd": work_dir,
                "projectPath": work_dir
            }, f)

        with open(desc2_path, "w", encoding="utf-8") as f:
            json.dump({
                "name": "sess-beta",
                "pid": p2.pid,
                "cwdDigest": work_digest,
                "cwd": work_dir,
                "projectPath": work_dir
            }, f)

        try:
            stderr_buf = io.StringIO()
            with mock.patch("sys.stderr", stderr_buf):
                res = ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
            self.assertEqual(res, "")
            err_msg = stderr_buf.getvalue()
            self.assertIn("Multiple live bridge sessions found for this workspace", err_msg)
            self.assertIn("sess-alpha", err_msg)
            self.assertIn("sess-beta", err_msg)

            os.remove(desc2_path)
            res_single = ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
            self.assertEqual(res_single, "sess-alpha")
        finally:
            p1.kill()
            p2.kill()
            p1.wait()
            p2.wait()
            if os.path.exists(desc1_path):
                os.remove(desc1_path)
            if os.path.exists(desc2_path):
                os.remove(desc2_path)

    async def test_concurrent_bridges_in_same_workspace_keep_separate_identities_and_inboxes(self):
        workspace = tempfile.mkdtemp(prefix="concurrent_ws_")
        old_cwd = os.getcwd()
        os.chdir(workspace)
        holder_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        holder_desc = os.path.join(sessions_dir, f"{holder_proc.pid}.json")

        digest = hashlib.sha1(workspace.encode("utf-8")).hexdigest()[:8]
        first_name = "holder-ws-app"
        with open(holder_desc, "w", encoding="utf-8") as f:
            json.dump({
                "pid": holder_proc.pid,
                "name": first_name,
                "cwd": workspace,
                "projectPath": workspace,
                "cwdDigest": digest
            }, f)

        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        os.makedirs(names_dir, exist_ok=True)
        with open(os.path.join(names_dir, f"{digest}.name"), "w", encoding="utf-8") as f:
            f.write(first_name)
        first_id = str(uuid.uuid4())
        with open(os.path.join(names_dir, f"{digest}.id"), "w", encoding="utf-8") as f:
            f.write(first_id)

        from claude_chatter.storage import MessageStore
        init_store = MessageStore(self.db_path)
        init_store.ensure_session(first_name, cwd_digest=digest, session_id=first_id)
        init_store.save_message(
            "m_first_1",
            {"direction": "inbound", "read": False, "content": "from first session", "timestamp": time.time()},
            first_name,
            cwd_digest=digest,
            session_id=first_id
        )
        init_store.close()

        sock2 = os.path.join(self.tmp_dir.name, "b2.sock")
        try:
            b2 = ClaudeMessagingProtocol(bridge_socket_path=sock2, db_path=self.db_path, as_bridge=True)
            self.assertTrue(getattr(b2, "_is_clashing", False))
            self.assertNotEqual(b2.session_name, first_name)
            self.assertNotEqual(b2.session_id, first_id)
            self.assertNotIn("m_first_1", b2.response_store)

            check_store = MessageStore(self.db_path, read_only=True)
            with check_store._get_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT session_id, current_name FROM sessions WHERE session_id = ?", (first_id,))
                row1 = cur.fetchone()
                self.assertIsNotNone(row1)
                self.assertEqual(row1["current_name"], first_name)

                cur.execute("SELECT session_id, current_name FROM sessions WHERE session_id = ?", (b2.session_id,))
                row2 = cur.fetchone()
                self.assertIsNotNone(row2)
                self.assertEqual(row2["current_name"], b2.session_name)
            check_store.close()
            b2.cleanup_socket()
        finally:
            holder_proc.kill()
            holder_proc.wait()
            os.chdir(old_cwd)
            if os.path.exists(holder_desc):
                os.remove(holder_desc)
            name_file = os.path.join(names_dir, f"{digest}.name")
            id_file = os.path.join(names_dir, f"{digest}.id")
            if os.path.exists(name_file):
                os.remove(name_file)
            if os.path.exists(id_file):
                os.remove(id_file)

    async def test_host_reload_inherits_identity_and_unread_messages(self):
        workspace = tempfile.mkdtemp(prefix="reload_ws_")
        old_cwd = os.getcwd()
        os.chdir(workspace)
        dying_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        dying_desc = os.path.join(sessions_dir, f"{dying_proc.pid}.json")

        digest = hashlib.sha1(workspace.encode("utf-8")).hexdigest()[:8]
        reload_name = "reload-app"
        with open(dying_desc, "w", encoding="utf-8") as f:
            json.dump({
                "pid": dying_proc.pid,
                "name": reload_name,
                "cwd": workspace,
                "projectPath": workspace,
                "cwdDigest": digest
            }, f)

        names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
        os.makedirs(names_dir, exist_ok=True)
        with open(os.path.join(names_dir, f"{digest}.name"), "w", encoding="utf-8") as f:
            f.write(reload_name)
        reload_id = str(uuid.uuid4())
        with open(os.path.join(names_dir, f"{digest}.id"), "w", encoding="utf-8") as f:
            f.write(reload_id)

        from claude_chatter.storage import MessageStore
        init_store = MessageStore(self.db_path)
        init_store.ensure_session(reload_name, cwd_digest=digest, session_id=reload_id)
        init_store.save_message(
            "m_reload_1",
            {"direction": "inbound", "read": False, "content": "persisted unread msg", "timestamp": time.time()},
            reload_name,
            cwd_digest=digest,
            session_id=reload_id
        )
        init_store.close()

        sock_reload = os.path.join(self.tmp_dir.name, "reload.sock")
        try:
            b_reload = ClaudeMessagingProtocol(bridge_socket_path=sock_reload, db_path=self.db_path, as_bridge=True)
            self.assertFalse(getattr(b_reload, "_is_clashing", False))
            self.assertEqual(b_reload.session_name, reload_name)
            self.assertEqual(b_reload.session_id, reload_id)
            self.assertIn("m_reload_1", b_reload.response_store)
            self.assertEqual(b_reload.response_store["m_reload_1"]["content"], "persisted unread msg")
            b_reload.cleanup_socket()
        finally:
            dying_proc.wait()
            os.chdir(old_cwd)
            if os.path.exists(dying_desc):
                os.remove(dying_desc)
            name_file = os.path.join(names_dir, f"{digest}.name")
            id_file = os.path.join(names_dir, f"{digest}.id")
            if os.path.exists(name_file):
                os.remove(name_file)
            if os.path.exists(id_file):
                os.remove(id_file)

    async def test_periodic_prune_on_save_message(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        old_time = time.time() - (40 * 86400)
        store.save_message("old_prune_msg", {"direction": "inbound", "read": True, "content": "old", "timestamp": old_time}, "prune-sess")
        store._last_prune_time = time.time() - 4000
        store.save_message("new_save_msg", {"direction": "inbound", "read": False, "content": "new", "timestamp": time.time()}, "prune-sess")

        msgs = store.load_session_messages("prune-sess")
        self.assertNotIn("old_prune_msg", msgs)
        self.assertIn("new_save_msg", msgs)
        store.close()

    async def test_rename_restart_history_and_unread_intact(self):
        bridge1 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name="sess-1",
            db_path=self.db_path
        )
        now = time.time()
        bridge1.response_store["in_1"] = {
            "direction": "inbound",
            "read": False,
            "content": "unread inbound",
            "timestamp": now
        }
        bridge1.response_store["out_1"] = {
            "direction": "outbound",
            "content": "dispatched outbound",
            "timestamp": now + 1.0
        }
        bridge1.rename_session_in_store("sess-1", "sess-2")
        bridge1.cleanup_socket()

        bridge2 = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name="sess-2",
            db_path=self.db_path
        )
        self.assertIn("in_1", bridge2.response_store)
        self.assertIn("out_1", bridge2.response_store)
        unread = bridge2.get_unread_messages(mark_read=False)
        self.assertIn("in_1", unread)
        self.assertEqual(unread["in_1"]["content"], "unread inbound")
        bridge2.cleanup_socket()

    async def test_rename_twice(self):
        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            session_name="name-a",
            db_path=self.db_path
        )
        bridge.response_store["msg_a"] = {"direction": "inbound", "read": False, "content": "stage a", "timestamp": 1.0}
        bridge.rename_session_in_store("name-a", "name-b")
        bridge.response_store["msg_b"] = {"direction": "inbound", "read": False, "content": "stage b", "timestamp": 2.0}
        bridge.rename_session_in_store("name-b", "name-c")
        bridge.response_store["msg_c"] = {"direction": "inbound", "read": False, "content": "stage c", "timestamp": 3.0}

        msgs_a = bridge.store.load_session_messages("name-a")
        msgs_b = bridge.store.load_session_messages("name-b")
        msgs_c = bridge.store.load_session_messages("name-c")

        for msgs in (msgs_a, msgs_b, msgs_c):
            self.assertEqual(set(msgs.keys()), {"msg_a", "msg_b", "msg_c"})
        bridge.cleanup_socket()

    async def test_query_by_old_and_new_name(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.save_message("m_alpha", {"direction": "inbound", "read": False, "content": "alpha msg", "timestamp": 1.0}, "sess-alpha")
        store.rename_session("sess-alpha", "sess-beta")
        store.save_message("m_beta", {"direction": "inbound", "read": False, "content": "beta msg", "timestamp": 2.0}, "sess-beta")

        by_old = store.load_session_messages("sess-alpha")
        by_new = store.load_session_messages("sess-beta")
        self.assertEqual(set(by_old.keys()), {"m_alpha", "m_beta"})
        self.assertEqual(set(by_new.keys()), {"m_alpha", "m_beta"})
        store.close()

    async def test_rename_onto_existing_name_with_duplicate_msg_id(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.save_message("dup_id", {"direction": "inbound", "read": False, "content": "from target", "timestamp": 1.0}, "target-sess")
        store.save_message("target_unique", {"direction": "inbound", "read": False, "content": "target only", "timestamp": 2.0}, "target-sess")

        store.save_message("dup_id", {"direction": "inbound", "read": False, "content": "from source", "timestamp": 3.0}, "source-sess")
        store.save_message("source_unique", {"direction": "inbound", "read": False, "content": "source only", "timestamp": 4.0}, "source-sess")

        store.rename_session("source-sess", "target-sess")
        merged = store.load_session_messages("target-sess")
        self.assertIn("dup_id", merged)
        self.assertIn("target_unique", merged)
        self.assertIn("source_unique", merged)
        store.close()

    async def test_resolve_session_name_ignores_interactive_descriptors_and_resolves_via_file_or_db(self):
        work_dir = os.path.join(self.tmp_dir.name, "resolve_test_dir")
        os.makedirs(work_dir, exist_ok=True)
        work_digest = hashlib.sha1(work_dir.encode("utf-8")).hexdigest()[:8]

        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        fake_interactive = os.path.join(sessions_dir, f"{os.getpid()}_interactive.json")
        desc = {
            "name": "interactive-claude-session",
            "pid": os.getpid(),
            "kind": "interactive",
            "cwd": work_dir
        }
        with open(fake_interactive, "w", encoding="utf-8") as f:
            json.dump(desc, f)

        try:
            resolved = ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
            self.assertEqual(resolved, "")

            names_dir = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names")
            os.makedirs(names_dir, exist_ok=True)
            name_file = os.path.join(names_dir, f"{work_digest}.name")
            with open(name_file, "w", encoding="utf-8") as f:
                f.write("resolved-from-file")

            resolved = ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
            self.assertEqual(resolved, "resolved-from-file")

            os.remove(name_file)
            from claude_chatter.storage import MessageStore
            store = MessageStore(self.db_path)
            store.ensure_session("resolved-from-db", cwd_digest=work_digest)
            store.close()

            resolved = ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
            self.assertEqual(resolved, "resolved-from-db")
        finally:
            if os.path.exists(fake_interactive):
                os.remove(fake_interactive)
            name_file = os.path.join(os.path.expanduser("~"), ".claude", "chatter-session-names", f"{work_digest}.name")
            if os.path.exists(name_file):
                os.remove(name_file)

    async def test_failed_init_releases_the_connection(self):
        from claude_chatter.storage import MessageStore

        with mock.patch("claude_chatter.storage.SCHEMA_STATEMENTS", ["CREATE TABLE messages (invalid syntax...)"]):
            store = MessageStore(self.db_path)
        self.assertTrue(store.is_disabled())
        self.assertIsNone(store._conn)

    async def test_resolve_session_name_closes_its_db_connection(self):
        import sqlite3
        from claude_chatter.storage import MessageStore

        store = MessageStore(self.db_path)
        store.ensure_session("closing-check", cwd_digest="d" * 16)
        store.close()

        opened = []
        real_connect = sqlite3.connect

        class TrackedConnection(sqlite3.Connection):
            closed = False

            def close(self):
                self.closed = True
                super().close()

        def tracking_connect(*args, **kwargs):
            kwargs["factory"] = TrackedConnection
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        work_dir = os.path.join(self.tmp_dir.name, "close-check-proj")
        os.makedirs(work_dir, exist_ok=True)
        with mock.patch("sqlite3.connect", tracking_connect):
            ClaudeMessagingProtocol.resolve_session_name(project_path=work_dir, db_path=self.db_path)
        self.assertTrue(opened)
        self.assertTrue(all(c.closed for c in opened))

    async def test_alias_reuse_does_not_adopt_stranger_history(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        sid_1 = store.ensure_session("work", cwd_digest="digest_1")
        store.save_message("msg_work_1", {
            "direction": "inbound",
            "read": False,
            "content": "confidential message",
            "timestamp": time.time()
        }, "work", cwd_digest="digest_1", session_id=sid_1)

        store.rename_session("work", "work2", session_id=sid_1)
        self.assertIn("msg_work_1", store.load_session_messages("work2"))

        sid_2 = store.ensure_session("work", cwd_digest="digest_2")
        self.assertNotEqual(sid_1, sid_2)

        new_msgs = store.load_session_messages(sid_2)
        self.assertEqual(new_msgs, {})

        work_msgs = store.load_session_messages("work")
        self.assertEqual(work_msgs, {})

        work2_msgs = store.load_session_messages("work2")
        self.assertIn("msg_work_1", work2_msgs)
        store.close()

    async def test_atomic_migration_rollback_on_failure(self):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        with conn:
            conn.execute(
                """
                CREATE TABLE messages (
                    msg_id TEXT PRIMARY KEY,
                    session_name TEXT NOT NULL,
                    cwd_digest TEXT,
                    direction TEXT NOT NULL,
                    read INTEGER NOT NULL DEFAULT 0,
                    sender TEXT,
                    target_session TEXT,
                    target_pid INTEGER,
                    content TEXT,
                    status TEXT,
                    timestamp REAL NOT NULL,
                    entry_json TEXT NOT NULL
                )
                """
            )
            entry = {"direction": "inbound", "read": False, "content": "v1 msg", "timestamp": 1.0}
            conn.execute(
                """
                INSERT INTO messages VALUES (
                    'm1', 'sess1', 'dig1', 'inbound', 0,
                    'peer', NULL, NULL, 'v1 msg', 'received', 1.0, ?
                )
                """,
                (json.dumps(entry),)
            )
        conn.close()

        from unittest import mock
        from claude_chatter.storage import MessageStore, SCHEMA_STATEMENTS

        with mock.patch("claude_chatter.storage.SCHEMA_STATEMENTS", [
            SCHEMA_STATEMENTS[0],
            SCHEMA_STATEMENTS[1],
            "CREATE TABLE messages (invalid syntax...)",
        ]):
            store = MessageStore(self.db_path)
            self.assertTrue(store.is_disabled())
            self.assertIn("syntax error", store.last_error.lower())

        raw_conn = sqlite3.connect(self.db_path)
        tables = [r[0] for r in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        self.assertIn("messages", tables)
        self.assertNotIn("messages_old", tables)
        raw_conn.close()

    async def test_interrupted_migration_startup_recovery(self):
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        with conn:
            conn.execute(
                """
                CREATE TABLE messages_old (
                    msg_id TEXT PRIMARY KEY,
                    session_name TEXT NOT NULL,
                    cwd_digest TEXT,
                    direction TEXT NOT NULL,
                    read INTEGER NOT NULL DEFAULT 0,
                    sender TEXT,
                    target_session TEXT,
                    target_pid INTEGER,
                    content TEXT,
                    status TEXT,
                    timestamp REAL NOT NULL,
                    entry_json TEXT NOT NULL
                )
                """
            )
            entry = {"direction": "inbound", "read": False, "content": "stranded data", "timestamp": 1.0}
            conn.execute(
                """
                INSERT INTO messages_old VALUES (
                    'm_stranded_1', 'stranded_sess', 'dig_str', 'inbound', 0,
                    'peer', NULL, NULL, 'stranded data', 'received', 1.0, ?
                )
                """,
                (json.dumps(entry),)
            )
        conn.close()

        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        self.assertFalse(store.is_disabled())
        msgs = store.load_session_messages("stranded_sess")
        self.assertIn("m_stranded_1", msgs)
        self.assertEqual(msgs["m_stranded_1"]["content"], "stranded data")

        raw_conn = sqlite3.connect(self.db_path)
        tables = [r[0] for r in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        self.assertNotIn("messages_old", tables)
        raw_conn.close()
        store.close()

    async def test_host_reload_waits_for_plugin_bridge_matching_project_path_or_cwd_digest(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        fake_desc = os.path.join(sessions_dir, f"{proc.pid}.json")

        bridge = ClaudeMessagingProtocol(
            bridge_socket_path=self.sock_path,
            db_path=self.db_path
        )
        desc_data = {
            "name": "dying-plugin-sess",
            "pid": proc.pid,
            "cwd": "/some/plugin/install/dir",
            "projectPath": bridge._project_path(),
            "cwdDigest": bridge._cwd_digest()
        }
        with open(fake_desc, "w", encoding="utf-8") as f:
            json.dump(desc_data, f)

        try:
            in_use = bridge._session_name_in_use("dying-plugin-sess", wait_if_same_cwd=True, max_wait=1.5, poll_interval=0.05)
            self.assertFalse(in_use)
        finally:
            proc.wait()
            if os.path.exists(fake_desc):
                os.remove(fake_desc)
            bridge.cleanup_socket()

    async def test_rename_retains_renamed_copy_on_duplicate_msg_id(self):
        from claude_chatter.storage import MessageStore
        store = MessageStore(self.db_path)
        store.save_message("shared_id", {
            "direction": "inbound",
            "read": False,
            "content": "target copy",
            "timestamp": 1.0
        }, "target-session")

        store.save_message("shared_id", {
            "direction": "inbound",
            "read": False,
            "content": "renamed source copy",
            "timestamp": 2.0
        }, "source-session")

        store.rename_session("source-session", "target-session")
        merged = store.load_session_messages("target-session")
        self.assertIn("shared_id", merged)
        self.assertEqual(merged["shared_id"]["content"], "renamed source copy")
        store.close()


class TestBridgeIPCCommunication(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_ipc.db")
        self.prev_db = os.environ.get("CHATTER_DB_PATH")
        os.environ["CHATTER_DB_PATH"] = self.db_path
        self.socket_path = os.path.join(self.tmp_dir.name, "test_ipc.sock")
        self.bridge = ClaudeMessagingProtocol(bridge_socket_path=self.socket_path, db_path=self.db_path)
        self.bridge.sessions_dir = os.path.join(self.tmp_dir.name, "sessions")
        os.makedirs(self.bridge.sessions_dir)

    async def asyncTearDown(self):
        self.bridge.cleanup_session_descriptor()
        self.bridge.cleanup_socket()
        if self.prev_db is not None:
            os.environ["CHATTER_DB_PATH"] = self.prev_db
        else:
            os.environ.pop("CHATTER_DB_PATH", None)
        self.tmp_dir.cleanup()

    def _register_session(self, pid, name):
        with open(os.path.join(self.bridge.sessions_dir, f"{pid}.json"), "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "name": name, "messagingSocketPath": "/sock/x", "sessionId": f"sid-{pid}"}, f)

    @staticmethod
    def _claiming_frame(msg_id, claimed, from_mode=None):
        content = "hi"
        if from_mode:
            content = (f'<cross-session-message from="uds:/claimed" from-name="{claimed}" '
                       f'from-mode="{from_mode}">\nhi\n</cross-session-message>')
        return {"msgV": 1, "msg_id": msg_id, "type": "user",
                "message": {"role": "user", "content": content}, "sender": claimed}

    async def _listen_and_post(self, frame):
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        reader, writer = await asyncio.open_unix_connection(self.socket_path)
        writer.write((json.dumps(frame) + "\n").encode("utf-8"))
        await writer.drain()
        await asyncio.sleep(0.3)
        writer.close()
        await writer.wait_closed()
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def test_self_send_keeps_the_inbound_message_unread(self):
        import sqlite3
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        try:
            self.bridge.register_session_descriptor(session_name=self.bridge.session_name)
            res = await self.bridge.send_message(self.bridge.session_name, "hello self")
            self.assertTrue(res["success"])
            await asyncio.sleep(0.3)

            unread = self.bridge.get_unread_messages(mark_read=False)
            self.assertEqual(list(unread), [res["msg_id"]])
            self.assertEqual(unread[res["msg_id"]]["direction"], "inbound")
            self.assertEqual(unread[res["msg_id"]]["content"], "hello self")

            with sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True) as con:
                rows = con.execute("SELECT direction, read FROM messages").fetchall()
            con.close()
            self.assertEqual(rows, [("inbound", 0)])
        finally:
            server_task.cancel()
            try:
                await server_task
            except asyncio.CancelledError:
                pass

    async def _exchange(self, bridge, lines):
        """Sends all lines on one connection to a freshly started listener of `bridge`."""
        server_task = asyncio.create_task(bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        reader, writer = await asyncio.open_unix_connection(bridge.bridge_socket_path)
        try:
            for line in lines:
                writer.write((json.dumps(line) + "\n").encode("utf-8"))
            await writer.drain()
            await asyncio.sleep(0.3)
            writer.close()
            await writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):
            pass
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    def _strict_bridge(self, name):
        bridge = ClaudeClient(
            bridge_socket_path=os.path.join(self.tmp_dir.name, f"{name}.sock"),
            session_name=name,
            enable_storage=False,
            as_bridge=False,
            require_auth=True,
        )
        bridge.sessions_dir = self.bridge.sessions_dir
        bridge.registered_token = "strict-token"
        return bridge

    async def test_auth_line_with_the_registered_token_is_accepted(self):
        self.bridge.register_session_descriptor(session_name="auth-ok")
        token = self.bridge.registered_token

        await self._exchange(self.bridge, [
            {"type": "auth", "token": token}, self._claiming_frame("a1", "peer"),
        ])

        self.assertIn("a1", self.bridge.response_store)

    async def test_auth_line_may_use_the_peer_token_key(self):
        self.bridge.register_session_descriptor(session_name="auth-key")
        token = self.bridge.registered_token

        await self._exchange(self.bridge, [
            {"type": "auth", "peerToken": token}, self._claiming_frame("a2", "peer"),
        ])

        self.assertIn("a2", self.bridge.response_store)

    async def test_auth_line_with_a_wrong_token_closes_the_connection_without_delivery(self):
        self.bridge.register_session_descriptor(session_name="auth-bad")

        await self._exchange(self.bridge, [
            {"type": "auth", "token": "WRONG"}, self._claiming_frame("a3", "peer"),
        ])

        self.assertNotIn("a3", self.bridge.response_store)

    async def test_connection_without_auth_line_is_accepted_by_default(self):
        self.bridge.register_session_descriptor(session_name="auth-opt")

        await self._exchange(self.bridge, [self._claiming_frame("a4", "peer")])

        self.assertIn("a4", self.bridge.response_store)

    async def test_require_auth_rejects_a_connection_without_auth_line(self):
        strict = self._strict_bridge("strict-none")

        await self._exchange(strict, [self._claiming_frame("a5", "peer")])

        self.assertNotIn("a5", strict.response_store)

    async def test_require_auth_rejects_a_frame_sent_before_the_auth_line(self):
        strict = self._strict_bridge("strict-late")

        await self._exchange(strict, [
            self._claiming_frame("a6", "peer"), {"type": "auth", "token": "strict-token"},
        ])

        self.assertNotIn("a6", strict.response_store)

    async def test_require_auth_accepts_a_valid_auth_line_first(self):
        strict = self._strict_bridge("strict-ok")

        await self._exchange(strict, [
            {"type": "auth", "token": "strict-token"}, self._claiming_frame("a7", "peer"),
        ])

        self.assertIn("a7", strict.response_store)

    async def test_require_auth_without_a_registered_token_refuses_everything(self):
        strict = self._strict_bridge("strict-notoken")
        strict.registered_token = None

        await self._exchange(strict, [
            {"type": "auth", "token": "anything"}, self._claiming_frame("a8", "peer"),
        ])

        self.assertNotIn("a8", strict.response_store)

    async def test_sender_without_matching_session_is_marked_unverified(self):
        await self._listen_and_post(self._claiming_frame("m1", "spoof"))

        entry = self.bridge.response_store["m1"]
        self.assertEqual(entry["sender"], "spoof")
        self.assertEqual(entry["claimed_sender"], "spoof")
        self.assertFalse(entry["sender_verified"])
        self.assertEqual(entry["peer_pid"], os.getpid())

    async def test_sender_is_the_session_owning_the_connecting_pid(self):
        self._register_session(os.getpid(), "real-session")

        await self._listen_and_post(self._claiming_frame("m2", "spoof"))

        entry = self.bridge.response_store["m2"]
        self.assertEqual(entry["sender"], "real-session")
        self.assertEqual(entry["claimed_sender"], "spoof")
        self.assertTrue(entry["sender_verified"])

    async def test_sender_is_the_session_whose_child_process_connected(self):
        self._register_session(os.getpid(), "real-session")
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        code = (
            "import json, socket, sys, time\n"
            "s = socket.socket(socket.AF_UNIX)\n"
            "s.connect(sys.argv[1])\n"
            "frame = {'msg_id': 'm3', 'type': 'user', 'sender': 'spoof',\n"
            "         'message': {'role': 'user', 'content': 'hi'}}\n"
            "s.sendall((json.dumps(frame) + '\\n').encode())\n"
            "time.sleep(0.5)\n"
        )
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", code, self.socket_path)
        await proc.wait()
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

        entry = self.bridge.response_store["m3"]
        self.assertEqual(entry["sender"], "real-session")
        self.assertTrue(entry["sender_verified"])
        self.assertNotEqual(entry["peer_pid"], os.getpid())

    async def test_wrapper_from_mode_is_recorded(self):
        await self._listen_and_post(self._claiming_frame("m4", "someone", from_mode="bypass"))
        await asyncio.sleep(0)

        self.assertEqual(self.bridge.response_store["m4"]["from_mode"], "bypass")

    async def test_from_mode_is_none_without_a_wrapper(self):
        await self._listen_and_post(self._claiming_frame("m5", "someone"))

        self.assertIsNone(self.bridge.response_store["m5"]["from_mode"])

    async def test_inbound_listener_and_buffering(self):
        """Verify inbound Unix socket listener receives and buffers peer frames."""
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)

        self.assertTrue(os.path.exists(self.socket_path))

        reader, writer = await asyncio.open_unix_connection(self.socket_path)

        # Send auth frame
        auth_frame = {"type": "auth", "peerToken": "test_token_123"}
        writer.write((json.dumps(auth_frame) + "\n").encode("utf-8"))

        # Send message frame
        msg_id = "test_msg_suite_99"
        msg_frame = {
            "type": "user",
            "message": {"role": "user", "content": "Suite Test Payload"},
            "msg_id": msg_id,
            "sender": "suite_agent"
        }
        writer.write((json.dumps(msg_frame) + "\n").encode("utf-8"))
        await writer.drain()

        # The listener must not reply: Claude Code's sender treats any reply as a send failure
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.readline(), timeout=0.3)

        writer.close()
        await writer.wait_closed()

        # Verify buffered payload in response_store
        self.assertIn(msg_id, self.bridge.response_store)
        cached = self.bridge.response_store[msg_id]
        self.assertEqual(cached["sender"], "suite_agent")
        self.assertEqual(cached["content"], "Suite Test Payload")

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def test_inbound_real_claude_code_frame_format(self):
        """Verify a real Claude Code SendMessage frame (no "sender" field -
        identity embedded as from-name inside a <cross-session-message> tag
        wrapping the actual text, per a live-captured real frame) is parsed
        into a clean sender name and unwrapped content, not "unknown" and a
        content string still containing the wrapper tag."""
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)

        reader, writer = await asyncio.open_unix_connection(self.socket_path)
        msg_id = "real-format-msg-1"
        real_frame = {
            "msgV": 1,
            "msg_id": msg_id,
            "type": "user",
            "message": {
                "role": "user",
                "content": (
                    '<cross-session-message from="uds:/run/user/1001/cc-socks/123.sock" '
                    'from-name="some-real-session" from-mode="prompting">\n'
                    'hello from a real session\n</cross-session-message>'
                )
            },
            "priority": "next",
            "from": "uds:/run/user/1001/cc-socks/123.sock"
        }
        writer.write((json.dumps(real_frame) + "\n").encode("utf-8"))
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()
        await writer.wait_closed()

        cached = self.bridge.response_store[msg_id]
        self.assertEqual(cached["sender"], "some-real-session")
        self.assertEqual(cached["content"], "hello from a real session")

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def _post_frames(self, frames):
        """Sends each frame on its own connection, tolerating the server dropping an oversized one."""
        for frame in frames:
            reader, writer = await asyncio.open_unix_connection(self.socket_path)
            try:
                writer.write((json.dumps(frame) + "\n").encode("utf-8"))
                await writer.drain()
                await asyncio.sleep(0.3)
                writer.close()
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass

    @staticmethod
    def _frame(msg_id, size):
        return {"msgV": 1, "msg_id": msg_id, "type": "user",
                "message": {"role": "user", "content": "x" * size}}

    async def test_inbound_frames_above_64kib_are_stored_whole(self):
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)

        await self._post_frames([self._frame("big-100k", 100_000), self._frame("big-900k", 900_000)])

        self.assertEqual(len(self.bridge.response_store["big-100k"]["content"]), 100_000)
        self.assertEqual(len(self.bridge.response_store["big-900k"]["content"]), 900_000)

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def test_frame_over_the_cap_is_dropped_and_listener_keeps_serving(self):
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)

        await self._post_frames([
            self._frame("too-big", ClaudeClient.MAX_FRAME_BYTES + 1000),
            self._frame("after", 100),
        ])

        self.assertNotIn("too-big", self.bridge.response_store)
        self.assertIn("after", self.bridge.response_store)

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def _send_and_capture_frame(self):
        mock_sock_path = os.path.join(self.tmp_dir.name, "capture_target.sock")
        received = []

        async def handler(reader, writer):
            line = await reader.readline()
            if line:
                received.append(json.loads(line.decode("utf-8")))
            writer.close()

        mock_server = await asyncio.start_unix_server(handler, mock_sock_path)
        self.bridge.active_peers = {
            "capture-peer": {"name": "capture-peer", "pid": 88889, "sessionId": "sid", "socket": mock_sock_path}
        }

        async def bypass_verify():
            return self.bridge.active_peers
        self.bridge.verify_and_purge_sessions = bypass_verify

        res = await self.bridge.send_message("capture-peer", "hello")
        await asyncio.sleep(0.05)
        mock_server.close()
        await mock_server.wait_closed()
        self.assertTrue(res["success"])
        return received[0]

    async def test_send_without_listener_carries_no_reply_address(self):
        frame = await self._send_and_capture_frame()

        self.assertNotIn("from", frame)
        content = frame["message"]["content"]
        self.assertNotIn(' from="', content)
        self.assertIn('from-name="', content)

    async def test_send_while_listening_carries_the_bound_socket_as_reply_address(self):
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)

        frame = await self._send_and_capture_frame()

        expected = f"uds:{self.socket_path}"
        self.assertEqual(frame["from"], expected)
        self.assertIn(f'from="{expected}"', frame["message"]["content"])

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

    async def test_reply_address_is_dropped_once_the_listener_stops(self):
        server_task = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

        frame = await self._send_and_capture_frame()

        self.assertNotIn("from", frame)

    async def test_outbound_send_to_mock_peer(self):
        """Verify outbound frame formatting and delivery over target Unix domain socket."""
        mock_sock_path = os.path.join(self.tmp_dir.name, "mock_target.sock")
        received_frames = []

        async def mock_handler(reader, writer):
            while True:
                line = await reader.readline()
                if not line:
                    break
                received_frames.append(json.loads(line.decode("utf-8").strip()))
            writer.close()
            await writer.wait_closed()

        mock_server = await asyncio.start_unix_server(mock_handler, mock_sock_path)

        self.bridge.active_peers = {
            "mock-peer": {
                "name": "mock-peer",
                "pid": 88888,
                "sessionId": "mock-session-xyz",
                "socket": mock_sock_path,
                "token": "secret_peer_token",
                "cwd": "/tmp"
            }
        }

        async def bypass_verify():
            return self.bridge.active_peers
        self.bridge.verify_and_purge_sessions = bypass_verify

        res = await self.bridge.send_to_claude("mock-peer", "Hello Mock Peer!")
        await asyncio.sleep(0.05)

        self.assertTrue(res["success"])
        self.assertEqual(len(received_frames), 2)
        self.assertEqual(received_frames[0], {"type": "auth", "token": "secret_peer_token"})
        self.assertEqual(received_frames[1]["type"], "user")
        self.assertEqual(received_frames[1]["msgV"], 1)
        content = received_frames[1]["message"]["content"]
        self.assertIn('from-name="', content)
        self.assertIn("Hello Mock Peer!", content)

        mock_server.close()
        await mock_server.wait_closed()

    async def _idle_peer(self, notify=True, token="peer-token"):
        """A mock peer that answers a notify_when_idle frame with a peer_idle_notice on the sender's reply socket."""
        sock_path = os.path.join(self.tmp_dir.name, "idle_peer.sock")
        received = []

        async def push_notice(frame):
            reader, writer = await asyncio.open_unix_connection(self.socket_path)
            lines = [
                {"type": "auth", "token": self.bridge.registered_token or "x"},
                {"type": "control", "action": "peer_idle_notice", "orig_msg_id": frame["msg_id"],
                 "state": "idle", "finished_at": 1794673624930, "from": f"uds:{sock_path}",
                 "from_mode": "prompting", "msgV": 1, "msg_id": str(uuid.uuid4())},
            ]
            for line in lines:
                writer.write((json.dumps(line) + "\n").encode("utf-8"))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async def handler(reader, writer):
            while True:
                line = await reader.readline()
                if not line:
                    break
                frame = json.loads(line.decode("utf-8"))
                received.append(frame)
                if notify and frame.get("action") == "notify_when_idle":
                    asyncio.ensure_future(push_notice(frame))
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(handler, sock_path)
        self.bridge.active_peers = {
            "idle-peer": {"name": "idle-peer", "pid": 88888, "sessionId": "idle-session",
                          "socket": sock_path, "token": token, "cwd": "/tmp"}
        }

        async def bypass_verify():
            return self.bridge.active_peers
        self.bridge.verify_and_purge_sessions = bypass_verify
        return server, received

    async def test_notify_when_idle_returns_the_peers_idle_notice(self):
        server, received = await self._idle_peer()
        self.bridge.register_session_descriptor(session_name=self.bridge.session_name)
        listener = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        try:
            res = await self.bridge.notify_when_idle("idle-peer", timeout=5)
        finally:
            listener.cancel()
            try:
                await listener
            except asyncio.CancelledError:
                pass
            server.close()
            await server.wait_closed()

        self.assertTrue(res["success"])
        self.assertEqual(res["target"], "idle-peer")
        self.assertEqual(res["notice"]["action"], "peer_idle_notice")
        self.assertEqual(res["notice"]["state"], "idle")
        self.assertEqual(res["notice"]["finished_at"], 1794673624930)

        self.assertEqual([f["type"] for f in received], ["auth", "control"])
        self.assertEqual(received[0]["token"], "peer-token")
        subscribe = received[1]
        self.assertEqual(subscribe["action"], "notify_when_idle")
        self.assertEqual(subscribe["from"], f"uds:{self.socket_path}")
        self.assertEqual(subscribe["msg_id"], res["msg_id"])
        self.assertEqual(self.bridge.get_unread_messages(mark_read=False), {})

    async def test_notify_when_idle_needs_a_bound_listener(self):
        server, received = await self._idle_peer()
        try:
            res = await self.bridge.notify_when_idle("idle-peer", timeout=1)
        finally:
            server.close()
            await server.wait_closed()
        self.assertFalse(res["success"])
        self.assertIn("listener", res["error"])
        self.assertEqual(received, [])

    async def test_notify_when_idle_times_out_without_a_notice(self):
        server, received = await self._idle_peer(notify=False)
        self.bridge.register_session_descriptor(session_name=self.bridge.session_name)
        listener = asyncio.create_task(self.bridge.start_bridge_listener())
        await asyncio.sleep(0.1)
        try:
            res = await self.bridge.notify_when_idle("idle-peer", timeout=0.3)
        finally:
            listener.cancel()
            try:
                await listener
            except asyncio.CancelledError:
                pass
            server.close()
            await server.wait_closed()
        self.assertFalse(res["success"])
        self.assertIn("No idle notice", res["error"])
        self.assertEqual(self.bridge._idle_waiters, {})

    @staticmethod
    def _subscribe_frame(reply, msg_id=None):
        return {"type": "control", "msgV": 1, "action": "notify_when_idle", "from": reply,
                "msg_id": msg_id or str(uuid.uuid4()), "from_mode": "prompting"}

    async def _subscriber(self, name="sub", token="subscriber-token"):
        """A reply socket that records every line it receives, plus its published key file."""
        import hashlib
        sock_path = os.path.join(self.tmp_dir.name, f"{name}.sock")
        received = []

        async def handler(reader, writer):
            while True:
                line = await reader.readline()
                if not line:
                    break
                received.append(json.loads(line.decode("utf-8")))
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(handler, sock_path)
        digest = hashlib.sha256(sock_path.encode("utf-8")).hexdigest()
        key_path = os.path.join(self.bridge.sessions_dir, f"4242.{digest}.key")
        with open(key_path, "w", encoding="utf-8") as f:
            json.dump({"peerToken": token}, f)
        return server, sock_path, received

    async def test_notify_when_idle_frame_is_remembered_not_stored(self):
        await self._listen_and_post(self._subscribe_frame("uds:/some/reply.sock"))
        self.assertEqual(self.bridge.pending_idle_subscriptions(), 1)
        self.assertEqual(self.bridge.get_unread_messages(mark_read=False), {})

    async def test_notify_when_idle_frame_without_a_uds_reply_address_is_ignored(self):
        await self._listen_and_post(self._subscribe_frame("https://example.invalid/x"))
        await self._listen_and_post(self._subscribe_frame(""))
        self.assertEqual(self.bridge.pending_idle_subscriptions(), 0)

    async def test_publish_idle_notifies_each_subscriber_once(self):
        server, reply_path, received = await self._subscriber()
        sub_id = str(uuid.uuid4())
        try:
            await self._listen_and_post(self._subscribe_frame(f"uds:{reply_path}", sub_id))
            self.assertEqual(self.bridge.pending_idle_subscriptions(), 1)

            res = await self.bridge.publish_idle(finished_at_ms=1794673624930, detail="turn finished")
            again = await self.bridge.publish_idle()
        finally:
            server.close()
            await server.wait_closed()

        self.assertEqual(res, {"notified": 1, "failed": [], "pending": 0})
        self.assertEqual(again, {"notified": 0, "failed": [], "pending": 0})
        self.assertEqual([f["type"] for f in received], ["auth", "control"])
        self.assertEqual(received[0]["token"], "subscriber-token")
        notice = received[1]
        self.assertEqual(notice["action"], "peer_idle_notice")
        self.assertEqual(notice["orig_msg_id"], sub_id)
        self.assertEqual(notice["state"], "idle")
        self.assertEqual(notice["finished_at"], 1794673624930)
        self.assertEqual(notice["detail"], "turn finished")
        self.assertEqual(notice["from"], f"uds:{self.socket_path}")
        self.assertEqual(notice["msgV"], 1)

    async def test_publish_idle_without_a_key_file_sends_no_auth_line(self):
        server, reply_path, received = await self._subscriber()
        for name in os.listdir(self.bridge.sessions_dir):
            if name.endswith(".key"):
                os.remove(os.path.join(self.bridge.sessions_dir, name))
        try:
            await self._listen_and_post(self._subscribe_frame(f"uds:{reply_path}"))
            res = await self.bridge.publish_idle()
        finally:
            server.close()
            await server.wait_closed()
        self.assertEqual(res["notified"], 1)
        self.assertEqual([f["type"] for f in received], ["control"])
        self.assertNotIn("detail", received[0])

    async def test_publish_idle_reports_an_unreachable_subscriber_and_drops_it(self):
        gone = os.path.join(self.tmp_dir.name, "gone.sock")
        sub_id = str(uuid.uuid4())
        await self._listen_and_post(self._subscribe_frame(f"uds:{gone}", sub_id))
        res = await self.bridge.publish_idle()
        self.assertEqual(res["notified"], 0)
        self.assertEqual(res["pending"], 0)
        self.assertEqual([(f["msg_id"], f["reply"]) for f in res["failed"]], [(sub_id, f"uds:{gone}")])
        self.assertTrue(res["failed"][0]["error"])

    async def test_idle_subscriptions_expire(self):
        await self._listen_and_post(self._subscribe_frame("uds:/some/reply.sock"))
        for sub in self.bridge._idle_subscribers.values():
            sub["subscribed_at"] -= self.bridge.IDLE_SUBSCRIPTION_TTL + 1
        self.assertEqual(self.bridge.pending_idle_subscriptions(), 0)
        res = await self.bridge.publish_idle()
        self.assertEqual(res, {"notified": 0, "failed": [], "pending": 0})

    async def test_control_frames_are_not_stored_as_messages(self):
        frame = {"type": "control", "action": "peer_message_status", "status": "delivered",
                 "orig_msg_id": str(uuid.uuid4()), "msgV": 1, "msg_id": str(uuid.uuid4())}
        await self._listen_and_post(frame)
        self.assertEqual(self.bridge.get_unread_messages(mark_read=False), {})

    async def test_oversized_message_is_refused_before_sending(self):
        mock_sock_path = os.path.join(self.tmp_dir.name, "mock_big.sock")
        connections = []

        async def mock_handler(reader, writer):
            connections.append(1)
            writer.close()
            await writer.wait_closed()

        mock_server = await asyncio.start_unix_server(mock_handler, mock_sock_path)
        self.bridge.active_peers = {
            "mock-peer": {"name": "mock-peer", "pid": 88888, "sessionId": "mock-session-xyz",
                          "socket": mock_sock_path, "token": "", "cwd": "/tmp"}
        }

        async def bypass_verify():
            return self.bridge.active_peers
        self.bridge.verify_and_purge_sessions = bypass_verify

        too_big = "x" * (self.bridge.MAX_FRAME_BYTES + 1)
        res = await self.bridge.send_message("mock-peer", too_big)
        await asyncio.sleep(0.05)

        self.assertFalse(res["success"])
        self.assertIn("too large", res["error"])
        self.assertIn(str(self.bridge.MAX_FRAME_BYTES), res["error"])
        self.assertEqual(connections, [])
        self.assertEqual(self.bridge.response_store, {})

        mock_server.close()
        await mock_server.wait_closed()

    async def test_outbound_send_without_a_peer_token_sends_no_auth_line(self):
        mock_sock_path = os.path.join(self.tmp_dir.name, "mock_notoken.sock")
        received_frames = []

        async def mock_handler(reader, writer):
            while True:
                line = await reader.readline()
                if not line:
                    break
                received_frames.append(json.loads(line.decode("utf-8").strip()))
            writer.close()
            await writer.wait_closed()

        mock_server = await asyncio.start_unix_server(mock_handler, mock_sock_path)
        self.bridge.active_peers = {
            "mock-peer": {"name": "mock-peer", "pid": 88888, "sessionId": "mock-session-xyz",
                          "socket": mock_sock_path, "token": "", "cwd": "/tmp"}
        }

        async def bypass_verify():
            return self.bridge.active_peers
        self.bridge.verify_and_purge_sessions = bypass_verify

        res = await self.bridge.send_to_claude("mock-peer", "No token here")
        await asyncio.sleep(0.05)

        self.assertTrue(res["success"])
        self.assertEqual([f["type"] for f in received_frames], ["user"])

        mock_server.close()
        await mock_server.wait_closed()


class PeerDirTestCase(unittest.IsolatedAsyncioTestCase):
    """Sessions dir with two live dummy processes and unix-socket listeners standing in for peers."""

    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.sessions_dir = os.path.join(self.tmp_dir.name, "sessions")
        os.makedirs(self.sessions_dir)
        self.procs = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
        self.pid_a, self.pid_b = self.procs[0].pid, self.procs[1].pid
        self.servers = []
        self.client = ClaudeClient(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "sender.sock"),
            session_name="sender",
            enable_storage=False,
            as_bridge=False,
        )
        self.client.sessions_dir = self.sessions_dir

    async def asyncTearDown(self):
        for server in self.servers:
            server.close()
            await server.wait_closed()
        for proc in self.procs:
            proc.kill()
            proc.wait()
        self.tmp_dir.cleanup()

    def _descriptor(self, filename, pid, name, sock, domain=None, **extra):
        path = os.path.join(self.sessions_dir, filename)
        data = {"pid": pid, "name": name, "messagingSocketPath": sock, "sessionId": f"sid-{pid}", **extra}
        if domain:
            data["pidDomain"] = domain
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    async def _listen(self, name, received):
        sock = os.path.join(self.tmp_dir.name, f"{name}.sock")

        async def handler(reader, writer):
            line = await reader.readline()
            if line:
                received.append(json.loads(line.decode("utf-8")))
            writer.close()

        self.servers.append(await asyncio.start_unix_server(handler, sock))
        return sock


class TestDuplicateSessionNames(PeerDirTestCase):
    async def test_scan_keeps_every_live_session_sharing_a_name(self):
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", "/sock/a")
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "worker", "/sock/b")

        peers = ClaudeWire.scan_sessions(self.sessions_dir)

        self.assertEqual(
            sorted(peers), sorted([f"worker#{self.pid_a}", f"worker#{self.pid_b}"])
        )
        self.assertEqual({p["socket"] for p in peers.values()}, {"/sock/a", "/sock/b"})
        self.assertEqual({p["name"] for p in peers.values()}, {"worker"})

    async def test_unique_names_stay_keyed_by_plain_name(self):
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "solo", "/sock/a")
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "other", "/sock/b")

        peers = ClaudeWire.scan_sessions(self.sessions_dir)

        self.assertEqual(sorted(peers), ["other", "solo"])

    async def test_named_descriptor_for_same_pid_is_not_a_duplicate(self):
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", "/sock/a")
        self._descriptor("bridge-worker.json", self.pid_a, "worker", "/sock/a")

        peers = ClaudeWire.scan_sessions(self.sessions_dir)

        self.assertEqual(list(peers), ["worker"])

    async def test_verify_and_purge_keeps_duplicates_and_their_files(self):
        file_a = self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", "/sock/a")
        file_b = self._descriptor(f"{self.pid_b}.json", self.pid_b, "worker", "/sock/b")

        peers = await self.client.verify_and_purge_sessions()

        self.assertEqual(len(peers), 2)
        self.assertTrue(os.path.exists(file_a))
        self.assertTrue(os.path.exists(file_b))

    async def test_send_to_ambiguous_name_is_refused_with_candidates(self):
        received_a, received_b = [], []
        sock_a = await self._listen("a", received_a)
        sock_b = await self._listen("b", received_b)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", sock_a)
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "worker", sock_b)

        res = await self.client.send_message("worker", "who gets this?")
        await asyncio.sleep(0.05)

        self.assertFalse(res["success"])
        self.assertEqual({c["pid"] for c in res["candidates"]}, {self.pid_a, self.pid_b})
        self.assertEqual(received_a, [])
        self.assertEqual(received_b, [])

    async def test_send_by_pid_reaches_only_that_session(self):
        received_a, received_b = [], []
        sock_a = await self._listen("a", received_a)
        sock_b = await self._listen("b", received_b)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", sock_a)
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "worker", sock_b)

        res_b = await self.client.send_message(str(self.pid_b), "for b only")
        await asyncio.sleep(0.05)
        self.assertTrue(res_b["success"])
        self.assertEqual(received_a, [])
        self.assertEqual(len(received_b), 1)

        res_a = await self.client.send_message(str(self.pid_a), "for a only")
        await asyncio.sleep(0.05)
        self.assertTrue(res_a["success"])
        self.assertEqual(len(received_a), 1)
        self.assertEqual(len(received_b), 1)

    async def test_send_by_session_id_reaches_only_that_session(self):
        received_a, received_b = [], []
        sock_a = await self._listen("a", received_a)
        sock_b = await self._listen("b", received_b)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", sock_a)
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "worker", sock_b)

        res = await self.client.send_message(f"sid-{self.pid_a}", "for a only")
        await asyncio.sleep(0.05)

        self.assertTrue(res["success"])
        self.assertEqual(len(received_a), 1)
        self.assertEqual(received_b, [])


class TestReadOnlyPeerScan(PeerDirTestCase):
    def _dead_descriptor(self):
        finished = subprocess.Popen(["true"])
        finished.wait()
        return self._descriptor(f"{finished.pid}.json", finished.pid, "gone", "/sock/gone")

    async def test_send_from_a_non_bridge_client_keeps_dead_descriptors(self):
        received = []
        sock = await self._listen("a", received)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", sock)
        dead = self._dead_descriptor()

        res = await self.client.send_message("worker", "hello")
        await asyncio.sleep(0.05)

        self.assertTrue(res["success"])
        self.assertEqual(len(received), 1)
        self.assertTrue(os.path.exists(dead))

    async def test_send_from_a_bridge_purges_dead_descriptors(self):
        received = []
        sock = await self._listen("a", received)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "worker", sock)
        dead = self._dead_descriptor()
        bridge = ClaudeClient(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "bridge.sock"),
            session_name="bridge",
            enable_storage=False,
            as_bridge=True,
        )
        bridge.sessions_dir = self.sessions_dir

        res = await bridge.send_message("worker", "hello")

        self.assertTrue(res["success"])
        self.assertFalse(os.path.exists(dead))


class TestSameNamedDescriptors(unittest.TestCase):
    def test_cleanup_of_one_session_keeps_the_descriptor_of_another_with_the_same_name(self):
        with tempfile.TemporaryDirectory() as sessions_dir:
            first = ClaudeWire.register_descriptor(sessions_dir, "worker", 4001, "/sock/a")
            second = ClaudeWire.register_descriptor(sessions_dir, "worker", 4002, "/sock/b")
            self.assertNotEqual(first[2], second[2])

            ClaudeWire.cleanup_descriptor(*first[:3])

            self.assertFalse(os.path.exists(first[2]))
            with open(second[2], "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["pid"], 4002)


class TestAgentReporting(PeerDirTestCase):
    def _three_descriptors(self):
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "tagged", "/sock/a", agent="agy")
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "claude-shaped", "/sock/b",
                         version="2.1.352", peerProtocol=1, entrypoint="cli", peerFeatures=["notify_idle"])
        self.procs.append(subprocess.Popen(["sleep", "60"]))
        self._descriptor(f"{self.procs[-1].pid}.json", self.procs[-1].pid, "bare", "/sock/c")

    def test_resolve_agent_prefers_field_then_claude_shape_then_unknown(self):
        self.assertEqual(ClaudeWire.resolve_agent({"agent": "agy", "version": "1", "peerProtocol": 1}), "agy")
        self.assertEqual(ClaudeWire.resolve_agent({"version": "1", "peerProtocol": 1}), "claude")
        self.assertEqual(ClaudeWire.resolve_agent({"version": "1"}), "unknown")
        self.assertEqual(ClaudeWire.resolve_agent({"agent": "", "peerProtocol": 1}), "unknown")
        self.assertEqual(ClaudeWire.resolve_agent({"agent": 5}), "unknown")
        self.assertEqual(ClaudeWire.resolve_agent({}), "unknown")

    async def test_scan_reports_agent_and_descriptor_identity(self):
        self._three_descriptors()
        peers = ClaudeWire.scan_sessions(self.sessions_dir)
        self.assertEqual(peers["tagged"]["agent"], "agy")
        claude = peers["claude-shaped"]
        self.assertEqual(claude["agent"], "claude")
        self.assertEqual(
            (claude["version"], claude["entrypoint"], claude["peerProtocol"], claude["peerFeatures"]),
            ("2.1.352", "cli", 1, ["notify_idle"]),
        )
        self.assertEqual(peers["bare"]["agent"], "unknown")

    async def test_verify_and_purge_reports_the_same_agents_as_scan(self):
        self._three_descriptors()
        purged = await self.client.verify_and_purge_sessions()
        scanned = ClaudeWire.scan_sessions(self.sessions_dir)
        for name in ("tagged", "claude-shaped", "bare"):
            for key in ("agent", "version", "entrypoint", "peerProtocol", "peerFeatures", "clientVersion"):
                self.assertEqual(purged[name][key], scanned[name][key], f"{name}.{key}")

    def test_register_descriptor_writes_agent_and_client_version(self):
        with tempfile.TemporaryDirectory() as sessions_dir:
            default = ClaudeWire.register_descriptor(sessions_dir, "one", 4001, "/sock/a")
            tagged = ClaudeWire.register_descriptor(sessions_dir, "two", 4002, "/sock/b", agent="agy")
            written = []
            for result in (default, tagged):
                with open(result[0], "r", encoding="utf-8") as f:
                    written.append(json.load(f))
        self.assertEqual([d["agent"] for d in written], ["claude-chatter", "agy"])
        self.assertTrue(all(d["clientVersion"] and d["clientVersion"] == written[0]["clientVersion"] for d in written))

    def test_client_version_is_tool_version_slash_library_version(self):
        from claude_chatter.wire import library_version
        with tempfile.TemporaryDirectory() as sessions_dir:
            alone = ClaudeWire.register_descriptor(sessions_dir, "one", 4001, "/sock/a")
            both = ClaudeWire.register_descriptor(sessions_dir, "two", 4002, "/sock/b", agent="agy", agent_version="1.4.2")
            written = []
            for result in (alone, both):
                with open(result[0], "r", encoding="utf-8") as f:
                    written.append(json.load(f)["clientVersion"])
        self.assertEqual(written, [f"na/{library_version()}", f"1.4.2/{library_version()}"])
        self.assertNotIn("/", library_version())

    def test_agent_version_env_var_argument_and_re_registration(self):
        from claude_chatter.wire import library_version
        with tempfile.TemporaryDirectory() as tmp:
            client = ClaudeClient(bridge_socket_path=os.path.join(tmp, "a.sock"), session_name="av",
                                  enable_storage=False, as_bridge=False)
            client.sessions_dir = os.path.join(tmp, "sessions")

            def registered_client_version(**kwargs):
                client.register_session_descriptor(session_name="av", **kwargs)
                with open(client.session_json_path, "r", encoding="utf-8") as f:
                    value = json.load(f)["clientVersion"]
                client.cleanup_session_descriptor()
                return value

            with mock.patch.dict(os.environ, {"CHATTER_AGENT_VERSION": "9.9.9"}):
                self.assertEqual(registered_client_version(), f"9.9.9/{library_version()}")
                self.assertEqual(registered_client_version(agent_version="2.0.0"), f"2.0.0/{library_version()}")
                self.assertEqual(registered_client_version(), f"2.0.0/{library_version()}")

    def test_chatter_agent_env_var_names_the_agent_and_an_argument_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ClaudeClient(bridge_socket_path=os.path.join(tmp, "a.sock"), session_name="envd",
                                  enable_storage=False, as_bridge=False)
            client.sessions_dir = os.path.join(tmp, "sessions")
            with mock.patch.dict(os.environ, {"CHATTER_AGENT": "from-env"}):
                client.register_session_descriptor(session_name="envd")
                with open(client.session_json_path, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["agent"], "from-env")
                client.cleanup_session_descriptor()
                client.register_session_descriptor(session_name="envd", agent="explicit")
                with open(client.session_json_path, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["agent"], "explicit")
            client.cleanup_session_descriptor()

    def test_daemon_agent_flag_reaches_the_descriptor_registration(self):
        from claude_chatter import cli
        args = cli.build_parser().parse_args(["daemon", "--agent", "agy", "--agent-version", "1.4.2"])
        self.assertEqual((args.agent, args.agent_version), ("agy", "1.4.2"))
        bare = cli.build_parser().parse_args(["standalone"])
        self.assertEqual((bare.agent, bare.agent_version), (None, None))
        with mock.patch.object(cli, "ClaudeClient"), mock.patch.object(cli, "run_standalone", new=mock.Mock()) as run:
            with mock.patch.object(cli.asyncio, "run"):
                cli._cmd_standalone(args)
        self.assertEqual(run.call_args.kwargs, {"agent": "agy", "agent_version": "1.4.2"})

    def test_agent_survives_a_re_registration_without_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ClaudeClient(bridge_socket_path=os.path.join(tmp, "a.sock"), session_name="orig",
                                  enable_storage=False, as_bridge=False)
            client.sessions_dir = os.path.join(tmp, "sessions")
            client.register_session_descriptor(session_name="orig", agent="agy")
            client.cleanup_session_descriptor()
            client.register_session_descriptor(session_name="renamed")
            with open(client.session_json_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["agent"], "agy")
            client.cleanup_session_descriptor()


class TestBridgeSocketOwnership(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.sock_path = os.path.join(self.tmp_dir.name, "shared.sock")
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _bridge(self):
        return ClaudeClient(
            bridge_socket_path=self.sock_path, session_name="worker", enable_storage=False, as_bridge=True
        )

    async def _start(self, bridge):
        task = asyncio.create_task(bridge.start_bridge_listener())
        self.tasks.append(task)
        await asyncio.sleep(0.1)
        return task

    async def _can_connect(self):
        try:
            _, writer = await asyncio.open_unix_connection(self.sock_path)
        except OSError:
            return False
        writer.close()
        await writer.wait_closed()
        return True

    def test_default_socket_path_includes_the_pid(self):
        bridge = self._bridge()
        other = ClaudeClient(session_name="worker", enable_storage=False, as_bridge=True)
        self.assertNotEqual(
            bridge._get_default_socket_path(1111, "worker"), bridge._get_default_socket_path(2222, "worker")
        )
        self.assertTrue(os.path.basename(other.bridge_socket_path).endswith(f"-{other.pid}.sock"))

    async def test_second_bridge_does_not_take_over_a_live_socket(self):
        first, second = self._bridge(), self._bridge()
        await self._start(first)

        await self._start(second)

        self.assertIn("already listening", second.listener_error)
        self.assertIsNone(first.listener_error)
        self.assertTrue(await self._can_connect())

    async def test_cleanup_leaves_a_socket_this_bridge_did_not_create(self):
        first, second = self._bridge(), self._bridge()
        await self._start(first)
        await self._start(second)

        second.cleanup_socket()

        self.assertTrue(os.path.exists(self.sock_path))
        self.assertTrue(await self._can_connect())

    async def test_cleanup_removes_the_socket_this_bridge_created(self):
        bridge = self._bridge()
        await self._start(bridge)

        bridge.cleanup_socket()

        self.assertFalse(os.path.exists(self.sock_path))

    async def test_stale_socket_file_is_replaced(self):
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(self.sock_path)
        stale.close()
        bridge = self._bridge()

        await self._start(bridge)

        self.assertIsNone(bridge.listener_error)
        self.assertTrue(await self._can_connect())


class TestPruneFrequency(PeerDirTestCase):
    async def test_session_scans_do_not_prune_the_message_store(self):
        client = ClaudeClient(
            bridge_socket_path=os.path.join(self.tmp_dir.name, "stored.sock"),
            session_name="stored",
            db_path=os.path.join(self.tmp_dir.name, "messages.db"),
            enable_storage=True,
            as_bridge=True,
        )
        self.addCleanup(client.store.close)
        client.sessions_dir = self.sessions_dir

        with mock.patch.object(MessageStore, "prune") as prune:
            for _ in range(3):
                await client.verify_and_purge_sessions()

        prune.assert_not_called()

    async def test_saving_messages_still_prunes_at_most_once_an_hour(self):
        store = MessageStore(os.path.join(self.tmp_dir.name, "hourly.db"))
        self.addCleanup(store.close)

        with mock.patch.object(MessageStore, "prune", autospec=True, side_effect=MessageStore.prune) as prune:
            for i in range(3):
                store.save_message(f"m{i}", {"direction": "inbound", "content": "x"}, "stored")

        self.assertEqual(prune.call_count, 1)


class TestTargetResolution(PeerDirTestCase):
    def _peers(self, *names):
        self.client.active_peers = ClaudeWire.index_peers(
            {"name": n, "pid": 1000 + i, "sessionId": f"sid-{i}", "socket": f"/sock/{n}"}
            for i, n in enumerate(names)
        )

    async def test_exact_name_wins_over_longer_names_containing_it(self):
        self._peers("api-worker", "api")

        self.assertEqual(self.client._resolve_session("api")["name"], "api")

    async def test_unique_partial_name_resolves_case_insensitively(self):
        self._peers("api-worker", "db")

        self.assertEqual(self.client._resolve_session("WORK")["name"], "api-worker")

    async def test_ambiguous_partial_name_raises_with_all_candidates(self):
        self._peers("api-worker", "rapid-db", "other")

        with self.assertRaises(AmbiguousSessionError) as ctx:
            self.client._resolve_session("api")

        self.assertEqual({c["name"] for c in ctx.exception.candidates}, {"api-worker", "rapid-db"})

    async def test_catch_all_aliases_do_not_pick_a_session(self):
        self._peers("api-worker", "rapid-db")

        for alias in ("any", "first", "default", "active"):
            self.assertIsNone(self.client._resolve_session(alias), alias)

    async def test_send_to_ambiguous_partial_name_delivers_nothing(self):
        received_a, received_b = [], []
        sock_a = await self._listen("a", received_a)
        sock_b = await self._listen("b", received_b)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "api-worker", sock_a)
        self._descriptor(f"{self.pid_b}.json", self.pid_b, "rapid-db", sock_b)

        res = await self.client.send_message("api", "which one?")
        await asyncio.sleep(0.05)

        self.assertFalse(res["success"])
        self.assertEqual({c["name"] for c in res["candidates"]}, {"api-worker", "rapid-db"})
        self.assertEqual(received_a, [])
        self.assertEqual(received_b, [])

    async def test_send_to_any_alias_delivers_nothing(self):
        received = []
        sock = await self._listen("a", received)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "api-worker", sock)

        res = await self.client.send_message("any", "to whoever")
        await asyncio.sleep(0.05)

        self.assertFalse(res["success"])
        self.assertEqual(received, [])


class TestPidDomainFiltering(PeerDirTestCase):
    FOREIGN = "linux:0123456789abcdef0123456789abcdef:pid:[4026539999]"

    async def test_purge_keeps_foreign_domain_descriptor_with_unknown_pid(self):
        path = self._descriptor("999999.json", 999999, "elsewhere", "/sock/e", domain=self.FOREIGN)

        peers = await self.client.verify_and_purge_sessions()

        self.assertTrue(os.path.exists(path))
        self.assertEqual(peers, {})

    async def test_foreign_domain_descriptor_is_not_listed_even_if_the_pid_exists_locally(self):
        path = self._descriptor(f"{self.pid_a}.json", self.pid_a, "elsewhere", "/sock/e", domain=self.FOREIGN)

        self.assertEqual(ClaudeWire.scan_sessions(self.sessions_dir), {})
        self.assertEqual(await self.client.verify_and_purge_sessions(), {})
        self.assertTrue(os.path.exists(path))

    async def test_local_domain_dead_session_is_still_purged(self):
        local = ClaudeWire.compute_pid_domain(os.getpid())
        path = self._descriptor("999999.json", 999999, "gone", "/sock/g", domain=local)

        await self.client.verify_and_purge_sessions()

        self.assertFalse(os.path.exists(path))

    async def test_local_domain_live_session_is_listed(self):
        local = ClaudeWire.compute_pid_domain(os.getpid())
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "here", "/sock/h", domain=local)

        self.assertEqual(list(ClaudeWire.scan_sessions(self.sessions_dir)), ["here"])

    async def test_send_to_foreign_domain_session_delivers_nothing(self):
        received = []
        sock = await self._listen("e", received)
        self._descriptor(f"{self.pid_a}.json", self.pid_a, "elsewhere", sock, domain=self.FOREIGN)

        res = await self.client.send_message("elsewhere", "hello?")
        await asyncio.sleep(0.05)

        self.assertFalse(res["success"])
        self.assertEqual(received, [])


class TestCoreCLI(unittest.TestCase):
    def setUp(self):
        self.script_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "claude_chatter", "cli.py"))

    def test_cli_list(self):
        """Verify python3 cli.py list --json executes and returns valid JSON."""
        res = subprocess.run(
            [sys.executable, self.script_path, "list", "--json"],
            capture_output=True,
            text=True
        )
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout)
        self.assertIsInstance(data, dict)

    def _run_script(self, tmp, *argv):
        env = dict(os.environ, HOME=tmp)
        return subprocess.run([sys.executable, self.script_path, *argv], capture_output=True, text=True, env=env)

    def test_cli_jobs_runs_as_a_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run_script(tmp, "jobs", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsInstance(json.loads(res.stdout), (dict, list))

    def test_cli_history_runs_as_a_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "messages.db")
            MessageStore(db).close()
            res = self._run_script(tmp, "history", "--name", "x", "--db", db, "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {})

    def test_cli_list_and_jobs_keep_dead_session_files(self):
        finished = subprocess.Popen(["true"])
        finished.wait()
        for command in ("list", "jobs"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                sessions = os.path.join(tmp, ".claude", "sessions")
                os.makedirs(sessions)
                descriptor = os.path.join(sessions, f"{finished.pid}.json")
                with open(descriptor, "w", encoding="utf-8") as f:
                    json.dump({"pid": finished.pid, "name": "gone", "messagingSocketPath": "/sock/gone"}, f)
                res = self._run_script(tmp, command, "--json")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(os.path.exists(descriptor))

    def test_cli_list_agent_filter(self):
        procs = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in procs])
        with tempfile.TemporaryDirectory() as tmp:
            sessions = os.path.join(tmp, ".claude", "sessions")
            os.makedirs(sessions)
            for proc, name, extra in ((procs[0], "tagged", {"agent": "agy"}),
                                      (procs[1], "claudish", {"version": "2.1.352", "peerProtocol": 1})):
                with open(os.path.join(sessions, f"{proc.pid}.json"), "w", encoding="utf-8") as f:
                    json.dump({"pid": proc.pid, "name": name, "messagingSocketPath": f"/sock/{name}", **extra}, f)
            listed = {agent: sorted(json.loads(self._run_script(tmp, "list", "--json", *flt).stdout))
                      for agent, flt in (("all", ()), ("agy", ("--agent", "agy")), ("claude", ("--agent", "claude")),
                                         ("none", ("--agent", "nope")))}
            table = self._run_script(tmp, "list", "--agent", "agy").stdout
        self.assertEqual(listed, {"all": ["claudish", "tagged"], "agy": ["tagged"], "claude": ["claudish"], "none": []})
        self.assertIn("AGENT", table.split("\n")[0])
        self.assertIn("tagged", table)
        self.assertNotIn("claudish", table)

    def test_cli_purge(self):
        """Verify python3 cli.py purge executes successfully."""
        res = subprocess.run(
            [sys.executable, self.script_path, "purge"],
            capture_output=True,
            text=True
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("Purge scan completed", res.stdout)

    def test_cli_standalone_daemon(self):
        """Verify python3 cli.py standalone starts and stops gracefully on SIGTERM."""
        socket_path = f"/tmp/test_standalone_{uuid.uuid4().hex[:8]}.sock"
        proc = subprocess.Popen(
            [sys.executable, self.script_path, "standalone", "--socket", socket_path, "--name", "test-standalone-daemon"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )

        try:
            time.sleep(1.0)
            self.assertTrue(os.path.exists(socket_path))
            proc.terminate()
            stdout, stderr = proc.communicate(timeout=3)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("Standalone daemon shut down gracefully", stderr)
            self.assertFalse(os.path.exists(socket_path))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            if os.path.exists(socket_path):
                try:
                    os.remove(socket_path)
                except OSError:
                    pass

    def test_cli_standalone_exits_non_zero_when_the_listener_cannot_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            socket_path = os.path.join(tmp, "missing-dir", "x.sock")
            res = self._run_script(tmp, "standalone", "--socket", socket_path, "--name", "no-listener")
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("Fatal standalone server error", res.stderr)
            self.assertNotIn("shut down gracefully", res.stderr)

    def test_cli_standalone_send(self):
        """Verify python3 cli.py send dispatches to a standalone daemon.
        send_message is fire-and-forget (no auto-reply scaffold, no transcript
        polling) - a real reply, if any, arrives later via a genuine send_message
        call from the target instead."""
        socket_path = f"/tmp/test_pingpong_{uuid.uuid4().hex[:8]}.sock"
        daemon_name = f"suite-daemon-{uuid.uuid4().hex[:6]}"

        proc = subprocess.Popen(
            [sys.executable, self.script_path, "standalone", "--socket", socket_path, "--name", daemon_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )

        try:
            time.sleep(1.0)
            self.assertTrue(os.path.exists(socket_path))

            # Send message to the daemon using send; dispatch should succeed
            # immediately since send_message is fire-and-forget.
            res = subprocess.run(
                [sys.executable, self.script_path, "send", daemon_name, "hello standalone", "--json"],
                capture_output=True,
                text=True,
                timeout=10
            )
            self.assertEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertTrue(data.get("success"))
            self.assertEqual(data.get("status"), "dispatched")

        finally:
            proc.terminate()
            proc.communicate(timeout=3)
            if os.path.exists(socket_path):
                try:
                    os.remove(socket_path)
                except OSError:
                    pass


class TestListJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        job_dir = os.path.join(self.tmp.name, "jobs", "abc12345")
        os.makedirs(job_dir)
        transcript = os.path.join(self.tmp.name, "t.jsonl")
        open(transcript, "w").close()
        with open(os.path.join(job_dir, "state.json"), "w") as f:
            json.dump({
                "state": "done", "detail": "PR #1 open", "output": {"result": "final summary"}, "name": "demo", "daemonShort": "abc12345",
                "updatedAt": "2026-11-02T10:00:00Z", "cwd": "/x",
                "children": [{"id": "1", "kind": "pr", "href": "https://example.test/pr/1"}],
                "respawnFlags": ["--secret"], "providerEnv": {"K": "V"}, "linkScanPath": transcript,
            }, f)
        with open(os.path.join(job_dir, "timeline.jsonl"), "w") as f:
            f.write(json.dumps({"at": "t1", "state": "working", "detail": "a", "text": "long"}) + "\n")
            f.write(json.dumps({"at": "t2", "state": "done", "detail": "b", "text": "long"}) + "\n")
            f.write("not json\n")
        with open(os.path.join(self.tmp.name, "jobs", "bad.json"), "w") as f:
            f.write("{")
        os.makedirs(os.path.join(self.tmp.name, "jobs", "broken"))
        with open(os.path.join(self.tmp.name, "jobs", "broken", "state.json"), "w") as f:
            f.write("{")

    def tearDown(self):
        self.tmp.cleanup()

    def test_lists_finished_job_without_sensitive_fields(self):
        from claude_chatter.jobs import list_jobs
        jobs = list_jobs(claude_dir=self.tmp.name)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["id"], "abc12345")
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["output"], {"result": "final summary"})
        self.assertEqual(job["children"][0]["href"], "https://example.test/pr/1")
        self.assertEqual(job["last_timeline"], {"at": "t2", "state": "done", "detail": "b"})
        self.assertTrue(job["transcript_path"].endswith("t.jsonl"))
        self.assertIsNotNone(job["transcript_mtime"])
        self.assertIsNone(job["live"])
        for hidden in ("respawnFlags", "providerEnv", "linkScanPath"):
            self.assertNotIn(hidden, job)

    def test_joins_live_session_by_job_id(self):
        from claude_chatter.jobs import list_jobs
        live = {"s": {"pid": 5, "kind": "bg", "status": "idle", "parkedJobId": "abc12345", "token": "t"}}
        job = list_jobs(claude_dir=self.tmp.name, live_sessions=live)[0]
        self.assertEqual(job["live"], {"pid": 5, "kind": "bg", "status": "idle"})

    def test_running_requires_live_worker_with_matching_start_time(self):
        from claude_chatter.jobs import list_jobs
        with open("/proc/%d/stat" % os.getpid()) as f:
            start = f.read().rsplit(")", 1)[1].split()[19]
        os.makedirs(os.path.join(self.tmp.name, "daemon"))
        roster = os.path.join(self.tmp.name, "daemon", "roster.json")
        with open(roster, "w") as f:
            json.dump({"workers": {"abc12345": {"pid": os.getpid(), "procStart": start}}}, f)
        self.assertTrue(list_jobs(claude_dir=self.tmp.name)[0]["running"])
        with open(roster, "w") as f:
            json.dump({"workers": {"abc12345": {"pid": os.getpid(), "procStart": "1"}}}, f)
        self.assertFalse(list_jobs(claude_dir=self.tmp.name)[0]["running"])
        os.remove(roster)
        self.assertFalse(list_jobs(claude_dir=self.tmp.name)[0]["running"])

    def test_pr_state_comes_from_cache(self):
        from claude_chatter.jobs import list_jobs
        with open(os.path.join(self.tmp.name, "gh-pr-status-cache.json"), "w") as f:
            json.dump({"https://example.test/pr/1": {"state": "MERGED", "title": "t"}}, f)
        self.assertEqual(list_jobs(claude_dir=self.tmp.name)[0]["children"][0]["pr_state"], "MERGED")

    def test_redact_peers_drops_token_only(self):
        peers = {"a": {"name": "a", "token": "secret", "pid": 1}}
        self.assertEqual(ClaudeMessagingProtocol.redact_peers(peers), {"a": {"name": "a", "pid": 1}})
        self.assertIn("token", peers["a"])


class TestClientCoreOperations(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_core.db")
        self.sock_path = os.path.join(self.tmp_dir.name, "test_core.sock")
        self.session_name = "test-core-sess"

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_client_get_history_pagination_and_ordering(self):
        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        for i in range(1, 6):
            client.response_store[f"msg_{i}"] = {
                "direction": "inbound",
                "content": f"msg {i}",
                "timestamp": float(i)
            }
        single = client.get_history(msg_id="msg_3")
        self.assertIn("history", single)
        self.assertEqual(single["history"]["msg_3"]["content"], "msg 3")

        all_res = client.get_history()
        self.assertEqual(len(all_res["history"]), 5)
        self.assertEqual(list(all_res["history"].keys()), ["msg_5", "msg_4", "msg_3", "msg_2", "msg_1"])

        p1 = client.get_history(limit=2)
        self.assertEqual(list(p1["history"].keys()), ["msg_5", "msg_4"])

        p2 = client.get_history(limit=2, offset=2)
        self.assertEqual(list(p2["history"].keys()), ["msg_3", "msg_2"])
        client.cleanup_socket()

    async def test_client_persistence_error_on_unwritable_db(self):
        from claude_chatter.storage import MessageStore
        bad_dir = os.path.join(self.tmp_dir.name, "bad_dir")
        os.makedirs(bad_dir, exist_ok=True)
        # Block directory creation deterministically for both root and non-root users
        blocking_file = os.path.join(bad_dir, "blocking_file")
        with open(blocking_file, "w", encoding="utf-8") as f:
            f.write("block")
        bad_db = os.path.join(blocking_file, "messages.db")
        store = MessageStore(bad_db)
        self.assertTrue(store.is_disabled())
        self.assertIsNotNone(store.last_error)

        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name="disabled-store-sess",
            db_path=bad_db
        )
        self.assertIsNotNone(client.persistence_error)
        history = client.get_history()
        self.assertIn("persistence_error", history)
        client.cleanup_socket()

    async def test_client_rename_with_unread_messages_pending(self):
        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name="pending-sess",
            db_path=self.db_path
        )
        client.response_store["pending_1"] = {
            "direction": "inbound",
            "read": False,
            "content": "unread message payload",
            "timestamp": 1.0
        }
        res = client.rename_session(new_name="renamed-pending-sess")
        self.assertTrue(res["success"])
        self.assertEqual(client.session_name, "renamed-pending-sess")

        unread = client.get_unread_messages(mark_read=False)
        self.assertIn("pending_1", unread)
        self.assertEqual(unread["pending_1"]["content"], "unread message payload")
        client.cleanup_session_descriptor()
        client.cleanup_socket()

    async def test_client_simulated_db_failure_during_rename_raises_storage_error(self):
        import sqlite3
        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name="original-name",
            db_path=self.db_path
        )
        client.register_session_descriptor(session_name="original-name")

        with mock.patch.object(client.store, "rename_session", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(StorageError):
                client.rename_session(new_name="failed-name")

        self.assertEqual(client.session_name, "original-name")
        self.assertEqual(client.response_store._session_name, "original-name")
        client.cleanup_session_descriptor()
        client.cleanup_socket()

    async def test_client_get_history_with_persistence_error_preserves_memory(self):
        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name=self.session_name,
            db_path=self.db_path
        )
        client.response_store["target_msg"] = {
            "direction": "inbound",
            "read": False,
            "content": "test payload",
            "timestamp": time.time()
        }
        client.store._disabled = True
        client.store.last_error = "disk failure simulated"

        res = client.get_history(msg_id="target_msg")
        self.assertIn("persistence_error", res)
        self.assertEqual(res["persistence_error"], "disk failure simulated")
        self.assertIn("target_msg", res["history"])

        self.assertNotIn("persistence_error", client.response_store["target_msg"])
        client.cleanup_socket()

    async def test_client_rename_rejected_when_name_in_use_raises_session_name_in_use_error(self):
        sessions_dir = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
        os.makedirs(sessions_dir, exist_ok=True)

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2.0)"])
        fake_desc = os.path.join(sessions_dir, f"{proc.pid}.json")
        desc_data = {
            "name": "already-active-sess",
            "pid": proc.pid,
            "cwd": "/some/other/cwd"
        }
        with open(fake_desc, "w", encoding="utf-8") as f:
            json.dump(desc_data, f)

        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name="my-curr-sess",
            db_path=self.db_path
        )
        client.register_session_descriptor(session_name="my-curr-sess")

        try:
            with self.assertRaises(SessionNameInUseError) as ctx:
                client.rename_session(new_name="already-active-sess")
            self.assertIn("currently in use by an active session", str(ctx.exception))
            self.assertEqual(client.session_name, "my-curr-sess")
        finally:
            proc.kill()
            proc.wait()
            if os.path.exists(fake_desc):
                os.remove(fake_desc)
            client.cleanup_session_descriptor()
            client.cleanup_socket()

    async def test_client_message_received_after_rename_stored_under_new_name_and_id(self):
        client = ClaudeClient(
            bridge_socket_path=self.sock_path,
            session_name="orig-sess",
            db_path=self.db_path
        )
        client.register_session_descriptor(session_name="orig-sess")
        client.rename_session(new_name="new-sess")

        server_task = asyncio.create_task(client.start_bridge_listener())
        await asyncio.sleep(0.1)

        reader, writer = await asyncio.open_unix_connection(self.sock_path)
        msg_id = "after_rename_msg_1"
        frame = {
            "msgV": 1,
            "msg_id": msg_id,
            "type": "user",
            "message": {
                "role": "user",
                "content": "message after rename"
            },
            "sender": "sender_peer"
        }
        writer.write((json.dumps(frame) + "\n").encode("utf-8"))
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.close()
        await writer.wait_closed()

        self.assertIn(msg_id, client.response_store)
        self.assertEqual(client.response_store[msg_id]["content"], "message after rename")

        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass

        client.cleanup_session_descriptor()
        client.cleanup_socket()

        from claude_chatter.storage import MessageStore
        check_store = MessageStore(self.db_path)
        conn = check_store._get_connection()
        cur = conn.execute("SELECT session_name, session_id FROM messages WHERE msg_id = ?", (msg_id,))
        row = cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["session_name"], "new-sess")
        self.assertEqual(row["session_id"], client.session_id)
        check_store.close()


class TestCliSubcommandsAndTables(unittest.TestCase):
    def test_modes_are_subcommands_and_flags_are_gone(self):
        from claude_chatter.cli import build_parser
        parser = build_parser()
        self.assertEqual(parser.parse_args(["list", "--json"]).command, "list")
        self.assertEqual(parser.parse_args(["daemon"]).command, "daemon")
        args = parser.parse_args(["send", "peer", "hello"])
        self.assertEqual((args.session, args.message), ("peer", "hello"))
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            for legacy in ("--list", "--jobs", "--inbox", "--history", "--purge", "--standalone"):
                with self.assertRaises(SystemExit, msg=legacy):
                    parser.parse_args([legacy])

    def test_common_options_work_before_and_after_the_command(self):
        from claude_chatter.cli import build_parser
        parser = build_parser()
        before = parser.parse_args(["--name", "a", "--db", "/x.db", "inbox"])
        after = parser.parse_args(["inbox", "--name", "a", "--db", "/x.db"])
        self.assertEqual((before.name, before.db), ("a", "/x.db"))
        self.assertEqual((after.name, after.db), ("a", "/x.db"))
        self.assertIsNone(parser.parse_args(["list"]).name)

    def test_table_has_aligned_columns_and_clips_the_last_one(self):
        from claude_chatter.render import render_table
        cols = [("A", lambda r: r[0]), ("LONGHEAD", lambda r: r[1]), ("TAIL", lambda r: r[2])]
        out = render_table(cols, [("x", "y", "z" * 100), ("longer", None, "")], width=40)
        lines = out.split("\n")
        self.assertEqual(lines[0], "A       LONGHEAD  TAIL")
        self.assertEqual(lines[1], "x       y         " + "z" * 19 + "...")
        self.assertEqual(lines[2], "longer  -         -")
        self.assertTrue(all(len(line) <= 40 for line in lines))
        self.assertTrue(out.isascii())

    def test_cell_text_stays_on_one_line(self):
        from claude_chatter.render import render_table
        out = render_table([("C", lambda r: r)], ["line one\n\tline two"], width=80)
        self.assertEqual(out.split("\n"), ["C", "line one line two"])

    def test_fmt_time_accepts_seconds_millis_and_iso(self):
        from claude_chatter.render import fmt_time
        self.assertEqual(fmt_time(1700000000), fmt_time(1700000000 * 1000))
        self.assertEqual(fmt_time("2026-11-26T10:11:12.345Z"), "2026-11-26 10:11:12")
        self.assertEqual(fmt_time(None), "-")

    def test_fmt_ago_units(self):
        from claude_chatter.render import fmt_ago
        now = 1_700_000_000
        self.assertEqual(fmt_ago(now - 5, now), "5s ago")
        self.assertEqual(fmt_ago((now - 180) * 1000, now), "3m ago")
        self.assertEqual(fmt_ago(now - 7300, now), "2h ago")
        self.assertEqual(fmt_ago(now - 4 * 86400, now), "4d ago")
        self.assertEqual(fmt_ago(now + 30, now), "now")
        self.assertEqual(fmt_ago("2023-11-14T22:13:20.000Z", now), "now")
        self.assertEqual(fmt_ago(None, now), "-")
        self.assertEqual(fmt_ago("garbage", now), "-")

    def test_sessions_table_shows_updated_as_age(self):
        from claude_chatter.render import sessions_table
        peers = {"a": {"name": "a", "pid": 1, "updatedAt": int((time.time() - 7300) * 1000), "cwd": "/w"}}
        self.assertIn("2h ago", sessions_table(peers, width=100))

    def test_narrow_table_shortens_home_before_dropping_columns(self):
        from claude_chatter.render import sessions_table
        peers = {"a": {"name": "a", "pid": 1, "kind": "bg", "status": "idle", "sessionId": "abcdef123456",
                       "cwd": "/h/user/proj/deep"}}
        with mock.patch.dict(os.environ, {"HOME": "/h/user"}):
            wide = sessions_table(peers, width=200)
            self.assertIn("/h/user/proj/deep", wide)
            width = max(len(line) for line in wide.split("\n")) - 3
            out = sessions_table(peers, width=width)
        header = out.split("\n")[0]
        self.assertIn("SID", header)
        self.assertIn("~/proj/deep", out)
        self.assertNotIn("...", out)
        self.assertTrue(all(len(line) <= width for line in out.split("\n")))

    def test_very_narrow_table_drops_ranked_columns_and_fits(self):
        from claude_chatter.render import sessions_table
        peers = {"a": {"name": "a", "pid": 1, "kind": "bg", "status": "idle", "sessionId": "abcdef123456",
                       "cwd": "/some/long/working/directory/path"}}
        out = sessions_table(peers, width=40)
        header = out.split("\n")[0].split()
        self.assertEqual(header[0], "NAME")
        self.assertEqual(header[-1], "CWD")
        self.assertNotIn("SID", header)
        self.assertTrue(all(len(line) <= 40 for line in out.split("\n")))

    def test_sessions_table_rows_and_empty(self):
        from claude_chatter.render import sessions_table
        peers = {
            "zeta": {"name": "zeta", "pid": 20, "agent": "agy", "kind": "bg", "status": "idle", "sessionId": "abcdef123456", "cwd": "/w/z"},
            "alpha": {"name": "alpha", "pid": 10, "agent": "claude", "kind": "interactive", "status": "busy", "sessionId": "", "cwd": "/w/a"},
        }
        lines = sessions_table(peers, width=100).split("\n")
        self.assertEqual(lines[0].split(), ["NAME", "PID", "AGENT", "KIND", "STATUS", "SID", "UPDATED", "CWD"])
        self.assertEqual(lines[1].split(), ["alpha", "10", "claude", "interactive", "busy", "-", "-", "/w/a"])
        self.assertEqual(lines[2].split(), ["zeta", "20", "agy", "bg", "idle", "abcd", "-", "/w/z"])
        self.assertEqual(sessions_table({}), "(no active sessions)")

    def test_jobs_table_rows_and_empty(self):
        from claude_chatter.render import jobs_table
        jobs = [{"id": "j1", "name": "build", "state": "done", "running": False, "live": None, "detail": "all green"},
                {"id": "j2", "name": "lint", "state": "working", "running": True, "live": {"pid": 77}, "detail": None}]
        lines = jobs_table(jobs, width=100).split("\n")
        self.assertEqual(lines[1].split(), ["j1", "build", "done", "no", "-", "-", "all", "green"])
        self.assertEqual(lines[2].split(), ["j2", "lint", "working", "yes", "77", "-", "-"])
        self.assertEqual(jobs_table([]), "(no jobs)")

    def test_messages_table_direction_peer_and_read(self):
        from claude_chatter.render import messages_table
        msgs = {
            "m1": {"direction": "inbound", "sender": "bob", "status": "received", "read": False, "content": "hi", "timestamp": 1700000000},
            "m2": {"direction": "outbound", "target_session": "carol", "status": "dispatched", "content": "yo", "timestamp": 1700000001},
        }
        lines = messages_table(msgs, width=100).split("\n")
        self.assertEqual(lines[0].split(), ["TIME", "DIR", "PEER", "STATUS", "READ", "ID", "CONTENT"])
        self.assertEqual(lines[1].split()[2:], ["in", "bob", "received", "no", "m1", "hi"])
        self.assertEqual(lines[2].split()[2:], ["out", "carol", "dispatched", "-", "m2", "yo"])
        self.assertEqual(messages_table({}), "(no messages)")

    def test_cli_inbox_prints_table_by_default_and_json_with_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "cli.db")
            from claude_chatter.storage import MessageStore
            store = MessageStore(db_path)
            store.save_message("tbl_1", {
                "direction": "inbound", "read": False, "sender": "bob",
                "content": "table payload", "timestamp": time.time(),
            }, "tbl-sess")
            store.close()
            base = [sys.executable, "-m", "claude_chatter.cli", "inbox", "--name", "tbl-sess", "--db", db_path]
            table = subprocess.run(base, capture_output=True, text=True, check=True).stdout
            self.assertEqual(table.split("\n")[0].split(), ["TIME", "DIR", "PEER", "STATUS", "READ", "ID", "CONTENT"])
            self.assertIn("table payload", table)
            self.assertFalse(table.lstrip().startswith("{"))
            as_json = subprocess.run(base + ["--json"], capture_output=True, text=True, check=True).stdout
            self.assertEqual(json.loads(as_json)["tbl_1"]["content"], "table payload")


class TestSessionIdPerExplicitName(unittest.TestCase):
    """Same project, one persisted per-project id: only the default name may reuse it, with or without storage."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        patcher = mock.patch.dict(os.environ, {"HOME": self.tmp})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("CHATTER_SESSION_NAME", "CHATTER_PROJECT_PATH", "CHATTER_BRIDGE_SOCKET"):
            os.environ.pop(key, None)
        self.project = os.path.join(self.tmp, "proj")
        os.makedirs(self.project)
        digest = hashlib.sha1(self.project.encode("utf-8")).hexdigest()[:8]
        names_dir = os.path.join(self.tmp, ".claude", "chatter-session-names")
        os.makedirs(names_dir)
        self.persisted_name = "proj-default"
        self.persisted_id = str(uuid.uuid4())
        with open(os.path.join(names_dir, f"{digest}.name"), "w", encoding="utf-8") as f:
            f.write(self.persisted_name)
        with open(os.path.join(names_dir, f"{digest}.id"), "w", encoding="utf-8") as f:
            f.write(self.persisted_id)

    def _client(self, name, enable_storage):
        client = ClaudeClient(
            bridge_socket_path=os.path.join(self.tmp, f"{name or 'default'}.sock"),
            session_name=name,
            db_path=os.path.join(self.tmp, "messages.db"),
            enable_storage=enable_storage,
            as_bridge=False,
            project_path=self.project,
        )
        if client.store:
            self.addCleanup(client.store.close)
        return client

    def test_distinct_explicit_names_get_distinct_ids(self):
        for enable_storage in (True, False):
            with self.subTest(enable_storage=enable_storage):
                first = self._client("alpha", enable_storage)
                second = self._client("beta", enable_storage)
                self.assertNotEqual(first.session_id, second.session_id)
                self.assertNotEqual(first.session_id, self.persisted_id)
                self.assertNotEqual(second.session_id, self.persisted_id)

    def test_default_or_persisted_name_reuses_persisted_id(self):
        for enable_storage in (True, False):
            for name in (None, self.persisted_name):
                with self.subTest(enable_storage=enable_storage, name=name):
                    self.assertEqual(self._client(name, enable_storage).session_id, self.persisted_id)

    def test_name_from_environment_counts_as_explicit(self):
        for enable_storage in (True, False):
            with self.subTest(enable_storage=enable_storage):
                ids = []
                for env_name in ("alpha", "beta"):
                    with mock.patch.dict(os.environ, {"CHATTER_SESSION_NAME": env_name}):
                        ids.append(self._client(None, enable_storage).session_id)
                self.assertNotEqual(ids[0], ids[1])
                self.assertNotIn(self.persisted_id, ids)

    def test_clashing_default_name_gets_fresh_id(self):
        for enable_storage in (True, False):
            with self.subTest(enable_storage=enable_storage):
                with mock.patch.object(ClaudeClient, "_session_name_in_use", return_value=True):
                    client = self._client(None, enable_storage)
                self.assertTrue(client._is_clashing)
                self.assertNotEqual(client.session_id, self.persisted_id)


if __name__ == "__main__":
    unittest.main()
