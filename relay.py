"""点「合并完成项目」之后，才按用量把没做完的任务换到下一个账户。

额度在服务器上仍然各算各的。这里只决定何时切换、何时等待。
正在使用的登录由桌面端自己刷新，本模块不刷新令牌。
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from quota import split_quota_line

QUOTA_ERROR_CODES = {"42212", "2056"}
QUOTA_MARKERS = (
    "Token Plan",
    "用量上限",
    "额度上限",
    "额度已用尽",
    "usage limit",
)
# 刚换完账户时，旧的用量错误还写在会话上。这段时间里不因为这条旧错误再换一次。
SWITCH_HOLD_MS = 90_000


class QuotaAccount(Protocol):
    id: str
    region: str
    quota_line: str
    quota_error: str
    quota_windows: list[dict[str, Any]]


@dataclass
class TaskView:
    session_id: str
    title: str
    status: str
    error_code: str
    error_message: str
    terminal_outcome: str
    resume_at_ms: int | None
    updated_at_ms: int
    archived: bool
    session_kind: str = ""
    visibility: str = ""


@dataclass
class RelayDecision:
    action: str
    profile_id: str = ""
    wait_until_ms: int | None = None
    reason: str = ""


def is_quota_failure(error_code: str | None, error_message: str | None) -> bool:
    code = str(error_code or "").strip()
    if code in QUOTA_ERROR_CODES:
        return True
    text = error_message or ""
    return any(marker in text for marker in QUOTA_MARKERS)


def _windows_of(account: QuotaAccount) -> list[dict[str, Any]]:
    windows = list(account.quota_windows or [])
    if windows:
        return windows
    return split_quota_line(account.quota_line)


def window_blocks(window: dict[str, Any]) -> bool:
    if window.get("unlimited"):
        return False
    shown = window.get("shown")
    if shown is None:
        return True
    try:
        return float(shown) <= 0
    except (TypeError, ValueError):
        return True


def account_exhausted(account: QuotaAccount) -> bool:
    """查到了窗口，并且五小时或本周已经用尽。查不到不算用尽。"""
    windows = _windows_of(account)
    if not windows:
        return False
    return any(window_blocks(window) for window in windows)


def account_can_run(account: QuotaAccount) -> bool:
    if (account.quota_error or "").strip():
        return False
    windows = _windows_of(account)
    if not windows:
        return False
    return not any(window_blocks(window) for window in windows)


def same_region(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        key = (value or "").strip().lower()
        if key in {"en", "global"}:
            return "global"
        return key

    return bool(norm(left)) and norm(left) == norm(right)


def account_recovery_ms(account: QuotaAccount, now_ms: int) -> int | None:
    moments: list[int] = []
    for window in _windows_of(account):
        if not window_blocks(window):
            continue
        reset = window.get("resets_at_ms")
        try:
            moment = int(reset)
        except (TypeError, ValueError):
            continue
        if moment > now_ms:
            moments.append(moment)
    if not moments:
        return None
    return min(moments)


def pick_next_account(
    profiles: list[QuotaAccount],
    current_id: str,
    region: str,
) -> QuotaAccount | None:
    if not profiles:
        return None
    start = 0
    for index, profile in enumerate(profiles):
        if profile.id == current_id:
            start = index + 1
            break
    ordered = list(profiles[start:]) + list(profiles[:start])
    for profile in ordered:
        if profile.id == current_id:
            continue
        if region and not same_region(profile.region, region):
            continue
        if account_can_run(profile):
            return profile
    return None


def earliest_recovery_ms(profiles: list[QuotaAccount], now_ms: int) -> int | None:
    moments = [
        moment
        for profile in profiles
        if (moment := account_recovery_ms(profile, now_ms)) is not None
    ]
    if not moments:
        return None
    return min(moments)


def _task_settled(task: TaskView) -> bool:
    return (
        task.status == "idle"
        and not task.archived
        and task.resume_at_ms is None
        and not is_quota_failure(task.error_code, task.error_message)
        and task.terminal_outcome == "completed"
    )


def task_needs_resume(task: TaskView) -> bool:
    """换账户之后还要接着做的会话。已经做完的，以及不是用量问题的失败，都不安排继续。"""
    if not task.session_id or task.archived or _task_settled(task):
        return False
    quota_hit = is_quota_failure(task.error_code, task.error_message)
    if task.terminal_outcome == "failed" and not quota_hit:
        return False
    if task.status == "error" and not quota_hit:
        return False
    return True


def decide_relay(
    task: TaskView | None,
    profiles: list[QuotaAccount],
    current_id: str,
    region: str,
    now_ms: int,
    *,
    switched_at_ms: int | None = None,
) -> RelayDecision:
    if task is None:
        return RelayDecision("stuck", reason="现在没有正在做的任务，合并先停在这里。")
    if task.archived:
        return RelayDecision("done", reason="这个任务已经归档")
    current = next((profile for profile in profiles if profile.id == current_id), None)
    current_blocked = current is not None and account_exhausted(current)
    quota_hit = is_quota_failure(task.error_code, task.error_message)
    if (
        switched_at_ms
        and task.updated_at_ms <= switched_at_ms
        and not current_blocked
    ):
        if _task_settled(task):
            return RelayDecision("done", reason="任务这一轮已经做完")
        if now_ms < switched_at_ms + SWITCH_HOLD_MS or quota_hit:
            return RelayDecision("holding")
    if _task_settled(task) and not current_blocked:
        return RelayDecision("done", reason="任务这一轮已经做完")
    if (
        task.terminal_outcome == "failed"
        and not quota_hit
        and not current_blocked
    ):
        return RelayDecision(
            "stuck",
            reason="这个任务停住了，不过不是因为用量用完。为了不把下一个账户的用量也花掉，合并先停在这里。",
        )
    if task.status == "error" and not quota_hit and not current_blocked:
        return RelayDecision(
            "stuck",
            reason="这个任务停住了，不过不是因为用量用完。为了不把下一个账户的用量也花掉，合并先停在这里。",
        )
    # 会话上可能还留着上一个账户的用量报错。当前账户的额度还够，就继续用它。
    if not current_blocked:
        return RelayDecision("watch")
    nxt = pick_next_account(profiles, current_id, region)
    if nxt is not None:
        return RelayDecision("switch", profile_id=nxt.id)
    until = earliest_recovery_ms(profiles, now_ms)
    if until is not None:
        return RelayDecision("wait", wait_until_ms=until)
    return RelayDecision(
        "stuck",
        reason="保存的账户现在都没有用量了，而且没有查到用量什么时候会恢复，所以合并先停在这里。",
    )


def decide_relay_many(
    tasks: list[TaskView],
    profiles: list[QuotaAccount],
    current_id: str,
    region: str,
    now_ms: int,
    *,
    switched_at_ms: int | None = None,
) -> RelayDecision:
    """多条一起看。还有任务没做完就继续盯；都做完才停。一条不是用量问题的失败，不拿去换账户。"""
    present = [task for task in tasks if task is not None]
    if not present:
        return RelayDecision("stuck", reason="现在没有正在做的任务，合并先停在这里。")
    workable: list[TaskView] = []
    blocked = False
    for task in present:
        if task.archived or _task_settled(task):
            continue
        if not task_needs_resume(task):
            blocked = True
            continue
        workable.append(task)
    if not workable:
        if blocked:
            return RelayDecision(
                "stuck",
                reason="这个任务停住了，不过不是因为用量用完。为了不把下一个账户的用量也花掉，合并先停在这里。",
            )
        return RelayDecision("done", reason="任务这一轮已经做完")
    decisions = [
        decide_relay(
            task,
            profiles,
            current_id,
            region,
            now_ms,
            switched_at_ms=switched_at_ms,
        )
        for task in workable
    ]
    for decision in decisions:
        if decision.action == "switch":
            return decision
    waits = [item for item in decisions if item.action == "wait" and item.wait_until_ms]
    moving = [item for item in decisions if item.action in {"watch", "holding"}]
    if waits and not moving:
        until = min(item.wait_until_ms for item in waits if item.wait_until_ms is not None)
        return RelayDecision("wait", wait_until_ms=until)
    if any(item.action == "watch" for item in decisions):
        return RelayDecision("watch")
    if any(item.action == "holding" for item in decisions):
        return RelayDecision("holding")
    stuck = next((item for item in decisions if item.action == "stuck"), None)
    if stuck is not None:
        return stuck
    if all(item.action == "done" for item in decisions):
        return RelayDecision("done", reason="任务这一轮已经做完")
    return RelayDecision("stuck", reason="现在没有正在做的任务，合并先停在这里。")


def _open_read(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)


def _row_to_task(row: sqlite3.Row) -> TaskView:
    resume = row["resume_at_ms"]
    try:
        resume_ms = int(resume) if resume is not None else None
    except (TypeError, ValueError):
        resume_ms = None
    try:
        updated = int(row["updated_at_ms"] or 0)
    except (TypeError, ValueError):
        updated = 0
    return TaskView(
        session_id=str(row["session_id"] or ""),
        title=str(row["title"] or ""),
        status=str(row["status"] or ""),
        error_code=str(row["error_code"] or ""),
        error_message=str(row["error_message"] or ""),
        terminal_outcome=str(row["terminal_outcome"] or ""),
        resume_at_ms=resume_ms,
        updated_at_ms=updated,
        archived=bool(row["archived"]),
        session_kind=str(row["session_kind"] or "") if "session_kind" in row.keys() else "",
        visibility=str(row["visibility"] or "") if "visibility" in row.keys() else "",
    )


_TASK_SQL = """
SELECT
    s.session_id,
    s.title,
    s.status,
    s.error_code,
    s.error_message,
    s.updated_at_ms,
    s.archived,
    a.terminal_outcome,
    r.resume_at_ms
FROM local_runtime_sessions AS s
LEFT JOIN local_runtime_session_agent_state AS a
    ON a.session_id = s.session_id
LEFT JOIN local_runtime_v2_session_auto_resume AS r
    ON r.session_id = s.session_id
"""


def _session_columns(connection: sqlite3.Connection) -> set[str]:
    try:
        return {str(row[1]) for row in connection.execute("PRAGMA table_info(local_runtime_sessions)")}
    except sqlite3.Error:
        return set()


def _load_rows(path: Path) -> list[TaskView]:
    connection = _open_read(path)
    if connection is None:
        return []
    try:
        connection.row_factory = sqlite3.Row
        columns = _session_columns(connection)
        extra = ""
        if "session_kind" in columns:
            extra += ", s.session_kind AS session_kind"
        if "visibility" in columns:
            extra += ", s.visibility AS visibility"
        sql = _TASK_SQL.replace(
            "    r.resume_at_ms\nFROM",
            "    r.resume_at_ms" + extra + "\nFROM",
            1,
        )
        try:
            rows = connection.execute(sql).fetchall()
        except sqlite3.Error:
            return []
        return [_row_to_task(row) for row in rows if row["session_id"]]
    finally:
        connection.close()


def _finished_idle(task: TaskView) -> bool:
    """已经做完、只是会话上还留着旧报错。这种不能拿来当当前任务。"""
    return task.status == "idle" and task.terminal_outcome == "completed"


def _is_user_session(task: TaskView) -> bool:
    """侧边栏里的对话才算一条任务。对话里面的子任务、藏起来的会话不算。"""
    if task.session_kind == "task":
        return False
    if task.visibility == "hidden":
        return False
    return True


def read_current_task(path: Path, *, now_ms: int | None = None) -> TaskView | None:
    """盯最近还在做的会话。已经做完的旧会话，即使留着用量报错，也不算。"""
    rows = _load_rows(path)
    if not rows:
        return None
    scheduled = [
        row
        for row in rows
        if row.resume_at_ms and not row.archived and not _finished_idle(row) and _is_user_session(row)
    ]
    if scheduled:
        return max(scheduled, key=lambda row: row.updated_at_ms)
    moment = int(time.time() * 1000) if now_ms is None else now_ms
    recent = [
        row
        for row in rows
        if not row.archived
        and not _finished_idle(row)
        and _is_user_session(row)
        and row.updated_at_ms >= moment - 6 * 60 * 60 * 1000
    ]
    if not recent:
        return None
    newest = max(recent, key=lambda row: row.updated_at_ms)
    if _task_settled(newest):
        return None
    return newest


def read_running_tasks(path: Path) -> list[TaskView]:
    """MiniMax Code 正在生成的对话。状态是 started。对话里的子任务不算单独一条。"""
    found = [
        row
        for row in _load_rows(path)
        if row.status == "started" and not row.archived and _is_user_session(row) and not _finished_idle(row)
    ]
    found.sort(key=lambda row: row.updated_at_ms, reverse=True)
    return found


def choose_relay_tasks(
    path: Path,
    *,
    app_running: bool,
    now_ms: int | None = None,
) -> list[TaskView]:
    """开着 MiniMax Code 时，正在跑的对话都要盯，最近那一条不在里面就补上。

    没有正在跑的，或者 MiniMax Code 没开，就只用最近一条还没做完的。
    """
    running = read_running_tasks(path) if app_running else []
    first = read_current_task(path, now_ms=now_ms)
    chosen: list[TaskView] = []
    seen: set[str] = set()

    def add(task: TaskView | None) -> None:
        if task is None or not task.session_id or task.session_id in seen:
            return
        if not _is_user_session(task) or task.archived or _finished_idle(task) or _task_settled(task):
            return
        seen.add(task.session_id)
        chosen.append(task)

    if running:
        for task in running:
            add(task)
        add(first)
        return chosen
    add(first)
    return chosen


@dataclass(frozen=True)
class RelayPrompt:
    intro: str
    items: tuple[tuple[str, str], ...]
    more: int
    ask: str
    detail: str


def relay_prompt(tasks: list[TaskView], *, app_running: bool) -> RelayPrompt:
    """合并前要给人看的内容。任务名称和说明分开，方便画在窗口自己的卡片上。"""
    running = [task for task in tasks if task.status == "started"]
    if app_running and running and len(tasks) == 1:
        intro = "MiniMax Code 现在开着。我读到这个正在运行的任务："
    elif app_running and running and any(task.status != "started" for task in tasks):
        intro = (
            "MiniMax Code 现在开着。正在运行的任务都在下面。"
            "最近那一条现在并没有在跑，我也补上了："
        )
    elif app_running and running:
        intro = "MiniMax Code 现在开着。我读到这些正在运行的任务："
    elif app_running:
        intro = (
            "MiniMax Code 现在开着，不过里面没有正在运行的任务。"
            "我就读取最近这一条还没做完的："
        )
    else:
        intro = (
            "MiniMax Code 现在没有开着，看不到正在运行的任务。"
            "我就读取最近这一条还没做完的："
        )
    shown = tasks[:12]
    items: list[tuple[str, str]] = []
    for task in shown:
        title = (task.title or "").strip() or "未命名任务"
        if task.status == "started":
            note = "正在运行"
        else:
            note = "最近还没做完，现在并没有在跑"
        items.append((title, note))
    if len(tasks) == 1:
        ask = "要不要合并额度，让这个任务接着做？"
        follow = (
            "只有现在点击「合并额度」，才会开始看。现在这个账户还有用量的话，这个任务就继续在这个账户上做。"
            "等这个账户的用量用完了，任务也还没做完，才会换到下一个还有用量的同一地区账户，"
            "并且把 MiniMax Code 关掉再打开，让它接着做。对话和项目还留在原来的地方。"
        )
    else:
        ask = "要不要合并额度，让这些任务一起接着做？"
        follow = (
            "只有现在点击「合并额度」，才会开始看。现在这个账户还有用量的话，这些任务就继续在这个账户上做。"
            "等这个账户的用量用完了，还有任务没做完，才会换到下一个还有用量的同一地区账户，"
            "并且把 MiniMax Code 关掉再打开，让上一个账户正在做的这些任务一起接着做。"
            "对话和项目还留在原来的地方。"
        )
    ending = (
        "保存的账户要是都没有用量了，就等到有用量恢复了再继续。"
        "这些任务都做完了，或者你再点击一次「停止合并」，就停下来。"
    )
    return RelayPrompt(
        intro=intro,
        items=tuple(items),
        more=max(0, len(tasks) - 12),
        ask=ask,
        detail=f"{follow}\n\n{ending}",
    )


def relay_confirm_message(tasks: list[TaskView], *, app_running: bool) -> str:
    """点合并之前给用户看的那段话。列出任务名称，并问要不要合并额度。"""
    prompt = relay_prompt(tasks, app_running=app_running)
    lines = [f"{index}. {title}（{note}）" for index, (title, note) in enumerate(prompt.items, start=1)]
    if prompt.more:
        lines.append(f"还有 {prompt.more} 个，确定之后也会一起接着做。")
    return f"{prompt.intro}\n\n" + "\n".join(lines) + f"\n\n{prompt.ask}\n\n{prompt.detail}"


def read_task(path: Path, session_id: str) -> TaskView | None:
    for row in _load_rows(path):
        if row.session_id == session_id:
            return row
    return None


def _stored_model(text: str | None) -> str:
    try:
        data = json.loads(text or "")
    except (TypeError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("effectiveModel", "model"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _plan_identity(connection: sqlite3.Connection, session_id: str) -> tuple[str, str] | None:
    """用会话里已经有的回合和模型补一条继续记录，不编造回合号。"""
    try:
        agent = connection.execute(
            """
            SELECT turn_id, terminal_outcome
            FROM local_runtime_session_agent_state
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if agent is None:
        return None
    turn_id = str(agent[0] or "").strip()
    if not turn_id or str(agent[1] or "") == "completed":
        return None
    try:
        session = connection.execute(
            """
            SELECT extra_data_json, record_json
            FROM local_runtime_sessions
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if session is None:
        return None
    model = _stored_model(session[0]) or _stored_model(session[1])
    if not model:
        return None
    return turn_id, model


def pull_resume_forward(path: Path, session_id: str, now_ms: int) -> bool:
    """进程已经结束后，让这个会话一打开就继续。

    已有预约就把时间改到刚才。强行关掉时 MiniMax Code 不会自己写预约，
    这时用会话里现成的回合补一条。没有回合号就不补。
    MiniMax Code 看到时间还在将来，就只会再等几个小时。
    """
    if not path.is_file() or not session_id:
        return False
    moment = int(now_ms)
    due = moment - 5_000
    for _ in range(5):
        wrote = False
        try:
            connection = sqlite3.connect(path, timeout=5)
            try:
                cursor = connection.execute(
                    """
                    UPDATE local_runtime_v2_session_auto_resume
                    SET resume_at_ms = ?, interrupted_at_ms = ?, updated_at_ms = ?
                    WHERE session_id = ?
                    """,
                    (due, moment, moment, session_id),
                )
                if cursor.rowcount > 0:
                    wrote = True
                else:
                    identity = _plan_identity(connection, session_id)
                    if identity is None:
                        return False
                    turn_id, model = identity
                    connection.execute(
                        """
                        INSERT INTO local_runtime_v2_session_auto_resume (
                            session_id, turn_id, resume_at_ms, interrupted_at_ms,
                            auto_retry_count, model_name, updated_at_ms
                        ) VALUES (?, ?, ?, ?, 0, ?, ?)
                        """,
                        (session_id, turn_id, due, moment, model, moment),
                    )
                    wrote = True
                connection.commit()
                connection.execute("PRAGMA wal_checkpoint(FULL)")
            finally:
                connection.close()
        except sqlite3.Error:
            time.sleep(0.2)
            continue
        if not wrote:
            return False
        try:
            check = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                row = check.execute(
                    """
                    SELECT resume_at_ms
                    FROM local_runtime_v2_session_auto_resume
                    WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
            finally:
                check.close()
        except sqlite3.Error:
            time.sleep(0.2)
            continue
        if row is not None and int(row[0]) <= moment:
            return True
        time.sleep(0.2)
    return False
