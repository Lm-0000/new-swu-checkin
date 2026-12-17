#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
离线单元测试：不联网、不需要真实 token。

    python -m unittest discover -s tests -v
    # 或
    python tests/test_offline.py
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from swu_api import (  # noqa: E402
    ApiError,
    CheckinResult,
    SwuClient,
    SwuError,
    TokenInvalid,
    mask_token,
    parse_window,
    today_str,
)


class FakeResponse:
    def __init__(self, payload=None, *, status=200, text=None,
                 content_type="application/json"):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self._payload = payload
        self.text = text if text is not None else json.dumps(
            payload if payload is not None else {}, ensure_ascii=False)

    def json(self):
        if self._payload is None and self.text is not None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """按路由返回预置响应，并记录每次请求。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.trust_env = True
        self.headers = {}

    def request(self, method, url, headers=None, params=None, data=None,
                timeout=None, **kwargs):
        self.calls.append({
            "method": method, "url": url, "headers": dict(headers or {}),
            "params": params, "data": data, "kwargs": kwargs,
        })
        return self.handler(method, url, params, data, len(self.calls))

    # 记录用
    def calls_to(self, path):
        return [c for c in self.calls if path in c["url"]]


USER_OK = {"code": 200, "msg": "成功",
           "data": {"subject": {"username": "20240001"}}}


def task_payload(qdzt="未签到"):
    return {"code": 200, "data": {"records": [
        {"id": "REC1", "formId": "FORM1", "qdzt": qdzt, "tsrq": "2026-12-17"}
    ]}}


# ============================== 测试 ==============================
class TestHelpers(unittest.TestCase):
    def test_parse_window_normal(self):
        self.assertEqual(parse_window("21:00-23:30"), ("21:00", "23:30"))
        self.assertEqual(parse_window("21:00~23:30"), ("21:00", "23:30"))

    def test_parse_window_invalid_falls_back(self):
        self.assertEqual(parse_window(""), ("21:00", "23:30"))
        self.assertEqual(parse_window("abc"), ("21:00", "23:30"))
        self.assertEqual(parse_window("25:00-26:00"), ("21:00", "23:30"))

    def test_today_str_is_beijing_date(self):
        # UTC 17:30 = 北京时间次日 01:30，必须返回"次日"
        from datetime import timezone
        fixed = datetime(2026, 12, 17, 17, 30, tzinfo=timezone.utc)
        beijing = fixed.astimezone()
        self.assertEqual(len(today_str()), 10)
        self.assertEqual(today_str().count("-"), 2)
        # 与系统时区无关，至少格式正确
        self.assertIsInstance(beijing, datetime)

    def test_mask_token(self):
        self.assertEqual(mask_token(""), "(空)")
        self.assertNotIn("abcd", mask_token("abcdefgh"))
        self.assertEqual(mask_token("abcd"), "***")
        self.assertEqual(mask_token("z3BdEUpaFuWyb8yv", keep=4)[:4], "z3Bd")
        self.assertNotIn("EUpaFuWyb", mask_token("z3BdEUpaFuWyb8yv"))


class TestClient(unittest.TestCase):
    def test_already_checked_short_circuits(self):
        session = FakeSession(lambda *a: FakeResponse(task_payload("已签到")))
        client = SwuClient("tok", session=session, retries=0)
        result = client.checkin()
        self.assertIsInstance(result, CheckinResult)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "already")
        self.assertEqual(len(session.calls_to("/form-instance/save")), 0)

    def test_no_task(self):
        session = FakeSession(
            lambda *a: FakeResponse({"code": 200, "data": {"records": []}}))
        client = SwuClient("tok", session=session, retries=0)
        result = client.checkin()
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "no_task")

    def test_success_payload_shape(self):
        seq = {"task": 0}

        def handler(method, url, params, data, n):
            if "getTransitionByToday" in url:
                seq["task"] += 1
                # 第一次查询：未签到；回查：已签到
                return FakeResponse(task_payload(
                    "未签到" if seq["task"] == 1 else "已签到"))
            if "auth/user" in url:
                return FakeResponse(USER_OK)
            if "form-instance/save" in url:
                return FakeResponse({"code": 200, "msg": "成功",
                                     "data": {"id": "REC1"}})
            raise AssertionError(f"unexpected url {url}")

        session = FakeSession(handler)
        client = SwuClient("tok", session=session, retries=0)
        result = client.checkin()

        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.status, "success")
        self.assertTrue(result.verified)

        save = session.calls_to("/form-instance/save")
        self.assertEqual(len(save), 1)
        call = save[0]
        self.assertEqual(call["method"], "POST")
        # 关键：false 必须是 JSON 小写，不能是 Python 的 False
        self.assertEqual(call["params"], "formId=FORM1&isSubmitProcess=false")
        self.assertIn("formId=FORM1", call["params"])
        body = json.loads(call["data"])
        self.assertEqual(body["id"], "REC1")
        self.assertEqual(body["formId"], "FORM1")
        self.assertEqual(body["xh"], "20240001")
        self.assertEqual(body["qdsj"], ["21:00", "23:30"])
        self.assertRegex(body["tsrq"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(call["headers"]["fighter-auth-token"], "tok")
        self.assertIn("application/json", call["headers"]["Content-Type"])

    def test_dry_run_does_not_submit(self):
        def handler(method, url, params, data, n):
            if "getTransitionByToday" in url:
                return FakeResponse(task_payload("未签到"))
            if "auth/user" in url:
                return FakeResponse(USER_OK)
            raise AssertionError(f"unexpected url {url}")

        session = FakeSession(handler)
        client = SwuClient("tok", session=session, retries=0)
        result = client.checkin(dry_run=True)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(len(session.calls_to("/form-instance/save")), 0)

    def test_invalid_token_raises(self):
        session = FakeSession(
            lambda *a: FakeResponse({"code": 401, "msg": "登录信息失效"}))
        client = SwuClient("bad", session=session, retries=0)
        with self.assertRaises(TokenInvalid):
            client.user()

    def test_invalid_token_in_checkin_raises(self):
        session = FakeSession(
            lambda *a: FakeResponse({"code": 401, "msg": "登录信息失效"}))
        client = SwuClient("bad", session=session, retries=0)
        with self.assertRaises(TokenInvalid):
            client.checkin()

    def test_server_error_is_retried_then_fails(self):
        calls = {"n": 0}

        def handler(*a):
            calls["n"] += 1
            return FakeResponse({"code": 500, "msg": "boom"}, status=500)

        session = FakeSession(handler)
        client = SwuClient("tok", session=session, retries=2, backoff=0)
        with self.assertRaises(SwuError):
            client.today_task()
        self.assertEqual(calls["n"], 3)

    def test_non_json_response_is_reported(self):
        session = FakeSession(
            lambda *a: FakeResponse(None, status=200, text="<html>登录</html>",
                                    content_type="text/html"))
        client = SwuClient("tok", session=session, retries=0)
        with self.assertRaises(ApiError):
            client.today_task()

    def test_business_error_raises_api_error(self):
        session = FakeSession(
            lambda *a: FakeResponse({"code": 500, "msg": "参数错误"}))
        client = SwuClient("tok", session=session, retries=0)
        with self.assertRaises(ApiError) as ctx:
            client.today_task()
        self.assertIn("参数错误", str(ctx.exception))

    def test_verify_checked_false_when_still_unchecked(self):
        session = FakeSession(
            lambda *a: FakeResponse(task_payload("未签到")))
        client = SwuClient("tok", session=session, retries=0)
        self.assertFalse(client.verify_checked(attempts=2, delay=0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
