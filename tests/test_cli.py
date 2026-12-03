from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import cli

COOKIE_A = "SESSDATA=sess-a; bili_jct=csrf-a; DedeUserID=1001"
COOKIE_B = "SESSDATA=sess-b; bili_jct=csrf-b; DedeUserID=2002"


def write_config(path: Path, **overrides) -> Path:
    data = {
        "cookie": COOKIE_A,
        "account_name": "A",
        "accounts": [{"name": "A", "cookie": COOKIE_A}],
        "room_id": "23612045",
        "check_interval": 10,
        "auto_claim": True,
        "task_ids": "",
        "watch_threads": 1,
        "notify_url": "",
        "active_accounts": ["A"],
        "config_version": 3,
    }
    data.update(overrides)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.config_path = Path(self._temp.name) / "config.json"

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_check_reports_room_and_account(self) -> None:
        write_config(self.config_path)

        code, out, _ = self.run_cli("--config", str(self.config_path), "--check")

        self.assertEqual(code, 0)
        self.assertIn("直播间：23612045", out)
        self.assertIn("账号：1 个（A）", out)
        self.assertIn("uid=1001", out)
        self.assertIn("--check 通过", out)

    def test_overrides_apply_without_rewriting_config(self) -> None:
        write_config(self.config_path)
        before = self.config_path.read_text(encoding="utf-8")

        code, out, _ = self.run_cli(
            "--config",
            str(self.config_path),
            "--check",
            "--room",
            "https://live.bilibili.com/24691018",
            "--threads",
            "3",
            "--interval",
            "30",
            "--no-auto-claim",
        )

        self.assertEqual(code, 0)
        self.assertIn("直播间：24691018", out)
        self.assertIn("每账号线程：3", out)
        self.assertIn("任务检查间隔：30 秒", out)
        self.assertIn("自动领奖：关闭", out)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)

    def test_invalid_room_is_rejected(self) -> None:
        write_config(self.config_path)

        with self.assertRaises(SystemExit):
            self.run_cli("--config", str(self.config_path), "--check", "--room", "not-a-room")

    def test_unknown_account_is_rejected(self) -> None:
        write_config(self.config_path)

        with self.assertRaises(SystemExit):
            self.run_cli("--config", str(self.config_path), "--check", "--account", "nobody")

    def test_missing_active_accounts_returns_two(self) -> None:
        write_config(self.config_path, active_accounts=[])

        code, _, err = self.run_cli("--config", str(self.config_path), "--check")

        self.assertEqual(code, 2)
        self.assertIn("没有可用账号", err)

    def test_duplicate_accounts_are_merged(self) -> None:
        write_config(
            self.config_path,
            accounts=[
                {"name": "A", "cookie": COOKIE_A},
                {"name": "A2", "cookie": COOKIE_A.replace("sess-a", "sess-a2")},
            ],
            active_accounts=["A", "A2"],
        )

        code, out, _ = self.run_cli("--config", str(self.config_path), "--check")

        self.assertEqual(code, 0)
        self.assertIn("同一 B 站账号", out)
        self.assertIn("账号：1 个", out)

    def test_account_filter_keeps_only_requested_account(self) -> None:
        write_config(
            self.config_path,
            accounts=[
                {"name": "A", "cookie": COOKIE_A},
                {"name": "B", "cookie": COOKIE_B},
            ],
            active_accounts=["A", "B"],
        )

        code, out, _ = self.run_cli("--config", str(self.config_path), "--check", "--account", "B")

        self.assertEqual(code, 0)
        self.assertIn("账号：1 个（B）", out)


if __name__ == "__main__":
    unittest.main()
