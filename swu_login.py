#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学自动打卡 —— 登录 / token 获取

学校门户现状（2026-12 实测）：
  * CAS 登录页已迁到 uaaap.swu.edu.cn，套了瑞数动态防护 + 滑块验证码，
    CI 里的无头浏览器会被直接 400，因此**不在 CI 里做 CAS 登录**；
  * 但门户自身留了一个纯 HTTP 登录接口（RSA 密码 + 图形验证码），
    没有瑞数、没有滑块，可以完全自动化：
        GET  /fighter-middle/api/captcha  -> {base64, text}
        POST /fighter-middle/api/login    -> data 即 token
  该接口要求平台本地账号密码（并非所有同学设置过，属于可选加速项）。

因此 token 的解析优先级：
  1. 环境变量 / 参数显式给出的 token（CI 的 SWU_TOKEN，最稳）
  2. 本地缓存文件 .swu_token（本地调试方便）
  3. 平台本地账号密码自动登录（可选，纯 HTTP）
  4. 失败 -> 提示用本地工具 tools/local_login.py 半自动刷新（真人过验证码）

所有敏感信息只出现在内存与本地文件，绝不打印完整 token。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import time
import urllib.parse
from typing import Optional

import requests

from swu_des import encrypt

log = logging.getLogger("swu")

PLATFORM_BASE = "https://of.swu.edu.cn/gateway"
CAPTCHA_PATH = "/fighter-middle/api/captcha"
LOGIN_PATH = "/fighter-middle/api/login"
EXCHANGE_PATH = "/fighter-middle/api/integrate/uaap/cas/exchange-token"
IDM_LOGIN_URL = "https://idm.swu.edu.cn/am/UI/Login"

# 统一认证入口（浏览器打开它，登录成功后会带着 token 回到门户）
CAS_ENTRY_URL = (
    "https://of.swu.edu.cn/cas/oauth/login/SWU_CAS2_FEDERAL"
    "?service=https%3A%2F%2Fof.swu.edu.cn%2Fgateway%2Ffighter-middle%2Fapi"
    "%2Fintegrate%2Fuaap%2Fcas%2Fresolve-cas-return"
    "%3Fnext%3Dhttps%253A%252F%252Fof.swu.edu.cn%252F%2523%252FcasLogin"
    "%253Ffrom%253D%25252FappCenter"
)
# 门户首页，用于读取 localStorage 里的 access_token
PORTAL_URL = "https://of.swu.edu.cn/"

# 反检测参数：缺了 --disable-blink-features，瑞数会把页面/表单请求打成 HTTP 400
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]

# 登录链路涉及的域名（都解析到同一台服务器）
LOGIN_HOSTS = ("of.swu.edu.cn", "uaaap.swu.edu.cn", "idm.swu.edu.cn")

# 瑞数脚本加载完成后才能点「统一认证登录」，点太快会让下一页直接 400
LOGIN_SETTLE_SECONDS = 2.5
USER_PATH = "/fighter-middle/api/auth/user?appType=fighter-portal"

# 门户前端 js/app.*.js 里 $encryption 用的 RSA 公钥（PKCS#1 v1.5 + Base64）
RSA_PUBLIC_KEY_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCjzfeZ+RYcvccR7ODRdiCNJVHumzdHmcfksn8R1wh6J"
    "rpiKnMEviEfo3G/p40VYZVa/f2xk66T1o2bNxV36Ed1Y0YsPDMYVB7tXJTFqa1w2H+DU/aPrKOf3KWC"
    "fiuFFb6RjQWsezUe9EP8jWCK9Muw3c1hTaozMFLE3BGmsSbh1wIDAQAB"
)

TOKEN_FILE = os.environ.get("SWU_TOKEN_FILE", ".swu_token")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ============================== 异常 ==============================
class LoginError(Exception):
    """登录失败，message 面向用户。"""


class LoginUnavailable(LoginError):
    """自动登录条件不具备（缺依赖/缺密码），应引导人工处理。"""


# ============================== 依赖 ==============================
def _require_rsa():
    try:
        from Crypto.Cipher import PKCS1_v1_5
        from Crypto.PublicKey import RSA
    except ImportError as exc:  # pragma: no cover
        raise LoginUnavailable(
            "缺少 pycryptodome，无法加密密码；请 pip install pycryptodome"
        ) from exc
    return RSA, PKCS1_v1_5


_ocr_engine = None


def _require_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        try:
            import ddddocr
        except ImportError as exc:  # pragma: no cover
            raise LoginUnavailable(
                "缺少 ddddocr，无法识别验证码；请 pip install ddddocr"
            ) from exc
        _ocr_engine = ddddocr.DdddOcr(show_ad=False)
    return _ocr_engine


def encrypt_password(password: str) -> str:
    """按门户前端的做法用 RSA 公钥加密密码，返回 Base64 串。"""
    RSA, PKCS1_v1_5 = _require_rsa()
    key = RSA.import_key(base64.b64decode(RSA_PUBLIC_KEY_B64))
    cipher = PKCS1_v1_5.new(key)
    return base64.b64encode(cipher.encrypt(password.encode("utf-8"))).decode()


# ============================== 会话 ==============================
def new_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://of.swu.edu.cn",
        "Referer": "https://of.swu.edu.cn/",
    })
    return s


def validate_token(token: str, *, retries: int = 2) -> Optional[dict]:
    """用 /auth/user 校验 token：有效返回 subject，无效返回 None。"""
    if not token:
        return None
    s = new_session()
    last = None
    for attempt in range(retries + 1):
        try:
            resp = s.get(PLATFORM_BASE + USER_PATH,
                         headers={"fighter-auth-token": token}, timeout=(5, 20))
            data = resp.json()
            if data.get("code") == 200:
                return (data.get("data") or {}).get("subject") or {}
            last = data.get("msg") or f"code={data.get('code')}"
            if data.get("code") in (401, 403):
                return None  # 明确失效，不重试
        except (requests.Timeout, requests.ConnectionError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
        except ValueError:
            last = "响应不是 JSON"
    log.warning("token 校验失败：%s", last)
    return None


# ============================== 平台账号登录 ==============================
def fetch_captcha(session: requests.Session) -> tuple[str, bytes]:
    """取图形验证码，返回 (uuid, png字节)。"""
    resp = session.get(PLATFORM_BASE + CAPTCHA_PATH, timeout=(5, 20))
    try:
        data = resp.json()
    except ValueError as exc:
        raise LoginError(f"验证码接口返回异常：{resp.text[:120]}") from exc
    if data.get("code") != 200 or not (data.get("data") or {}).get("base64"):
        raise LoginError(f"获取验证码失败：{data.get('msg') or data}")
    payload = data["data"]
    uuid = str(payload.get("text") or "")
    image = payload["base64"]
    raw = base64.b64decode(image.split(",", 1)[-1])
    return uuid, raw


def login_with_password(
    username: str,
    password: str,
    *,
    max_attempts: int = 3,
    session: Optional[requests.Session] = None,
) -> str:
    """
    用"平台本地账号密码 + 图形验证码"换取 token（纯 HTTP）。

    安全约定：只有验证码识别问题才重试；一旦服务端明确提示账号或密码错误，
    立刻停止，避免把账号错误次数刷到锁定。
    """
    if not username or not password:
        raise LoginUnavailable("缺少平台账号或密码")
    ocr = _require_ocr()
    enc_password = encrypt_password(password)
    s = session or new_session()

    last_msg = ""
    for attempt in range(1, max_attempts + 1):
        uuid, image = fetch_captcha(s)
        code = (ocr.classification(image) or "").strip()
        if not code:
            log.warning("第 %d 次验证码识别为空，重试", attempt)
            continue
        body = {
            "username": username,
            "password": enc_password,
            "code": code,
            "remember": True,
            "uuid": uuid,
        }
        try:
            resp = s.post(PLATFORM_BASE + LOGIN_PATH, json=body, timeout=(5, 25))
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("第 %d 次登录请求异常：%s", attempt, exc)
            last_msg = str(exc)
            time.sleep(1.5 * attempt)
            continue

        msg = (data.get("msg") or "").strip()
        if data.get("code") == 200:
            token = data.get("data")
            if isinstance(token, dict):
                token = token.get("access_token") or token.get("token")
            token = str(token or "").strip()
            if not token:
                raise LoginError("登录接口返回成功但没有 token，接口可能已变更")
            if validate_token(token):
                log.info("平台账号登录成功")
                return token
            raise LoginError("登录返回的 token 校验不通过，请重试")

        last_msg = msg or str(data.get("code"))
        if "验证码" in msg:
            log.warning("验证码不正确（第 %d 次），换一张重试", attempt)
            time.sleep(0.8)
            continue
        # 账号/密码/锁定类错误：不重试
        raise LoginError(f"平台账号登录失败：{msg or data}")

    raise LoginError(f"平台账号登录失败（验证码多次未通过）：{last_msg}")


# ============================== 统一认证自动登录（浏览器 + HTTP 混合） ==============================
#
# 为什么是"混合"：
#   瑞数会拦截浏览器里对 /am/UI/Login 的表单提交（返回 HTTP 400），
#   但只要页面正常加载，它已经帮我们把 Cookie 和当次的 DES 密钥（#random）准备好了。
#   于是：浏览器只负责"打开登录页、拿密钥/验证码/Cookie"，
#   真正的登录 POST 和后续 CAS 回调链交给 requests —— 实测可以稳定拿到 token。


def _pick_ticket(url: str) -> str:
    """从回调 URL 的 query 或 hash 中取出 ST 票据。"""
    parsed = urllib.parse.urlparse(url)
    if "of.swu.edu.cn" not in parsed.netloc:
        return ""
    for part in (parsed.fragment, parsed.query):
        if not part:
            continue
        qs = part.split("?", 1)[-1]
        values = urllib.parse.parse_qs(qs).get("ticket") or []
        if values:
            return urllib.parse.unquote(values[0])
    return ""


def _build_login_payload(enc_user: str, enc_pass: str, goto: str,
                         code: str) -> dict:
    """构造 idm 登录表单的 POST 字段（与页面 form[name=Login] 一致）。"""
    return {
        "IDToken1": enc_user,
        "IDToken2": enc_pass,
        "IDToken3": "",
        "goto": goto,
        "gotoOnFail": "",
        "sunQueryParamsString": "cmVhbG09LyZzZXJ2aWNlPWluaXRTZXJ2aWNlJg==",
        "encoded": "true",
        "gx_charset": "UTF-8",
        "validateCode": code,
    }


def _login_page_hint(html: str) -> str:
    for kw in ("密码错误", "用户名或密码", "账号或密码", "锁定", "冻结",
               "验证码不正确", "验证码错误", "验证码输入不正确"):
        if kw in html:
            return kw
    return ""


def resolve_login_hosts(
    hosts: tuple[str, ...] = LOGIN_HOSTS,
    *,
    attempts: int = 3,
) -> dict[str, str]:
    """
    用系统解析器把登录域名解析成 IP。

    GitHub Runner 上 Chromium 自带的解析器偶尔会 ERR_NAME_NOT_RESOLVED，
    而 Python（系统 getaddrinfo）通常是好的。拿到 IP 后用
    --host-resolver-rules 固定映射，可绕开浏览器侧 DNS 抖动。
    """
    resolved: dict[str, str] = {}
    for host in hosts:
        for index in range(attempts):
            try:
                infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                if infos:
                    resolved[host] = infos[0][4][0]
                    log.debug("DNS %s -> %s", host, resolved[host])
                    break
            except OSError as exc:
                log.warning("解析 %s 失败（%d/%d）：%s", host, index + 1,
                            attempts, exc)
                if index + 1 < attempts:
                    time.sleep(1.5 * (index + 1))
    missing = [h for h in hosts if h not in resolved]
    if missing:
        log.warning("以下域名未能解析：%s", ", ".join(missing))
    return resolved


def build_browser_args(host_map: Optional[dict[str, str]] = None) -> list[str]:
    """在反检测参数基础上，追加固定 DNS 映射。"""
    args = list(BROWSER_ARGS)
    mapping = host_map if host_map is not None else {}
    if mapping:
        rules = ",".join(f"MAP {host} {ip}" for host, ip in mapping.items())
        args.append(f"--host-resolver-rules={rules}")
    return args


def _prepare_uaaap_session() -> tuple[str, dict[str, str]]:
    """
    用 requests 走一遍统一认证入口，拿到 uaaap 登录页 URL 和会话 Cookie。
    这一步不经过浏览器，不受瑞数对"页面内点击"的拦截影响。
    """
    session = new_session()
    try:
        resp = session.get(CAS_ENTRY_URL, timeout=(5, 25), allow_redirects=True)
    except requests.RequestException as exc:
        raise LoginError(f"访问统一认证入口失败（DNS/网络）：{exc}") from exc
    if "uaaap.swu.edu.cn" not in resp.url:
        raise LoginError(
            f"统一认证入口跳转异常（HTTP {resp.status_code}）：{resp.url[:120]}")
    cookies = {c.name: c.value for c in session.cookies}
    log.debug("uaaap 会话就绪：%d 个 Cookie", len(cookies))
    return resp.url, cookies


def _idm_authorize_url(uaaap_url: str) -> str:
    """由 uaaap 登录页 URL 拼出 idm 的 OAuth2 授权地址（等价于页面里的 goto）。"""
    return (
        "http://idm.swu.edu.cn/am/oauth2/authorize?service=initService"
        "&response_type=code&client_id=7c1zoklojl9bbih6"
        "&scope=uid+cn+userIdCode"
        "&redirect_uri=" + urllib.parse.quote(uaaap_url, safe="")
        + "&federalEnable=true&decision=Allow"
    )


def _open_login_page_direct(headless: bool, timeout_ms: int) -> dict:
    """
    策略 B：不点按钮，直接用 requests 拿到的 uaaap 会话拼出 idm 授权地址，
    让浏览器只打开 idm 登录页。用于策略 A（点击）被瑞数拦下时兜底。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise LoginUnavailable(
            "缺少 playwright，无法自动登录；"
            "请 pip install playwright && python -m playwright install chromium"
        ) from exc

    uaaap_url, uaaap_cookies = _prepare_uaaap_session()
    idm_url = _idm_authorize_url(uaaap_url)
    host_map = resolve_login_hosts()

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                headless=headless,
                ignore_default_args=["--enable-automation"],
                args=build_browser_args(host_map),
            )
        except Exception as exc:  # 浏览器未安装等
            raise LoginUnavailable(f"浏览器启动失败：{exc}") from exc
        try:
            ctx = browser.new_context(
                locale="zh-CN",
                viewport={"width": 1280, "height": 900},
                user_agent=DEFAULT_UA,
            )
            ctx.add_cookies([
                {"name": name, "value": value,
                 "domain": "uaaap.swu.edu.cn", "path": "/"}
                for name, value in uaaap_cookies.items()
            ])
            page = ctx.new_page()
            last_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    page.goto(idm_url, wait_until="domcontentloaded",
                              timeout=timeout_ms)
                    page.wait_for_selector("#loginName", state="attached",
                                           timeout=timeout_ms)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    log.warning("打开 idm 登录页失败（%d/2）：%s",
                                attempt + 1, exc)
                    time.sleep(2 * (attempt + 1))
            if last_error is not None:
                raise LoginError(
                    f"打开 idm 登录页失败：{last_error}。"
                    f"已解析域名：{host_map or '无'}"
                ) from last_error
            time.sleep(LOGIN_SETTLE_SECONDS)  # 等验证码 / 瑞数脚本就绪
            captcha = page.locator("#kaptchaImage").first
            captcha.wait_for(state="visible", timeout=15000)
            browser_cookies = {c["name"]: c["value"] for c in ctx.cookies()}
            return {
                "random": page.eval_on_selector("#random", "el => el.value"),
                "goto": page.eval_on_selector(
                    "form[name=Login] input[name=goto]", "el => el.value"),
                "captcha": captcha.screenshot(),
                "cookies": {**uaaap_cookies, **browser_cookies},
                "user_agent": page.evaluate("navigator.userAgent"),
            }
        finally:
            try:
                browser.close()
            except Exception:
                pass


def _open_login_page_click(headless: bool, timeout_ms: int) -> dict:
    """
    策略 A（默认）：打开统一认证入口 → 等瑞数脚本就绪 → 点「统一认证登录」
    → 进入 idm 账号密码页，收集 DES 密钥、goto、验证码、Cookie、UA。

    注意：点得太早会让 reload 被瑞数打成 400，所以必须先 settle 几秒。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise LoginUnavailable(
            "缺少 playwright，无法自动登录；"
            "请 pip install playwright && python -m playwright install chromium"
        ) from exc

    host_map = resolve_login_hosts()
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                headless=headless,
                ignore_default_args=["--enable-automation"],
                args=build_browser_args(host_map),
            )
        except Exception as exc:  # pragma: no cover
            raise LoginUnavailable(f"浏览器启动失败：{exc}") from exc
        try:
            ctx = browser.new_context(
                locale="zh-CN",
                viewport={"width": 1280, "height": 900},
                user_agent=DEFAULT_UA,
            )
            page = ctx.new_page()
            page.goto(CAS_ENTRY_URL, wait_until="domcontentloaded",
                      timeout=timeout_ms)
            page.wait_for_selector(
                "#loginName, div.loginMethd, img[src*='unified_button']",
                state="attached", timeout=timeout_ms)
            if page.locator("#loginName").count() == 0:
                time.sleep(LOGIN_SETTLE_SECONDS)  # 等瑞数 JS 完成
                for selector in ("div.loginMethd",
                                 "img[src*='unified_button']"):
                    locator = page.locator(selector).first
                    if locator.count():
                        locator.click()
                        break
                page.wait_for_selector("#loginName", state="attached",
                                       timeout=timeout_ms)
            time.sleep(LOGIN_SETTLE_SECONDS)
            captcha = page.locator("#kaptchaImage").first
            captcha.wait_for(state="visible", timeout=15000)
            return {
                "random": page.eval_on_selector("#random", "el => el.value"),
                "goto": page.eval_on_selector(
                    "form[name=Login] input[name=goto]", "el => el.value"),
                "captcha": captcha.screenshot(),
                "cookies": {c["name"]: c["value"] for c in ctx.cookies()},
                "user_agent": page.evaluate("navigator.userAgent"),
            }
        finally:
            try:
                browser.close()
            except Exception:
                pass


def _open_login_page(headless: bool, timeout_ms: int,
                     strategy: str = "click") -> dict:
    """按策略打开登录页：click（默认）或 direct（兜底）。"""
    if strategy == "direct":
        return _open_login_page_direct(headless, timeout_ms)
    return _open_login_page_click(headless, timeout_ms)


def _follow_to_ticket(session: requests.Session, location: str,
                      max_hops: int = 14) -> str:
    """跟着 CAS 回调链走，直到拿到门户的 ST 票据。"""
    url = location
    for _ in range(max_hops):
        resp = session.get(url, timeout=(5, 30), allow_redirects=False,
                           headers={"Referer": "https://of.swu.edu.cn/"})
        ticket = _pick_ticket(url)
        if ticket:
            return ticket
        loc = resp.headers.get("Location")
        if resp.status_code not in (301, 302, 303, 307) or not loc:
            # 若停在 uaaap 登录页，说明还没触发联邦换票；
            # 补上 federalEnable=true 再走一次（等价于页面点击后的 reload）。
            if ("uaaap.swu.edu.cn/cas/login" in url
                    and "federalEnable" not in url):
                url += ("&" if "?" in url else "?") + "federalEnable=true"
                continue
            return ""
        url = urllib.parse.urljoin(resp.url, loc)
    return ""


def _exchange_ticket(session: requests.Session, ticket: str) -> str:
    resp = session.get(
        PLATFORM_BASE + EXCHANGE_PATH,
        params={"token": ticket, "remember": "true"},
        headers={"Referer": "https://of.swu.edu.cn/"},
        timeout=(5, 30),
    )
    try:
        data = resp.json()
    except ValueError as exc:
        raise LoginError(f"换 token 接口返回非 JSON：{resp.text[:120]}") from exc
    token = data.get("data")
    if data.get("code") != 200 or not token:
        raise LoginError(f"换 token 失败：{data.get('msg') or data}")
    return str(token)


def login_with_cas_browser(
    username: str,
    password: str,
    *,
    headless: bool = True,
    max_attempts: int = 3,
    timeout_ms: int = 60000,
) -> str:
    """
    用统一认证账号密码自动换取 token。

    每次尝试：开一次浏览器 → 取随机密钥/验证码/Cookie → 关浏览器
              → requests POST 登录 → 跟 CAS 回调 → exchange-token。
    验证码识别错误会换一张重试；密码错误则立刻停止（避免累计错误次数）。
    """
    if not username or not password:
        raise LoginUnavailable("缺少统一认证账号或密码")
    ocr = _require_ocr()
    last_error = ""

    # 前两次用"点击统一认证"（正常路径），后面用"直连 idm"兜底
    strategies = ["click", "click", "direct", "direct"]
    for attempt in range(1, max_attempts + 1):
        strategy = strategies[min(attempt - 1, len(strategies) - 1)]
        if attempt > 1:
            time.sleep(5)  # 给瑞数/网关一点冷却时间
        log.info("统一认证自动登录：第 %d/%d 次尝试（策略 %s）",
                 attempt, max_attempts, strategy)
        try:
            page_data = _open_login_page(headless, timeout_ms, strategy)
        except LoginUnavailable:
            raise
        except Exception as exc:
            last_error = f"打开登录页失败：{exc}"
            log.warning(last_error)
            continue

        code = (ocr.classification(page_data["captcha"]) or "").strip()
        if not code:
            last_error = "验证码识别结果为空"
            log.warning(last_error)
            continue

        session = new_session()
        session.cookies.update(page_data["cookies"])
        session.headers.update({
            "User-Agent": page_data["user_agent"],
            "Origin": "https://idm.swu.edu.cn",
            "Referer": IDM_LOGIN_URL,
        })
        payload = _build_login_payload(
            encrypt(username, page_data["random"]),
            encrypt(password, page_data["random"]),
            page_data["goto"],
            code,
        )
        try:
            resp = session.post(IDM_LOGIN_URL, data=payload,
                                timeout=(5, 30), allow_redirects=False)
        except requests.RequestException as exc:
            last_error = f"登录请求异常：{exc}"
            log.warning(last_error)
            continue

        if resp.status_code == 200:
            hint = _login_page_hint(resp.text)
            if hint and ("密码" in hint or "锁定" in hint or "冻结" in hint):
                raise LoginError(
                    f"统一认证登录失败：{hint}。请检查 SWU_USERNAME / SWU_PASSWORD；"
                    "不要反复重试，以免账号被锁定。"
                )
            last_error = f"登录被拒绝（服务端提示：{hint or '无'}）"
            log.warning("验证码可能识别错误（%s），换一张重试", hint or "无提示")
            continue
        if resp.status_code != 302:
            last_error = f"登录接口返回 HTTP {resp.status_code}"
            log.warning(last_error)
            continue

        location = resp.headers.get("Location") or ""
        if not location:
            last_error = "登录成功但响应缺少跳转地址"
            continue
        try:
            ticket = _follow_to_ticket(
                session, urllib.parse.urljoin(resp.url, location))
            if not ticket:
                last_error = "CAS 回调链路未返回票据"
                log.warning(last_error)
                continue
            token = _exchange_ticket(session, ticket)
        except LoginError as exc:
            last_error = str(exc)
            log.warning(last_error)
            continue
        except requests.RequestException as exc:
            last_error = f"CAS 回调请求异常：{exc}"
            log.warning(last_error)
            continue

        if validate_token(token):
            log.info("统一认证自动登录成功")
            return token
        last_error = "换到的 token 校验不通过"
        log.warning(last_error)

    raise LoginError(f"统一认证自动登录失败（已尝试 {max_attempts} 次）：{last_error}")


# ============================== token 解析 ==============================
def read_cached_token(path: str = TOKEN_FILE) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except OSError:
        pass
    return ""


def write_cached_token(token: str, path: str = TOKEN_FILE) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(token.strip() + "\n")
        log.info("token 已写入本地缓存 %s", path)
    except OSError as exc:  # pragma: no cover
        log.warning("写入 token 缓存失败：%s", exc)


def resolve_token(
    *,
    explicit: str = "",
    username: str = "",
    password: str = "",
    platform_password: str = "",
    allow_browser_login: bool = True,
    allow_platform_login: bool = True,
    cache_path: str = TOKEN_FILE,
) -> tuple[str, str]:
    """
    返回 (token, 来源)，按优先级尝试：
      1. 显式传入的 token（命令行）
      2. 环境变量 SWU_TOKEN
      3. 本地缓存（.swu_token）
      4. 统一认证自动登录（SWU_USERNAME + SWU_PASSWORD，需要 playwright）
      5. 平台本地账号登录（SWU_PLATFORM_PASSWORD，可选）
    失败抛 LoginError。
    """
    candidates: list[tuple[str, str]] = []
    explicit = (explicit or "").strip()
    if explicit:
        candidates.append((explicit, "参数/环境变量"))
    env_token = (os.environ.get("SWU_TOKEN") or "").strip()
    if env_token and env_token != explicit:
        candidates.append((env_token, "环境变量 SWU_TOKEN"))
    cached = read_cached_token(cache_path)
    if cached and cached not in [c[0] for c in candidates]:
        candidates.append((cached, f"本地缓存 {cache_path}"))

    for token, source in candidates:
        subject = validate_token(token)
        if subject:
            log.info("使用 %s 的 token（学号 %s）", source, subject.get("username"))
            return token, source
        log.warning("%s 中的 token 已失效", source)

    # 统一认证自动登录：最通用的方式（学号 + CAS 密码）
    if allow_browser_login and username and password:
        log.info("token 不可用，尝试统一认证自动登录……")
        token = login_with_cas_browser(username, password)
        write_cached_token(token, cache_path)
        return token, "统一认证自动登录"

    # 平台本地账号：要求门户里单独设置过密码，部分同学可用
    if allow_platform_login and username and platform_password:
        log.info("尝试平台本地账号自动登录……")
        token = login_with_password(username, platform_password)
        write_cached_token(token, cache_path)
        return token, "平台账号自动登录"

    raise LoginUnavailable(
        "没有可用的 token，也无法自动登录。请任选其一：\n"
        "  · 配置 SWU_USERNAME + SWU_PASSWORD（统一认证账号密码）实现全自动登录；\n"
        "  · 配置 SWU_PLATFORM_PASSWORD（门户本地密码）作为备用；\n"
        "  · 本地运行 python tools/local_login.py 取 token，填入 Secret SWU_TOKEN。"
    )


# ============================== GitHub Secret 自动更新（可选） ==============================
def update_github_secret(
    repo: str,
    name: str,
    value: str,
    pat: str,
    *,
    api: str = "https://api.github.com",
) -> bool:
    """
    用 GitHub API 更新仓库 Secret（需 PAT 具备 Actions secrets 写权限）。
    依赖 PyNaCl 做 libsodium sealed box 加密。失败只告警，不影响打卡。
    """
    if not (repo and name and value and pat):
        return False
    try:
        from nacl import encoding, public
    except ImportError:
        log.warning("缺少 PyNaCl，跳过 GitHub Secret 自动更新")
        return False

    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "swu-auto-checkin",
    }
    try:
        key_resp = requests.get(
            f"{api}/repos/{repo}/actions/secrets/public-key",
            headers=headers, timeout=20, trust_env=False,
        )
        if key_resp.status_code != 200:
            log.warning("获取仓库公钥失败：HTTP %s %s",
                        key_resp.status_code, key_resp.text[:120])
            return False
        key_info = key_resp.json()
        pk = public.PublicKey(key_info["key"].encode(), encoding.Base64Encoder())
        sealed = public.SealedBox(pk).encrypt(value.encode())
        payload = {
            "encrypted_value": base64.b64encode(sealed).decode(),
            "key_id": key_info["key_id"],
        }
        put = requests.put(
            f"{api}/repos/{repo}/actions/secrets/{name}",
            headers=headers, json=payload, timeout=20, trust_env=False,
        )
        if put.status_code in (201, 204):
            log.info("已自动更新 GitHub Secret %s（下次运行免登录）", name)
            return True
        log.warning("更新 Secret 失败：HTTP %s %s",
                    put.status_code, put.text[:160])
        return False
    except (requests.RequestException, KeyError, ValueError) as exc:
        log.warning("更新 Secret 异常：%s", exc)
        return False


def maybe_sync_secret(token: str) -> bool:
    """当环境里配了 GH_PAT/GH_REPO 且允许时，把 token 写回仓库 Secret。"""
    if os.environ.get("SWU_SYNC_SECRET", "1") not in ("1", "true", "True"):
        return False
    if not (os.environ.get("GH_PAT") and os.environ.get("GH_REPO")):
        log.info("未配置 GH_PAT / GH_REPO，跳过 token 回写（下次运行仍需重新登录）")
        return False
    return update_github_secret(
        repo=(os.environ.get("GH_REPO") or "").strip(),
        name=(os.environ.get("SWU_TOKEN_SECRET_NAME") or "SWU_TOKEN").strip(),
        value=token,
        pat=(os.environ.get("GH_PAT") or "").strip(),
    )


def dump_debug(token: str) -> None:  # pragma: no cover - 调试辅助
    log.debug("token=%s", json.dumps(token[:4] + "..."))
