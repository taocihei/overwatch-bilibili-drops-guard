from __future__ import annotations

import base64
import ctypes
import json
import logging
import math
import os
import re
import tempfile
import threading
from collections.abc import Callable, Iterator
from copy import deepcopy
from ctypes import wintypes
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .bilibili import normalize_room_id


APP_DIR = Path.home() / "AppData" / "Roaming" / "OverwatchBiliDrops"
CONFIG_PATH = APP_DIR / "config.json"
LEGACY_DEFAULT_TASK_IDS = (
    "6ERAcwloghvqrb00,6ERAcwloghvqnk00,6ERAcwloghvql500,"
    "6ERAcwloghvq2v00,6ERAxwloghv0cj00,6ERAcwloghvwuf00,"
    "6ERAcwloghvqks00,6ERAcwloghvqka00,6ERAcwloghvwbs00"
)
DEFAULT_TASK_IDS = ""
DEFAULT_ROOM_ID = "23612045"
MIN_CHECK_INTERVAL = 10
MAX_CHECK_INTERVAL = 600
MAX_WATCH_THREADS = 100
DEFAULT_CHECK_INTERVAL = 10
LEGACY_DEFAULT_CHECK_INTERVAL = 60
CONFIG_VERSION = 3
_DPAPI_KEY = "dpapi"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_CONFIG_IO_LOCK = threading.Lock()


class CookieConfigError(OSError):
    """保存或读取 Windows 用户保护的 Cookie 失败。"""


@dataclass
class AccountProfile:
    name: str = "默认账号"
    cookie: str = ""


@dataclass
class AppConfig:
    cookie: str = ""
    account_name: str = "默认账号"
    accounts: list[AccountProfile] = field(default_factory=list)
    room_id: str = DEFAULT_ROOM_ID
    check_interval: int = DEFAULT_CHECK_INTERVAL
    auto_claim: bool = True
    task_ids: str = DEFAULT_TASK_IDS
    watch_threads: int = 1
    notify_url: str = ""
    active_accounts: list[str] = field(default_factory=list)
    config_version: int = CONFIG_VERSION


def load_config(
    *,
    on_warning: Callable[[str], None] | None = None,
    migrate_legacy: bool = True,
) -> AppConfig:
    path = CONFIG_PATH
    migration_failed = False
    with _CONFIG_IO_LOCK:
        try:
            data = _read_config_file(path)
        except OSError:
            return AppConfig()
        if data is None:
            return AppConfig()
        has_plaintext = _decrypt_config_cookies(data)
        if has_plaintext and migrate_legacy:
            try:
                encrypted = deepcopy(data)
                _encrypt_config_cookies(encrypted)
                _write_config_file(path, encrypted)
            except (OSError, UnicodeError):
                migration_failed = True

    if migration_failed:
        warning = on_warning or logging.getLogger(__name__).warning
        warning("旧版配置中的 Cookie 迁移失败，请检查当前 Windows 用户环境和配置文件的写入权限。")
    if "watch_threads" not in data and "claim_threads" in data:
        data["watch_threads"] = data["claim_threads"]
    if data.get("task_ids") == LEGACY_DEFAULT_TASK_IDS:
        data["task_ids"] = DEFAULT_TASK_IDS
    config_version = _coerce_int(data.get("config_version", 1), CONFIG_VERSION, 1, CONFIG_VERSION)
    if config_version < 2 and data.get("check_interval") == LEGACY_DEFAULT_CHECK_INTERVAL:
        data["check_interval"] = DEFAULT_CHECK_INTERVAL
    if config_version < 3 and data.get("cookie") and not data.get("accounts"):
        data["accounts"] = [{"name": data.get("account_name") or "默认账号", "cookie": data["cookie"]}]
    accounts = data.get("accounts")
    if "active_accounts" not in data and isinstance(accounts, list):
        data["active_accounts"] = [
            str(item.get("name") or "").strip()
            for item in accounts
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
    known_fields = {item.name for item in fields(AppConfig)}
    known_data = {key: value for key, value in data.items() if key in known_fields}
    return sanitize_config(AppConfig(**known_data))


def save_config(config: AppConfig) -> None:
    path = CONFIG_PATH
    encrypted = asdict(sanitize_config(config))
    _encrypt_config_cookies(encrypted)
    with _CONFIG_IO_LOCK:
        existing = _read_config_file(path)
        if existing is not None:
            _decrypt_config_cookies(existing)
        _write_config_file(path, encrypted)


def _read_config_file(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _cookie_fields(data: dict[str, object]) -> Iterator[dict[str, object]]:
    yield data
    accounts = data.get("accounts")
    if isinstance(accounts, list):
        yield from (account for account in accounts if isinstance(account, dict))


def _decrypt_config_cookies(data: dict[str, object]) -> bool:
    has_plaintext = False
    for entry in _cookie_fields(data):
        value = entry.get("cookie")
        if isinstance(value, dict):
            try:
                encrypted = base64.b64decode(value[_DPAPI_KEY], validate=True)
                entry["cookie"] = _dpapi(encrypted, protect=False).decode("utf-8")
            except (KeyError, OSError, TypeError, ValueError):
                raise CookieConfigError("无法解密已保存的 Cookie，请检查配置文件和当前 Windows 用户。") from None
        elif isinstance(value, str) and value:
            has_plaintext = True
    return has_plaintext


def _encrypt_config_cookies(data: dict[str, object]) -> None:
    for entry in _cookie_fields(data):
        value = entry.get("cookie")
        if isinstance(value, str) and value:
            try:
                encrypted = _dpapi(value.encode("utf-8"), protect=True)
            except (OSError, UnicodeError):
                raise CookieConfigError("无法使用当前 Windows 用户加密 Cookie，配置未保存。") from None
            entry["cookie"] = {_DPAPI_KEY: base64.b64encode(encrypted).decode("ascii")}


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(value: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        raise OSError("Windows DPAPI unavailable")

    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = _DataBlob(len(value), buffer)
    result = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    blob_pointer = ctypes.POINTER(_DataBlob)
    if protect:
        operation = crypt32.CryptProtectData
        description_type = wintypes.LPCWSTR
    else:
        operation = crypt32.CryptUnprotectData
        description_type = ctypes.POINTER(wintypes.LPWSTR)
    operation.argtypes = (
        blob_pointer, description_type, blob_pointer, wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, blob_pointer,
    )
    operation.restype = wintypes.BOOL
    local_free = ctypes.WinDLL("kernel32").LocalFree
    local_free.argtypes = (wintypes.HLOCAL,)
    local_free.restype = wintypes.HLOCAL

    try:
        if not operation(ctypes.byref(source), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(result.data, result.size)
    finally:
        if result.data:
            local_free(result.data)


def _write_config_file(path: Path, data: dict[str, object]) -> None:
    config_dir = path.parent
    config_dir.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    # 先完整写入同目录临时文件，再原子替换正式配置。即使程序在保存过程中退出，
    # 旧配置也不会变成半截 JSON；同目录还能保证 os.replace 不跨磁盘失败。
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=config_dir,
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(serialized)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def sanitize_config(config: AppConfig) -> AppConfig:
    room_id = normalize_room_id(str(config.room_id or "")) or DEFAULT_ROOM_ID
    active_cookie = config.cookie if isinstance(config.cookie, str) else ""
    accounts = _sanitize_accounts(config.accounts, active_cookie, str(config.account_name or "默认账号"))
    account_name = str(config.account_name or "").strip() or (accounts[0].name if accounts else "默认账号")
    for account in accounts:
        if account.name == account_name:
            active_cookie = account.cookie
            break
    known_names = {account.name for account in accounts}
    requested_accounts = config.active_accounts if isinstance(config.active_accounts, (list, tuple)) else []
    active_accounts = [
        name for name in requested_accounts
        if isinstance(name, str) and name in known_names
    ]
    return AppConfig(
        cookie=active_cookie,
        account_name=account_name,
        accounts=accounts,
        room_id=room_id,
        check_interval=_coerce_int(config.check_interval, DEFAULT_CHECK_INTERVAL, MIN_CHECK_INTERVAL, MAX_CHECK_INTERVAL),
        auto_claim=_coerce_bool(config.auto_claim, True),
        task_ids=normalize_task_ids(str(config.task_ids or "")),
        watch_threads=_coerce_int(config.watch_threads, 1, 1, MAX_WATCH_THREADS),
        notify_url=str(config.notify_url or "").strip(),
        active_accounts=active_accounts,
        config_version=CONFIG_VERSION,
    )


def parse_task_ids(value: str) -> list[str]:
    return [item for item in re.split(r"[\s,，;；]+", (value or "").strip()) if item]


def normalize_task_ids(value: str) -> str:
    return ",".join(parse_task_ids(value))


def _sanitize_accounts(value: object, fallback_cookie: str, fallback_name: str) -> list[AccountProfile]:
    accounts: list[AccountProfile] = []
    seen: set[str] = set()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, AccountProfile):
                name = item.name
                cookie = item.cookie
            elif isinstance(item, dict):
                name = str(item.get("name") or "")
                cookie = item.get("cookie")
            else:
                continue
            name = name.strip() or f"账号 {len(accounts) + 1}"
            cookie = cookie.strip() if isinstance(cookie, str) else ""
            if not cookie or name in seen:
                continue
            accounts.append(AccountProfile(name=name, cookie=cookie))
            seen.add(name)
    fallback_name = fallback_name.strip() or "默认账号"
    fallback_cookie = fallback_cookie.strip()
    if fallback_cookie and fallback_name not in seen:
        accounts.insert(0, AccountProfile(name=fallback_name, cookie=fallback_cookie))
    return accounts


def _coerce_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = default
    return min(max(number, minimum), maximum)


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return bool(value)
    return default
