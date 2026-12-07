"""额度解析与保存测试。不访问网络，也不读取本机登录。"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from datetime import datetime

from manager import MiniMaxAccountManager, _quota_windows, effective_auth_status
from quota import (
    QuotaError,
    _SameHostRedirect,
    access_token_from_files,
    fetch_quota,
    format_reset_time,
    normalize_quota_line,
    parse_quota_body,
    quota_failure_label,
    split_quota_line,
)
from tests.test_core import RecordingProcesses, account_files


LIVE_GENERAL = {
    "model_name": "general",
    "current_interval_used_percent": "57%",
    "current_interval_total_percent": "100%",
    "current_interval_usage_count": -1,
    "current_interval_status": 1,
    "start_time": 1_796_400_000_000,
    "end_time": 1_796_418_000_000,
    "current_weekly_used_percent": "48%",
    "current_weekly_total_percent": "100%",
    "current_weekly_usage_count": -1,
    "current_weekly_status": 1,
}


def _body(rows: list[dict]) -> dict:
    return {"base_resp": {"status_code": 0, "status_msg": "success"}, "model_remains": rows}


class ParseQuotaTest(unittest.TestCase):
    def test_used_percent_strings_become_remaining(self) -> None:
        parsed = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "video",
                        "current_interval_usage_count": 0,
                        "current_interval_total_count": 5,
                    },
                    LIVE_GENERAL,
                ]
            )
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["line"], "5小时剩 43% · 本周剩 52%")
        self.assertEqual(parsed["left"], 43.0)

    def test_remaining_percent_fallback(self) -> None:
        parsed = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "general",
                        "current_interval_remaining_percent": 42,
                        "current_weekly_remaining_percent": 51,
                        "start_time": 1_796_400_000_000,
                        "end_time": 1_796_418_000_000,
                    }
                ]
            )
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["line"], "5小时剩 42% · 本周剩 51%")
        self.assertEqual(parsed["left"], 42.0)

    def test_exhausted_and_unlimited(self) -> None:
        exhausted = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "general",
                        "current_interval_status": 2,
                        "start_time": 1_796_400_000_000,
                        "end_time": 1_796_418_000_000,
                        "current_weekly_status": 3,
                    }
                ]
            )
        )
        self.assertIsNotNone(exhausted)
        assert exhausted is not None
        self.assertEqual(exhausted["line"], "5小时已用尽 · 本周不限")
        self.assertEqual(exhausted["left"], 0.0)

    def test_non_100_grant_shows_points(self) -> None:
        parsed = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "general",
                        "current_interval_used_percent": "30",
                        "current_interval_total_percent": "150",
                        "start_time": 1_796_400_000_000,
                        "end_time": 1_796_418_000_000,
                    }
                ]
            )
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["line"], "5小时剩 120%")
        self.assertEqual(parsed["left"], 80.0)

    def test_weekly_150_percent_plan_stays_in_percent(self) -> None:
        parsed = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "general",
                        "current_interval_used_percent": "0%",
                        "current_interval_total_percent": "100%",
                        "current_interval_status": 1,
                        "start_time": 1_796_400_000_000,
                        "end_time": 1_796_418_000_000,
                        "current_weekly_used_percent": "11%",
                        "current_weekly_total_percent": "150%",
                        "current_weekly_status": 1,
                    }
                ]
            )
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["line"], "5小时剩 100% · 本周剩 139%")
        self.assertAlmostEqual(parsed["left"], 139 / 150 * 100)
        self.assertEqual(parsed["windows"][1]["shown"], 139)
        self.assertEqual(parsed["windows"][1]["grant"], 150)
        self.assertFalse(parsed["windows"][1]["unlimited"])

    def test_old_fraction_line_splits_into_percent_points(self) -> None:
        windows = split_quota_line("5小时剩 100% · 本周剩 139/150")
        self.assertEqual(windows[0]["shown"], 100)
        self.assertEqual(windows[1]["label"], "本周")
        self.assertEqual(windows[1]["shown"], 139)
        self.assertEqual(windows[1]["grant"], 150)
        unlimited = split_quota_line("5小时已用尽 · 本周不限")
        self.assertEqual(unlimited[0]["shown"], 0)
        self.assertTrue(unlimited[1]["unlimited"])

    def test_error_status_is_ignored(self) -> None:
        self.assertIsNone(
            parse_quota_body(
                {
                    "base_resp": {"status_code": 1004, "status_msg": "login fail"},
                    "model_remains": [LIVE_GENERAL],
                }
            )
        )

    def test_short_slice_is_still_called_five_hours(self) -> None:
        row = dict(LIVE_GENERAL)
        row["start_time"] = 1_796_400_000_000
        row["end_time"] = 1_796_400_000_000 + 4 * 3_600_000
        parsed = parse_quota_body(_body([row]))
        assert parsed is not None
        self.assertEqual(parsed["windows"][0]["label"], "5小时")
        self.assertTrue(parsed["line"].startswith("5小时剩"))
        self.assertEqual(normalize_quota_line("4小时剩 100% · 本周剩 100%"), "5小时剩 100% · 本周剩 100%")

    def test_second_timestamp_unit_is_still_five_hours(self) -> None:
        row = dict(LIVE_GENERAL)
        row["start_time"] = 1_796_400_000
        row["end_time"] = 1_796_418_000
        parsed = parse_quota_body(_body([row]))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["line"].startswith("5小时剩"))
        self.assertEqual(parsed["windows"][0]["resets_at_ms"], 1_796_418_000_000)

    def test_weekly_end_and_duration_are_kept(self) -> None:
        row = dict(LIVE_GENERAL)
        row["weekly_end_time"] = 1_796_800_000
        parsed = parse_quota_body(_body([row]))
        assert parsed is not None
        self.assertEqual(parsed["windows"][0]["resets_at_ms"], 1_796_418_000_000)
        self.assertEqual(parsed["windows"][1]["resets_at_ms"], 1_796_800_000_000)
        now = 1_700_000_000_000
        counted = parse_quota_body(
            _body(
                [
                    {
                        "model_name": "general",
                        "current_interval_remaining_percent": 10,
                        "remains_time": 3_600_000,
                        "current_weekly_remaining_percent": 20,
                        "weekly_remains_time": 86_400_000,
                    }
                ]
            ),
            now_ms=now,
        )
        assert counted is not None
        self.assertEqual(counted["windows"][0]["resets_at_ms"], now + 3_600_000)
        self.assertEqual(counted["windows"][1]["resets_at_ms"], now + 86_400_000)
        saved = _quota_windows(parsed["windows"])
        self.assertEqual(saved[1]["resets_at_ms"], 1_796_800_000_000)

    def test_reset_time_labels_today_tomorrow_and_later(self) -> None:
        moment = int(datetime(2026, 12, 5, 16, 20).timestamp() * 1000)
        today = int(datetime(2026, 12, 5, 12, 0).timestamp() * 1000)
        yesterday = int(datetime(2026, 12, 4, 12, 0).timestamp() * 1000)
        earlier = int(datetime(2026, 12, 1, 12, 0).timestamp() * 1000)
        self.assertEqual(format_reset_time(moment, today), "今天 16:20")
        self.assertEqual(format_reset_time(moment, yesterday), "明天 16:20")
        self.assertEqual(format_reset_time(moment, earlier), "12-05 16:20")
        self.assertEqual(format_reset_time(None, today), "—")


class FetchQuotaTest(unittest.TestCase):
    def test_falls_through_to_second_path(self) -> None:
        seen: list[str] = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit):
                if seen[-1].endswith("remains_percent"):
                    return json.dumps(
                        {"base_resp": {"status_code": 1004, "status_msg": "login fail"}}
                    ).encode()
                return json.dumps(
                    _body(
                        [
                            {
                                "model_name": "general",
                                "current_interval_remaining_percent": 42,
                                "current_weekly_remaining_percent": 51,
                                "start_time": 1_796_400_000_000,
                                "end_time": 1_796_418_000_000,
                            }
                        ]
                    )
                ).encode()

        def opener(request, timeout=12):
            self.assertEqual(timeout, 12)
            self.assertTrue(request.get_header("Authorization", "").startswith("Bearer "))
            seen.append(request.full_url)
            return Response()

        parsed = fetch_quota("token-value", "cn", opener=opener)
        self.assertEqual(parsed["line"], "5小时剩 42% · 本周剩 51%")
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(url.startswith("https://www.minimaxi.com") for url in seen))

    def test_cross_host_redirect_is_refused(self) -> None:
        handler = _SameHostRedirect()
        request = urllib.request.Request("https://www.minimaxi.com/backend/account/token_plan/remains_percent")
        refused = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://www.minimax.io/backend/account/token_plan/remains_percent",
        )
        self.assertIsNone(refused)
        stayed = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://www.minimaxi.com/v1/api/openplatform/coding_plan/remains",
        )
        self.assertIsNotNone(stayed)


class TokenPickTest(unittest.TestCase):
    def test_latest_expiry_wins_and_runtime_is_fallback(self) -> None:
        files = account_files("1001", "Alice", token="from-auth")
        auth_rel = next(rel for rel in files if rel.endswith("/auth.json"))
        auth = json.loads(files[auth_rel])
        auth["records"]["older"] = {
            "accessToken": "access-older",
            "expiresAtMs": 10,
        }
        files[auth_rel] = json.dumps(auth)
        self.assertEqual(access_token_from_files(files), "access-from-auth")
        files.pop(auth_rel)
        self.assertEqual(access_token_from_files(files), "header.payload.sig")


class RefreshQuotaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.data = root / "data"
        self.store = root / "store"
        self.data.mkdir()
        self.mgr = MiniMaxAccountManager(
            store_dir=self.store,
            data_dir=self.data,
            exe_path=root / "MiniMax Code.exe",
            processes=RecordingProcesses(),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_saves_percent_and_not_the_token(self) -> None:
        for rel, text in account_files("1001", "Alice", token="secret-token").items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        saved = self.mgr.save_current()
        with patch(
            "manager.fetch_quota",
            return_value={"line": "5小时剩 43% · 本周剩 52%", "left": 43},
        ) as fetch:
            updated = self.mgr.refresh_profile_quota(saved.id)
        fetch.assert_called_once()
        self.assertEqual(updated.quota_line, "5小时剩 43% · 本周剩 52%")
        self.assertEqual(updated.quota_left, 43.0)
        self.assertEqual(updated.quota_error, "")
        config_text = (self.store / "config.json").read_text(encoding="utf-8")
        self.assertIn("5小时剩 43%", config_text)
        self.assertNotIn("secret-token", config_text)
        self.assertNotIn("access-secret-token", config_text)

    def test_error_clears_stale_line(self) -> None:
        for rel, text in account_files("1001", "Alice", token="secret-token").items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        saved = self.mgr.save_current()
        saved.quota_line = "5小时剩 43%"
        saved.quota_left = 43.0
        with patch("manager.fetch_quota", side_effect=QuotaError("额度接口连不上")):
            updated = self.mgr.refresh_profile_quota(saved.id)
        self.assertEqual(updated.quota_line, "")
        self.assertIsNone(updated.quota_left)
        self.assertEqual(updated.quota_error, "额度接口连不上")

    def test_expired_stored_account_refreshes_without_touching_the_live_login(self) -> None:
        token = "old-refresh"
        files = account_files("1001", "Alice", token=token, expires=1)
        auth_rel = next(rel for rel in files if rel.endswith("/auth.json"))
        auth = json.loads(files[auth_rel])
        record = next(iter(auth["records"].values()))
        record["generation"] = 4
        record["loginEpoch"] = "epoch-1"
        record["scopes"] = ["agent.default"]
        files[auth_rel] = json.dumps(auth)
        state_rel = next(rel for rel in files if rel.endswith("/auth-state.json"))
        state = json.loads(files[state_rel])
        state["status"] = "expired"
        state["scopes"] = ["agent.default"]
        files[state_rel] = json.dumps(state)
        files["integrations/mcode-tools/credentials.json"] = json.dumps(
            {
                "schema_version": 1,
                "subject": "1001",
                "access_token": f"access-{token}",
                "refresh_token": token,
                "expires_in": 10,
                "obtained_at": "2026-12-04T00:00:00+00:00",
                "scope": "agent.default",
            }
        )
        files["integrations/mcode-tools/electron-session.json"] = '{"schema_version":1,"login_session":"keep"}\n'
        for rel, text in files.items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        saved = self.mgr.save_current()
        for rel, text in account_files("2002", "Bob", token="bob-refresh").items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for extra in (
            "integrations/mcode-tools/credentials.json",
            "integrations/mcode-tools/electron-session.json",
        ):
            leftover = self.data / extra
            if leftover.exists():
                leftover.unlink()

        def fake_refresh(region: str, refresh_token: str, opener: object = None) -> dict:
            self.assertEqual(region, "cn")
            self.assertEqual(refresh_token, token)
            return {
                "access_token": "access-new",
                "refresh_token": "refresh-new",
                "expires_in": 3600,
                "scopes": ["agent.default"],
            }

        def fake_fetch(access: str, region: str, opener: object = None) -> dict:
            self.assertEqual(access, "access-new")
            self.assertEqual(region, "cn")
            return {
                "line": "5小时剩 12% · 本周剩 34%",
                "left": 12,
                "windows": [
                    {"label": "5小时", "unlimited": False, "shown": 12, "grant": 100},
                    {"label": "本周", "unlimited": False, "shown": 34, "grant": 150},
                ],
            }

        with patch("manager.refresh_grant", side_effect=fake_refresh), patch(
            "manager.fetch_quota", side_effect=fake_fetch
        ):
            updated = self.mgr.refresh_profile_quota(saved.id)
        self.assertEqual(updated.quota_line, "5小时剩 12% · 本周剩 34%")
        self.assertEqual(updated.quota_error, "")
        self.assertEqual(updated.auth_status, "ok")
        self.assertEqual(updated.quota_windows[1]["shown"], 34)
        stored = self.mgr.read_profile_files(saved.id)
        stored_auth = json.loads(next(text for rel, text in stored.items() if rel.endswith("/auth.json")))
        stored_record = next(iter(stored_auth["records"].values()))
        self.assertEqual(stored_record["accessToken"], "access-new")
        self.assertEqual(stored_record["refreshToken"], "refresh-new")
        self.assertEqual(stored_record["generation"], 4)
        self.assertEqual(stored_record["loginEpoch"], "epoch-1")
        stored_state = json.loads(next(text for rel, text in stored.items() if rel.endswith("/auth-state.json")))
        self.assertEqual(stored_state["status"], "authenticated")
        creds = json.loads(stored["integrations/mcode-tools/credentials.json"])
        self.assertEqual(creds["subject"], "1001")
        self.assertEqual(creds["access_token"], "access-new")
        self.assertEqual(creds["refresh_token"], "refresh-new")
        session_text = stored["integrations/mcode-tools/electron-session.json"]
        self.assertIn("keep", session_text)
        self.assertNotIn("access-new", session_text)
        self.assertNotIn("refresh-new", session_text)
        live_auth = (self.data / auth_rel).read_text(encoding="utf-8")
        self.assertIn("bob-refresh", live_auth)
        self.assertNotIn("refresh-new", live_auth)
        self.assertNotIn("access-new", live_auth)
        config_text = (self.store / "config.json").read_text(encoding="utf-8")
        self.assertNotIn("access-new", config_text)
        self.assertNotIn("refresh-new", config_text)
        self.assertNotIn(token, config_text)

    def test_current_login_reads_the_token_minimax_already_wrote(self) -> None:
        stale = account_files("1001", "Alice", token="stale-refresh", expires=1)
        for rel, text in stale.items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        saved = self.mgr.save_current()
        fresh = account_files("1001", "Alice", token="fresh-refresh", expires=9_999_999_999_000)
        for rel, text in fresh.items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        def fake_fetch(access: str, region: str, opener: object = None) -> dict:
            self.assertEqual(access, "access-fresh-refresh")
            self.assertEqual(region, "cn")
            return {
                "line": "5小时剩 0% · 本周剩 89%",
                "left": 0,
                "windows": [
                    {"label": "5小时", "unlimited": False, "shown": 0, "grant": 100},
                    {"label": "本周", "unlimited": False, "shown": 89, "grant": 150},
                ],
            }

        with patch("manager.fetch_quota", side_effect=fake_fetch), patch(
            "manager.refresh_grant", side_effect=AssertionError("refreshed the live grant")
        ):
            updated = self.mgr.refresh_profile_quota(saved.id)
        self.assertEqual(updated.quota_error, "")
        self.assertEqual(updated.auth_status, "ok")
        self.assertEqual(updated.quota_windows[0]["shown"], 0)
        self.assertGreater(updated.expires_at_ms or 0, 1)
        stored = self.mgr.read_profile_files(saved.id)
        auth_text = next(text for rel, text in stored.items() if rel.endswith("/auth.json"))
        self.assertIn("fresh-refresh", auth_text)
        self.assertNotIn("stale-refresh", auth_text)

    def test_live_login_is_not_refreshed_when_quota_returns_401(self) -> None:
        files = account_files("1001", "Alice", token="live-refresh", expires=1)
        for rel, text in files.items():
            path = self.data / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        saved = self.mgr.save_current()
        with patch("manager.fetch_quota", side_effect=QuotaError("额度接口 HTTP 401")), patch(
            "manager.refresh_grant", side_effect=AssertionError("refreshed the live grant")
        ):
            updated = self.mgr.refresh_profile_quota(saved.id)
        self.assertEqual(updated.quota_error, "额度接口 HTTP 401")
        stored = self.mgr.read_profile_files(saved.id)
        auth_text = next(text for rel, text in stored.items() if rel.endswith("/auth.json"))
        self.assertIn("live-refresh", auth_text)
        self.assertNotIn("access-new", auth_text)


class QuotaLabelTest(unittest.TestCase):
    def test_failure_label_names_the_reason(self) -> None:
        self.assertEqual(quota_failure_label("", 1, now_ms=5), "未查询")
        self.assertEqual(quota_failure_label("额度接口 HTTP 401", 1, now_ms=5), "已过期")
        self.assertEqual(quota_failure_label("额度接口 HTTP 401", 9000, now_ms=5), "未授权")
        self.assertEqual(quota_failure_label("需要重新登录", 1, now_ms=5), "需重登")
        self.assertEqual(quota_failure_label("额度接口连不上", None, now_ms=5), "连不上")
        self.assertEqual(quota_failure_label("额度接口没有套餐数据", None, now_ms=5), "失败")

    def test_saved_ok_shows_expired_after_the_clock_passes(self) -> None:
        self.assertEqual(effective_auth_status("ok", 1, now_ms=2), "expired")
        self.assertEqual(effective_auth_status("ok", 10, now_ms=2), "ok")
        self.assertEqual(effective_auth_status("invalid", 1, now_ms=2), "invalid")
