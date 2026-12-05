"""用 MiniMax Code 的登录令牌查询套餐额度。

控制台接口是 GET /backend/account/token_plan/remains_percent。
它认 OAuth 访问令牌，不认开放平台的 API Key。
本模块只查询，不刷新令牌。正在使用的登录由桌面端自己刷新，
这里再刷一次会轮换 refresh token，把正在跑的 MiniMax Code 踢下线。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

PATHS = (
    "/backend/account/token_plan/remains_percent",
    "/v1/api/openplatform/coding_plan/remains",
)


class QuotaError(Exception):
    pass


def _hosts(region: str) -> list[str]:
    key = (region or "").strip().lower()
    if key == "global":
        return ["https://www.minimax.io", "https://platform.minimax.io"]
    if key == "cn":
        return ["https://www.minimaxi.com"]
    return ["https://www.minimaxi.com", "https://www.minimax.io"]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().rstrip("%").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def quota_failure_label(
    error: str,
    expires_at_ms: int | None = None,
    *,
    now_ms: int | None = None,
) -> str:
    """额度列放不下整句错误，收成一个能看懂的词。"""
    text = (error or "").strip()
    if not text:
        return "未查询"
    moment = int(time.time() * 1000) if now_ms is None else now_ms
    if "重新登录" in text:
        return "需重登"
    expired = (
        isinstance(expires_at_ms, int)
        and not isinstance(expires_at_ms, bool)
        and expires_at_ms <= moment
    )
    if "过期" in text or expired:
        return "已过期"
    if "401" in text or "未授权" in text:
        return "未授权"
    if "连不上" in text:
        return "连不上"
    return "失败"


def access_token_from_files(files: dict[str, str]) -> str:
    """取还没过期、到期最晚的访问令牌。找不到就用本地运行时里的那一份。"""
    best = ""
    best_exp = -1
    for rel, text in files.items():
        if not str(rel).replace("\\", "/").endswith("/auth.json"):
            continue
        try:
            data = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            continue
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, dict):
            continue
        for record in records.values():
            if not isinstance(record, dict):
                continue
            token = str(record.get("accessToken") or "")
            if not token:
                continue
            try:
                expires = int(record.get("expiresAtMs") or 0)
            except (TypeError, ValueError):
                expires = 0
            if expires >= best_exp:
                best = token
                best_exp = expires
    if best:
        return best
    try:
        runtime = json.loads(files.get("local-runtime.auth.json") or "")
    except (TypeError, json.JSONDecodeError):
        return ""
    auth = runtime.get("auth") if isinstance(runtime, dict) else None
    if not isinstance(auth, dict):
        return ""
    return str(auth.get("accessToken") or "")


def _window_label(row: dict[str, Any], weekly: bool) -> str:
    if weekly:
        return "本周"
    start = _num(row.get("start_time")) or 0
    end = _num(row.get("end_time")) or 0
    if end <= start or start <= 0:
        return "额度"
    span = end - start
    # 2026 年的毫秒时间戳大于 1e12，秒级时间戳大约是 1e9。用起点判断单位，
    # 不能用窗口长度：5 小时只有 1.8e7 毫秒，也会小于 1e12。
    if start < 1_000_000_000_000:
        span *= 1000
    hours = int(round(span / 3_600_000))
    if hours > 0:
        return f"{hours}小时"
    return "额度"


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝跨主机跳转，避免把大陆令牌送到国际站。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        old = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
        new = (urllib.parse.urlparse(newurl).hostname or "").lower()
        if not old or old != new:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _absolute_ms(value: float | None) -> int | None:
    """接口里的绝对时间：小于 1e12 的是秒，否则是毫秒。"""
    if value is None or value <= 0:
        return None
    if value < 1_000_000_000_000:
        value *= 1000
    return int(value)


def _reset_at_ms(row: dict[str, Any], weekly: bool, now_ms: int) -> int | None:
    """5 小时窗口用 end_time，本周窗口用 weekly_end_time。

    开放平台另一路接口给的是 remains_time / weekly_remains_time，单位是毫秒倒计时。
    """
    if weekly:
        absolute = _absolute_ms(_num(row.get("weekly_end_time")))
        duration = _num(row.get("weekly_remains_time"))
    else:
        absolute = _absolute_ms(_num(row.get("end_time")))
        duration = _num(row.get("remains_time"))
    if absolute is not None:
        return absolute
    if duration is None or duration <= 0:
        return None
    return int(now_ms + duration)


def format_reset_time(resets_at_ms: int | None, now_ms: int | None = None) -> str:
    """刷新时间。今天、明天写相对日期，更远的写月-日。"""
    if not resets_at_ms:
        return "—"
    moment_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    try:
        moment = datetime.fromtimestamp(int(resets_at_ms) / 1000)
        now = datetime.fromtimestamp(moment_ms / 1000)
    except (OSError, OverflowError, ValueError):
        return "—"
    clock = moment.strftime("%H:%M")
    if moment.date() == now.date():
        return f"今天 {clock}"
    if moment.date().toordinal() == now.date().toordinal() + 1:
        return f"明天 {clock}"
    return moment.strftime("%m-%d %H:%M")


def _one_window(row: dict[str, Any], weekly: bool, now_ms: int) -> dict[str, Any] | None:
    prefix = "current_weekly" if weekly else "current_interval"
    status = _num(row.get(f"{prefix}_status"))
    used_pct = _num(row.get(f"{prefix}_used_percent"))
    total_pct = _num(row.get(f"{prefix}_total_percent"))
    remain_pct = _num(row.get(f"{prefix}_remaining_percent"))
    label = _window_label(row, weekly)
    resets_at_ms = _reset_at_ms(row, weekly, now_ms)
    if status == 3:
        return {
            "label": label,
            "unlimited": True,
            "left": None,
            "shown": None,
            "grant": None,
            "resets_at_ms": resets_at_ms,
        }
    if used_pct is None and remain_pct is None and status != 2:
        return None
    grant = total_pct if total_pct and total_pct > 0 else 100.0
    if status == 2:
        shown = 0.0
    elif used_pct is not None:
        shown = max(0.0, grant - used_pct)
    else:
        shown = max(0.0, float(remain_pct))
    # 颜色看这档额度还剩几成。150% 套餐剩 139 个点时，文字是 139%，颜色按 139/150。
    left = 0.0 if shown <= 0 else shown / grant * 100.0
    text = f"{label}已用尽" if shown <= 0 else f"{label}剩 {shown:.0f}%"
    return {
        "label": label,
        "unlimited": False,
        "left": left,
        "text": text,
        "shown": int(round(shown)),
        "grant": int(round(grant)),
        "resets_at_ms": resets_at_ms,
    }


def parse_quota_body(body: dict[str, Any], now_ms: int | None = None) -> dict[str, Any] | None:
    """从额度接口的 JSON 取出通用套餐的剩余比例。没有可用窗口时返回 None。"""
    base = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
    status = base.get("status_code")
    if isinstance(status, int) and status != 0:
        return None
    rows = body.get("model_remains")
    if not isinstance(rows, list):
        return None
    general = None
    for row in rows:
        if isinstance(row, dict) and str(row.get("model_name") or "").lower() == "general":
            general = row
            break
    if general is None:
        for row in rows:
            if isinstance(row, dict):
                general = row
                break
    if general is None:
        return None
    moment = int(time.time() * 1000) if now_ms is None else int(now_ms)
    windows = []
    for weekly in (False, True):
        window = _one_window(general, weekly, moment)
        if window:
            windows.append(window)
    if not windows:
        return None
    parts = []
    lefts: list[float] = []
    for window in windows:
        if window["unlimited"]:
            parts.append(f"{window['label']}不限")
        else:
            parts.append(str(window["text"]))
            lefts.append(float(window["left"]))
    return {
        "line": " · ".join(parts),
        "left": min(lefts) if lefts else None,
        "windows": [_public_window(window) for window in windows],
    }


def _public_window(window: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": window["label"],
        "unlimited": bool(window["unlimited"]),
        "shown": window.get("shown"),
        "grant": window.get("grant"),
        "resets_at_ms": window.get("resets_at_ms"),
    }


_QUOTA_PART = re.compile(
    r"^(?P<label>.*?)(?:剩\s*(?P<shown>\d+)(?:\s*/\s*(?P<grant>\d+))?%?|已用尽|不限)\s*$"
)


def split_quota_line(line: str) -> list[dict[str, Any]]:
    """把已经存下来的额度文字拆成 5小时 / 本周两列。旧的 139/150 也按点数读。"""
    windows: list[dict[str, Any]] = []
    for part in str(line or "").split("·"):
        piece = part.strip()
        match = _QUOTA_PART.match(piece)
        if not match:
            continue
        label = (match.group("label") or "").strip() or "额度"
        if match.group("shown") is None and piece.endswith("不限"):
            windows.append({"label": label, "unlimited": True, "shown": None, "grant": None})
            continue
        if match.group("shown") is None:
            windows.append({"label": label, "unlimited": False, "shown": 0, "grant": None})
            continue
        grant = match.group("grant")
        windows.append(
            {
                "label": label,
                "unlimited": False,
                "shown": int(match.group("shown")),
                "grant": int(grant) if grant else None,
            }
        )
    return windows


def fetch_quota(token: str, region: str, *, opener: Any | None = None) -> dict[str, Any]:
    if not token:
        raise QuotaError("没有登录令牌")
    open_url = opener or urllib.request.build_opener(_SameHostRedirect()).open
    last = "额度接口没有返回"
    for host in _hosts(region):
        for path in PATHS:
            request = urllib.request.Request(
                host + path,
                headers={
                    "Accept": "application/json",
                    "Authorization": "Bearer " + token,
                },
                method="GET",
            )
            try:
                with open_url(request, timeout=12) as response:
                    raw = response.read(200_000)
                    code = int(getattr(response, "status", 200) or 200)
            except urllib.error.HTTPError as exc:
                last = f"额度接口 HTTP {exc.code}"
                continue
            except Exception:
                last = "额度接口连不上"
                continue
            if code >= 400:
                last = f"额度接口 HTTP {code}"
                continue
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError):
                last = "额度接口返回的不是 JSON"
                continue
            if not isinstance(body, dict):
                last = "额度接口返回的不是 JSON"
                continue
            base = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
            status = base.get("status_code")
            if isinstance(status, int) and status != 0:
                last = str(base.get("status_msg") or "额度查询失败")[:80]
                continue
            parsed = parse_quota_body(body)
            if parsed:
                return parsed
            last = "额度接口没有套餐数据"
    raise QuotaError(last)
