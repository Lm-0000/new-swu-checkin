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
import shutil
import socket
import tempfile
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
            ctx = _new_context(browser, cookies=uaaap_cookies)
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
            ctx = _new_context(browser)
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


def _new_context(browser, *, cookies: Optional[dict[str, str]] = None,
                 cookie_domain: str = "uaaap.swu.edu.cn"):
    """
    建一个"版本自洽"的浏览器上下文。

    为什么不能把 UA 写死：Playwright 自带的 Chromium 会随版本升级（实测已到
    160），而写死的 Chrome/131 与引擎真实版本、以及 UA 里的 HeadlessChrome
    标记都对不上，瑞数会直接按自动化流量处理（表现为页面空白 / HTTP 400）。
    这里取真实 UA，只把 "HeadlessChrome" 换成 "Chrome"，并用 init script
    让 JS 侧与请求头的 UA 保持一致。
    """
    probe = browser.new_context(locale="zh-CN",
                                viewport={"width": 1280, "height": 900})
    try:
        page = probe.new_page()
        page.goto("about:blank")
        real_ua = page.evaluate("navigator.userAgent") or DEFAULT_UA
    except Exception:  # pragma: no cover - 极端情况下退回默认 UA
        real_ua = DEFAULT_UA
    finally:
        try:
            probe.close()
        except Exception:
            pass
    ua = real_ua.replace("HeadlessChrome", "Chrome")
    ctx = browser.new_context(locale="zh-CN",
                              viewport={"width": 1280, "height": 900},
                              user_agent=ua)
    ctx.add_init_script(
        "Object.defineProperty(navigator, 'userAgent', {get: () => %r});" % ua)
    if cookies:
        ctx.add_cookies([
            {"name": name, "value": value, "domain": cookie_domain, "path": "/"}
            for name, value in cookies.items()
        ])
    return ctx


CHROME_CANDIDATES = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium-browser",
    "/usr/bin/chromium",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)


def find_chrome_path() -> str:
    """
    找一个"真实 Chrome"的可执行文件。

    GitHub Actions 的 ubuntu-latest 自带 google-chrome，本地一般装在
    Program Files；两者都不在时还能用 SWU_CHROME_PATH 显式指定。
    """
    env_path = (os.environ.get("SWU_CHROME_PATH") or "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path
    for path in CHROME_CANDIDATES:
        if os.path.isfile(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _read_dp_token(dp) -> str:
    """从 DrissionPage 当前页面读 localStorage/sessionStorage 里的 token。"""
    try:
        token = dp.run_js(
            "return localStorage.getItem('access_token') "
            "|| sessionStorage.getItem('access_token') || '';")
    except Exception:
        return ""
    return str(token or "").strip()


def _captcha_png_bytes(dp, *, timeout_s: float = 8.0) -> bytes:
    """
    取当前验证码的 PNG 字节。

    提交失败后页面会重绘，`#kaptchaImage` 的节点常处于"已换掉/没加载完"
    的状态，直接 save() 会报"该元素无可保存的内容"。这里改成在页面内用
    canvas 把它画出来再取 dataURL（同源，允许），并且等到图片真正加载完。
    """
    script = """
        var img = document.querySelector('#kaptchaImage');
        if (!img || !img.complete || !img.naturalWidth) return '';
        var c = document.createElement('canvas');
        c.width = img.naturalWidth;
        c.height = img.naturalHeight;
        c.getContext('2d').drawImage(img, 0, 0);
        return c.toDataURL('image/png');
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            data_url = dp.run_js(script) or ""
        except Exception:
            data_url = ""
        if data_url and "," in data_url:
            return base64.b64decode(data_url.split(",", 1)[-1])
        time.sleep(0.4)
    return b""


def _recognize_captcha(png: bytes) -> tuple[str, float]:
    """
    识别验证码，返回 (code, 置信度)。

    ddddocr 的 probability=True 会给出逐字符概率，取整体 confidence。
    有了置信度就能"认不准就换一张"，而不是拿猜的结果去撞——撞错一次
    整个登录页就废了（瑞数会把后续加载拦成空白页）。
    """
    ocr = _require_ocr()
    try:
        res = ocr.classification(png, probability=True)
    except Exception:  # pragma: no cover - 老版本 ddddocr 不支持 probability
        return (ocr.classification(png) or "").strip(), 0.0
    if isinstance(res, dict):
        code = str(res.get("text") or "").strip()
        try:
            confidence = float(res.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return code, confidence
    return str(res or "").strip(), 0.0


_ocr_beta_engine = None


def _require_ocr_beta():
    """ddddocr 的 beta 模型：和默认模型互补，用来做"双模型投票"。"""
    global _ocr_beta_engine
    if _ocr_beta_engine is None:
        try:
            import ddddocr

            _ocr_beta_engine = ddddocr.DdddOcr(show_ad=False, beta=True)
        except Exception:  # beta 不可用就退化成单模型
            _ocr_beta_engine = False
    return _ocr_beta_engine or None


def _get_confident_captcha(dp) -> str:
    """
    反复换图，直到"能读准"为止；读不准就不提交。

    只看置信度不够——实测 ddddocr 给出 1.00 也会认错，而提交错一次整个
    登录页就废了。所以再让 beta 模型独立读一遍，两个模型结果一致才提交。
    """
    last = ""
    for _ in range(MAX_CAPTCHA_READS):
        raw = _captcha_png_bytes(dp)
        if not raw:
            time.sleep(0.5)
            continue
        code, confidence = _recognize_captcha(raw)
        if len(code) != 4 or confidence < MIN_CAPTCHA_CONFIDENCE:
            last = code
            log.debug("验证码 %r 置信度 %.2f 偏低，换一张", code, confidence)
            _refresh_idm_captcha(dp)
            continue

        beta = _require_ocr_beta()
        if beta is not None:
            try:
                alt = (beta.classification(raw) or "").strip()
            except Exception:  # pragma: no cover
                alt = code
            if alt and alt != code:
                last = code
                log.info("两个模型结果不一致（%s / %s），换一张", code, alt)
                _refresh_idm_captcha(dp)
                continue

        log.info("验证码 %s（置信度 %.2f，双模型一致）", code, confidence)
        return code
    log.warning("连续 %d 张验证码都认不准（最后一张 %r）",
                MAX_CAPTCHA_READS, last)
    return ""


def _refresh_idm_captcha(dp) -> None:
    """
    在同一个登录页里换一张验证码（不重新加载页面）。

    重新加载登录页会被瑞数判成异常（整页空白），而点验证码图片只会触发
    页面自己的 getKaptcha()，代价小得多，是更接近真人的做法。
    """
    try:  # 验证码错误的提示是模态框，先关掉再点图
        for sel in ("text:确定", ".layui-layer-btn0", "@value=确定"):
            btn = dp.ele(sel, timeout=0.5)
            if btn:
                try:
                    btn.click()
                except Exception:
                    pass
                break
        img = dp.ele("#kaptchaImage", timeout=5)
        if img:
            try:
                img.click()  # 触发页面自己的 getKaptcha()
            except Exception:
                pass
        else:
            dp.run_js("getKaptcha && getKaptcha();")
    except Exception:  # pragma: no cover - 换图失败就按原图重试
        pass
    time.sleep(1.5)


def _click_unified_entry(dp, *, settle: float = LOGIN_SETTLE_SECONDS,
                         timeout: float = 30.0) -> bool:
    """
    在统一认证入口页点「统一认证登录」，进入 idm 账号密码页。

    跳转地址是瑞数脚本（/cas/tac/load.js 里的 _goLogin）在点击时动态生成的，
    所以这条路的会话服务端认；手工拼 idm 地址虽然也能渲染出表单，
    但提交时验证码怎么填都会被判"验证码输入不正确"。

    runner 上这一步偶尔会被拦（点完停在 uaaap，或整页空白），所以：
      · 先移动几次鼠标再点，避免"凭空出现的一次点击"被判定为非人类；
      · 点完没跳转就再点一次，最后用页面自己的 _goLogin() 兜底。
    """
    btn = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        btn = (dp.ele("@src=img/unified_button.png", timeout=2)
               or dp.ele("div.loginMethd", timeout=2))
        if btn:
            break
        time.sleep(0.5)
    if not btn:
        return False

    time.sleep(settle)  # 等瑞数脚本就绪，点太早下一页会被打成 400

    for approach in ("mouse", "mouse", "js"):
        try:
            if approach == "mouse":
                _human_like_move(dp, btn)
                btn.click()
            else:
                dp.run_js("_goLogin && _goLogin();")
        except Exception:  # pragma: no cover - 点击失败就换下一种
            log.debug("点击统一认证入口失败（%s）", approach)
        deadline = time.time() + min(timeout, 20.0)
        while time.time() < deadline:
            if dp.ele("#loginName", timeout=1):
                return True
            time.sleep(0.5)
        # 被拦后页面可能已经变空白，重新打开入口再试
        if not dp.ele("div.loginMethd", timeout=2):
            dp.get(CAS_ENTRY_URL)
            time.sleep(2.0)
            btn = (dp.ele("@src=img/unified_button.png", timeout=5)
                   or dp.ele("div.loginMethd", timeout=5))
            if not btn:
                break
    return False


def _human_like_move(dp, elem, *, steps: int = 4) -> None:
    """把鼠标分几步移到目标元素上，模拟真人移动轨迹。"""
    try:
        box = elem.rect.location
        size = elem.rect.size
        target_x = box[0] + size[0] / 2
        target_y = box[1] + size[1] / 2
        start_x, start_y = target_x - 180, target_y - 120
        for i in range(1, steps + 1):
            x = start_x + (target_x - start_x) * i / steps
            y = start_y + (target_y - start_y) * i / steps
            dp.actions.move_to((int(x), int(y)))
            time.sleep(0.12)
    except Exception:  # pragma: no cover - 移动失败不影响点击
        pass


def login_with_chrome(
    username: str,
    password: str,
    *,
    headless: bool = True,
    max_captcha_attempts: int = 4,
    token_wait_s: float = 25.0,
) -> str:
    """
    策略 0（最稳）：用真实 Chrome（DrissionPage 驱动）直开 idm 登录页登录。

    三个要点，缺一个就会失败（2026-12-20 实测）：
      1. 真实 Chrome 而不是 Playwright 自带 Chromium —— 后者的 UA/版本指纹
         与引擎不一致，瑞数会直接按自动化流量处理（页面空白 / HTTP 400）；
      2. 直接打开 idm 登录页，跳过点「统一认证登录」触发的 uaaap 重载，
         这一步现在常被拦成 400；
      3. 登录 POST 由页面自己的 JS 提交，瑞数的 $_ts/动态参数天然带上，
         不会像 requests 复刻表单那样被拦。
    验证码识别错误只刷新验证码重试，绝不重试密码（避免累计错误次数）。
    """
    try:
        from DrissionPage import ChromiumOptions, ChromiumPage
    except ImportError as exc:
        raise LoginUnavailable(
            "缺少 DrissionPage，无法用真实 Chrome 登录；"
            "请 pip install DrissionPage") from exc

    chrome_path = find_chrome_path()
    if not chrome_path:
        raise LoginUnavailable(
            "未找到 Chrome 可执行文件，无法用真实 Chrome 登录；"
            "可用 SWU_CHROME_PATH 指定路径")

    _require_ocr()  # 提前确认 OCR 依赖可用（缺了就抛 LoginUnavailable）
    profile_dir = tempfile.mkdtemp(prefix="swu-chrome-")

    co = ChromiumOptions()
    try:
        co.set_browser_path(chrome_path)
    except Exception:  # pragma: no cover
        log.warning("设置 Chrome 路径失败，交由 DrissionPage 自行查找")
    if hasattr(co, "headless"):
        co.headless(headless)
    else:  # pragma: no cover - DrissionPage 3.x
        co.set_headless(headless)
    for arg in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,900", "--disable-cache"):
        co.set_argument(arg)
    try:
        co.set_user_data_path(profile_dir)
    except Exception:  # pragma: no cover
        pass

    dp = ChromiumPage(co)
    last_error = "未提交登录表单"
    try:
        # 只加载一次登录页：实测同一 IP 短时间内重新加载会被瑞数判成异常
        # （整页空白），所以验证码识别错时只在**当前页面**换一张图重试。
        #
        # 入口优先走"点统一认证"（与真人一致，页面自己生成跳转地址）：
        # 直连拼出来的 idm 地址虽然能渲染出表单，但会话不被服务端认，
        # 表现就是验证码怎么填都被判"验证码输入不正确"。
        # 只有"点统一认证"这条路的会话会被服务端认（直连带 goto 的地址虽然
        # 能渲染表单，但验证码永远被判错误），所以两次都走点击入口，中间留
        # 足冷却时间——同一 IP 连点会被瑞数拦成 400/空白页。
        for page_attempt, entry in enumerate(("click", "click"), start=1):
            try:
                _prepare_uaaap_session()  # 顺便确认 uaaap 可达
            except LoginError as exc:
                last_error = f"访问统一认证入口失败：{exc}"
                log.warning(last_error)
                time.sleep(5)
                continue
            dp.get(CAS_ENTRY_URL if entry == "click" else _idm_login_url(
                _prepare_uaaap_session()[0]))
            if entry == "click":
                if not _click_unified_entry(dp):
                    last_error = "点「统一认证登录」后没有进入登录页（疑似被瑞数拦截）"
                    log.warning("%s，冷却 %d 秒后重试", last_error, 60 * page_attempt)
                    time.sleep(60 * page_attempt)
                    continue
            if not dp.ele("#loginName", timeout=20):
                last_error = "idm 登录页未渲染出登录框（疑似被瑞数拦截）"
                log.warning("%s，冷却 %d 秒后重试", last_error, 60 * page_attempt)
                time.sleep(60 * page_attempt)  # 越急着重试越被拦
                continue

            need_refill = True
            for captcha_try in range(1, max_captcha_attempts + 1):
                if need_refill:
                    dp.ele("#loginName").clear().input(username)
                    dp.ele("#password").clear().input(password)
                    need_refill = False

                code = _get_confident_captcha(dp)
                if not code:
                    last_error = "验证码多张都识别不确定，未提交"
                    break

                try:
                    cap = dp.ele("#validateCode", timeout=10)
                    cap.clear()
                    dp.actions.click(cap).type(code)
                    dp.run_js(
                        "var el=arguments[0];"
                        "el.dispatchEvent(new Event('input',{bubbles:true}));"
                        "el.dispatchEvent(new Event('change',{bubbles:true}));"
                        "el.dispatchEvent(new Event('blur',{bubbles:true}));", cap)
                    time.sleep(0.4)
                    button = (dp.ele("@style=vertical-align: top;", timeout=3)
                              or dp.ele(".btn.btn-default.blue", timeout=3)
                              or dp.ele("tag:input@type=submit", timeout=3))
                    if button:
                        button.click()
                    else:
                        dp.run_js("butOnClick && butOnClick();")
                except Exception as exc:
                    last_error = f"提交表单失败：{exc}"
                    log.warning(last_error)
                    need_refill = True
                    time.sleep(1.0)
                    continue
                time.sleep(2.0)

                seen = ""
                deadline = time.time() + token_wait_s
                while time.time() < deadline:
                    token = _read_dp_token(dp)
                    if token and token != seen:
                        seen = token
                        if validate_token(token):
                            log.info("统一认证自动登录成功（真实 Chrome 提交）")
                            return token
                    time.sleep(0.5)

                try:
                    body = dp.ele("tag:body").text or ""
                except Exception:
                    body = ""
                hint = _login_page_hint(body)
                if hint and ("密码" in hint or "锁定" in hint or "冻结" in hint):
                    raise LoginError(
                        f"统一认证登录失败：{hint}。请检查 SWU_USERNAME / "
                        "SWU_PASSWORD；不要反复重试，以免账号被锁定。")
                if _looks_like_captcha_error(body):
                    last_error = f"验证码识别错误（第 {captcha_try} 次）"
                    log.warning("%s，同一页面换图重试", last_error)
                    time.sleep(1.5)
                    continue

                last_error = f"登录未成功：{hint or (body[:80] or '页面空白')}"
                log.warning(last_error)
                need_refill = True
                break

            if dp.ele("#loginName", timeout=2):
                break  # 登录框还在，说明不是被拦，继续加载也没有意义
            time.sleep(45)
        raise LoginError(f"统一认证自动登录失败（真实 Chrome）：{last_error}")
    finally:
        try:
            dp.quit()
        except Exception:
            pass
        shutil.rmtree(profile_dir, ignore_errors=True)


def _idm_login_url(uaaap_url: str) -> str:
    """由 uaaap 登录页 URL 拼出 idm 用户名密码登录页地址。"""
    auth_url = _idm_authorize_url(uaaap_url)
    return (
        IDM_LOGIN_URL
        + "?realm=%2F&service=initService&goto="
        + urllib.parse.quote(auth_url, safe="")
    )


CAPTCHA_ERROR_HINTS = ("验证码输入不正确", "验证码不正确", "验证码错误")

# 验证码识别的置信度门槛：低于这个值就换一张，绝不提交（提交错一次
# 整个登录页就废了，只能等几分钟换新会话）
MIN_CAPTCHA_CONFIDENCE = 0.85
# 最多换多少张验证码来找一张认得准的（每张只是一次 GET，代价很小）
MAX_CAPTCHA_READS = 12


def _looks_like_captcha_error(text: str) -> bool:
    return any(kw in text for kw in CAPTCHA_ERROR_HINTS)


def _portal_token(page) -> str:
    """从门户页面读前端写入的 access_token（拿不到返回空串）。"""
    try:
        token = page.evaluate(
            "() => localStorage.getItem('access_token') "
            "|| sessionStorage.getItem('access_token') || ''")
    except Exception:  # 页面可能已关闭/跨域
        return ""
    return str(token or "").strip()


def login_with_idm_browser(
    username: str,
    password: str,
    *,
    headless: bool = True,
    max_captcha_attempts: int = 4,
    timeout_ms: int = 60000,
) -> str:
    """
    策略 0（首选）：直接打开 idm 用户名密码登录页，在浏览器里原生填表提交。

    为什么单独做一条路（2026-12-20 实测）：
      · 点「统一认证登录」会让 uaaap 页面自身重载，这一步现在常被瑞数打成
        HTTP 400（页面变空白），是无头环境下最主要的失败点；
      · 直接打开 idm 登录页可以完全跳过这次重载，页面正常渲染登录框；
      · 表单由页面自己的 JS 提交，瑞数需要的 $_ts/动态参数都在，
        不会像"用 requests 提交同一份表单"那样被拦成 400；
      · 验证码识别错误只刷新验证码重试，绝不重试密码（避免累计错误次数）。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise LoginUnavailable(
            "缺少 playwright，无法自动登录；"
            "请 pip install playwright && python -m playwright install chromium"
        ) from exc

    ocr = _require_ocr()
    uaaap_url, uaaap_cookies = _prepare_uaaap_session()
    login_url = _idm_login_url(uaaap_url)
    host_map = resolve_login_hosts()
    last_error = "未能提交登录表单"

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
            ctx = _new_context(browser, cookies=uaaap_cookies)
            page = ctx.new_page()
            page.goto(login_url, wait_until="domcontentloaded",
                      timeout=timeout_ms)
            page.wait_for_selector("#loginName", state="attached",
                                   timeout=timeout_ms)
            time.sleep(LOGIN_SETTLE_SECONDS)  # 等瑞数脚本/验证码就绪

            for attempt in range(1, max_captcha_attempts + 1):
                page.fill("#loginName", username)
                page.fill("#password", password)
                captcha = page.locator("#kaptchaImage").first
                try:
                    captcha.wait_for(state="visible", timeout=15000)
                except Exception as exc:
                    last_error = f"验证码图片未出现：{exc}"
                    log.warning(last_error)
                    break
                code = (ocr.classification(captcha.screenshot()) or "").strip()
                if not code:
                    log.warning("验证码识别为空，换一张重试")
                    continue
                page.fill("#validateCode", code)
                time.sleep(0.3)
                try:
                    with page.expect_navigation(timeout=timeout_ms):
                        page.press("#validateCode", "Enter")
                except Exception:
                    pass  # 未跳转说明登录被拒，下面按页面提示判断
                time.sleep(1.5)

                # 成功路径 A：已经落到门户，前端 JS 写入了 access_token
                for _ in range(20):
                    token = _portal_token(page)
                    if token and validate_token(token):
                        log.info("统一认证自动登录成功（浏览器内提交）")
                        return token
                    time.sleep(0.5)

                # 成功路径 B：URL 里已经带上了 CAS 票据
                ticket = _pick_ticket(page.url)
                if ticket:
                    session = new_session()
                    session.cookies.update(
                        {c["name"]: c["value"] for c in ctx.cookies()})
                    session.headers.update({
                        "User-Agent": page.evaluate("navigator.userAgent"),
                        "Referer": "https://of.swu.edu.cn/",
                    })
                    token = _exchange_ticket(session, ticket)
                    if validate_token(token):
                        log.info("统一认证自动登录成功（票据换取）")
                        return token
                    last_error = "换到的 token 校验不通过"
                    continue

                try:
                    body = page.evaluate(
                        "() => document.body ? document.body.innerText : ''") or ""
                except Exception:
                    body = ""
                hint = _login_page_hint(body)
                if hint and ("密码" in hint or "锁定" in hint or "冻结" in hint):
                    raise LoginError(
                        f"统一认证登录失败：{hint}。请检查 SWU_USERNAME / "
                        "SWU_PASSWORD；不要反复重试，以免账号被锁定。"
                    )
                last_error = f"登录未成功（第 {attempt} 次）：{hint or body[:80]!r}"
                log.warning(last_error)
                if _looks_like_captcha_error(body):
                    # 只换验证码，不重试密码
                    try:
                        page.locator("#kaptchaImage").first.click()
                    except Exception:
                        pass
                    time.sleep(1.2)
                    continue
                if page.locator("#loginName").count() == 0:
                    break  # 页面已不在登录框，重试也没意义
            raise LoginError(f"统一认证自动登录失败（浏览器内提交）：{last_error}")
        finally:
            try:
                browser.close()
            except Exception:
                pass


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

    # 首选"真实 Chrome 直开 idm 登录页"（最稳），其次 Playwright 同路径，
    # 再退回"点统一认证按钮"，最后"直连 idm + requests 提交"。
    strategies = ["chrome", "idm", "click", "direct"]
    for attempt in range(1, max_attempts + 1):
        strategy = strategies[min(attempt - 1, len(strategies) - 1)]
        if attempt > 1:
            time.sleep(5)  # 给瑞数/网关一点冷却时间
        log.info("统一认证自动登录：第 %d/%d 次尝试（策略 %s）",
                 attempt, max_attempts, strategy)
        if strategy == "chrome":
            try:
                return login_with_chrome(username, password, headless=headless)
            except LoginUnavailable as exc:
                log.warning("%s，改用 Playwright 策略", exc)
                last_error = str(exc)
                continue
            except LoginError as exc:
                last_error = str(exc)
                log.warning(last_error)
                continue
        if strategy == "idm":
            try:
                return login_with_idm_browser(
                    username, password, headless=headless, timeout_ms=timeout_ms)
            except LoginUnavailable:
                raise
            except LoginError as exc:
                last_error = str(exc)
                log.warning(last_error)
                continue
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
