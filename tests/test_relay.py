#!/usr/bin/env python3
"""合并完成项目的判断。使用临时数据库，不读取本机 ~/.minimax。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import (  # noqa: E402
    SWITCH_HOLD_MS,
    TaskView,
    account_can_run,
    choose_relay_tasks,
    decide_relay,
    decide_relay_many,
    is_quota_failure,
    pick_next_account,
    pull_resume_forward,
    read_current_task,
    read_running_tasks,
    read_task,
    relay_confirm_message,
    task_needs_resume,
)


class Account:
    def __init__(
        self,
        profile_id: str,
        region: str,
        windows: list[dict],
        *,
        error: str = "",
        line: str = "",
    ) -> None:
        self.id = profile_id
        self.region = region
        self.quota_windows = windows
        self.quota_error = error
        self.quota_line = line


def window(label: str, shown: int | None, *, unlimited: bool = False, reset: int | None = None) -> dict:
    return {
        "label": label,
        "unlimited": unlimited,
        "shown": shown,
        "resets_at_ms": reset,
    }


def task(**kwargs: object) -> TaskView:
    base = dict(
        session_id="s1",
        title="当前任务",
        status="idle",
        error_code="",
        error_message="",
        terminal_outcome="completed",
        resume_at_ms=None,
        updated_at_ms=1_000,
        archived=False,
    )
    base.update(kwargs)
    return TaskView(**base)  # type: ignore[arg-type]


class RelayDecisionTest(unittest.TestCase):
    def test_quota_markers(self) -> None:
        self.assertTrue(is_quota_failure("42212", ""))
        self.assertTrue(is_quota_failure("", "已达到 Token Plan 用量上限"))
        self.assertFalse(is_quota_failure("500", "网络中断"))

    def test_five_hour_cap_blocks_even_when_week_is_open(self) -> None:
        blocked = Account(
            "a",
            "cn",
            [window("5小时", 0, reset=5_000), window("本周", None, unlimited=True)],
        )
        open_account = Account(
            "b",
            "cn",
            [window("5小时", 40), window("本周", 80)],
        )
        self.assertFalse(account_can_run(blocked))
        self.assertTrue(account_can_run(open_account))

    def test_pick_next_wraps_inside_the_same_region(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 0, reset=9_000)]),
            Account("b", "global", [window("5小时", 90)]),
            Account("c", "cn", [window("5小时", 10), window("本周", 10)]),
        ]
        picked = pick_next_account(profiles, "a", "cn")
        assert picked is not None
        self.assertEqual(picked.id, "c")
        self.assertIsNone(pick_next_account(profiles, "c", "cn"))

    def test_switch_when_the_task_hit_the_plan_limit(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 0, reset=8_000)]),
            Account("b", "cn", [window("5小时", 20)]),
        ]
        decision = decide_relay(
            task(status="error", error_code="42212", error_message="用量上限", terminal_outcome="failed"),
            profiles,
            "a",
            "cn",
            1_000,
        )
        self.assertEqual(decision.action, "switch")
        self.assertEqual(decision.profile_id, "b")

    def test_wait_when_every_account_is_exhausted(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 0, reset=5_000)]),
            Account("b", "cn", [window("5小时", 0, reset=9_000)]),
        ]
        decision = decide_relay(
            task(status="error", error_code="42212", terminal_outcome="failed"),
            profiles,
            "a",
            "cn",
            1_000,
        )
        self.assertEqual(decision.action, "wait")
        self.assertEqual(decision.wait_until_ms, 5_000)

    def test_watch_while_the_current_account_still_has_room(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 30)]),
            Account("b", "cn", [window("5小时", 90)]),
        ]
        decision = decide_relay(task(status="idle", terminal_outcome=""), profiles, "a", "cn", 1_000)
        self.assertEqual(decision.action, "watch")

    def test_done_when_the_turn_finished_cleanly(self) -> None:
        profiles = [Account("a", "cn", [window("5小时", 30)])]
        decision = decide_relay(task(), profiles, "a", "cn", 2_000)
        self.assertEqual(decision.action, "done")

    def test_hold_after_switch_until_the_session_updates(self) -> None:
        profiles = [
            Account("b", "cn", [window("5小时", 50)]),
            Account("c", "cn", [window("5小时", 80)]),
        ]
        stale = task(
            status="error",
            error_code="42212",
            terminal_outcome="failed",
            updated_at_ms=1_000,
        )
        holding = decide_relay(
            stale,
            profiles,
            "b",
            "cn",
            1_000 + SWITCH_HOLD_MS + 1,
            switched_at_ms=1_000,
        )
        self.assertEqual(holding.action, "holding")
        moved = task(
            status="error",
            error_code="42212",
            terminal_outcome="failed",
            updated_at_ms=2_000,
        )
        again = decide_relay(
            moved,
            profiles,
            "b",
            "cn",
            2_000 + SWITCH_HOLD_MS + 1,
            switched_at_ms=1_000,
        )
        self.assertEqual(again.action, "watch")

    def test_old_quota_error_does_not_switch_while_quota_remains(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 89), window("本周", 99)]),
            Account("b", "cn", [window("5小时", 100), window("本周", 140)]),
        ]
        decision = decide_relay(
            task(status="error", error_code="42212", error_message="用量上限", terminal_outcome="failed"),
            profiles,
            "a",
            "cn",
            1_000,
        )
        self.assertEqual(decision.action, "watch")

    def test_other_error_does_not_rotate(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 30)]),
            Account("b", "cn", [window("5小时", 30)]),
        ]
        decision = decide_relay(
            task(status="error", error_code="500", error_message="网络中断", terminal_outcome="failed"),
            profiles,
            "a",
            "cn",
            1_000,
        )
        self.assertEqual(decision.action, "stuck")

    def test_several_tasks_stay_until_every_one_finishes(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 0, reset=8_000)]),
            Account("b", "cn", [window("5小时", 20)]),
        ]
        running = task(session_id="run", title="甲", status="started", terminal_outcome="")
        finished = task(session_id="done", title="乙")
        decision = decide_relay_many([finished, running], profiles, "a", "cn", 1_000)
        self.assertEqual(decision.action, "switch")
        self.assertEqual(decision.profile_id, "b")
        both_done = decide_relay_many(
            [finished, task(session_id="run", title="甲")],
            profiles,
            "a",
            "cn",
            1_000,
        )
        self.assertEqual(both_done.action, "done")

    def test_one_ordinary_failure_does_not_drop_the_running_task(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 40)]),
            Account("b", "cn", [window("5小时", 90)]),
        ]
        running = task(session_id="run", status="started", terminal_outcome="")
        broken = task(
            session_id="bad",
            status="error",
            error_code="500",
            error_message="网络中断",
            terminal_outcome="failed",
        )
        decision = decide_relay_many([running, broken], profiles, "a", "cn", 1_000)
        self.assertEqual(decision.action, "watch")
        self.assertTrue(task_needs_resume(running))
        self.assertFalse(task_needs_resume(broken))

    def test_only_an_ordinary_failure_stops_without_switching(self) -> None:
        profiles = [
            Account("a", "cn", [window("5小时", 0, reset=8_000)]),
            Account("b", "cn", [window("5小时", 90)]),
        ]
        broken = task(
            status="error",
            error_code="500",
            error_message="网络中断",
            terminal_outcome="failed",
        )
        decision = decide_relay_many([broken], profiles, "a", "cn", 1_000)
        self.assertEqual(decision.action, "stuck")


class ResumeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "runtime-state.sqlite"
        connection = sqlite3.connect(self.path)
        connection.executescript(
            """
            CREATE TABLE local_runtime_sessions (
                session_id TEXT, title TEXT, status TEXT, error_code TEXT,
                error_message TEXT, updated_at_ms INTEGER, archived INTEGER
            );
            CREATE TABLE local_runtime_session_agent_state (
                session_id TEXT, terminal_outcome TEXT
            );
            CREATE TABLE local_runtime_v2_session_auto_resume (
                session_id TEXT, resume_at_ms INTEGER, interrupted_at_ms INTEGER,
                updated_at_ms INTEGER
            );
            """
        )
        connection.execute(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("keep", "页游", "error", "42212", "用量上限", 50, 0),
        )
        connection.execute(
            "INSERT INTO local_runtime_session_agent_state VALUES (?, ?)",
            ("keep", "failed"),
        )
        connection.execute(
            "INSERT INTO local_runtime_v2_session_auto_resume VALUES (?, ?, ?, ?)",
            ("keep", 9_000, 40, 50),
        )
        connection.execute(
            "INSERT INTO local_runtime_v2_session_auto_resume VALUES (?, ?, ?, ?)",
            ("other", 8_000, 10, 10),
        )
        connection.execute(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("other", "别的", "idle", "", "", 10, 0),
        )
        connection.commit()
        connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_old_finished_session_does_not_hide_the_interrupted_one(self) -> None:
        connection = sqlite3.connect(self.path)
        connection.execute("DELETE FROM local_runtime_v2_session_auto_resume")
        connection.execute(
            """
            UPDATE local_runtime_sessions
            SET status = 'idle', error_code = '42212', error_message = '用量上限', updated_at_ms = 10
            WHERE session_id = 'keep'
            """
        )
        connection.execute(
            "UPDATE local_runtime_session_agent_state SET terminal_outcome = 'completed' WHERE session_id = 'keep'"
        )
        connection.execute(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("live", "正在做", "interrupted", "", "", 90, 0),
        )
        connection.execute(
            "INSERT INTO local_runtime_session_agent_state VALUES (?, ?)",
            ("live", ""),
        )
        connection.commit()
        connection.close()
        found = read_current_task(self.path, now_ms=100)
        assert found is not None
        self.assertEqual(found.session_id, "live")

    def test_current_task_is_the_scheduled_one(self) -> None:
        found = read_current_task(self.path, now_ms=100)
        assert found is not None
        self.assertEqual(found.session_id, "keep")
        self.assertEqual(found.resume_at_ms, 9_000)

    def test_pull_resume_only_moves_the_watched_session(self) -> None:
        self.assertTrue(pull_resume_forward(self.path, "keep", 5_200))
        found = read_task(self.path, "keep")
        assert found is not None
        self.assertEqual(found.resume_at_ms, 200)
        connection = sqlite3.connect(self.path)
        other = connection.execute(
            "SELECT resume_at_ms FROM local_runtime_v2_session_auto_resume WHERE session_id = ?",
            ("other",),
        ).fetchone()
        connection.close()
        self.assertEqual(other[0], 8_000)
        self.assertFalse(pull_resume_forward(self.path, "missing", 5_200))

    def test_pull_inserts_a_plan_when_the_kill_left_none(self) -> None:
        path = Path(self.tmp.name) / "full.sqlite"
        connection = sqlite3.connect(path)
        connection.executescript(
            """
            CREATE TABLE local_runtime_sessions (
                session_id TEXT, extra_data_json TEXT, record_json TEXT
            );
            CREATE TABLE local_runtime_session_agent_state (
                session_id TEXT, turn_id TEXT, terminal_outcome TEXT
            );
            CREATE TABLE local_runtime_v2_session_auto_resume (
                session_id TEXT, turn_id TEXT, resume_at_ms INTEGER,
                interrupted_at_ms INTEGER, auto_retry_count INTEGER,
                model_name TEXT, updated_at_ms INTEGER
            );
            """
        )
        connection.execute(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?)",
            ("live", '{"effectiveModel":"minimax/MiniMax-M4"}', "{}"),
        )
        connection.execute(
            "INSERT INTO local_runtime_session_agent_state VALUES (?, ?, ?)",
            ("live", "turn-live", ""),
        )
        connection.commit()
        connection.close()
        self.assertTrue(pull_resume_forward(path, "live", 5_200))
        connection = sqlite3.connect(path)
        row = connection.execute(
            "SELECT turn_id, model_name, resume_at_ms FROM local_runtime_v2_session_auto_resume WHERE session_id = ?",
            ("live",),
        ).fetchone()
        connection.close()
        self.assertEqual(row[0], "turn-live")
        self.assertEqual(row[1], "minimax/MiniMax-M4")
        self.assertEqual(row[2], 200)

    def test_running_tasks_are_kept_and_the_child_task_is_not(self) -> None:
        path = Path(self.tmp.name) / "kinds.sqlite"
        connection = sqlite3.connect(path)
        connection.executescript(
            """
            CREATE TABLE local_runtime_sessions (
                session_id TEXT, title TEXT, status TEXT, error_code TEXT,
                error_message TEXT, updated_at_ms INTEGER, archived INTEGER,
                session_kind TEXT, visibility TEXT
            );
            CREATE TABLE local_runtime_session_agent_state (
                session_id TEXT, terminal_outcome TEXT
            );
            CREATE TABLE local_runtime_v2_session_auto_resume (
                session_id TEXT, resume_at_ms INTEGER, interrupted_at_ms INTEGER,
                updated_at_ms INTEGER
            );
            """
        )
        sessions = [
            ("run-new", "甲", "started", "", "", 80, 0, "conversation", "visible"),
            ("run-old", "乙", "started", "", "", 50, 0, "conversation", "visible"),
            ("child", "子任务", "started", "", "", 90, 0, "task", "visible"),
            ("hidden", "藏着", "started", "", "", 70, 0, "conversation", "hidden"),
            ("recent", "最近", "interrupted", "", "", 95, 0, "conversation", "visible"),
            ("done", "做完", "idle", "", "", 100, 0, "conversation", "visible"),
        ]
        connection.executemany(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sessions,
        )
        connection.execute(
            "INSERT INTO local_runtime_session_agent_state VALUES (?, ?)",
            ("done", "completed"),
        )
        connection.commit()
        connection.close()
        running = read_running_tasks(path)
        self.assertEqual([item.session_id for item in running], ["run-new", "run-old"])
        opened = choose_relay_tasks(path, app_running=True, now_ms=100)
        self.assertEqual([item.session_id for item in opened], ["run-new", "run-old", "recent"])
        closed = choose_relay_tasks(path, app_running=False, now_ms=100)
        self.assertEqual([item.session_id for item in closed], ["recent"])
        message = relay_confirm_message(opened, app_running=True)
        self.assertIn("甲", message)
        self.assertIn("乙", message)
        self.assertIn("最近", message)
        self.assertIn("要不要合并额度", message)
        self.assertIn("现在并没有在跑", message)
        self.assertNotIn("子任务", message)
        self.assertNotIn("藏着", message)

    def test_no_running_task_falls_back_to_the_newest_unfinished(self) -> None:
        connection = sqlite3.connect(self.path)
        connection.execute("DELETE FROM local_runtime_v2_session_auto_resume")
        connection.execute(
            """
            UPDATE local_runtime_sessions
            SET status = 'idle', updated_at_ms = 10
            WHERE session_id = 'keep'
            """
        )
        connection.execute(
            "UPDATE local_runtime_session_agent_state SET terminal_outcome = 'completed' WHERE session_id = 'keep'"
        )
        connection.execute(
            "INSERT INTO local_runtime_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("live", "正在做", "interrupted", "", "", 90, 0),
        )
        connection.execute(
            "INSERT INTO local_runtime_session_agent_state VALUES (?, ?)",
            ("live", ""),
        )
        connection.commit()
        connection.close()
        chosen = choose_relay_tasks(self.path, app_running=True, now_ms=100)
        self.assertEqual([item.session_id for item in chosen], ["live"])
        message = relay_confirm_message(chosen, app_running=True)
        self.assertIn("没有正在运行的任务", message)
        self.assertIn("正在做", message)

    def test_each_watched_session_can_be_pulled(self) -> None:
        self.assertTrue(pull_resume_forward(self.path, "keep", 5_200))
        self.assertTrue(pull_resume_forward(self.path, "other", 5_200))
        connection = sqlite3.connect(self.path)
        rows = connection.execute(
            "SELECT session_id, resume_at_ms FROM local_runtime_v2_session_auto_resume ORDER BY session_id"
        ).fetchall()
        connection.close()
        self.assertEqual(rows, [("keep", 200), ("other", 200)])


class PromptCardTest(unittest.TestCase):
    def test_card_is_wide_and_uses_the_app_buttons(self) -> None:
        import customtkinter as ctk

        from main import build_prompt_card

        root = ctk.CTk()
        root.geometry("1120x620")
        root.withdraw()
        try:
            empty = build_prompt_card(
                root,
                "合并完成项目",
                "我看了一下，现在没有还在做的任务。\nMiniMax Code 里也没有正在运行的项目，所以先不合并额度。",
                lambda _ok: None,
            )
            root.update_idletasks()
            self.assertGreaterEqual(empty.winfo_reqwidth(), 420)
            texts = _button_texts(empty)
            self.assertEqual(texts, ["知道了"])
            empty.destroy()

            confirm = build_prompt_card(
                root,
                "合并完成项目",
                "MiniMax Code 现在开着。我读到这个正在运行的任务：",
                lambda _ok: None,
                confirm="合并额度",
                items=(("页游", "正在运行"),),
                ask="要不要合并额度，让这个任务接着做？",
                detail="只有现在点击「合并额度」，才会开始看。",
            )
            root.update_idletasks()
            self.assertGreaterEqual(confirm.winfo_reqwidth(), 420)
            self.assertEqual(_button_texts(confirm), ["合并额度", "先不合并"])
            self.assertIn("页游", _label_texts(confirm))
            confirm.destroy()
        finally:
            root.destroy()


def _button_texts(widget: object) -> list[str]:
    import customtkinter as ctk

    found: list[str] = []
    children = getattr(widget, "winfo_children", lambda: [])()
    for child in children:
        if isinstance(child, ctk.CTkButton):
            found.append(str(child.cget("text")))
        found.extend(_button_texts(child))
    return found


def _label_texts(widget: object) -> list[str]:
    import customtkinter as ctk

    found: list[str] = []
    children = getattr(widget, "winfo_children", lambda: [])()
    for child in children:
        if isinstance(child, ctk.CTkLabel):
            found.append(str(child.cget("text")))
        found.extend(_label_texts(child))
    return found


if __name__ == "__main__":
    unittest.main()
