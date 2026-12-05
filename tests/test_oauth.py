"""设备码登录测试。不访问网络，也不读取本机登录。"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from manager import MiniMaxAccountManager, describe_snapshot
from oauth_login import (
    OAuthError,
    auth_account_id,
    fetch_account_identity,
    poll_device_login,
    refresh_grant,
    safe_verification_url,
    snapshot_files,
    start_device_login,
)
from tests.test_core import RecordingProcesses


class Response:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._payload = payload

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self, _limit: int) -> bytes:
        return json.dumps(self._payload).encode()


class ScriptedOpener:
    def __init__(self, steps: list[tuple[int, dict]]) -> None:
        self.steps = list(steps)
        self.bodies: list[str] = []
        self.urls: list[str] = []

    def __call__(self, request, timeout: int = 20) -> Response:
        self.urls.append(request.full_url)
        if request.data:
            self.bodies.append(request.data.decode())
        code, payload = self.steps.pop(0)
        if code >= 400:
            import urllib.error

            raise urllib.error.HTTPError(request.full_url, code, "err", hdrs=None, fp=_Bytes(json.dumps(payload).encode()))
        return Response(payload, code)


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, _limit: int = -1) -> bytes:
        return self._data

    def close(self) -> None:
        return None


class DeviceLoginTest(unittest.TestCase):
    def test_account_style_response_uses_user_code_polling(self) -> None:
        opener = ScriptedOpener(
            [
                (
                    200,
                    {
                        "user_code": "ABCD-EFGH",
                        "verification_uri": "https://account.minimax.cn/device",
                        "verification_uri_complete": "https://evil.example/phish",
                        "expired_in": 1_800_000_000_000,
                        "interval": 5000,
                    },
                )
            ]
        )
        login = start_device_login("cn", opener=opener, now_ms=1_796_400_000_000)
        self.assertEqual(login.user_code, "ABCD-EFGH")
        self.assertTrue(login.poll_user_code)
        self.assertEqual(login.verification_url, "https://account.minimax.cn/device")
        self.assertEqual(login.interval_sec, 5)
        self.assertGreater(login.expires_in, 0)
        sent = urllib.parse.parse_qs(opener.bodies[0])
        self.assertEqual(sent["client_id"], ["mcode-public"])
        self.assertEqual(sent["code_challenge_method"], ["S256"])
        self.assertNotIn(login.verifier, opener.bodies[0])

    def test_poll_waits_then_returns_tokens(self) -> None:
        opener = ScriptedOpener(
            [
                (400, {"error": "authorization_pending"}),
                (
                    200,
                    {
                        "access_token": "access-new",
                        "refresh_token": "refresh-new",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                        "scope": "agent.default",
                    },
                ),
            ]
        )
        from oauth_login import DeviceLogin

        login = DeviceLogin(
            region="cn",
            user_code="CODE",
            verification_url="https://account.minimax.cn/device",
            expires_in=30,
            interval_sec=0,
            device_code="device",
            verifier="verifier-secret",
            poll_user_code=False,
        )
        clock = {"now": 0.0}

        def cancelled() -> bool:
            return False

        grant = poll_device_login(login, cancelled, opener=opener, now=lambda: clock["now"])
        self.assertEqual(grant["access_token"], "access-new")
        self.assertEqual(grant["scopes"], ["agent.default"])
        self.assertIn("code_verifier=verifier-secret", opener.bodies[0])

    def test_rejected_authorization(self) -> None:
        opener = ScriptedOpener([(200, {"status": "access_denied"})])
        from oauth_login import DeviceLogin

        login = DeviceLogin(
            region="cn",
            user_code="CODE",
            verification_url="",
            expires_in=30,
            interval_sec=1,
            device_code="device",
            verifier="verifier",
            poll_user_code=True,
        )
        with self.assertRaises(OAuthError) as caught:
            poll_device_login(login, lambda: False, opener=opener, now=lambda: 0)
        self.assertIn("拒绝", str(caught.exception))

    def test_unsafe_url_is_dropped(self) -> None:
        self.assertEqual(safe_verification_url("http://account.minimax.cn/device"), "")
        self.assertEqual(safe_verification_url("https://evil.example/device"), "")
        self.assertTrue(safe_verification_url("https://account.minimax.cn/device?user_code=1"))


class RefreshGrantTest(unittest.TestCase):
    def test_posts_the_same_form_as_the_desktop(self) -> None:
        opener = ScriptedOpener(
            [
                (
                    200,
                    {
                        "access_token": "access-new",
                        "refresh_token": "refresh-new",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                        "scope": "agent.default",
                    },
                )
            ]
        )
        grant = refresh_grant("cn", "refresh-old", opener=opener)
        self.assertEqual(grant["access_token"], "access-new")
        self.assertEqual(grant["refresh_token"], "refresh-new")
        self.assertEqual(grant["expires_in"], 3600)
        self.assertTrue(opener.urls[0].startswith("https://account.minimax.cn/oauth2/token"))
        body = urllib.parse.parse_qs(opener.bodies[0])
        self.assertEqual(body["grant_type"], ["refresh_token"])
        self.assertEqual(body["refresh_token"], ["refresh-old"])
        self.assertEqual(body["client_id"], ["mcode-public"])
        self.assertEqual(body["audience"], ["agent-backend"])
        self.assertEqual(body["scope"], ["agent.default"])

    def test_rejected_refresh_does_not_echo_the_token(self) -> None:
        opener = ScriptedOpener([(400, {"error": "invalid_grant", "error_description": "refresh-secret-value"})])
        with self.assertRaises(OAuthError) as caught:
            refresh_grant("cn", "refresh-secret-value", opener=opener)
        self.assertIn("重新登录", str(caught.exception))
        self.assertNotIn("refresh-secret-value", str(caught.exception))


class SnapshotTest(unittest.TestCase):
    def test_snapshot_matches_desktop_files_and_import_hides_token_from_config(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        data = root / "data"
        data.mkdir()
        grant = {
            "access_token": "access-oauth",
            "refresh_token": "refresh-oauth",
            "expires_in": 3600,
            "scopes": ["agent.default"],
        }
        identity = {"real_user_id": "8888", "user_name": "Bob", "user_email": ""}
        files = snapshot_files(data, "cn", grant, identity, now_ms=1_700_000_000_000)
        auth = json.loads(files["auth/prod/cn/mcode-public/auth.json"])
        record_key = next(iter(auth["records"]))
        service, account = record_key.split("\u0000", 1)
        self.assertEqual(service, "com.minimax.mcode.oauth.prod.cn")
        self.assertEqual(account, auth_account_id(data))
        record = auth["records"][record_key]
        self.assertEqual(record["tokenType"], "Bearer")
        self.assertEqual(record["clientId"], "mcode-public")
        self.assertEqual(record["audience"], "agent-backend")
        self.assertEqual(record["scopes"], ["agent.default"])
        state = json.loads(files["auth/prod/cn/mcode-public/auth-state.json"])
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["region"], "cn")
        info = describe_snapshot(files, now_ms=1_700_000_000_000)
        self.assertEqual(info.user_id, "8888")
        self.assertEqual(info.user_name, "Bob")
        self.assertEqual(info.auth_status, "ok")
        self.assertNotIn("device_code", json.dumps(files))

        manager = MiniMaxAccountManager(
            store_dir=root / "store",
            data_dir=data,
            exe_path=root / "MiniMax Code.exe",
            processes=RecordingProcesses(),
        )
        profile = manager.import_files(files, name="Bob")
        self.assertEqual(profile.user_id, "8888")
        config_text = (root / "store" / "config.json").read_text(encoding="utf-8")
        self.assertNotIn("access-oauth", config_text)
        self.assertNotIn("refresh-oauth", config_text)
        tmp.cleanup()


class IdentityTest(unittest.TestCase):
    def test_reads_user_info(self) -> None:
        opener = ScriptedOpener(
            [
                (
                    200,
                    {"statusInfo": {"code": 0}, "data": {"userInfo": {"realUserID": "42", "name": "Ada"}}},
                )
            ]
        )
        identity = fetch_account_identity("access-oauth", "cn", opener=opener, now_ms=1_700_000_000_000)
        self.assertEqual(identity["real_user_id"], "42")
        self.assertEqual(identity["user_name"], "Ada")
        request_url = opener.urls[0]
        self.assertTrue(request_url.startswith("https://agent.minimax.cn/v1/api/user/info?"))
        self.assertNotIn("access-oauth", request_url)
