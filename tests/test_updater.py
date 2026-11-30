from __future__ import annotations

from concurrent.futures import Future
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bili_drop_guard import gui, updater


class ReleaseUpdateTests(unittest.TestCase):
    def setUp(self):
        self.payload = b"test-release-content"
        self.tag = "v1.10.0"
        name = f"OverwatchBiliDrops-{self.tag}.exe"
        self.asset = {
            "name": name, "browser_download_url": f"{updater.RELEASES}/download/{self.tag}/{name}",
            "digest": "sha256:" + sha256(self.payload).hexdigest(), "size": len(self.payload),
        }
        self.record = {"tag_name": self.tag, "assets": [self.asset]}
        self.release = updater.parse_release(self.record, "1.9.0")

    def test_only_newer_stable_versions_are_selected(self):
        self.assertEqual(self.release.version, "1.10.0")
        for current in ("1.10.0", "1.11.0", "2.0.0"):
            self.assertIsNone(updater.parse_release(self.record, current))
        for flag in ("draft", "prerelease"):
            self.assertIsNone(updater.parse_release({**self.record, flag: True}, "1.9.0"))
        with self.assertRaises(ValueError):
            updater.parse_release({**self.record, "tag_name": "v1.10.0-beta1"}, "1.9.0")

    def test_asset_requires_repository_url_filename_digest_and_size(self):
        for changed in ({"browser_download_url": "https://example.org/file.exe"},
                        {"name": "another.exe"}, {"digest": None}, {"digest": "sha256:ab"},
                        {"size": 0}, {"size": updater.MAX_SIZE + 1}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                updater.parse_release({**self.record, "assets": [{**self.asset, **changed}]}, "1.9.0")
        with self.assertRaises(ValueError), patch.object(updater.requests, "get") as get:
            updater._asset_response("https://github.com.example.org/file")
        get.assert_not_called()

    def test_verified_cache_resumes_without_downloading_again(self):
        response = Mock()
        response.iter_content.return_value = [self.payload[:8], self.payload[8:]]
        with tempfile.TemporaryDirectory() as temp, patch.object(updater, "_asset_response", return_value=nullcontext(response)) as get:
            report = Mock()
            cache = Path(temp)
            result = updater.download(self.release, report, Event(), cache)
            self.assertEqual(result.read_bytes(), self.payload)
            self.assertEqual(result, updater.download(self.release, report, Event(), cache))
            get.assert_called_once()
            report.assert_called_with(100)
            unrelated = cache / "user-notes.txt"
            unrelated.touch()
            updater.prune_cache("1.9.0", cache)
            self.assertTrue(result.exists())
            updater.prune_cache("1.10.0", cache)
            self.assertEqual(list(cache.iterdir()), [unrelated])

    def test_bad_or_interrupted_download_never_becomes_installable(self):
        for body, cancelled in ((b"truncated", False), (b"x"*len(self.payload), False),
                                (self.payload+b"x", False), (self.payload, True)):
            with self.subTest(body=body, cancelled=cancelled), tempfile.TemporaryDirectory() as temp:
                response = Mock()
                response.iter_content.return_value = [body]
                cancel = Event()
                if cancelled:
                    cancel.set()
                with patch.object(updater, "_asset_response", return_value=nullcontext(response)):
                    with self.assertRaises((ValueError, InterruptedError)):
                        updater.download(self.release, Mock(), cancel, Path(temp))
                self.assertEqual(list(Path(temp).iterdir()), [])

    def test_cancellation_after_final_chunk_does_not_publish_download(self):
        cancel = Event()
        response = Mock()
        response.iter_content.return_value = iter([self.payload])
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            with patch.object(updater, "_asset_response", return_value=nullcontext(response)):
                with self.assertRaises(InterruptedError):
                    updater.download(self.release, lambda _percent: cancel.set(), cancel, cache)
            self.assertEqual(list(cache.iterdir()), [])

    def test_startup_confirmation_waits_for_visible_window_in_mainloop(self):
        app = Mock()
        scheduled = []
        app.after_idle.side_effect = scheduled.append
        app.after.side_effect = lambda _interval, fn: scheduled.append(fn)
        app.winfo_viewable.side_effect = [False, True]
        with patch.object(gui, "App", return_value=app), patch.object(updater, "startup_event", return_value="event"), \
                patch.object(updater, "confirm_startup") as confirm:
            def mainloop():
                confirm.assert_not_called()
                scheduled.pop(0)()
                confirm.assert_not_called()
                scheduled.pop(0)()
                confirm.assert_called_once_with()
            app.mainloop.side_effect = mainloop
            gui.main()

    def test_install_waits_for_settings_and_rechecks_when_they_finish(self):
        for outcome in ("saved", "write-failed", "watcher-started"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temp:
                stage = Path(temp)
                pending = Future()
                queued = []
                app = SimpleNamespace(
                    _update_busy=False,
                    _update_package=(self.release, stage / "update.exe"),
                    _update_cancel=Event(),
                    _update_message=Mock(),
                    _refresh_update_action=Mock(),
                    _update_install_failed=Mock(),
                    _update_blocker=Mock(return_value=""),
                    _queue_ui=queued.append,
                    _save_runtime_settings_on_close=Mock(return_value=pending),
                    _close_now=Mock(),
                    after=lambda _interval, callback: queued.append(callback),
                )
                with patch.object(updater, "prepare_install", return_value=stage), \
                        patch.object(gui.threading, "Thread",
                                     side_effect=lambda target, **_: SimpleNamespace(start=target)):
                    gui.App._update_clicked(app)
                    queued.pop(0)()
                    self.assertFalse((stage / "install").exists())
                    app._close_now.assert_not_called()
                    if outcome == "write-failed":
                        pending.set_exception(OSError("write failed"))
                    else:
                        pending.set_result(None)
                    if outcome == "watcher-started":
                        app._update_blocker.return_value = "挂宝已开始。"
                    queued.pop(0)()
                if outcome == "saved":
                    self.assertTrue((stage / "install").is_file())
                    self.assertFalse((stage / "cancel").exists())
                    app._close_now.assert_called_once_with()
                else:
                    self.assertFalse((stage / "install").exists())
                    self.assertTrue((stage / "cancel").is_file())
                    app._close_now.assert_not_called()

    def test_restart_defers_for_active_work_and_unsaved_credentials(self):
        app = SimpleNamespace(watcher=SimpleNamespace(running=False, claiming=False),
                              cookie_capture_thread=None, _account_editor_is_dirty=lambda: False)
        self.assertEqual(gui.App._update_blocker(app), "")
        for owner, key in ((app.watcher, "running"), (app.watcher, "claiming"), (app, "_stop_pending")):
            setattr(owner, key, True)
            self.assertTrue(gui.App._update_blocker(app))
            setattr(owner, key, False)
        app.cookie_capture_thread = SimpleNamespace(is_alive=lambda: True)
        self.assertTrue(gui.App._update_blocker(app))
        app.cookie_capture_thread = None
        app._account_editor_is_dirty = lambda: True
        self.assertTrue(gui.App._update_blocker(app))
