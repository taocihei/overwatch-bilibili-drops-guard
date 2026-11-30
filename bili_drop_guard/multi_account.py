from __future__ import annotations

import hashlib
import threading
import time
from typing import Callable

from .bilibili import parse_cookie_header
from .config import AppConfig, parse_task_ids
from .watcher import LiveWatcher, WatchOptions, WatchWorkerStatus


LogSink = Callable[[str], None]
DuplicateAccountSink = Callable[[str, str], None]
ACCOUNT_START_STAGGER_SECONDS = 2.0
STOP_WAIT_TIMEOUT_SECONDS = 2.0


def _account_identity(cookie: str) -> str:
    """Return a privacy-safe identity used to collapse aliases of one Bilibili account."""

    normalized_cookie = str(cookie or "").strip()
    try:
        parsed = parse_cookie_header(normalized_cookie)
    except Exception:
        parsed = {}
    user_id = str(parsed.get("DedeUserID") or "").strip()
    if user_id:
        return f"uid:{user_id}"
    auth_material = "\x1f".join(
        str(parsed.get(key) or "").strip()
        for key in ("SESSDATA", "bili_jct")
    )
    if auth_material.strip("\x1f"):
        return "auth:" + hashlib.sha256(auth_material.encode("utf-8")).hexdigest()
    return "cookie:" + hashlib.sha256(normalized_cookie.encode("utf-8")).hexdigest()


def build_account_options(
    config: AppConfig,
    on_duplicate: DuplicateAccountSink | None = None,
) -> list[tuple[str, WatchOptions]]:
    """把配置展开成「每个勾选账号一组 WatchOptions」。active_accounts 为空表示未选择。"""
    active = set(config.active_accounts or [])
    if not active:
        return []
    pairs: list[tuple[str, WatchOptions]] = []
    identity_names: dict[str, str] = {}
    for account in config.accounts:
        if account.name not in active:
            continue
        if not account.cookie:
            continue
        identity = _account_identity(account.cookie)
        kept_name = identity_names.get(identity)
        if kept_name is not None:
            if on_duplicate is not None:
                on_duplicate(account.name, kept_name)
            continue
        identity_names[identity] = account.name
        options = WatchOptions(
            cookie=account.cookie,
            room_id=config.room_id,
            check_interval=config.check_interval,
            auto_claim=config.auto_claim,
            task_ids=parse_task_ids(config.task_ids),
            watch_threads=config.watch_threads,
        )
        pairs.append((account.name, options))
    return pairs


def find_duplicate_active_accounts(config: AppConfig) -> list[tuple[str, str]]:
    """Return ``(duplicate_name, kept_name)`` without exposing account credentials."""

    duplicates: list[tuple[str, str]] = []
    build_account_options(config, lambda duplicate, kept: duplicates.append((duplicate, kept)))
    return duplicates


class MultiAccountWatcher:
    """协调多个账号的并行观看会话。复刻 LiveWatcher 的公开接口供 GUI 直接替换。"""

    def __init__(
        self,
        account_options: list[tuple[str, WatchOptions]],
        log: LogSink,
        *,
        watcher_factory: Callable[..., object] = LiveWatcher,
        stagger_seconds: float = ACCOUNT_START_STAGGER_SECONDS,
    ) -> None:
        self._log = log
        self._stagger_seconds = stagger_seconds
        self._watcher_factory = watcher_factory
        self._stop = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._claim_lock = threading.Lock()
        self._start_thread: threading.Thread | None = None
        self._claim_thread: threading.Thread | None = None
        self._children: list[tuple[str, object]] = []
        self._target_route_count = 0
        identity_names: dict[str, str] = {}
        for name, options in account_options:
            identity = _account_identity(options.cookie)
            kept_name = identity_names.get(identity)
            if kept_name is not None:
                self._log(f"检测到同一 B 站账号：{name} 已与 {kept_name} 合并，本次只启动一组")
                continue
            identity_names[identity] = name
            child = watcher_factory(options, self._make_child_log(name))
            self._children.append((name, child))
            try:
                self._target_route_count += max(1, int(options.watch_threads or 1))
            except (TypeError, ValueError):
                self._target_route_count += 1

    def _make_child_log(self, name: str) -> LogSink:
        return lambda message, _name=name: self._log(f"[{_name}] {message}")

    def start(self) -> None:
        with self._lifecycle_lock:
            if self.running or (self._start_thread is not None and self._start_thread.is_alive()):
                self._log("已经在运行中")
                return
            self._stop.clear()
            self._start_thread = threading.Thread(target=self._staggered_start, daemon=True)
            self._start_thread.start()

    def _staggered_start(self) -> None:
        for index, (name, child) in enumerate(self._children):
            if index > 0 and self._stagger_seconds > 0:
                self._stop.wait(self._stagger_seconds)
            # 「检查是否已停止」和「启动子账号」必须原子完成：否则 stop() 可能恰好插在
            # 两者之间，而 LiveWatcher.start() 会清掉它自己的停止标志，导致这一路计时
            # 永远停不下来（线程泄漏、持续打 B 站接口）。用 _lifecycle_lock 串起来，
            # 并保证只在锁外做错峰等待，避免长时间持锁。
            with self._lifecycle_lock:
                if self._stop.is_set():
                    return
                child.start()

    def _await_start_for_test(self) -> None:
        if self._start_thread is not None:
            self._start_thread.join(timeout=5)

    def stop(self) -> bool:
        # 持锁设置停止标志并停掉所有子账号，与 _staggered_start 的「检查+启动」互斥，
        # 确保停止后不会再有账号被启动，已启动的也都会被停掉。
        with self._lifecycle_lock:
            self._stop.set()
            for _name, child in self._children:
                child.stop()
        # 所有 child 已同时收到停止信号，再共享一个总等待预算回收线程，避免账号数越多
        # 停止越慢，也避免快速重启时遗留上一轮连接。
        deadline = time.monotonic() + STOP_WAIT_TIMEOUT_SECONDS
        stopped = True
        for _name, child in self._children:
            waiter = getattr(child, "wait_for_stop", None)
            if not callable(waiter):
                continue
            remaining = max(0.0, deadline - time.monotonic())
            try:
                result = waiter(timeout=remaining)
            except TypeError:
                result = waiter(remaining)
            if result is False:
                stopped = False
        current = threading.current_thread()
        for thread in (self._start_thread, self._claim_thread):
            if thread is not None:
                if thread is not current:
                    thread.join(timeout=max(0.0, deadline - time.monotonic()))
                stopped = not thread.is_alive() and stopped
        self._log("已请求停止全部账号" if stopped else "已请求停止全部账号，正在等待未结束的网络请求退出")
        return stopped

    @property
    def running(self) -> bool:
        starting = self._start_thread is not None and self._start_thread.is_alive()
        return starting or any(getattr(child, "running", False) for _name, child in self._children)

    @property
    def claiming(self) -> bool:
        return bool(self._claim_thread and self._claim_thread.is_alive()) or any(
            getattr(child, "claiming", False) for _, child in self._children
        )

    def get_watch_status_snapshot(self) -> tuple[list[WatchWorkerStatus], str]:
        rows: list[WatchWorkerStatus] = []
        normal_routes = 0
        reconnect_routes = 0
        failed_routes = 0
        waiting_routes = 0
        total_routes = 0
        next_intervals: list[int] = []
        server_rates: list[float] = []
        for _account_index, (name, child) in enumerate(self._children, start=1):
            child_rows: list[WatchWorkerStatus] = []
            getter = getattr(child, "get_watch_status_snapshot", None)
            if callable(getter):
                try:
                    snapshot = getter()
                    if isinstance(snapshot, tuple) and len(snapshot) == 2:
                        candidate_rows, _child_summary = snapshot
                        if isinstance(candidate_rows, list):
                            child_rows = [row for row in candidate_rows if isinstance(row, WatchWorkerStatus)]
                except Exception:
                    # 单账号状态读取异常不应拖垮整体状态展示
                    child_rows = []
            rate_getter = getattr(child, "get_server_credit_rate", None)
            if callable(rate_getter):
                try:
                    rate = rate_getter()
                    if rate is not None:
                        server_rates.append(max(0.0, float(rate)))
                except (TypeError, ValueError):
                    pass
            if not child_rows:
                child_rows = [WatchWorkerStatus(worker_id=1, state="启动中", interval=None, message=name)]
            for child_row in child_rows:
                total_routes += 1
                if child_row.state == "正常":
                    normal_routes += 1
                elif child_row.state == "重连中":
                    reconnect_routes += 1
                elif "失败" in child_row.state or "异常" in child_row.state:
                    failed_routes += 1
                elif "等待" in child_row.state:
                    waiting_routes += 1
                if child_row.interval is not None:
                    next_intervals.append(child_row.interval)
                message_parts = [name]
                if child_row.message:
                    message_parts.append(child_row.message)
                rows.append(WatchWorkerStatus(
                    worker_id=total_routes,
                    state=child_row.state,
                    interval=child_row.interval,
                    message="：".join(message_parts),
                ))
        target_routes = self._target_route_count or total_routes
        summary = f"多账号并行：{len(self._children)} 个账号，观看连接：{normal_routes}/{total_routes} 心跳已接受"
        if reconnect_routes:
            summary += f"，{reconnect_routes} 路重连中"
        if failed_routes:
            summary += f"，{failed_routes} 路稍后重试"
        if waiting_routes:
            summary += f"，{waiting_routes} 路等待开播"
        if next_intervals:
            summary += f"，下一次约 {min(next_intervals)} 秒后"
        if server_rates:
            if len(server_rates) == 1 or max(server_rates) - min(server_rates) < 0.05:
                summary += f"，设置 {target_routes} 路 / B 站实绩约 {sum(server_rates) / len(server_rates):.1f}x"
            else:
                summary += f"，每账号 {target_routes} 路 / 各账号实绩约 {min(server_rates):.1f}x-{max(server_rates):.1f}x"
        else:
            summary += f"，每账号 {target_routes} 路 / 等待 B 站实绩样本"
        return rows, summary

    def get_local_watch_estimate_minutes(self) -> float:
        estimates: list[float] = []
        for _name, child in self._children:
            getter = getattr(child, "get_local_watch_estimate_minutes", None)
            if not callable(getter):
                continue
            try:
                estimates.append(max(0.0, float(getter())))
            except (TypeError, ValueError):
                continue
        return max(estimates, default=0.0)

    @property
    def task_monitor_degraded(self) -> bool:
        """Whether any account needs manual task/reward handling.

        This flag deliberately does not affect ``running``: every child keeps
        its watch sessions alive even when Bilibili changes the task page.
        """

        return any(bool(getattr(child, "task_monitor_degraded", False)) for _name, child in self._children)

    def get_server_credit_rate(self) -> float | None:
        """返回各账号 totalv2 实绩倍率之和，供主界面展示整体有效速度。"""

        rates: list[float] = []
        for _name, child in self._children:
            getter = getattr(child, "get_server_credit_rate", None)
            if not callable(getter):
                continue
            try:
                rate = getter()
                if rate is not None:
                    rates.append(max(0.0, float(rate)))
            except (TypeError, ValueError):
                continue
        return sum(rates) if rates else None

    def claim_completed_tasks(self) -> None:
        with self._claim_lock:
            if self._claim_thread is not None and self._claim_thread.is_alive():
                self._log("领取线程正在运行中")
                return
            self._claim_thread = threading.Thread(target=self._staggered_claim, daemon=True)
            self._claim_thread.start()

    def set_auto_claim(self, enabled: bool) -> None:
        """把运行时开关立即同步给每个账号。"""

        for name, child in self._children:
            fn = getattr(child, "set_auto_claim", None)
            if not callable(fn):
                continue
            try:
                fn(bool(enabled))
            except Exception as exc:
                self._log(f"[{name}] 更新自动领取失败：{exc}")

    def _staggered_claim(self) -> None:
        for index, (name, child) in enumerate(self._children):
            if self._stop.is_set():
                return
            if index > 0 and self._stagger_seconds > 0:
                self._stop.wait(self._stagger_seconds)
                if self._stop.is_set():
                    return
            with self._lifecycle_lock:
                if self._stop.is_set():
                    return
                self._delegate_to_child(child, name, "claim_completed_tasks", "领取触发")

    def _await_claim_for_test(self) -> None:
        if self._claim_thread is not None:
            self._claim_thread.join(timeout=5)

    def refresh_progress_once(self) -> None:
        for name, child in self._children:
            self._delegate_to_child(child, name, "refresh_progress_once", "刷新进度")

    def rediscover_tasks_once(self) -> None:
        for name, child in self._children:
            self._delegate_to_child(child, name, "rediscover_tasks_once", "重新识别任务")

    def _delegate_to_child(self, child: object, name: str, method: str, action: str) -> None:
        """对单个子账号调用某方法；单账号失败只记日志、不影响其他账号。"""
        fn = getattr(child, method, None)
        if not callable(fn):
            return
        try:
            fn()
        except Exception as exc:
            self._log(f"[{name}] {action}失败：{exc}")
