#!/usr/bin/env python3
"""MiniMax Code 多账户：登录快照、切换、重启桌面端。

只替换数据目录里的登录文件。会话、项目和配置偏好保留在原处。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any

from atomic_io import atomic_write_json, atomic_write_text
from oauth_login import OAuthError, refresh_grant
from quota import QuotaError, access_token_from_files, fetch_quota

log = logging.getLogger("minimaxcode_account_manager")

# 这些进程和 MiniMax Code 共用 ~/.minimax/auth。切换前必须先结束，
# 否则退出阶段会把旧令牌写回去。
PROCESS_NAMES = {
    "minimax code",
    "mcode",
}

EXACT_FILES = (
    "local-runtime.auth.json",
    "integrations/mcode-tools/credentials.json",
    "integrations/mcode-tools/electron-session.json",
)

SNAPSHOT_FORMAT = "minimaxcode-account-snapshot"
SNAPSHOT_VERSION = 1
MAX_FILE_CHARS = 2_000_000

REGION_LABELS = {
    "cn": "中国大陆",
    "en": "Global",
    "global": "Global",
}


def default_data_dir() -> Path:
    env = os.environ.get("MINIMAX_DATA_DIR") or os.environ.get("MAVIS_DATA_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".minimax"


def default_store_dir() -> Path:
    return Path.home() / ".minimaxcode-account-manager"


def default_exe_candidates() -> list[Path]:
    local = os.environ.get("LOCALAPPDATA", "")
    program = os.environ.get("ProgramFiles", "")
    candidates = []
    if local:
        candidates.append(Path(local) / "Programs" / "MiniMax Code" / "MiniMax Code.exe")
    if program:
        candidates.append(Path(program) / "MiniMax Code" / "MiniMax Code.exe")
    return candidates


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _now_ms() -> int:
    return int(time.time() * 1000)


def region_label(region: str) -> str:
    key = (region or "").strip().lower()
    return REGION_LABELS.get(key, region or "未知地区")


def format_expiry(expires_at_ms: int | None) -> str:
    if not expires_at_ms:
        return "未知"
    try:
        moment = datetime.fromtimestamp(expires_at_ms / 1000)
    except (OSError, OverflowError, ValueError):
        return "未知"
    return moment.strftime("%Y-%m-%d %H:%M")


def _read_text(path: Path) -> str:
    """按原文读取。Path.read_text() 会把 CRLF 收成 LF，再写回就改了文件字节。"""
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def is_managed_rel(rel: str) -> bool:
    """只允许登录快照里的相对路径，拒绝跳出数据目录。"""
    text = (rel or "").replace("\\", "/").lstrip("/")
    if not text or text.startswith("/") or ":" in text:
        return False
    parts = Path(text).parts
    if ".." in parts or any(part in ("", ".") for part in parts):
        return False
    if text in EXACT_FILES:
        return True
    return text.startswith("auth/") and text.endswith(".json")


def _load_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _jwt_user(token: str) -> tuple[str, str]:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return "", ""
    try:
        segment = parts[1]
        pad = "=" * ((4 - len(segment) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment + pad))
    except (json.JSONDecodeError, ValueError, TypeError):
        return "", ""
    user = payload.get("user") if isinstance(payload, dict) else None
    if not isinstance(user, dict):
        return "", ""
    return str(user.get("id") or ""), str(user.get("name") or "")


def _jwt_exp_ms(token: str) -> int | None:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return None
    try:
        segment = parts[1]
        pad = "=" * ((4 - len(segment) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment + pad))
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp") is None:
        return None
    try:
        return int(payload["exp"]) * 1000
    except (TypeError, ValueError):
        return None


def _iter_auth_records(auth: dict[str, Any]) -> list[dict[str, Any]]:
    records = auth.get("records")
    if not isinstance(records, dict):
        return []
    return [item for item in records.values() if isinstance(item, dict)]


def _token_fingerprint(files: dict[str, str]) -> str:
    materials: list[str] = []
    for rel, text in sorted(files.items()):
        data = _load_json(text) or {}
        if rel.endswith("/auth.json") or rel == "auth.json":
            for record in _iter_auth_records(data):
                refresh = str(record.get("refreshToken") or "")
                access = str(record.get("accessToken") or "")
                if refresh or access:
                    materials.append(refresh or access)
        runtime_auth = data.get("auth") if rel == "local-runtime.auth.json" else None
        if isinstance(runtime_auth, dict):
            access = str(runtime_auth.get("accessToken") or "")
            if access:
                materials.append(access)
    if not materials:
        return ""
    digest = hashlib.sha256("\n".join(materials).encode("utf-8")).hexdigest()
    return digest[:16]


@dataclass
class SnapshotInfo:
    user_name: str = ""
    user_id: str = ""
    region: str = ""
    build_env: str = ""
    client_id: str = ""
    raw_status: str = ""
    auth_status: str = "unknown"
    expires_at_ms: int | None = None
    identity_key: str = ""
    has_token: bool = False

    def display_name(self) -> str:
        return self.user_name or self.user_id or "未命名账户"

    def subtitle(self) -> str:
        bits = [region_label(self.region)]
        if self.build_env:
            bits.append(self.build_env)
        if self.client_id:
            bits.append(self.client_id)
        return " · ".join(bits)


def describe_snapshot(files: dict[str, str], *, now_ms: int | None = None) -> SnapshotInfo:
    """从原始登录文件文本识别账户。解析失败时返回空身份。"""
    info = SnapshotInfo()
    moment = _now_ms() if now_ms is None else now_ms
    state: dict[str, Any] | None = None
    state_score = -1
    expires_candidates: list[int] = []

    for rel, text in files.items():
        if not is_managed_rel(rel):
            continue
        data = _load_json(text)
        if not data:
            continue
        if rel.endswith("/auth-state.json"):
            status = str(data.get("status") or "")
            try:
                expires = int(data.get("expiresAtMs") or 0)
            except (TypeError, ValueError):
                expires = 0
            score = (2 if status == "authenticated" else 0) + (1 if expires > moment else 0)
            if state is None or score > state_score or (
                score == state_score and expires > int((state or {}).get("expiresAtMs") or 0)
            ):
                state = data
                state_score = score
            if expires:
                expires_candidates.append(expires)
        if rel.endswith("/auth.json"):
            for record in _iter_auth_records(data):
                if record.get("refreshToken") or record.get("accessToken"):
                    info.has_token = True
                try:
                    expires = int(record.get("expiresAtMs") or 0)
                except (TypeError, ValueError):
                    expires = 0
                if expires:
                    expires_candidates.append(expires)
        if rel == "local-runtime.auth.json":
            auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
            info.user_id = str(auth.get("realUserID") or info.user_id)
            info.user_name = str(auth.get("userName") or info.user_name)
            access = str(auth.get("accessToken") or "")
            if access:
                info.has_token = True
                if not info.user_id or not info.user_name:
                    jwt_id, jwt_name = _jwt_user(access)
                    info.user_id = info.user_id or jwt_id
                    info.user_name = info.user_name or jwt_name
                jwt_exp = _jwt_exp_ms(access)
                if jwt_exp:
                    expires_candidates.append(jwt_exp)
        if rel == "integrations/mcode-tools/credentials.json":
            if data.get("access_token") or data.get("refresh_token"):
                info.has_token = True
            if not info.user_id:
                info.user_id = str(data.get("subject") or "")
            if not info.region:
                info.region = str(data.get("region") or "")

    if state:
        info.region = str(state.get("region") or info.region)
        info.build_env = str(state.get("buildEnv") or "")
        info.client_id = str(state.get("clientId") or "")
        info.raw_status = str(state.get("status") or "")
        try:
            state_expires = int(state.get("expiresAtMs") or 0)
        except (TypeError, ValueError):
            state_expires = 0
        info.expires_at_ms = state_expires or None
    if info.expires_at_ms is None and expires_candidates:
        info.expires_at_ms = max(expires_candidates)

    if info.user_id:
        info.identity_key = f"minimax:{info.region or 'unknown'}:{info.user_id}"
    else:
        fingerprint = _token_fingerprint(files)
        if fingerprint:
            info.identity_key = f"token:{info.region or 'unknown'}:{fingerprint}"

    if not info.has_token or not info.identity_key:
        info.auth_status = "invalid"
    elif info.expires_at_ms and info.expires_at_ms <= moment:
        info.auth_status = "expired"
    elif info.raw_status and info.raw_status != "authenticated":
        info.auth_status = "invalid"
    else:
        info.auth_status = "ok"
    return info


def _quota_windows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    windows: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label or len(label) > 20:
            continue
        unlimited = bool(item.get("unlimited"))
        shown = item.get("shown")
        grant = item.get("grant")
        try:
            shown_i = int(shown) if shown is not None and shown != "" else None
        except (TypeError, ValueError):
            shown_i = None
        try:
            grant_i = None if unlimited or grant is None or grant == "" else int(grant)
        except (TypeError, ValueError):
            grant_i = None
        reset = item.get("resets_at_ms")
        try:
            reset_i = int(reset) if reset else None
        except (TypeError, ValueError):
            reset_i = None
        if reset_i is not None and reset_i <= 0:
            reset_i = None
        windows.append(
            {
                "label": label,
                "unlimited": unlimited,
                "shown": shown_i,
                "grant": grant_i,
                "resets_at_ms": reset_i,
            }
        )
    return windows[:4]


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def auth_badge(status: str) -> tuple[str, str]:
    key = (status or "unknown").lower()
    if key == "ok":
        return "有效", "ok"
    if key == "expired":
        return "已过期", "warn"
    if key == "invalid":
        return "无效", "bad"
    return "未检测", "muted"


def effective_auth_status(status: str, expires_at_ms: int | None, now_ms: int | None = None) -> str:
    """保存时还有效、现在已经过点的访问令牌，按已过期显示。"""
    moment = _now_ms() if now_ms is None else now_ms
    if (status or "unknown").lower() == "ok" and expires_at_ms and expires_at_ms <= moment:
        return "expired"
    return status or "unknown"


@dataclass
class AccountProfile:
    id: str
    name: str
    user_name: str = ""
    user_id: str = ""
    region: str = ""
    build_env: str = ""
    client_id: str = ""
    note: str = ""
    created_at: str = ""
    updated_at: str = ""
    last_used_at: str = ""
    auth_status: str = "unknown"
    expires_at_ms: int | None = None
    identity_key: str = ""
    quota_line: str = ""
    quota_left: float | None = None
    quota_error: str = ""
    quota_fetched_at: str = ""
    quota_windows: list[dict[str, Any]] = field(default_factory=list)

    def display_title(self) -> str:
        return self.name or self.user_name or self.user_id or self.id[:8]

    def subtitle(self) -> str:
        bits = []
        if self.user_name and self.user_name != self.name:
            bits.append(self.user_name)
        bits.append(region_label(self.region))
        if self.user_id:
            bits.append(self.user_id)
        return " · ".join(bit for bit in bits if bit)


@dataclass
class AppConfig:
    active_id: str | None = None
    data_dir: str = ""
    exe_path: str = ""
    auto_restart: bool = True
    profiles: list[AccountProfile] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_id": self.active_id,
            "data_dir": self.data_dir,
            "exe_path": self.exe_path,
            "auto_restart": self.auto_restart,
            "profiles": [asdict(profile) for profile in self.profiles],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        profiles: list[AccountProfile] = []
        for item in data.get("profiles") or []:
            if not isinstance(item, dict):
                continue
            expires = item.get("expires_at_ms")
            try:
                expires_i = int(expires) if expires is not None else None
            except (TypeError, ValueError):
                expires_i = None
            profiles.append(
                AccountProfile(
                    id=str(item.get("id") or uuid.uuid4().hex),
                    name=str(item.get("name") or ""),
                    user_name=str(item.get("user_name") or ""),
                    user_id=str(item.get("user_id") or ""),
                    region=str(item.get("region") or ""),
                    build_env=str(item.get("build_env") or ""),
                    client_id=str(item.get("client_id") or ""),
                    note=str(item.get("note") or ""),
                    created_at=str(item.get("created_at") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                    last_used_at=str(item.get("last_used_at") or ""),
                    auth_status=str(item.get("auth_status") or "unknown"),
                    expires_at_ms=expires_i,
                    identity_key=str(item.get("identity_key") or ""),
                    quota_line=str(item.get("quota_line") or ""),
                    quota_left=_opt_float(item.get("quota_left")),
                    quota_error=str(item.get("quota_error") or ""),
                    quota_fetched_at=str(item.get("quota_fetched_at") or ""),
                    quota_windows=_quota_windows(item.get("quota_windows")),
                )
            )
        return cls(
            active_id=data.get("active_id"),
            data_dir=str(data.get("data_dir") or ""),
            exe_path=str(data.get("exe_path") or ""),
            auto_restart=bool(data.get("auto_restart", True)),
            profiles=profiles,
        )


class TasklistProcessController:
    """用 tasklist / taskkill 管理 MiniMax Code，避免额外依赖。"""

    def list_targets(self) -> list[tuple[int, str]]:
        if os.name != "nt":
            return []
        try:
            completed = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            return []
        found: list[tuple[int, str]] = []
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [part.strip().strip('"') for part in line.split('","')]
            if len(parts) < 2:
                continue
            name = parts[0]
            if name.lower().endswith(".exe"):
                name = name[:-4]
            if name.lower() not in PROCESS_NAMES:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            found.append((pid, name))
        return found

    def kill(self, pid: int) -> dict[str, Any]:
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            ok = completed.returncode == 0
            err = "" if ok else (completed.stderr or completed.stdout or "").strip()
            return {"pid": pid, "ok": ok, "error": err}
        except OSError as exc:
            return {"pid": pid, "ok": False, "error": str(exc)}

    def launch(self, command: list[str]) -> dict[str, Any]:
        try:
            subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            return {"ok": True, "error": "", "cmd": command}
        except OSError as exc:
            return {"ok": False, "error": str(exc), "cmd": command}


def _load_json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(data, dict):
        return data
    return None


def _dump_json(data: dict[str, Any]) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if not text.endswith("\n"):
        text += "\n"
    return text


def _refresh_tokens_in(files: dict[str, str]) -> set[str]:
    found: set[str] = set()
    for rel, text in files.items():
        norm = str(rel).replace("\\", "/")
        data = _load_json_object(text)
        if not data:
            continue
        if norm.endswith("/auth.json"):
            records = data.get("records")
            if isinstance(records, dict):
                for record in records.values():
                    if isinstance(record, dict):
                        token = record.get("refreshToken")
                        if isinstance(token, str) and token:
                            found.add(token)
        elif norm == "integrations/mcode-tools/credentials.json":
            token = data.get("refresh_token")
            if isinstance(token, str) and token:
                found.add(token)
    return found


def _first_refresh_token(files: dict[str, str]) -> str:
    for rel, text in files.items():
        if not str(rel).replace("\\", "/").endswith("/auth.json"):
            continue
        data = _load_json_object(text)
        if not data:
            continue
        records = data.get("records")
        if not isinstance(records, dict):
            continue
        for record in records.values():
            if not isinstance(record, dict):
                continue
            token = record.get("refreshToken")
            if isinstance(token, str) and token:
                return token
    return ""


def _access_expired(files: dict[str, str], now_ms: int | None = None) -> bool:
    moment = _now_ms() if now_ms is None else now_ms
    latest = 0
    seen = False
    for rel, text in files.items():
        if not str(rel).replace("\\", "/").endswith("/auth.json"):
            continue
        data = _load_json_object(text)
        if not data:
            continue
        records = data.get("records")
        if not isinstance(records, dict):
            continue
        for record in records.values():
            if not isinstance(record, dict) or not record.get("accessToken"):
                continue
            try:
                expires = int(record.get("expiresAtMs") or 0)
            except (TypeError, ValueError):
                expires = 0
            if expires:
                seen = True
                latest = max(latest, expires)
    return seen and latest <= moment


def _redact(message: str, files: dict[str, str]) -> str:
    text = message.strip()
    secrets = set(_refresh_tokens_in(files))
    access = access_token_from_files(files)
    if access:
        secrets.add(access)
    for secret in secrets:
        if len(secret) >= 8 and secret in text:
            text = text.replace(secret, "")
    text = " ".join(text.split())
    return text[:120] or "额度查询失败"


def _apply_refreshed_grant(files: dict[str, str], grant: dict[str, Any], now_ms: int) -> dict[str, str]:
    """把新令牌写进快照副本。generation 和 loginEpoch 保持不动，和桌面端刷新一致。"""
    expires_at = now_ms + int(grant["expires_in"]) * 1000
    access = str(grant["access_token"])
    refresh = str(grant["refresh_token"])
    scopes = grant.get("scopes")
    scope_list = list(scopes) if isinstance(scopes, list) and scopes else None
    updated: dict[str, str] = {}
    touched = False
    for rel, text in files.items():
        norm = str(rel).replace("\\", "/")
        data = _load_json_object(text)
        if data is None:
            updated[rel] = text
            continue
        changed = False
        if norm.endswith("/auth.json"):
            records = data.get("records")
            if isinstance(records, dict):
                for record in records.values():
                    if not isinstance(record, dict):
                        continue
                    if not (record.get("refreshToken") or record.get("accessToken")):
                        continue
                    record["accessToken"] = access
                    record["refreshToken"] = refresh
                    record["expiresAtMs"] = expires_at
                    if scope_list is not None and "scopes" in record:
                        record["scopes"] = scope_list
                    changed = True
                    touched = True
        elif norm.endswith("/auth-state.json"):
            if "expiresAtMs" in data:
                data["expiresAtMs"] = expires_at
                changed = True
            if data.get("status") == "expired":
                data["status"] = "authenticated"
                changed = True
            if scope_list is not None and "scopes" in data:
                data["scopes"] = scope_list
                changed = True
        elif norm == "local-runtime.auth.json":
            auth = data.get("auth")
            if isinstance(auth, dict) and "accessToken" in auth:
                auth["accessToken"] = access
                changed = True
            updated_at = data.get("updatedAtMs")
            if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
                data["updatedAtMs"] = now_ms
                changed = True
        elif norm == "integrations/mcode-tools/credentials.json":
            if "access_token" in data:
                data["access_token"] = access
                changed = True
            if "refresh_token" in data:
                data["refresh_token"] = refresh
                changed = True
            if "expires_in" in data:
                data["expires_in"] = int(grant["expires_in"])
                changed = True
            obtained = data.get("obtained_at")
            if isinstance(obtained, str) and obtained:
                moment = datetime.fromtimestamp(now_ms / 1000, timezone.utc).replace(microsecond=0)
                data["obtained_at"] = moment.isoformat()
                changed = True
            elif isinstance(obtained, (int, float)) and not isinstance(obtained, bool):
                data["obtained_at"] = now_ms if obtained >= 1_000_000_000_000 else now_ms // 1000
                changed = True
            if isinstance(data.get("scope"), str) and scope_list is not None:
                data["scope"] = " ".join(str(item) for item in scope_list)
                changed = True
        if changed:
            updated[rel] = _dump_json(data)
        else:
            updated[rel] = text
    if not touched:
        raise QuotaError("登录文件里没有可更新的令牌")
    return updated


class MiniMaxAccountManager:
    def __init__(
        self,
        store_dir: Path | str | None = None,
        data_dir: Path | str | None = None,
        exe_path: Path | str | None = None,
        processes: Any | None = None,
    ):
        self.store_dir = Path(store_dir) if store_dir else default_store_dir()
        self.profiles_dir = self.store_dir / "profiles"
        self.config_path = self.store_dir / "config.json"
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        self.processes = processes or TasklistProcessController()
        self._lock = threading.RLock()
        self.config = self._load_config()
        if data_dir is not None:
            self.config.data_dir = str(data_dir)
        elif not self.config.data_dir:
            self.config.data_dir = str(default_data_dir())
        if exe_path is not None:
            self.config.exe_path = str(exe_path)

    @property
    def data_dir(self) -> Path:
        return Path(self.config.data_dir).expanduser()

    def save_config(self) -> None:
        atomic_write_json(self.config_path, self.config.to_dict())

    def _load_config(self) -> AppConfig:
        if not self.config_path.exists():
            return AppConfig()
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return AppConfig()
        if not isinstance(data, dict):
            return AppConfig()
        return AppConfig.from_dict(data)

    def list_profiles(self) -> list[AccountProfile]:
        return list(self.config.profiles)

    def get_profile(self, profile_id: str) -> AccountProfile | None:
        for profile in self.config.profiles:
            if profile.id == profile_id:
                return profile
        return None

    def _find_by_identity(self, identity_key: str) -> AccountProfile | None:
        if not identity_key:
            return None
        for profile in self.config.profiles:
            if profile.identity_key == identity_key:
                return profile
        return None

    def read_live_files(self) -> dict[str, str]:
        root = self.data_dir
        files: dict[str, str] = {}
        auth_root = root / "auth"
        if auth_root.is_dir():
            for path in auth_root.rglob("*.json"):
                if not path.is_file():
                    continue
                rel = path.relative_to(root).as_posix()
                if is_managed_rel(rel):
                    files[rel] = _read_text(path)
        for rel in EXACT_FILES:
            path = root / rel
            if path.is_file():
                files[rel] = _read_text(path)
        return files

    def write_live_files(self, files: dict[str, str]) -> None:
        clean = {rel: text for rel, text in files.items() if is_managed_rel(rel)}
        existing = self.read_live_files()
        for rel in existing:
            if rel not in clean:
                try:
                    (self.data_dir / rel).unlink()
                except OSError as exc:
                    raise OSError(f"无法移除旧登录文件 {rel}: {exc}") from exc
        for rel, text in clean.items():
            atomic_write_text(self.data_dir / rel, text)
        self._prune_empty_dirs(self.data_dir / "auth")
        self._prune_empty_dirs(self.data_dir / "integrations" / "mcode-tools")

    @staticmethod
    def _prune_empty_dirs(start: Path) -> None:
        """删掉切换后留下的空目录。只修剪登录目录，不动会话。"""
        if not start.is_dir():
            return
        for path in sorted(start.rglob("*"), reverse=True):
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass

    def live_info(self) -> SnapshotInfo:
        try:
            files = self.read_live_files()
        except OSError:
            return SnapshotInfo()
        if not files:
            return SnapshotInfo()
        return describe_snapshot(files)

    def detect_active_match(self) -> AccountProfile | None:
        info = self.live_info()
        if not info.identity_key:
            return None
        return self._find_by_identity(info.identity_key)

    def profile_dir(self, profile_id: str) -> Path:
        return self.profiles_dir / profile_id

    def read_profile_files(self, profile_id: str) -> dict[str, str]:
        root = self.profile_dir(profile_id)
        if not root.is_dir():
            raise FileNotFoundError(f"账户快照不存在: {root}")
        files: dict[str, str] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if is_managed_rel(rel):
                files[rel] = _read_text(path)
        if not files:
            raise FileNotFoundError(f"账户快照是空的: {root}")
        return files

    def write_profile_files(self, profile_id: str, files: dict[str, str]) -> None:
        root = self.profile_dir(profile_id)
        root.mkdir(parents=True, exist_ok=True)
        clean = {rel: text for rel, text in files.items() if is_managed_rel(rel)}
        existing: list[Path] = []
        if root.exists():
            existing = [path for path in root.rglob("*") if path.is_file()]
        for path in existing:
            rel = path.relative_to(root).as_posix()
            if rel not in clean:
                path.unlink()
        for rel, text in clean.items():
            atomic_write_text(root / rel, text)

    def _apply_info(self, profile: AccountProfile, info: SnapshotInfo, name: str | None) -> None:
        if name:
            profile.name = name
        elif not profile.name:
            profile.name = info.display_name()
        profile.user_name = info.user_name
        profile.user_id = info.user_id
        profile.region = info.region
        profile.build_env = info.build_env
        profile.client_id = info.client_id
        profile.auth_status = info.auth_status
        profile.expires_at_ms = info.expires_at_ms
        profile.identity_key = info.identity_key
        profile.updated_at = _utc_now_iso()

    def _upsert(
        self,
        files: dict[str, str],
        *,
        name: str | None = None,
        note: str = "",
        make_active: bool = False,
    ) -> AccountProfile:
        info = describe_snapshot(files)
        if not info.identity_key:
            raise ValueError("无法识别账户。登录文件里没有用户 ID，也没有令牌。")
        now = _utc_now_iso()
        existing = self._find_by_identity(info.identity_key)
        profile_id = existing.id if existing else uuid.uuid4().hex
        try:
            self.write_profile_files(profile_id, files)
        except Exception:
            if existing is None:
                shutil.rmtree(self.profile_dir(profile_id), ignore_errors=True)
            raise
        if existing:
            profile = existing
        else:
            profile = AccountProfile(
                id=profile_id,
                name=name or info.display_name(),
                note=note,
                created_at=now,
            )
            self.config.profiles.append(profile)
        self._apply_info(profile, info, name)
        if note:
            profile.note = note
        if not existing:
            profile.created_at = now
        if make_active:
            self.config.active_id = profile.id
            profile.last_used_at = now
        self.save_config()
        return profile

    def save_current(self, name: str | None = None, note: str = "") -> AccountProfile:
        with self._lock:
            files = self.read_live_files()
            if not files:
                raise FileNotFoundError(
                    f"未找到当前登录文件。请先在 MiniMax Code 登录。数据目录: {self.data_dir}"
                )
            return self._upsert(files, name=name, note=note, make_active=True)

    def import_files(
        self,
        files: dict[str, str],
        name: str | None = None,
        note: str = "",
        make_active: bool = False,
    ) -> AccountProfile:
        with self._lock:
            self._validate_files(files)
            return self._upsert(files, name=name, note=note, make_active=make_active)

    def import_bundle(
        self,
        bundle: dict[str, Any],
        name: str | None = None,
        make_active: bool = False,
    ) -> AccountProfile:
        if bundle.get("format") != SNAPSHOT_FORMAT:
            raise ValueError("这不是 MiniMax Code 账户快照文件")
        files = bundle.get("files")
        if not isinstance(files, dict):
            raise ValueError("快照缺少 files")
        clean = {str(key): value for key, value in files.items() if isinstance(value, str)}
        bundle_name = name or str(bundle.get("name") or "") or None
        return self.import_files(clean, name=bundle_name, make_active=make_active)

    def import_directory(self, path: Path | str, name: str | None = None) -> AccountProfile:
        root = Path(path)
        if not root.is_dir():
            raise FileNotFoundError(f"目录不存在: {root}")
        files: dict[str, str] = {}
        for file_path in root.rglob("*.json"):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(root).as_posix()
            if is_managed_rel(rel):
                files[rel] = _read_text(file_path)
        if not files:
            raise ValueError("这个目录里没有 MiniMax Code 登录文件")
        return self.import_files(files, name=name)

    def export_bundle(self, profile_id: str) -> dict[str, Any]:
        profile = self.get_profile(profile_id)
        if not profile:
            raise KeyError("账户不存在")
        return {
            "format": SNAPSHOT_FORMAT,
            "version": SNAPSHOT_VERSION,
            "name": profile.name,
            "identity_key": profile.identity_key,
            "files": self.read_profile_files(profile_id),
        }

    def export_to(self, profile_id: str, path: Path | str) -> Path:
        target = Path(path)
        atomic_write_json(target, self.export_bundle(profile_id))
        return target

    def _grant_is_live(self, files: dict[str, str], identity: str) -> bool:
        """这张刷新令牌正写在当前数据目录里。再刷新会把正在运行的 MiniMax Code 踢下线。"""
        live = self.live_info()
        if identity and live.identity_key and identity == live.identity_key:
            return True
        try:
            live_files = self.read_live_files()
        except OSError:
            return False
        return bool(_refresh_tokens_in(files) & _refresh_tokens_in(live_files))

    def _refresh_stored_grant(
        self,
        profile_id: str,
        files: dict[str, str],
        region: str,
    ) -> tuple[dict[str, str], str]:
        refresh = _first_refresh_token(files)
        if not refresh:
            raise QuotaError("没有刷新令牌")
        grant = refresh_grant(region, refresh)
        updated = _apply_refreshed_grant(files, grant, _now_ms())
        with self._lock:
            self.write_profile_files(profile_id, updated)
            profile = self.get_profile(profile_id)
            if profile:
                self._apply_info(profile, describe_snapshot(updated), None)
                self.save_config()
        return updated, str(grant["access_token"])

    def refresh_profile_quota(self, profile_id: str) -> AccountProfile:
        """查询这个账户的套餐额度。网络请求不占着锁。

        访问令牌过期时，只刷新账户库里、而且不是当前登录的那一份。
        """
        with self._lock:
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            files = self.read_profile_files(profile_id)
            region = profile.region
            identity = profile.identity_key
        live = self.live_info()
        if identity and live.identity_key == identity:
            try:
                live_files = self.read_live_files()
            except OSError:
                live_files = {}
            # 桌面端自己刷新后会把新访问令牌写回数据目录。账户库里的副本可能还是过期的那一份。
            if live_files and access_token_from_files(live_files) != access_token_from_files(files):
                synced = self.sync_live_into_store()
                if synced is not None:
                    profile_id = synced.id
                    files = self.read_profile_files(profile_id)
                    region = synced.region
                    identity = synced.identity_key
        token = access_token_from_files(files)
        summary: dict[str, Any] = {}
        error = ""
        try:
            if not token:
                raise QuotaError("没有登录令牌")
            owns_live_login = self._grant_is_live(files, identity)
            if _access_expired(files) and not owns_live_login:
                files, token = self._refresh_stored_grant(profile_id, files, region)
                owns_live_login = False
            try:
                summary = fetch_quota(token, region)
            except QuotaError as exc:
                if owns_live_login or "401" not in str(exc):
                    raise
                files, token = self._refresh_stored_grant(profile_id, files, region)
                summary = fetch_quota(token, region)
        except (QuotaError, OAuthError) as exc:
            error = _redact(str(exc), files)
        with self._lock:
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            profile.quota_line = str(summary.get("line") or "")
            left = summary.get("left")
            profile.quota_left = float(left) if isinstance(left, (int, float)) else None
            profile.quota_windows = _quota_windows(summary.get("windows"))
            profile.quota_error = error
            profile.quota_fetched_at = _utc_now_iso()
            if (
                error
                and profile.auth_status == "ok"
                and profile.expires_at_ms
                and profile.expires_at_ms <= _now_ms()
            ):
                profile.auth_status = "expired"
            self.save_config()
            return profile

    def rename(self, profile_id: str, name: str) -> AccountProfile:
        with self._lock:
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            cleaned = name.strip()
            if not cleaned:
                raise ValueError("名称不能为空")
            profile.name = cleaned
            profile.updated_at = _utc_now_iso()
            self.save_config()
            return profile

    def delete_profile(self, profile_id: str) -> None:
        """只删除账户库里的快照，不退出当前 MiniMax Code 登录。"""
        with self._lock:
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            self.config.profiles = [item for item in self.config.profiles if item.id != profile_id]
            if self.config.active_id == profile_id:
                self.config.active_id = None
            self.save_config()
            root = self.profile_dir(profile_id)
            if root.exists():
                for path in sorted(root.rglob("*"), reverse=True):
                    if path.is_file():
                        path.unlink()
                    elif path.is_dir():
                        try:
                            path.rmdir()
                        except OSError:
                            pass
                try:
                    root.rmdir()
                except OSError:
                    pass

    def sync_live_into_store(self) -> AccountProfile | None:
        """把当前登录写入账户库。同一身份覆盖快照，新身份自动加入。"""
        with self._lock:
            files = self.read_live_files()
            if not files:
                return None
            info = describe_snapshot(files)
            if not info.identity_key:
                return None
            return self._upsert(files, make_active=True)

    def switch_to(
        self,
        profile_id: str,
        restart: bool | None = None,
        before_launch: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            # 先回写当前登录，再读取目标快照。同步失败就停在这里，此时还没有结束进程。
            self.sync_live_into_store()
            profile = self.get_profile(profile_id)
            if not profile:
                raise KeyError("账户不存在")
            target_files = self.read_profile_files(profile_id)
            target_info = describe_snapshot(target_files)
            if not target_info.identity_key:
                raise ValueError("目标账户没有可用登录信息")

            previous_files = self.read_live_files()
            previous_active = self.config.active_id
            do_restart = self.config.auto_restart if restart is None else restart
            restart_info: dict[str, Any] = {
                "restarted": False,
                "killed": [],
                "remaining": [],
                "launched": False,
            }
            stopped = False
            if do_restart:
                stopped_info = self.stop_app()
                restart_info.update(
                    {
                        "restarted": True,
                        "killed": stopped_info.get("killed") or [],
                        "remaining": stopped_info.get("remaining") or [],
                    }
                )
                if not stopped_info.get("stopped"):
                    names = ", ".join(
                        str(item.get("name") or item.get("pid"))
                        for item in stopped_info.get("remaining") or []
                    )
                    raise RuntimeError(
                        "无法完全结束 MiniMax Code，已取消写入登录文件"
                        + (f"（仍在运行：{names}）" if names else "")
                    )
                stopped = True

            try:
                self.write_live_files(target_files)
                written = describe_snapshot(self.read_live_files())
                if written.identity_key != target_info.identity_key:
                    raise RuntimeError("登录文件写入后校验失败")
                now = _utc_now_iso()
                self._apply_info(profile, target_info, None)
                profile.last_used_at = now
                self.config.active_id = profile.id
                self.save_config()
                if before_launch is not None:
                    before_launch()
            except Exception:
                try:
                    self.write_live_files(previous_files)
                except Exception:
                    log.exception("切换失败后恢复原登录文件失败")
                self.config.active_id = previous_active
                try:
                    self.save_config()
                except Exception:
                    log.exception("切换失败后恢复活动账户失败")
                if stopped:
                    self.launch_app()
                raise

            if do_restart:
                launched = self.launch_app()
                restart_info["launched"] = bool(launched.get("ok"))
                restart_info["launch"] = launched
            return {
                "profile": profile,
                "info": target_info,
                "restart": restart_info,
            }

    def find_exe(self) -> Path | None:
        configured = (self.config.exe_path or "").strip()
        if configured:
            path = Path(configured).expanduser()
            if path.is_file():
                return path
        for candidate in default_exe_candidates():
            if candidate.is_file():
                return candidate
        return None

    def is_app_running(self) -> bool:
        return bool(self.processes.list_targets())

    def stop_app(self, wait_after_kill: float = 1.0) -> dict[str, Any]:
        killed: list[dict[str, Any]] = []
        for pid, name in self.processes.list_targets():
            result = self.processes.kill(pid)
            result["name"] = name
            killed.append(result)
        time.sleep(max(0.0, wait_after_kill))
        remaining_pairs = self.processes.list_targets()
        if remaining_pairs:
            for pid, name in remaining_pairs:
                result = self.processes.kill(pid)
                result["name"] = name
                killed.append(result)
            time.sleep(0.4)
            remaining_pairs = self.processes.list_targets()
        remaining = [{"pid": pid, "name": name} for pid, name in remaining_pairs]
        return {"stopped": not remaining, "killed": killed, "remaining": remaining}

    def launch_app(self) -> dict[str, Any]:
        exe = self.find_exe()
        if exe is None:
            return {
                "ok": False,
                "error": "找不到 MiniMax Code.exe。可在账户库 config.json 里设置 exe_path。",
                "cmd": None,
            }
        return self.processes.launch([str(exe)])

    def restart_app(self) -> dict[str, Any]:
        stopped = self.stop_app()
        if not stopped.get("stopped"):
            return {
                "restarted": False,
                "stopped": False,
                "killed": stopped.get("killed") or [],
                "remaining": stopped.get("remaining") or [],
                "launched": False,
            }
        launched = self.launch_app()
        return {
            "restarted": True,
            "stopped": True,
            "killed": stopped.get("killed") or [],
            "remaining": [],
            "launched": bool(launched.get("ok")),
            "launch": launched,
        }

    @staticmethod
    def _validate_files(files: dict[str, str]) -> None:
        if not isinstance(files, dict) or not files:
            raise ValueError("登录快照是空的")
        total = 0
        for rel, text in files.items():
            if not isinstance(rel, str) or not isinstance(text, str):
                raise ValueError("登录快照格式无效")
            if not is_managed_rel(rel):
                raise ValueError(f"快照包含不允许的路径: {rel}")
            if len(text) > MAX_FILE_CHARS:
                raise ValueError(f"文件过大: {rel}")
            total += len(text)
        if total > MAX_FILE_CHARS * 4:
            raise ValueError("登录快照过大")
