"""MiniMax Code 设备码登录，以及账户库里过期令牌的刷新。

设备码登录只生成新快照，不读写当前数据目录。
refresh_grant 只向授权服务换新令牌，由调用方写入账户库。
正在使用的那张刷新令牌不能在这里换，否则会把桌面端踢下线。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

CLIENT_ID = "mcode-public"
SCOPE = "agent.default"
AUDIENCE = "agent-backend"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

_ACCOUNT_ORIGIN = {
    "cn": "https://account.minimax.cn",
    "en": "https://account.minimax.io",
}
_IDENTITY_ORIGIN = {
    "cn": "https://agent.minimax.cn",
    "en": "https://agent.minimax.io",
}
_OPEN_HOSTS = {
    "account.minimax.cn",
    "account.minimax.io",
    "agent.minimax.cn",
    "agent.minimax.io",
    "www.minimaxi.com",
    "www.minimax.com",
    "platform.minimax.cn",
    "platform.minimax.io",
}


class OAuthError(Exception):
    pass


@dataclass
class DeviceLogin:
    region: str
    user_code: str
    verification_url: str
    expires_in: int
    interval_sec: float
    device_code: str = field(repr=False)
    verifier: str = field(repr=False)
    poll_user_code: bool = False


def _md5(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def _encode_uri_component(value: str) -> str:
    return urllib.parse.quote(value, safe="-_.!~*'()")


def _region(region: str) -> str:
    key = (region or "cn").strip().lower()
    if key == "global":
        key = "en"
    if key not in _ACCOUNT_ORIGIN:
        raise OAuthError("只支持中国大陆或 Global 登录")
    return key


def _opener() -> Callable[..., Any]:
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            return None

    return urllib.request.build_opener(_NoRedirect()).open


def _post_form(
    url: str,
    fields: dict[str, str],
    opener: Callable[..., Any],
    *,
    timeout: int = 20,
) -> tuple[int, dict[str, Any], str]:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read(200_000)
            code = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(200_000)
            code = int(exc.code)
        finally:
            exc.close()
    except OAuthError:
        raise
    except Exception as exc:
        raise OAuthError("连不上 MiniMax 授权服务") from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise OAuthError("授权服务返回的不是 JSON") from exc
    if not isinstance(body, dict):
        raise OAuthError("授权服务返回的不是 JSON")
    error = body.get("error")
    error_text = error.strip() if isinstance(error, str) else ""
    return code, body, error_text


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


def _positive(body: dict[str, Any], key: str) -> float | None:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value > 0:
        return float(value)
    return None


def _text(body: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _expiry_seconds(body: dict[str, Any], now_ms: int) -> int:
    expires = _positive(body, "expires_in")
    if expires is not None:
        return max(1, int(expires))
    expired_in = _positive(body, "expired_in")
    if expired_in is None:
        return 0
    if expired_in < 1_000_000_000_000:
        return max(1, int(expired_in))
    remaining = int(expired_in) - now_ms
    return max(0, (remaining + 999) // 1000)


def safe_verification_url(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value.strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or host not in _OPEN_HOSTS:
        return ""
    return value.strip()


def start_device_login(
    region: str,
    *,
    opener: Callable[..., Any] | None = None,
    now_ms: int | None = None,
) -> DeviceLogin:
    key = _region(region)
    verifier, challenge = _pkce()
    code, body, error = _post_form(
        f"{_ACCOUNT_ORIGIN[key]}/oauth2/device/code",
        {
            "client_id": CLIENT_ID,
            "scope": SCOPE,
            "audience": AUDIENCE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        opener or _opener(),
    )
    if code >= 400 or error:
        raise OAuthError(_failure_text(body) or "无法开始登录")
    user_code = _text(body, "user_code")
    device_code = _text(body, "device_code")
    moment = int(time.time() * 1000) if now_ms is None else now_ms
    account_expired = _positive(body, "expired_in")
    poll_user_code = not device_code and bool(user_code) and account_expired is not None
    if poll_user_code:
        device_code = user_code
    verification = _text(body, "verification_uri", "verification_url")
    complete = _text(body, "verification_uri_complete")
    if poll_user_code and not complete:
        complete = verification
    expires = _expiry_seconds(body, moment)
    raw_interval = _positive(body, "interval")
    if poll_user_code and raw_interval is not None:
        interval = raw_interval / 1000
    else:
        interval = raw_interval if raw_interval is not None else 5
    if not device_code or not user_code or not verification or expires <= 0:
        raise OAuthError("授权服务没有返回验证码")
    return DeviceLogin(
        region=key,
        user_code=user_code,
        verification_url=safe_verification_url(complete) or safe_verification_url(verification),
        expires_in=expires,
        interval_sec=max(1.0, float(interval)),
        device_code=device_code,
        verifier=verifier,
        poll_user_code=poll_user_code,
    )


def _failure_text(body: dict[str, Any]) -> str:
    for key in ("error_description", "status_msg", "message", "error"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:80]
    return ""


def _wait(seconds: float, cancelled: Callable[[], bool]) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancelled():
            raise OAuthError("登录已取消")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


def poll_device_login(
    login: DeviceLogin,
    cancelled: Callable[[], bool],
    *,
    opener: Callable[..., Any] | None = None,
    now: Callable[[], float] | None = None,
) -> dict[str, Any]:
    clock = now or time.monotonic
    open_url = opener or _opener()
    deadline = clock() + login.expires_in
    interval = login.interval_sec
    polling = {"user_code": login.user_code} if login.poll_user_code else {"device_code": login.device_code}
    while clock() < deadline:
        if cancelled():
            raise OAuthError("登录已取消")
        code, body, error = _post_form(
            f"{_ACCOUNT_ORIGIN[login.region]}/oauth2/token",
            {
                "grant_type": DEVICE_GRANT,
                **polling,
                "client_id": CLIENT_ID,
                "code_verifier": login.verifier,
            },
            open_url,
        )
        status = _text(body, "status")
        if status == "pending" or error == "authorization_pending":
            _wait(interval, cancelled)
            continue
        if status == "slow_down" or error == "slow_down":
            interval += 5
            _wait(interval, cancelled)
            continue
        if status in {"denied", "access_denied"} or error in {"denied", "access_denied"}:
            raise OAuthError("授权被拒绝")
        if status in {"expired", "expired_token"} or error in {"expired", "expired_token"}:
            raise OAuthError("授权已过期，请重新登录")
        access = _text(body, "access_token")
        refresh = _text(body, "refresh_token")
        if access and refresh and code < 400 and not error:
            expires = _positive(body, "expires_in")
            if expires is None:
                raise OAuthError("授权服务没有返回令牌有效期")
            scopes = _scopes(body.get("scope"))
            return {
                "access_token": access,
                "refresh_token": refresh,
                "expires_in": int(expires),
                "scopes": scopes,
            }
        raise OAuthError(_failure_text(body) or "授权服务没有返回登录令牌")
    raise OAuthError("登录超时，请重新开始")


def refresh_grant(
    region: str,
    refresh_token: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """用桌面端同一张表单换访问令牌。调用方负责把新令牌写进账户库。"""
    key = _region(region)
    if not refresh_token:
        raise OAuthError("没有刷新令牌")
    code, body, error = _post_form(
        f"{_ACCOUNT_ORIGIN[key]}/oauth2/token",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLIENT_ID,
            "scope": SCOPE,
            "audience": AUDIENCE,
        },
        opener or _opener(),
    )
    access = _text(body, "access_token")
    refresh = _text(body, "refresh_token") or refresh_token
    expires = _positive(body, "expires_in")
    description = _failure_text(body)
    if refresh_token and refresh_token in description:
        description = ""
    if error in {"invalid_grant", "invalid_token", "refresh_token_expired"} or (
        code == 401 and not access
    ):
        raise OAuthError("需要重新登录")
    if code >= 400 or error or not access or expires is None:
        raise OAuthError(description or "刷新登录失败")
    token_type = _text(body, "token_type")
    if token_type and token_type.lower() != "bearer":
        raise OAuthError("授权服务返回的令牌类型不对")
    scopes = _scopes(body.get("scope")) if body.get("scope") else [SCOPE]
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": int(expires),
        "scopes": scopes,
    }


def _scopes(value: Any) -> list[str]:
    if isinstance(value, str):
        scopes = [item for item in value.split() if item]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        scopes = list(value)
    else:
        scopes = [SCOPE]
    if SCOPE not in scopes:
        raise OAuthError("授权范围不包含 MiniMax Code")
    return scopes


def _timezone_offset_seconds() -> int:
    if time.localtime().tm_isdst and time.daylight:
        west = time.altzone
    else:
        west = time.timezone
    return -int(west)


def _identity_headers(url: str, request_time_ms: int) -> dict[str, str]:
    parsed = urllib.parse.urlsplit(url)
    signed = _encode_uri_component(f"{parsed.path}?{parsed.query}")
    second = request_time_ms // 1000
    # 与桌面端同一套请求头。签名只放在请求里，不写进日志。
    yy_material = f"{signed}_{_md5(str(request_time_ms))}ooui"
    signature_material = f"{second}I*7Cf%WZ#S&%1RlZJ&C2"
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "MiniMaxCode",
        "yy": _md5(yy_material),
        "x-timestamp": str(second),
        "x-signature": _md5(signature_material),
    }


def fetch_account_identity(
    access_token: str,
    region: str,
    *,
    opener: Callable[..., Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, str]:
    if not access_token:
        raise OAuthError("没有登录令牌")
    key = _region(region)
    moment = int(time.time() * 1000) if now_ms is None else now_ms
    query = urllib.parse.urlencode(
        {
            "device_platform": "mcode",
            "biz_id": "3",
            "app_id": "3001",
            "version_code": "22201",
            "unix": str(moment),
            "timezone_offset": str(_timezone_offset_seconds()),
            "sys_language": "zh" if key == "cn" else "en",
            "lang": "zh" if key == "cn" else "en",
            "device_id": "0",
            "os_name": os.name if os.name != "nt" else "win32",
            "browser_name": "mcode",
            "user_id": "0",
            "client": "mcode",
        }
    )
    url = f"{_IDENTITY_ORIGIN[key]}/v1/api/user/info?{query}"
    request = urllib.request.Request(
        url,
        headers={**_identity_headers(url, moment), "Authorization": "Bearer " + access_token},
        method="GET",
    )
    open_url = opener or _opener()
    try:
        with open_url(request, timeout=8) as response:
            raw = response.read(200_000)
            code = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise OAuthError("登录令牌未被账户服务接受") from exc
        raise OAuthError("没有取到用户名") from exc
    except OAuthError:
        raise
    except Exception as exc:
        raise OAuthError("没有取到用户名") from exc
    if code >= 400:
        raise OAuthError("没有取到用户名")
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise OAuthError("没有取到用户名") from exc
    if not isinstance(body, dict):
        raise OAuthError("没有取到用户名")
    status = body.get("statusInfo") if isinstance(body.get("statusInfo"), dict) else {}
    if status.get("code") not in (None, 0):
        raise OAuthError("没有取到用户名")
    base = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
    if base.get("status_code") not in (None, 0):
        raise OAuthError("没有取到用户名")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    user = data.get("userInfo") or data.get("user_info") or body.get("userInfo") or body.get("user_info")
    if not isinstance(user, dict):
        user = {}
    real_user_id = _text(user, "realUserID", "real_user_id")
    if not real_user_id:
        raise OAuthError("没有取到用户 ID")
    return {
        "real_user_id": real_user_id,
        "user_name": _text(user, "name", "userName", "user_name"),
        "user_email": _text(user, "email", "userMail", "user_email"),
    }


def auth_account_id(data_dir: Path | str) -> str:
    """与桌面端 FileStore 的账户键一致：数据目录 auth 路径加客户端 ID。"""
    auth_home = str(Path(data_dir).expanduser().resolve() / "auth")
    digest = hashlib.sha256(auth_home.encode("utf-8") + b"\0" + CLIENT_ID.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def snapshot_files(
    data_dir: Path | str,
    region: str,
    grant: dict[str, Any],
    identity: dict[str, str] | None = None,
    *,
    now_ms: int | None = None,
) -> dict[str, str]:
    key = _region(region)
    moment = int(time.time() * 1000) if now_ms is None else now_ms
    expires_at = moment + int(grant["expires_in"]) * 1000
    scopes = list(grant.get("scopes") or [SCOPE])
    if SCOPE not in scopes:
        raise OAuthError("授权范围不包含 MiniMax Code")
    credential = {
        "schemaVersion": 1,
        "accessToken": grant["access_token"],
        "refreshToken": grant["refresh_token"],
        "tokenType": "Bearer",
        "clientId": CLIENT_ID,
        "scopes": scopes,
        "audience": AUDIENCE,
        "expiresAtMs": expires_at,
        "generation": 1,
        "loginEpoch": str(uuid.uuid4()),
    }
    record_key = f"com.minimax.mcode.oauth.prod.{key}\u0000{auth_account_id(data_dir)}"
    auth = {"schemaVersion": 1, "records": {record_key: credential}}
    state = {
        "schemaVersion": 2,
        "status": "authenticated",
        "storeKind": "file",
        "clientId": CLIENT_ID,
        "scopes": scopes,
        "audience": AUDIENCE,
        "buildEnv": "prod",
        "region": key,
        "generation": 1,
        "expiresAtMs": expires_at,
    }
    runtime_auth: dict[str, str] = {"accessToken": str(grant["access_token"])}
    if identity:
        if identity.get("real_user_id"):
            runtime_auth["realUserID"] = identity["real_user_id"]
        if identity.get("user_name"):
            runtime_auth["userName"] = identity["user_name"]
        if identity.get("user_email"):
            runtime_auth["userEmail"] = identity["user_email"]
    runtime = {"version": 1, "updatedAtMs": moment, "auth": runtime_auth}
    prefix = f"auth/prod/{key}/{CLIENT_ID}"

    def dump(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=True, indent=2) + "\n"

    return {
        f"{prefix}/auth.json": dump(auth),
        f"{prefix}/auth-state.json": dump(state),
        "local-runtime.auth.json": dump(runtime),
    }


def open_private_browser(url: str) -> str:
    target = safe_verification_url(url)
    if not target:
        raise OAuthError("授权链接不可用，请看窗口里的验证码")
    local = os.environ.get("LOCALAPPDATA", "")
    program = os.environ.get("ProgramFiles", "")
    program86 = os.environ.get("ProgramFiles(x86)", "")
    candidates = [
        ("Chrome", [Path(local) / "Google/Chrome/Application/chrome.exe", Path(program) / "Google/Chrome/Application/chrome.exe"], ["--incognito"]),
        ("Edge", [Path(program) / "Microsoft/Edge/Application/msedge.exe", Path(program86) / "Microsoft/Edge/Application/msedge.exe"], ["--inprivate"]),
        ("Firefox", [Path(program) / "Mozilla Firefox/firefox.exe", Path(program86) / "Mozilla Firefox/firefox.exe"], ["-private-window"]),
    ]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    for name, paths, args in candidates:
        for path in paths:
            if not path.is_file():
                continue
            subprocess.Popen(
                [str(path), *args, target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            return name
    raise OAuthError("没有找到 Chrome、Edge 或 Firefox，请手动打开授权链接")
