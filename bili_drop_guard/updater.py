"""GitHub stable releases and in-place updates of the Windows portable EXE."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable
from urllib.parse import urljoin, urlsplit

import requests

from . import __version__
from .config import APP_DIR

REPO = "taocihei/overwatch-bilibili-drops-guard"
RELEASES = f"https://github.com/{REPO}/releases"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
CACHE = APP_DIR / "updates"
LAST_ERROR = APP_DIR / "update-error.txt"
VERSION = r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})"
MAX_SIZE = 256 * 1024 * 1024
READY_EVENT = "OVERWATCH_UPDATE_READY"


def startup_event() -> str:
    value = os.environ.get(READY_EVENT, "")
    return value if re.fullmatch(r"Local\\OverwatchBiliDrops-Ready-[0-9a-f]{32}", value) else ""


def confirm_startup() -> None:
    name = startup_event()
    if not name or sys.platform != "win32":
        return
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
    if handle:
        try:
            if kernel.SetEvent(handle):
                os.environ.pop(READY_EVENT, None)
        finally:
            kernel.CloseHandle(handle)


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    size: int
    sha256: str


def version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def parse_release(data: dict, current: str) -> Release | None:
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name", "")
    if not isinstance(tag, str) or not re.fullmatch("v" + VERSION, tag):
        raise ValueError("发布版本号无法识别。")
    version = tag[1:]
    if version_key(version) <= version_key(current):
        return None
    name = f"OverwatchBiliDrops-{tag}.exe"
    url = f"{RELEASES}/download/{tag}/{name}"
    for asset in data.get("assets", []):
        if asset.get("name") != name or asset.get("browser_download_url") != url:
            continue
        digest, size = asset.get("digest"), asset.get("size")
        if (isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                and type(size) is int and 0 < size <= MAX_SIZE):
            return Release(version, url, size, digest[7:])
    raise ValueError(f"{tag} 缺少可校验的 Windows 安装包。")


def latest_release(current: str = __version__) -> Release | None:
    with requests.get(LATEST, headers={"Accept": "application/vnd.github+json"},
                      timeout=(6, 15), allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"GitHub 返回 HTTP {response.status_code}，请稍后重试。")
        return parse_release(response.json(), current)


def _asset_response(url: str) -> requests.Response:
    # Release assets are redirected to a short-lived signed GitHub CDN URL.
    for _ in range(5):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc not in
                {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}):
            raise ValueError("下载地址不属于 GitHub 发布服务。")
        response = requests.get(url, stream=True, allow_redirects=False, timeout=(8, 30))
        if response.status_code == 200:
            return response
        location = response.headers.get("Location") if response.is_redirect else None
        response.close()
        if not location:
            raise ValueError(f"下载失败，GitHub 返回 HTTP {response.status_code}。")
        url = urljoin(url, location)
    raise ValueError("下载重定向次数过多。")


def download(release: Release, report: Callable[[int], None], cancel: Event,
             cache: Path = CACHE) -> Path:
    if cancel.is_set():
        raise InterruptedError("下载已取消。")
    cache.mkdir(parents=True, exist_ok=True)
    final = cache / f"OverwatchBiliDrops-v{release.version}-{release.sha256}.exe"
    if final.is_file() and final.stat().st_size == release.size:
        with final.open("rb") as existing:
            if hashlib.file_digest(existing, "sha256").hexdigest() == release.sha256:
                if cancel.is_set():
                    raise InterruptedError("下载已取消。")
                return final
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache, prefix="download-", suffix=".part", delete=False) as out:
            temporary = Path(out.name)
            digest = hashlib.sha256()
            received, previous = 0, -1
            with _asset_response(release.url) as response:
                for chunk in response.iter_content(256 * 1024):
                    if cancel.is_set():
                        raise InterruptedError("下载已取消。")
                    received += len(chunk)
                    if received > release.size:
                        raise ValueError("更新包大小与发布记录不符。")
                    out.write(chunk)
                    digest.update(chunk)
                    progress = received * 100 // release.size
                    if progress != previous:
                        report(progress)
                        previous = progress
            if received != release.size or digest.hexdigest() != release.sha256:
                raise ValueError("更新包未通过 SHA-256 校验，请重新检查更新。")
        if cancel.is_set():
            raise InterruptedError("下载已取消。")
        os.replace(temporary, final)
        return final
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def prune_cache(current: str = __version__, cache: Path = CACHE) -> None:
    if not cache.is_dir():
        return
    for path in cache.iterdir():
        match = re.fullmatch(rf"OverwatchBiliDrops-v({VERSION})-[0-9a-f]{{64}}\.exe", path.name)
        try:
            if match and version_key(match[1]) <= version_key(current):
                path.unlink()
            elif re.fullmatch(r"download-[\w-]+\.part", path.name) and time.time() - path.stat().st_mtime > 172800:
                path.unlink()
        except OSError:
            pass


def prepare_install(target: Path, package: Path, release: Release, cancel: Event) -> Path:
    """Wait for the helper to validate both files before allowing the GUI to exit."""
    if cancel.is_set():
        raise InterruptedError("更新已取消。")
    target = target.resolve(strict=True)
    package = package.resolve(strict=True)
    stage = Path(tempfile.mkdtemp(prefix=".overwatch-update-", dir=target.parent))
    script = stage / "install-update.ps1"
    helper = None
    try:
        resources = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
        shutil.copyfile(resources / "assets" / script.name, script)
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        helper = subprocess.Popen(
            [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
             "-File", str(script), str(target), str(package), release.sha256, __version__,
             release.version, str(os.getpid()), str(LAST_ERROR)],
            cwd=target.parent, creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
        )
        deadline = time.monotonic() + 45
        while not cancel.wait(.1) and time.monotonic() < deadline:
            if helper.poll() is not None:
                break
            if (stage / "ready").is_file():
                return stage
        if cancel.is_set():
            raise InterruptedError("更新已取消。")
        detail = stage / "prepare-error.txt"
        if detail.is_file():
            raise OSError("无法准备更新：" + detail.read_text(encoding="utf-8-sig")[:350])
        raise OSError("更新助手未能启动，请检查程序目录的写入权限及 PowerShell 运行权限。")
    except Exception:
        if helper is not None and helper.poll() is None:
            try:
                (stage / "cancel").touch()
                helper.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    helper.terminate()
                    helper.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if helper is None or helper.poll() is not None:
            shutil.rmtree(stage, ignore_errors=True)
        raise
