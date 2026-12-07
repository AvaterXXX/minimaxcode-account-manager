#!/usr/bin/env python3
"""账户快照与切换测试。全部使用临时目录，不读取本机 ~/.minimax。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from manager import (  # noqa: E402
    MiniMaxAccountManager,
    describe_snapshot,
    is_managed_rel,
)


def account_files(
    user_id: str,
    name: str,
    *,
    region: str = "cn",
    token: str = "refresh-token",
    expires: int = 9_999_999_999_000,
    status: str = "authenticated",
) -> dict[str, str]:
    auth = {
        "schemaVersion": 1,
        "records": {
            "record-key": {
                "schemaVersion": 1,
                "accessToken": f"access-{token}",
                "refreshToken": token,
                "tokenType": "Bearer",
                "clientId": "mcode-public",
                "expiresAtMs": expires,
            }
        },
    }
    state = {
        "schemaVersion": 2,
        "status": status,
        "storeKind": "file",
        "clientId": "mcode-public",
        "buildEnv": "prod",
        "region": region,
        "expiresAtMs": expires,
    }
    runtime = {
        "version": 1,
        "auth": {
            "accessToken": "header.payload.sig",
            "realUserID": user_id,
            "userName": name,
        },
    }
    prefix = f"auth/prod/{region}/mcode-public"
    return {
        f"{prefix}/auth.json": json.dumps(auth),
        f"{prefix}/auth-state.json": json.dumps(state),
        "local-runtime.auth.json": json.dumps(runtime),
    }


class RecordingProcesses:
    def __init__(self, running: bool = False) -> None:
        self.running = running
        self.events: list[str] = []

    def list_targets(self) -> list[tuple[int, str]]:
        if self.running:
            return [(42, "MiniMax Code")]
        return []

    def kill(self, pid: int) -> dict:
        self.events.append(f"kill:{pid}")
        self.running = False
        return {"pid": pid, "ok": True, "error": ""}

    def launch(self, command: list[str]) -> dict:
        self.events.append("launch")
        self.running = True
        return {"ok": True, "error": "", "cmd": command}


class StickyProcesses(RecordingProcesses):
    def kill(self, pid: int) -> dict:
        self.events.append(f"kill:{pid}")
        return {"pid": pid, "ok": False, "error": "access denied"}


class ManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "minimax-data"
        self.store = self.root / "store"
        self.data.mkdir()
        (self.data / "sessions").mkdir()
        (self.data / "sessions" / "keep.txt").write_text("session", encoding="utf-8")
        self.processes = RecordingProcesses()
        self.mgr = MiniMaxAccountManager(
            store_dir=self.store,
            data_dir=self.data,
            exe_path=self.root / "MiniMax Code.exe",
            processes=self.processes,
        )
        (self.root / "MiniMax Code.exe").write_text("exe", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_live(self, files: dict[str, str]) -> None:
        for rel, text in files.items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(text)

    def test_save_current_and_merge_same_identity(self) -> None:
        self.write_live(account_files("1001", "Alice", token="first"))
        saved = self.mgr.save_current()
        self.assertEqual(saved.user_id, "1001")
        self.assertEqual(saved.user_name, "Alice")
        self.assertEqual(saved.region, "cn")
        self.assertEqual(saved.auth_status, "ok")
        self.assertEqual(len(self.mgr.list_profiles()), 1)

        self.write_live(account_files("1001", "Alice", token="refreshed"))
        again = self.mgr.save_current(name="工作号")
        self.assertEqual(again.id, saved.id)
        self.assertEqual(again.name, "工作号")
        stored = self.mgr.read_profile_files(saved.id)
        auth_text = next(text for rel, text in stored.items() if rel.endswith("/auth.json"))
        self.assertIn("refreshed", auth_text)
        self.assertNotIn("first", auth_text)
        config_text = (self.store / "config.json").read_text(encoding="utf-8")
        self.assertNotIn("refreshed", config_text)
        self.assertNotIn("first", config_text)

    def test_switch_to_current_keeps_refreshed_token(self) -> None:
        self.write_live(account_files("1001", "Alice", token="old-token"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.mgr.save_current()
        self.write_live(account_files("1001", "Alice", token="new-token"))
        self.mgr.switch_to(alice.id, restart=False)
        live_text = json.dumps(self.mgr.read_live_files())
        self.assertIn("new-token", live_text)
        self.assertNotIn("old-token", live_text)

    def test_switch_snapshots_unsaved_live_account(self) -> None:
        self.write_live(account_files("1001", "Alice", token="alice-token"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.mgr.switch_to(alice.id, restart=False)
        saved = {item.user_id: item for item in self.mgr.list_profiles()}
        self.assertIn("2002", saved)
        self.assertEqual(self.mgr.live_info().user_id, "1001")
        self.mgr.switch_to(saved["2002"].id, restart=False)
        self.assertEqual(self.mgr.live_info().user_id, "2002")
        self.assertIn("bob-token", json.dumps(self.mgr.read_live_files()))

    def test_switch_replaces_auth_and_keeps_sessions(self) -> None:
        self.write_live(account_files("1001", "Alice", token="alice-token"))
        alice = self.mgr.save_current(name="Alice")
        self.write_live(account_files("2002", "Bob", region="global", token="bob-token"))
        bob = self.mgr.save_current(name="Bob")
        self.assertEqual(len(self.mgr.list_profiles()), 2)
        self.assertEqual(self.mgr.detect_active_match().id, bob.id)

        result = self.mgr.switch_to(alice.id, restart=False)
        self.assertEqual(result["profile"].id, alice.id)
        live = describe_snapshot(self.mgr.read_live_files())
        self.assertEqual(live.user_id, "1001")
        self.assertEqual(live.region, "cn")
        self.assertNotIn("bob-token", json.dumps(self.mgr.read_live_files()))
        self.assertTrue((self.data / "sessions" / "keep.txt").exists())
        self.assertFalse((self.data / "auth" / "prod" / "global").exists())

    def test_switch_stops_before_write_and_relaunches(self) -> None:
        self.write_live(account_files("1001", "Alice"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        bob = self.mgr.save_current()
        self.processes.running = True
        self.processes.events.clear()

        original = self.mgr.write_live_files

        def wrapped(files: dict[str, str]) -> None:
            self.assertFalse(self.processes.running)
            self.processes.events.append("write")
            original(files)

        self.mgr.write_live_files = wrapped  # type: ignore[method-assign]
        self.mgr.switch_to(alice.id, restart=True)
        self.assertEqual(self.mgr.live_info().user_id, "1001")
        self.assertIn("kill:42", self.processes.events)
        self.assertLess(
            self.processes.events.index("kill:42"),
            self.processes.events.index("write"),
        )
        self.assertLess(
            self.processes.events.index("write"),
            self.processes.events.index("launch"),
        )
        self.assertEqual(bob.user_id, "2002")

    def test_before_launch_runs_after_the_login_write(self) -> None:
        self.write_live(account_files("1001", "Alice"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.mgr.save_current()
        self.processes.running = True
        seen: list[str] = []

        def before_launch() -> None:
            seen.append(self.mgr.live_info().user_id)
            seen.append("running" if self.processes.running else "stopped")

        self.mgr.switch_to(alice.id, restart=True, before_launch=before_launch)
        self.assertEqual(seen, ["1001", "stopped"])
        self.assertEqual(self.processes.events[0], "kill:42")
        self.assertEqual(self.processes.events[-1], "launch")

    def test_switch_aborts_when_process_remains(self) -> None:
        self.write_live(account_files("1001", "Alice", token="alice-token"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.mgr.save_current()
        sticky = StickyProcesses(running=True)
        self.mgr.processes = sticky
        before = json.dumps(self.mgr.read_live_files())
        with self.assertRaises(RuntimeError):
            self.mgr.switch_to(alice.id, restart=True)
        self.assertEqual(json.dumps(self.mgr.read_live_files()), before)
        self.assertNotIn("launch", sticky.events)

    def test_failed_write_restores_previous_login(self) -> None:
        self.write_live(account_files("1001", "Alice", token="alice-token"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.mgr.save_current()
        original = self.mgr.write_live_files

        def wrapped(files: dict[str, str]) -> None:
            original(files)
            runtime = files.get("local-runtime.auth.json", "")
            if '"realUserID": "1001"' in runtime:
                raise RuntimeError("simulated write failure")

        self.mgr.write_live_files = wrapped  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            self.mgr.switch_to(alice.id, restart=False)
        self.assertEqual(self.mgr.live_info().user_id, "2002")
        self.assertIn("bob-token", json.dumps(self.mgr.read_live_files()))

    def test_import_rejects_path_escape(self) -> None:
        files = account_files("1001", "Alice")
        files["auth/../../secret.json"] = "{\"stolen\": true}"
        with self.assertRaises(ValueError):
            self.mgr.import_files(files)
        self.assertFalse((self.root / "secret.json").exists())

    def test_import_bundle_and_delete_keeps_live_login(self) -> None:
        bundle = {
            "format": "minimaxcode-account-snapshot",
            "version": 1,
            "name": "导入号",
            "files": account_files("3003", "Cara", token="cara-token"),
        }
        imported = self.mgr.import_bundle(bundle)
        self.assertEqual(imported.name, "导入号")
        self.write_live(account_files("3003", "Cara", token="cara-token"))
        self.mgr.delete_profile(imported.id)
        self.assertEqual(self.mgr.list_profiles(), [])
        self.assertEqual(self.mgr.live_info().user_id, "3003")
        self.assertFalse(self.mgr.profile_dir(imported.id).exists())

    def test_expired_status_and_region_identity(self) -> None:
        expired = describe_snapshot(
            account_files("1001", "Alice", expires=1_000),
            now_ms=2_000,
        )
        self.assertEqual(expired.auth_status, "expired")
        cn = describe_snapshot(account_files("1001", "Alice", region="cn"))
        global_info = describe_snapshot(account_files("1001", "Alice", region="global"))
        self.assertNotEqual(cn.identity_key, global_info.identity_key)

    def test_save_preserves_crlf_and_escaped_key(self) -> None:
        files = account_files("1001", "Alice", token="alice-token")
        auth_rel = "auth/prod/cn/mcode-public/auth.json"
        files[auth_rel] = files[auth_rel].replace(
            "record-key",
            "com.minimax.mcode.oauth.prod.cn\\u0000abc",
        ).replace("\n", "\r\n")
        if not files[auth_rel].endswith("\r\n"):
            files[auth_rel] += "\r\n"
        self.write_live(files)
        original = (self.data / auth_rel).read_bytes()
        self.assertIn(b"\r\n", original)
        self.assertIn(b"\\u0000", original)
        saved = self.mgr.save_current()
        stored = (self.mgr.profile_dir(saved.id) / auth_rel).read_bytes()
        self.assertEqual(stored, original)
        other = account_files("2002", "Bob", token="bob-token")
        self.mgr.import_files(other, name="Bob")
        bob = next(item for item in self.mgr.list_profiles() if item.user_id == "2002")
        self.mgr.switch_to(bob.id, restart=False)
        self.mgr.switch_to(saved.id, restart=False)
        self.assertEqual((self.data / auth_rel).read_bytes(), original)

    def test_failed_new_profile_write_leaves_no_profile(self) -> None:
        self.write_live(account_files("1001", "Alice"))

        def boom(profile_id: str, files: dict[str, str]) -> None:
            raise OSError("disk full")

        self.mgr.write_profile_files = boom  # type: ignore[method-assign]
        with self.assertRaises(OSError):
            self.mgr.save_current()
        self.assertEqual(self.mgr.list_profiles(), [])
        self.assertFalse(any(self.mgr.profiles_dir.iterdir()))

    def test_switch_aborts_before_stop_when_snapshot_fails(self) -> None:
        self.write_live(account_files("1001", "Alice", token="alice-token"))
        alice = self.mgr.save_current()
        self.write_live(account_files("2002", "Bob", token="bob-token"))
        self.processes.running = True
        self.processes.events.clear()

        def boom() -> None:
            raise OSError("snapshot failed")

        self.mgr.sync_live_into_store = boom  # type: ignore[method-assign]
        before = self.mgr.read_live_files()
        with self.assertRaises(OSError):
            self.mgr.switch_to(alice.id, restart=True)
        self.assertEqual(self.mgr.read_live_files(), before)
        self.assertEqual(self.processes.events, [])

    def test_managed_path_rules(self) -> None:
        self.assertTrue(is_managed_rel("auth/prod/cn/mcode-public/auth.json"))
        self.assertTrue(is_managed_rel("local-runtime.auth.json"))
        self.assertFalse(is_managed_rel("config.yaml"))
        self.assertFalse(is_managed_rel("auth/../config.json"))
        self.assertFalse(is_managed_rel("C:/auth/auth.json"))


if __name__ == "__main__":
    unittest.main()
