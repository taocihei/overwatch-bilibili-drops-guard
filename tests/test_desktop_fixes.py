from __future__ import annotations

import ctypes
import json
import tempfile
import threading
import time
import unittest
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from bili_drop_guard import gui
from bili_drop_guard.sponsor import SponsorClient, SponsorOrder, SponsorUnavailable
from tests.test_gui_v040 import _shared_hidden_root


class DesktopInteractionTest(unittest.TestCase):
    def setUp(self):
        _shared_hidden_root()  # Keep Tcl loaded across App instances on Python 3.14/Windows.
        self.app = gui.App(preview_mode=True)
        self.app.update()

    def tearDown(self):
        self.app.watcher = None
        self.app.destroy()

    def test_detail_has_native_rounded_corners_and_no_visible_scrollbar(self):
        self.app.deiconify()
        dialog = self.app.watch_status_card.show_detail_window()
        self.app.update()
        text = self.app.watch_status_card._detail_text
        self.assertFalse(any(isinstance(child, gui.ttk.Scrollbar) and child.winfo_ismapped()
                             for child in text.master.winfo_children()))
        if gui.sys.platform == "win32":
            u, g = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            u.GetAncestor.restype = wintypes.HWND
            u.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
            g.CreateRectRgn.restype = wintypes.HRGN
            g.PtInRegion.argtypes = [wintypes.HRGN, ctypes.c_int, ctypes.c_int]
            g.DeleteObject.argtypes = [wintypes.HANDLE]
            region = g.CreateRectRgn(0, 0, 0, 0)
            try:
                self.assertNotEqual(u.GetWindowRgn(u.GetAncestor(dialog.winfo_id(), 2), region), 0)
                self.assertFalse(g.PtInRegion(region, 0, 0))
                self.assertTrue(g.PtInRegion(region, 20, 20))
            finally:
                g.DeleteObject(region)

    def test_unchanged_routes_reuse_widgets_and_preserve_detail_scroll(self):
        card = self.app.watch_status_card
        rows = [gui.WatchWorkerStatus(i, "正常", 30, "测试") for i in range(1, 101)]
        card.update_snapshot(rows, "100 routes")
        card.show_detail_window()
        self.app.update_idletasks()  # Lay out the sample without polling a live watcher.
        card._detail_text.yview_moveto(0.6)
        before_scroll = card._detail_text.yview()
        before_widgets = card._status_grid.winfo_children()
        card.update_snapshot(rows, "100 routes")
        self.assertEqual(card._status_grid.winfo_children(), before_widgets)
        self.assertEqual(card._detail_text.yview(), before_scroll)

    def test_draft_does_not_highlight_saved_account_and_management_is_explicit(self):
        app = self.app
        app.config_data.accounts = [gui.AccountProfile("主号", "SESSDATA=fixture")]
        app._load_account_editor("主号")
        app._begin_new_account()
        rows = app._account_check_frame.winfo_children()
        self.assertFalse(any(getattr(row, "is_current_account", False) for row in rows))
        buttons = [child for row in rows for child in row.inner.winfo_children()
                   if isinstance(child, gui.LabelButton) and child.text == "管理"]
        self.assertEqual(len(buttons), 1)
        buttons[0].command()
        self.assertEqual(app.editing_account_name, "主号")
        self.assertTrue(app._account_editor_is_open())

    def test_repeated_validation_clicks_launch_one_request(self):
        self.app.cookie_text.insert("1.0", "SESSDATA=x; bili_jct=y; DedeUserID=1")
        with patch.object(gui.threading, "Thread") as thread:
            self.app._validate_cookie_text()
            self.app._validate_cookie_text()
        self.assertEqual(thread.call_count, 1)
        self.assertEqual(self.app.cookie_validate_button.text, "验证中…")

    def test_cookie_result_for_previous_editor_is_ignored(self):
        app = self.app
        cookie = "SESSDATA=x; bili_jct=y; DedeUserID=1"
        app.config_data.accounts = [gui.AccountProfile("A", cookie), gui.AccountProfile("B", cookie)]
        app._load_account_editor("A")
        with patch.object(gui.threading, "Thread"):
            app._validate_cookie_text()
        generation = app._cookie_validation_generation
        app._load_account_editor("B")
        app._apply_cookie_validation_result({"generation": generation, "logged_in": True, "uname": "A"})
        self.assertNotEqual(app.cookie_validation_var.get(), "B站已登录")

    def test_cookie_network_wait_keeps_gui_event_loop_alive(self):
        app = self.app
        app.cookie_text.insert("1.0", "SESSDATA=x; bili_jct=y; DedeUserID=1")
        release = threading.Event()
        finished = threading.Event()
        ticks = []
        def check_login():
            release.wait(2)
            finished.set()
            return MagicMock(logged_in=True, uname="fixture", mid=1, message="ok")
        with patch.object(gui, "BilibiliClient") as client:
            client.return_value.check_login.side_effect = check_login
            app.after(40, lambda: (ticks.append(not finished.is_set()), release.set(), app.quit()))
            app._validate_cookie_text()
            app.mainloop()
            self.assertTrue(finished.wait(1))
        self.assertEqual(ticks, [True])

    def test_stop_does_not_wait_on_gui_thread(self):
        main_thread = threading.get_ident()
        finished = threading.Event()
        def stop():
            self.assertNotEqual(threading.get_ident(), main_thread)
            finished.set()
            return True
        self.app.watcher = MagicMock()
        self.app.watcher.stop.side_effect = stop
        self.app._stop()
        self.assertTrue(finished.wait(1))


class SponsorRecoveryTest(unittest.TestCase):
    def test_slow_cache_write_does_not_hold_ui_cache_lock(self):
        app = object.__new__(gui.App)
        app._sponsor_order_cache = {}
        app._sponsor_cache_lock = threading.RLock()
        entered, release = threading.Event(), threading.Event()
        def slow_replace(*_args):
            entered.set()
            release.wait(2)
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(gui, "SPONSOR_ORDER_CACHE_PATH", Path(temp) / "orders.json"), \
                patch.object(gui.os, "replace", side_effect=slow_replace):
            worker = threading.Thread(target=app._persist_sponsor_order_cache)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                acquired = app._sponsor_cache_lock.acquire(timeout=0.1)
                if acquired:
                    app._sponsor_cache_lock.release()
                self.assertTrue(acquired)
            finally:
                release.set()
                worker.join(2)

    def test_expired_service_order_gets_new_intent_before_qr_is_displayed(self):
        app = object.__new__(gui.App)
        app._sponsor_install_id = "fixture-installation-12345"
        app._cache_sponsor_order = MagicMock()
        expired = SponsorOrder("old", expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
        fresh = SponsorOrder("new", qr_content="weixin://wxpay/bizpayurl?pr=test")
        client = MagicMock()
        client.create_order.side_effect = [expired, fresh]
        client.download_order_qr.return_value = b"png"
        with patch.object(gui.SponsorClient, "from_environment", return_value=client):
            _, order, _ = app._create_sponsor_order_network("10.00", intent_id="old-intent")
        self.assertIs(order, fresh)
        self.assertNotEqual(client.create_order.call_args_list[0].kwargs["checkout_intent_id"],
                            client.create_order.call_args_list[1].kwargs["checkout_intent_id"])
        client.download_order_qr.assert_called_once_with(fresh)

    def test_http_error_keeps_service_reason(self):
        response = requests.Response()
        response.status_code = 503
        response._content = json.dumps({"ok": False, "error": "支付通道暂时繁忙，请稍后重试。"}).encode()
        session = MagicMock()
        session.request.return_value = response
        client = SponsorClient("https://example.com/api/sponsor", session=session)
        with self.assertRaisesRegex(SponsorUnavailable, "支付通道暂时繁忙"):
            client._request_json("POST", "/orders")
