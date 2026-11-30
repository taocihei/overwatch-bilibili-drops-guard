from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bili_drop_guard import config
from bili_drop_guard.config import AppConfig, AccountProfile, sanitize_config


class ConfigTest(unittest.TestCase):
    def test_update_startup_can_read_legacy_config_without_replacing_it(self) -> None:
        cookie = "SESSDATA=synthetic-legacy"
        content = json.dumps({"cookie": cookie})
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(content, encoding="utf-8")
            with patch.object(config, "CONFIG_PATH", path), patch.object(config, "_dpapi") as protect:
                self.assertEqual(config.load_config(migrate_legacy=False).cookie, cookie)
                protect.assert_not_called()
            self.assertEqual(path.read_text(encoding="utf-8"), content)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_save_config_encrypts_and_loads_all_account_cookies(self) -> None:
        main = "SESSDATA=synthetic-main; bili_jct=test-a"
        alternate = "SESSDATA=synthetic-other; bili_jct=test-b"
        saved_config = AppConfig(
            account_name="主账号",
            accounts=[AccountProfile("主账号", main), AccountProfile("小号", alternate)],
            active_accounts=["小号"],
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            with patch.object(config, "CONFIG_PATH", path):
                config.save_config(saved_config)
                raw = path.read_text(encoding="utf-8")
                data = json.loads(raw)
                self.assertNotIn(main, raw)
                self.assertNotIn(alternate, raw)
                self.assertTrue(data["cookie"]["dpapi"])
                self.assertTrue(all(account["cookie"]["dpapi"] for account in data["accounts"]))
                loaded = config.load_config()
                self.assertEqual(path.read_text(encoding="utf-8"), raw)

        self.assertEqual(loaded.cookie, main)
        self.assertEqual(loaded.accounts, saved_config.accounts)
        self.assertEqual(loaded.active_accounts, ["小号"])

    def test_unreadable_cookie_keeps_original_file_during_load_and_save(self) -> None:
        content = json.dumps({
            "cookie": "SESSDATA=synthetic-legacy",
            "accounts": [{"name": "主账号", "cookie": {"dpapi": "Y29ycnVwdA=="}}],
        })
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(content, encoding="utf-8")
            with patch.object(config, "CONFIG_PATH", path):
                with self.assertRaisesRegex(config.CookieConfigError, "无法解密"):
                    config.load_config()
                with self.assertRaisesRegex(config.CookieConfigError, "无法解密"):
                    config.save_config(AppConfig())
                self.assertEqual(path.read_text(encoding="utf-8"), content)
                self.assertEqual(list(path.parent.glob(".config.json.*.tmp")), [])

    def test_encryption_failure_warns_and_preserves_legacy_config(self) -> None:
        cookie = "SESSDATA=synthetic-legacy"
        content = json.dumps({"cookie": cookie})
        warnings: list[str] = []
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            path.write_text(content, encoding="utf-8")
            with patch.object(config, "CONFIG_PATH", path), patch.object(config, "_dpapi", side_effect=OSError(cookie)):
                self.assertEqual(config.load_config(on_warning=warnings.append).cookie, cookie)
                with self.assertRaisesRegex(config.CookieConfigError, "无法.*加密") as error:
                    config.save_config(AppConfig(cookie=cookie))
                self.assertEqual(path.read_text(encoding="utf-8"), content)
                self.assertEqual(list(path.parent.glob(".config.json.*.tmp")), [])

        self.assertNotIn(cookie, str(error.exception))
        self.assertEqual(len(warnings), 1)
        self.assertIn("迁移失败", warnings[0])
        self.assertNotIn(cookie, warnings[0])

    def test_load_config_ignores_future_unknown_fields(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps({"check_interval": 42, "future_option": {"enabled": True}}),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.check_interval, 42)

    def test_save_config_atomically_replaces_existing_file(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text('{"room_id":"old"}', encoding="utf-8")

                config.save_config(AppConfig(room_id="123456", check_interval=35))

                saved = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))
                temporary_files = list(config.CONFIG_PATH.parent.glob(".config.json.*.tmp"))
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(saved["room_id"], "123456")
        self.assertEqual(saved["check_interval"], 35)
        self.assertEqual(temporary_files, [])

    def test_save_config_keeps_old_file_when_replace_fails(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                original_content = '{"room_id":"old"}'
                config.CONFIG_PATH.write_text(original_content, encoding="utf-8")

                with patch("bili_drop_guard.config.os.replace", side_effect=OSError("locked")):
                    with self.assertRaisesRegex(OSError, "locked"):
                        config.save_config(AppConfig(room_id="123456"))

                current_content = config.CONFIG_PATH.read_text(encoding="utf-8")
                temporary_files = list(config.CONFIG_PATH.parent.glob(".config.json.*.tmp"))
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(current_content, original_content)
        self.assertEqual(temporary_files, [])

    def test_save_config_cleans_up_temp_file_when_fsync_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            original = '{"check_interval":42}'
            path.write_text(original, encoding="utf-8")
            with patch.object(config, "CONFIG_PATH", path), patch.object(config.os, "fsync", side_effect=OSError("flush failed")):
                with self.assertRaisesRegex(OSError, "flush failed"):
                    config.save_config(AppConfig(check_interval=55))
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(path.parent.glob(".config.json.*.tmp")), [])

    def test_load_config_clears_legacy_default_task_ids(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps({"task_ids": config.LEGACY_DEFAULT_TASK_IDS}, ensure_ascii=False),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path
        self.assertEqual(loaded.task_ids, "")

    def test_load_config_sanitizes_bad_values(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps(
                        {
                            "check_interval": "oops",
                            "auto_claim": "false",
                            "watch_threads": 9999,
                            "cookie": None,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.check_interval, config.DEFAULT_CHECK_INTERVAL)
        self.assertFalse(loaded.auto_claim)
        self.assertEqual(loaded.watch_threads, config.MAX_WATCH_THREADS)
        self.assertEqual(loaded.cookie, "")
        self.assertEqual(loaded.room_id, config.DEFAULT_ROOM_ID)

    def test_nonfinite_numeric_fields_fall_back_individually(self) -> None:
        cases = (
            ({"check_interval": float("inf"), "watch_threads": 7}, config.DEFAULT_CHECK_INTERVAL, 7),
            ({"check_interval": 56, "claim_threads": float("-inf")}, 56, 1),
            ({"check_interval": 60, "watch_threads": float("nan"), "config_version": float("inf")}, 60, 1),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.json"
            with patch.object(config, "CONFIG_PATH", path):
                for numeric_data, interval, threads in cases:
                    with self.subTest(data=numeric_data):
                        path.write_text(json.dumps({**numeric_data, "room_id": "123456", "auto_claim": False}), encoding="utf-8")
                        loaded = config.load_config()
                        self.assertEqual(loaded.check_interval, interval)
                        self.assertEqual(loaded.watch_threads, threads)
                        self.assertEqual(loaded.room_id, "123456")
                        self.assertFalse(loaded.auto_claim)

    def test_load_config_migrates_cookie_to_account_profile(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps({
                        "cookie": "SESSDATA=a;bili_jct=b",
                        "account_name": "主账号",
                        "config_version": 2,
                        "future_option": {"enabled": True},
                    }, ensure_ascii=False),
                    encoding="utf-8",
                )

                loaded = config.load_config()
                if os.name == "nt":
                    migrated = config.CONFIG_PATH.read_text(encoding="utf-8")
                    self.assertNotIn("SESSDATA=a;bili_jct=b", migrated)
                    data = json.loads(migrated)
                    self.assertTrue(data["cookie"]["dpapi"])
                    self.assertEqual(data["future_option"], {"enabled": True})
                    self.assertEqual(config.load_config(), loaded)
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.account_name, "主账号")
        self.assertEqual(loaded.cookie, "SESSDATA=a;bili_jct=b")
        self.assertEqual([(item.name, item.cookie) for item in loaded.accounts], [("主账号", "SESSDATA=a;bili_jct=b")])
        self.assertEqual(loaded.config_version, config.CONFIG_VERSION)

    def test_load_config_migrates_missing_active_accounts_to_all_accounts(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps(
                        {
                            "accounts": [
                                {"name": "主账号", "cookie": "SESSDATA=a"},
                                {"name": "小号", "cookie": "SESSDATA=b"},
                            ],
                            "account_name": "主账号",
                            "config_version": config.CONFIG_VERSION,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.active_accounts, ["主账号", "小号"])

    def test_sanitize_config_uses_selected_account_cookie(self) -> None:
        sanitized = config.sanitize_config(
            config.AppConfig(
                cookie="old-cookie",
                account_name="小号",
                accounts=[
                    config.AccountProfile(name="主账号", cookie="main-cookie"),
                    config.AccountProfile(name="小号", cookie="alt-cookie"),
                ],
            )
        )

        self.assertEqual(sanitized.cookie, "alt-cookie")
        self.assertEqual(sanitized.account_name, "小号")

    def test_sanitize_config_keeps_notify_url(self) -> None:
        sanitized = config.sanitize_config(config.AppConfig(notify_url=" https://example.com/hook "))

        self.assertEqual(sanitized.notify_url, "https://example.com/hook")

    def test_default_config_uses_overwatch_room_url(self) -> None:
        self.assertEqual(config.AppConfig().room_id, config.DEFAULT_ROOM_ID)

    def test_legacy_default_interval_migrates_to_ten_seconds_once(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps({"check_interval": config.LEGACY_DEFAULT_CHECK_INTERVAL}, ensure_ascii=False),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.check_interval, config.DEFAULT_CHECK_INTERVAL)

    def test_saved_new_config_can_keep_sixty_second_interval(self) -> None:
        original_path = config.CONFIG_PATH
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                config.CONFIG_PATH = Path(temp_dir) / "config.json"
                config.CONFIG_PATH.write_text(
                    json.dumps(
                        {"check_interval": config.LEGACY_DEFAULT_CHECK_INTERVAL, "config_version": config.CONFIG_VERSION},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

                loaded = config.load_config()
            finally:
                config.CONFIG_PATH = original_path

        self.assertEqual(loaded.check_interval, config.LEGACY_DEFAULT_CHECK_INTERVAL)

    def test_sanitize_config_stores_room_url_as_number(self) -> None:
        room_url = "https://live.bilibili.com/23612045?live_from=82002&spm_id_from=333.788.top_right_bar_window_dynamic.content.click"

        sanitized = config.sanitize_config(config.AppConfig(room_id=room_url))

        self.assertEqual(sanitized.room_id, "23612045")

    def test_sanitize_config_normalizes_task_id_separators(self) -> None:
        sanitized = config.sanitize_config(config.AppConfig(task_ids="task-a，task-b, task-c；task-d\n task-e"))

        self.assertEqual(sanitized.task_ids, "task-a,task-b,task-c,task-d,task-e")
        self.assertEqual(config.parse_task_ids(sanitized.task_ids), ["task-a", "task-b", "task-c", "task-d", "task-e"])

    def test_active_accounts_defaults_to_empty(self) -> None:
        cfg = AppConfig()
        self.assertEqual(cfg.active_accounts, [])

    def test_sanitize_keeps_only_known_active_accounts(self) -> None:
        cfg = AppConfig(
            cookie="SESSDATA=a",
            account_name="主号",
            accounts=[AccountProfile(name="主号", cookie="SESSDATA=a"),
                      AccountProfile(name="小号", cookie="SESSDATA=b")],
            active_accounts=["小号", "不存在的号"],
        )
        cleaned = sanitize_config(cfg)
        # 只保留确实存在的账号名，过滤无效项
        self.assertEqual(cleaned.active_accounts, ["小号"])


if __name__ == "__main__":
    unittest.main()
