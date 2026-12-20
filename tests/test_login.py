#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录层离线测试：验证码/密码加密/错误分支，不联网。"""

from __future__ import annotations

import base64
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import swu_login  # noqa: E402

# 1x1 透明 PNG，仅用于走通"验证码 -> OCR"的字节流
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class FakeResp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._payload


class FakeOcr:
    def __init__(self, values):
        self.values = list(values)

    def classification(self, image):
        return self.values.pop(0) if self.values else "abcd"


class FakeSession:
    def __init__(self, login_payload, captcha_payload=None):
        self.login_payload = login_payload
        self.captcha_payload = captcha_payload or {
            "code": 200, "data": {"text": "CODE_x", "base64": base64.b64encode(PNG_1PX).decode()}
        }
        self.calls = []
        self.headers = {}
        self.trust_env = True

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return FakeResp(self.captcha_payload)

    def post(self, url, json=None, **kw):
        self.calls.append(("POST", url, json))
        return FakeResp(self.login_payload)


class TestEncrypt(unittest.TestCase):
    # 只用合成密码：本仓库公开，测试里不允许出现真实凭据
    FAKE_PASSWORD = "fake-pass-9x7"

    def test_encrypt_password_is_base64_rsa_block(self):
        enc = swu_login.encrypt_password(self.FAKE_PASSWORD)
        self.assertEqual(len(enc), 172)  # 128 字节 -> Base64
        self.assertNotIn("fake-pass", enc)
        raw = base64.b64decode(enc)
        self.assertEqual(len(raw), 128)
        # 同一个密码每次加密结果都应不同（PKCS#1 v1.5 随机填充）
        self.assertNotEqual(enc, swu_login.encrypt_password(self.FAKE_PASSWORD))


class TestLoginWithPassword(unittest.TestCase):
    def setUp(self):
        swu_login._ocr_engine = FakeOcr(["abcd", "efgh", "ijkl"])

    def tearDown(self):
        swu_login._ocr_engine = None

    def test_success_returns_token(self):
        session = FakeSession({"code": 200, "msg": "成功", "data": "TOKEN123"})
        with mock.patch.object(swu_login, "validate_token",
                               return_value={"username": "20240001"}) as v:
            token = swu_login.login_with_password("20240001", "pwd", session=session)
        self.assertEqual(token, "TOKEN123")
        v.assert_called_once_with("TOKEN123")
        posts = [c for c in session.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)
        body = posts[0][2]
        self.assertEqual(body["username"], "20240001")
        self.assertTrue(body["remember"])
        self.assertEqual(body["code"], "abcd")
        self.assertEqual(body["uuid"], "CODE_x")

    def test_wrong_password_stops_immediately(self):
        session = FakeSession({"code": 500, "msg": "账号或密码错误", "data": 1})
        with self.assertRaises(swu_login.LoginError) as ctx:
            swu_login.login_with_password("20240001", "bad", session=session)
        self.assertIn("账号或密码错误", str(ctx.exception))
        posts = [c for c in session.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1, "密码错误不应重试，避免累计错误次数")

    def test_captcha_error_retries_with_new_image(self):
        session = FakeSession({"code": 500, "msg": "验证码错误", "data": None})
        with self.assertRaises(swu_login.LoginError):
            swu_login.login_with_password("20240001", "pwd", session=session,
                                          max_attempts=3)
        posts = [c for c in session.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 3)
        codes = [c[2]["code"] for c in posts]
        self.assertEqual(codes, ["abcd", "efgh", "ijkl"])

    def test_token_not_valid_raises(self):
        session = FakeSession({"code": 200, "msg": "成功", "data": "TOKEN123"})
        with mock.patch.object(swu_login, "validate_token", return_value=None):
            with self.assertRaises(swu_login.LoginError):
                swu_login.login_with_password("20240001", "pwd", session=session)

    def test_empty_captcha_skips_post(self):
        swu_login._ocr_engine = FakeOcr(["", "", ""])
        session = FakeSession({"code": 200, "data": "x"})
        with self.assertRaises(swu_login.LoginError):
            swu_login.login_with_password("20240001", "pwd", session=session,
                                          max_attempts=2)
        self.assertEqual([c for c in session.calls if c[0] == "POST"], [])


class TestResolveToken(unittest.TestCase):
    def test_prefers_explicit_token(self):
        with mock.patch.object(swu_login, "validate_token",
                               return_value={"username": "1"}) as v:
            token, source = swu_login.resolve_token(explicit="ABC",
                                                    cache_path="__nope__")
        self.assertEqual(token, "ABC")
        self.assertIn("参数", source)
        self.assertEqual(v.call_args[0][0], "ABC")

    def test_falls_back_to_cas_browser_login(self):
        with mock.patch.object(swu_login, "validate_token", return_value=None), \
             mock.patch.object(swu_login, "login_with_cas_browser",
                               return_value="NEWTOKEN") as lb, \
             mock.patch.object(swu_login, "write_cached_token") as w:
            token, source = swu_login.resolve_token(
                explicit="OLD", username="u", password="cas-pass",
                cache_path="__nope__")
        self.assertEqual(token, "NEWTOKEN")
        self.assertIn("统一认证", source)
        lb.assert_called_once_with("u", "cas-pass")
        w.assert_called_once()

    def test_platform_login_only_with_platform_password(self):
        with mock.patch.object(swu_login, "validate_token", return_value=None), \
             mock.patch.object(swu_login, "login_with_cas_browser") as lb, \
             mock.patch.object(swu_login, "login_with_password",
                               return_value="PLAT") as lp, \
             mock.patch.object(swu_login, "write_cached_token"):
            token, source = swu_login.resolve_token(
                username="u", platform_password="pp",
                allow_browser_login=False, cache_path="__nope__")
        self.assertEqual(token, "PLAT")
        self.assertIn("平台", source)
        lb.assert_not_called()
        lp.assert_called_once_with("u", "pp")

    def test_raises_when_nothing_works(self):
        with mock.patch.object(swu_login, "validate_token", return_value=None):
            with self.assertRaises(swu_login.LoginUnavailable):
                swu_login.resolve_token(explicit="", cache_path="__nope__")


class TestBrowserLoginHelpers(unittest.TestCase):
    def test_pick_ticket_from_hash(self):
        url = ("https://of.swu.edu.cn/#/casLogin?from=%2FappCenter"
               "&ticket=ST-123-abc-xyz")
        self.assertEqual(swu_login._pick_ticket(url), "ST-123-abc-xyz")

    def test_pick_ticket_from_query(self):
        url = "https://of.swu.edu.cn/cas/login?service=x&ticket=ST-9-zz"
        self.assertEqual(swu_login._pick_ticket(url), "ST-9-zz")

    def test_pick_ticket_ignores_other_hosts(self):
        self.assertEqual(swu_login._pick_ticket(
            "https://uaaap.swu.edu.cn/cas/oauth2.0/callbackAuthorize?ticket=ST-1"), "")
        self.assertEqual(swu_login._pick_ticket(
            "https://of.swu.edu.cn/#/casLogin?code=CD-1"), "")

    def test_build_login_payload(self):
        payload = swu_login._build_login_payload("U", "P", "GOTO", "1234")
        self.assertEqual(payload["IDToken1"], "U")
        self.assertEqual(payload["IDToken2"], "P")
        self.assertEqual(payload["goto"], "GOTO")
        self.assertEqual(payload["validateCode"], "1234")
        self.assertEqual(payload["encoded"], "true")
        self.assertIn("sunQueryParamsString", payload)

    def test_login_page_hint(self):
        self.assertEqual(swu_login._login_page_hint("密码错误，请重试"), "密码错误")
        self.assertEqual(swu_login._login_page_hint("验证码不正确"), "验证码不正确")
        self.assertEqual(swu_login._login_page_hint("正常页面"), "")

    def test_idm_login_url_wraps_authorize_into_goto(self):
        uaaap = "https://uaaap.swu.edu.cn/cas/login?service=x&originalRequestUrl=y"
        url = swu_login._idm_login_url(uaaap)
        self.assertTrue(url.startswith(
            "https://idm.swu.edu.cn/am/UI/Login"
            "?realm=%2F&service=initService&goto="))
        goto = url.split("goto=", 1)[1]
        self.assertIn("redirect_uri%3D", goto)
        self.assertNotIn(" ", url)

    def test_looks_like_captcha_error(self):
        self.assertTrue(swu_login._looks_like_captcha_error(
            "提示 !验证码输入不正确 确定"))
        self.assertTrue(swu_login._looks_like_captcha_error("验证码错误"))
        self.assertFalse(swu_login._looks_like_captcha_error("账号或密码错误"))

    def test_find_chrome_path_prefers_env(self):
        with mock.patch.dict(os.environ, {"SWU_CHROME_PATH": "/opt/x/chrome"}), \
             mock.patch.object(swu_login.os.path, "isfile", return_value=True):
            self.assertEqual(swu_login.find_chrome_path(), "/opt/x/chrome")

    def test_find_chrome_path_returns_empty_when_missing(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(swu_login.os.path, "isfile", return_value=False), \
             mock.patch.object(swu_login.shutil, "which", return_value=None):
            self.assertEqual(swu_login.find_chrome_path(), "")

    def test_recognize_captcha_reads_confidence(self):
        class Ocr:
            def classification(self, image, probability=False):
                if probability:
                    return {"text": "1234", "confidence": 0.97}
                return "1234"

        with mock.patch.object(swu_login, "_require_ocr", return_value=Ocr()):
            code, confidence = swu_login._recognize_captcha(PNG_1PX)
        self.assertEqual(code, "1234")
        self.assertAlmostEqual(confidence, 0.97)

    def test_recognize_captcha_falls_back_without_probability(self):
        class Ocr:
            def classification(self, image, probability=False):
                if probability:
                    raise TypeError("旧版不支持")
                return " ab12 "

        with mock.patch.object(swu_login, "_require_ocr", return_value=Ocr()):
            code, confidence = swu_login._recognize_captcha(PNG_1PX)
        self.assertEqual(code, "ab12")
        self.assertEqual(confidence, 0.0)

    def test_beta_ocr_degrades_gracefully(self):
        with mock.patch.object(swu_login, "_ocr_beta_engine", None), \
             mock.patch.dict(sys.modules, {"ddddocr": None}):
            self.assertIsNone(swu_login._require_ocr_beta())


class TestBrowserNetwork(unittest.TestCase):
    def test_build_browser_args_injects_dns_mapping(self):
        args = swu_login.build_browser_args({"of.swu.edu.cn": "1.2.3.4"})
        self.assertIn("--disable-blink-features=AutomationControlled", args)
        rules = [a for a in args if a.startswith("--host-resolver-rules=")]
        self.assertEqual(len(rules), 1)
        self.assertIn("MAP of.swu.edu.cn 1.2.3.4", rules[0])

    def test_build_browser_args_without_mapping(self):
        args = swu_login.build_browser_args({})
        self.assertFalse(any("host-resolver-rules" in a for a in args))

    def test_resolve_login_hosts(self):
        fake = [(2, 1, 6, "", ("9.9.9.9", 443))]
        with mock.patch.object(swu_login.socket, "getaddrinfo",
                               return_value=fake):
            mapping = swu_login.resolve_login_hosts(("a.cn", "b.cn"))
        self.assertEqual(mapping, {"a.cn": "9.9.9.9", "b.cn": "9.9.9.9"})

    def test_resolve_login_hosts_gives_up_gracefully(self):
        with mock.patch.object(swu_login.socket, "getaddrinfo",
                               side_effect=OSError("boom")), \
             mock.patch.object(swu_login.time, "sleep"):
            mapping = swu_login.resolve_login_hosts(("a.cn",), attempts=3)
        self.assertEqual(mapping, {})

    def test_idm_authorize_url_escapes_redirect(self):
        uaaap = "https://uaaap.swu.edu.cn/cas/login?service=x&originalRequestUrl=y"
        url = swu_login._idm_authorize_url(uaaap)
        self.assertTrue(url.startswith("http://idm.swu.edu.cn/am/oauth2/authorize?"))
        self.assertIn("client_id=7c1zoklojl9bbih6", url)
        self.assertIn("federalEnable=true", url)
        self.assertNotIn("originalRequestUrl=y&", url)  # 已被转义进 redirect_uri
        self.assertIn("redirect_uri=", url)

    def test_prepare_uaaap_session_requires_uaaap_redirect(self):
        class R:
            status_code = 200
            url = "https://of.swu.edu.cn/something"

        with mock.patch.object(swu_login, "new_session") as ns:
            ns.return_value.get.return_value = R()
            with self.assertRaises(swu_login.LoginError):
                swu_login._prepare_uaaap_session()


if __name__ == "__main__":
    unittest.main(verbosity=2)
