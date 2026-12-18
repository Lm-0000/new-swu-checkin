#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""入口层测试：7 类结果 / 退出码 / RESULT 行 / Summary / JSON。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as entry  # noqa: E402
from swu_api import CheckinResult, SwuError, TokenInvalid  # noqa: E402
from swu_login import LoginError, LoginUnavailable  # noqa: E402


class FakeClient:
    """可配置的 SwuClient 替身。"""

    user_exc = None
    task = {"qdzt": "未签到", "formId": "F", "id": "R"}
    checkin_result = CheckinResult(True, "success", "打卡成功", verified=True)

    def __init__(self, token=None, **kw):
        self.token = token
        self.checkin_kwargs = {}

    def user(self):
        if self.user_exc:
            raise self.user_exc
        return {"username": "20240001"}

    def student_id(self):
        return "20240001"

    def today_task(self):
        return self.task

    def checkin(self, **kw):
        self.checkin_kwargs = kw
        return self.checkin_result


def parse_result_line(out: str) -> dict:
    data = {}
    for line in out.splitlines():
        line = line.strip()
        for key in ("RESULT", "RESULT_KEY", "EXIT_CODE"):
            if line.startswith(key + "="):
                data[key] = line.split("=", 1)[1]
    return data


class EntryBase(unittest.TestCase):
    def run_main(self, argv, env=None, *, resolve=None, client_cls=FakeClient):
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("SWU_", "GH_", "GITHUB_"))}
        clean.update(env or {})
        resolve = resolve or dict(
            return_value=("TOKEN", "环境变量 SWU_TOKEN"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean, clear=True), \
             mock.patch.object(entry, "SwuClient", client_cls), \
             mock.patch.object(entry, "resolve_token", **resolve), \
             contextlib.redirect_stdout(out):
            code = entry.main(argv)
        return code, out.getvalue()


class TestOutcomes(EntryBase):
    def assert_outcome(self, out, label, key, code):
        parsed = parse_result_line(out)
        self.assertEqual(parsed.get("RESULT"), label, out)
        self.assertEqual(parsed.get("RESULT_KEY"), key, out)
        self.assertEqual(int(parsed.get("EXIT_CODE")), code, out)

    def test_checkin_success(self):
        code, out = self.run_main([])
        self.assertEqual(code, 0)
        self.assert_outcome(out, "打卡成功", "checkin_success", 0)

    def test_already_checked(self):
        class C(FakeClient):
            checkin_result = CheckinResult(True, "already", "今日已签到")
        code, out = self.run_main([], client_cls=C)
        self.assertEqual(code, 0)
        self.assert_outcome(out, "今日已签到", "already_checked", 0)

    def test_no_task(self):
        class C(FakeClient):
            checkin_result = CheckinResult(True, "no_task", "今日暂无打卡任务")
        code, out = self.run_main([], client_cls=C)
        self.assertEqual(code, 0)
        self.assert_outcome(out, "无打卡任务", "no_task", 0)

    def test_login_failed(self):
        code, out = self.run_main(
            [], resolve=dict(side_effect=LoginError("账号或密码错误")))
        self.assertEqual(code, 20)
        self.assert_outcome(out, "登录失败", "login_failed", 20)

    def test_token_fetch_failed(self):
        code, out = self.run_main(
            [], resolve=dict(side_effect=LoginUnavailable("未配置账号密码")))
        self.assertEqual(code, 21)
        self.assert_outcome(out, "token获取失败", "token_fetch_failed", 21)

    def test_token_invalid(self):
        class C(FakeClient):
            user_exc = TokenInvalid("登录信息失效")
        code, out = self.run_main([], client_cls=C)
        self.assertEqual(code, 22)
        self.assert_outcome(out, "token无效", "token_invalid", 22)

    def test_checkin_failed(self):
        class C(FakeClient):
            checkin_result = CheckinResult(False, "failed", "打卡提交失败：参数错误")
        code, out = self.run_main([], client_cls=C)
        self.assertEqual(code, 30)
        self.assert_outcome(out, "打卡失败", "checkin_failed", 30)

    def test_checkin_exception_maps_to_failed(self):
        class C(FakeClient):
            def checkin(self, **kw):
                raise SwuError("网络请求失败")
        code, out = self.run_main([], client_cls=C)
        self.assertEqual(code, 30)
        self.assert_outcome(out, "打卡失败", "checkin_failed", 30)

    def test_dry_run(self):
        class C(FakeClient):
            checkin_result = CheckinResult(True, "dry_run", "演练模式")
        code, out = self.run_main(["--dry-run"], client_cls=C)
        self.assertEqual(code, 0)
        self.assert_outcome(out, "演练模式（未提交）", "dry_run", 0)

    def test_strict_window_skipped(self):
        current = entry.now_local()
        start = (current.hour + 3) % 24
        window = f"{start:02d}:00-{(start + 1) % 24:02d}:00"
        code, out = self.run_main(["--strict-window"],
                                  env={"SWU_CHECKIN_WINDOW": window})
        self.assertEqual(code, 0)
        self.assert_outcome(out, "窗口外跳过", "skipped", 0)

    def test_check_only(self):
        code, out = self.run_main(["--check-only"])
        self.assertEqual(code, 0)
        self.assert_outcome(out, "状态检查完成", "checked_only", 0)


class TestExtras(EntryBase):
    def test_summary_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "summary.md")
            self.run_main([], env={"GITHUB_STEP_SUMMARY": path})
            with open(path, encoding="utf-8") as fh:
                content = fh.read()
        self.assertIn("打卡成功", content)

    def test_json_fields(self):
        code, out = self.run_main(["--json"])
        payload = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                payload = json.loads(line)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["result"], "打卡成功")
        self.assertEqual(payload["result_key"], "checkin_success")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["student_id"], "20240001")

    def test_dry_run_flag_passed_to_client(self):
        class C(FakeClient):
            checkin_result = CheckinResult(True, "dry_run", "演练模式")

            def __init__(self, token=None, **kw):
                super().__init__(token, **kw)

        holder = {}

        class CC(C):
            def checkin(self, **kw):
                holder.update(kw)
                return self.checkin_result

        self.run_main(["--dry-run"], client_cls=CC)
        self.assertTrue(holder.get("dry_run"))

    def test_window_env_parsed(self):
        with mock.patch.dict(os.environ, {"SWU_CHECKIN_WINDOW": "06:30-07:45"}):
            self.assertEqual(
                entry.parse_window(os.environ["SWU_CHECKIN_WINDOW"]),
                ("06:30", "07:45"))

    def test_outcome_table_is_consistent(self):
        for key, outcome in entry.OUTCOMES.items():
            self.assertEqual(key, outcome.key)
            self.assertTrue(outcome.label)
            self.assertIsInstance(outcome.code, int)
        self.assertEqual(len([o for o in entry.OUTCOMES.values()
                              if o.key not in ("dry_run", "skipped",
                                               "checked_only")]), 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
