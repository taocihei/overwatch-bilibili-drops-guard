#!/usr/bin/env python
"""无头 CLI 入口：不启动 Tk 界面，直接驱动挂宝核心。

界面里「开始挂宝」做的事本质只有三步：
    读配置 -> build_account_options() -> MultiAccountWatcher.start()
这里原样复用这条链路，日志改成写 stdout / 文件，因此不需要任何可交互桌面。

既可以用 python.exe 跑（有控制台），也可以用 pythonw.exe 跑（无控制台），
后者适合注册成计划任务在后台常驻。
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from bili_drop_guard import __version__
from bili_drop_guard import config as config_module
from bili_drop_guard.bilibili import normalize_room_id, parse_cookie_header
from bili_drop_guard.config import load_config, sanitize_config
from bili_drop_guard.multi_account import MultiAccountWatcher, build_account_options

DEFAULT_STATUS_EVERY = 60.0


def _ensure_console() -> None:
    """pythonw.exe 下 sys.stdout/stderr 是 None，替换成 devnull，避免 print 抛异常。"""

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout


def _build_log(log_file: str | None):
    lock = threading.Lock()
    handle = open(log_file, "a", encoding="utf-8") if log_file else None

    def sink(message: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}"
        with lock:
            print(line, flush=True)
            if handle is not None:
                handle.write(line + "\n")
                handle.flush()

    sink.close = lambda: handle.close() if handle is not None else None  # type: ignore[attr-defined]
    return sink


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="drops-guard",
        description="守望先锋 B 站直播挂宝的无头 CLI 入口（复用 GUI 相同的核心链路）",
    )
    parser.add_argument("--config", help="config.json 路径，默认 %%APPDATA%%\\OverwatchBiliDrops\\config.json")
    parser.add_argument("--room", help="直播间号或直播间链接，覆盖配置")
    parser.add_argument("--threads", type=int, help="每个账号的观看线程数，覆盖配置")
    parser.add_argument("--interval", type=int, help="任务检查间隔（秒），覆盖配置")
    parser.add_argument("--account", action="append", metavar="NAME", help="只挂指定账号，可重复")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--auto-claim", dest="auto_claim", action="store_true", help="任务完成后自动领奖")
    group.add_argument("--no-auto-claim", dest="auto_claim", action="store_false", help="关闭自动领奖")
    parser.set_defaults(auto_claim=None)
    parser.add_argument("--duration", type=float, help="运行指定秒数后自动停止（调试用）")
    parser.add_argument("--status-every", type=float, default=DEFAULT_STATUS_EVERY, help="状态播报间隔（秒）")
    parser.add_argument("--log-file", help="同时把日志追加写入该文件")
    parser.add_argument("--check", action="store_true", help="只校验配置并打印将要执行的任务，不联网")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


def _apply_overrides(config, args: argparse.Namespace):
    if args.room:
        normalized = normalize_room_id(args.room)
        if not normalized:
            raise SystemExit("直播间号无效：请填写数字房间号或 B 站直播间链接")
        config.room_id = normalized
    if args.threads is not None:
        config.watch_threads = args.threads
    if args.interval is not None:
        config.check_interval = args.interval
    if args.auto_claim is not None:
        config.auto_claim = args.auto_claim
    if args.account:
        wanted = {name.strip() for name in args.account if name.strip()}
        unknown = wanted - {profile.name for profile in config.accounts}
        if unknown:
            raise SystemExit("配置里没有这些账号：" + "、".join(sorted(unknown)))
        config.active_accounts = [name for name in config.active_accounts if name in wanted] or [
            profile.name for profile in config.accounts if profile.name in wanted
        ]
    return sanitize_config(config)


def _describe(config, pairs) -> str:
    lines = [
        f"直播间：{config.room_id}",
        f"账号：{len(pairs)} 个（{'、'.join(name for name, _ in pairs)}）",
        f"每账号线程：{config.watch_threads}",
        f"任务检查间隔：{config.check_interval} 秒",
        f"自动领奖：{'开启' if config.auto_claim else '关闭'}",
    ]
    for name, options in pairs:
        parsed = parse_cookie_header(options.cookie)
        uid = parsed.get("DedeUserID") or "-"
        csrf = "有" if parsed.get("bili_jct") else "无（领奖可能失败）"
        lines.append(f"  - {name}: uid={uid}, bili_jct={csrf}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _ensure_console()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    log = _build_log(args.log_file)

    if args.config:
        config_module.CONFIG_PATH = Path(args.config)
    config = _apply_overrides(load_config(), args)

    duplicates: list[str] = []
    pairs = build_account_options(
        config,
        lambda duplicate, kept: duplicates.append(f"{duplicate} 与 {kept} 是同一 B 站账号，已合并"),
    )
    for message in duplicates:
        log(message)
    if not pairs:
        message = "没有可用账号：请在配置文件里保存 Cookie 并勾选账号（active_accounts）"
        log(message)
        print(message, file=sys.stderr)
        log.close()
        return 2

    log(f"drops-guard {__version__} 配置：{config_module.CONFIG_PATH}")
    log(_describe(config, pairs))
    if args.check:
        log("--check 通过：配置可以用于无头挂宝")
        log.close()
        return 0

    watcher = MultiAccountWatcher(pairs, log)
    log(f"启动无头挂宝：{len(pairs)} 个账号，每账号 {config.watch_threads} 路，房间 {config.room_id}")
    watcher.start()

    deadline = time.monotonic() + args.duration if args.duration else None
    next_status = time.monotonic() + max(5.0, args.status_every)
    exit_code = 0
    try:
        while True:
            time.sleep(0.5)
            now = time.monotonic()
            if now >= next_status:
                next_status = now + max(5.0, args.status_every)
                try:
                    _rows, summary = watcher.get_watch_status_snapshot()
                except Exception as exc:  # 状态读取失败不应终止挂宝
                    summary = f"状态读取失败：{exc}"
                log(summary)
            if deadline is not None and now >= deadline:
                log(f"已运行 {args.duration:.0f} 秒，按计划停止")
                break
            if not watcher.running:
                log("挂宝线程已全部结束")
                exit_code = 1
                break
    except KeyboardInterrupt:
        log("收到中断，正在停止…")
    finally:
        try:
            stopped = watcher.stop()
        except Exception as exc:
            log(f"停止失败：{exc}")
            stopped = False
        if not stopped:
            log("仍有网络请求未退出，进程将直接结束")
        log.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
