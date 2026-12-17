#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""入口层离线测试：配置缺失、窗口判断、退出码与 Summary。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as entry  # noqa: E402
from swu_api import CheckinResult  # noqa: E402
from swu_login import LoginUnavailable  # noqa: E402


class FakeClient:
    def __init__(self, token=None, **kw):
        self.token = token
        self.calls = []

    def user(self):
        return {"username": "20240001"}

    def student_id(self):
        return "20240001"

    def today_task(self):
        return {"qdzt": "未签到", "formId": "F", "id": "R"}

    def checkin(self, **kw):
        self.calls.append(kw)
        return CheckinResult(True, "success", "打卡成功", verified=True,
                             task={"qdzt": "未签到"})


class TestEntry(unittest.TestCase):
    def run_main(self, argv, env=None):
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("SWU_", "GH_", "GITHUB_"))}
        clean.update(env or {})
        with mock.patch.dict(os.environ, clean, clear=True):
            with mock.patch.object(entry, "SwuClient", FakeClient), \
                 mock.patch.object(entry, "resolve_token",
                                   return_value=("TOKEN", "环境变量 SWU_TOKEN")):
                return entry.main(argv)

    def test_missing_token_returns_config_error(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}, clear=False):
            with mock.patch.object(entry, "resolve_token",
                                   side_effect=LoginUnavailable("无 token")):
                code = entry.main(["--check-only"])
        self.assertEqual(code, entry.EXIT_CONFIG)

    def test_success_returns_zero(self):
        self.assertEqual(self.run_main([]), entry.EXIT_OK)

    def test_dry_run_flag_passed_through(self):
        self.assertEqual(self.run_main(["--dry-run"]), entry.EXIT_OK)

    def test_strict_window_skips_when_outside(self):
        # 把窗口设成一个必然不包含"现在"的区间
        current = entry.now_local()
        start = (current.hour + 3) % 24
        window = f"{start:02d}:00-{(start + 1) % 24:02d}:00"
        code = self.run_main(["--strict-window"],
                             env={"SWU_CHECKIN_WINDOW": window})
        self.assertEqual(code, entry.EXIT_OK)

    def test_window_env_is_parsed(self):
        with mock.patch.dict(os.environ, {"SWU_CHECKIN_WINDOW": "06:30-07:45"}):
            self.assertEqual(entry.parse_window(os.environ["SWU_CHECKIN_WINDOW"]),
                             ("06:30", "07:45"))

    def test_summary_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "summary.md")
            self.run_main([], env={"GITHUB_STEP_SUMMARY": path})
            with open(path, encoding="utf-8") as fh:
                content = fh.read()
        self.assertIn("西南大学自动打卡", content)
        self.assertIn("20240001", content)

    def test_json_output(self):
        argv = ["--check-only", "--json"]
        buf = []

        class Capture:
            def write(self, s):
                buf.append(s)
                return len(s)

            def flush(self):
                pass

        # --check-only 走 student/user/task 分支，不调用 checkin
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main(argv)
        payload = None
        for line in out.getvalue().splitlines():
            line = line.strip()
            if line.startswith("{"):
                payload = json.loads(line)
        self.assertIsNotNone(payload)
        self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
