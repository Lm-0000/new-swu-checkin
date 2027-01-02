#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学新版「今日签到」定位打卡（ehallxgdt.swu.edu.cn/xsfwdt/sys/swmcqdkappswu）
单文件整合版：自动登录 + 查询 + 直接提交 + 回查；支持 xvfb 伪有头 / 无头模式。

固定提交位置从环境变量或命令行读取：
    SWU_LNG / SWU_LAT / SWU_ADDR
日志、state.json 对地址、经纬度、点位名称、ticket 做脱敏处理。
"""

from __future__ import annotations

import argparse
import ast
import base64
import builtins
import json
import logging
import math
import os
import re
import shutil
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

# 双保险：某些 DrissionPage 版本内部直接调用 literal_eval 但漏了 import
if not hasattr(builtins, "literal_eval"):
    builtins.literal_eval = ast.literal_eval

from DrissionPage import ChromiumOptions, ChromiumPage
from DrissionPage.errors import BaseError as DrissionError

log = logging.getLogger("swu.checkin")

ROOT = Path(__file__).resolve().parent
TARGET = "https://ehallxgdt.swu.edu.cn/xsfwdt/sys/swmcqdkappswu/*default/index.do"
TARGET_URL = TARGET
DEFAULT_PROFILE = ".browser_profile_dp"
DEFAULT_PROFILE_PATH = ROOT / DEFAULT_PROFILE

# 不硬编码地址/坐标，必须由环境变量或命令行提供
DEFAULT_LNG = ""
DEFAULT_LAT = ""
DEFAULT_ADDR = ""

BROWSER_ARGS = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-blink-features=AutomationControlled",
    "--disable-cache",
    "--window-size=1920,1080",
    "--disable-features=IsolateOrigins,site-per-process",
)
HEADLESS_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)
CHROME_CANDIDATES = (
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
CAPTCHA_ERROR_HINTS = ("验证码输入不正确", "验证码不正确", "验证码错误")
MIN_CAPTCHA_CONFIDENCE = 0.85
MAX_CAPTCHA_READS = 12

APP_READY_JS = """(async () => {
  try {
    const r = await fetch(
      '/xsfwdt/sys/swmcqdkappswu/MobileJrqdController/getKqInfo.do',
      {method: 'POST', credentials: 'include',
       headers: {'Content-Type': 'application/x-www-form-urlencoded'},
       body: 'data=%7B%7D'});
    const j = await r.json();
    return r.status === 200 && j.code === '0';
  } catch (e) {
    return false;
  }
})()"""

CAPTCHA_JS = """
    var img = document.querySelector('#kaptchaImage');
    if (!img || !img.complete || !img.naturalWidth) return '';
    var c = document.createElement('canvas');
    c.width = img.naturalWidth;
    c.height = img.naturalHeight;
    c.getContext('2d').drawImage(img, 0, 0);
    return c.toDataURL('image/png');
"""

GET_KQ_JS = """(async () => {
  const url = '/xsfwdt/sys/swmcqdkappswu/MobileJrqdController/getKqInfo.do';
  const r = await fetch(url, {
    method: 'POST',
    credentials: 'include',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: 'data=' + encodeURIComponent(JSON.stringify({}))
  });
  return {status: r.status, text: await r.text()};
})()"""

SUBMIT_KQ_JS_TEMPLATE = """(async () => {
  const url = '/xsfwdt/sys/swmcqdkappswu/MobileJrqdController/addKqInfo.do';
  const param = %s;
  const r = await fetch(url, {
    method: 'POST',
    credentials: 'include',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: 'data=' + encodeURIComponent(JSON.stringify(param))
  });
  return {status: r.status, text: await r.text()};
})()"""

PAGE_STATE_JS = """(() => {
  const btn = document.querySelector('.action-button');
  const text = btn ? btn.innerText.replace(/\\s+/g, ' ').trim() : '';
  const lines = document.body.innerText.split('\\n');
  const idx = lines.findIndex(l => l.includes('当前位置'));
  return {
    url: location.href,
    title: document.title,
    text: document.body.innerText.slice(0, 2000),
    curLng: window.curlng,
    curLat: window.curlat,
    curAddress: idx >= 0 && lines[idx + 1] ? lines[idx + 1].trim() : '',
    hasRefresh: !!document.querySelector('.van-icon-replay'),
    actionButtonText: text,
    canSign: !!document.querySelector('.action-button:not(.disabled)') && text.includes('立即打卡')
  };
})()"""

_ocr_engine = None
_ocr_beta_engine = None


# ---------------------------------------------------------------------------
# 脱敏工具
# ---------------------------------------------------------------------------

def _mask_url(url: str) -> str:
    u = re.sub(r'(ticket=)[^&]+', r'\1***', str(url or ""))
    u = re.sub(r'(code=)[^&]+', r'\1***', u)
    return u[:240]


def _mask_id(value: str) -> str:
    s = str(value or "")
    if len(s) <= 4:
        return "***"
    return s[:4] + "***"


def _mask_sensitive(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("QDDD", "QDDZ", "curAddress", "text", "raw"):
                out[k] = "<已隐藏>"
            elif k in ("JDZB", "WDZB", "curLng", "curLat"):
                out[k] = "<已隐藏>"
            elif k == "DDDM":
                out[k] = _mask_id(v)
            elif k == "url":
                out[k] = _mask_url(str(v or ""))
            else:
                out[k] = _mask_sensitive(v)
        return out
    if isinstance(obj, list):
        return [_mask_sensitive(x) for x in obj]
    return obj


def sanitize_result(data: dict, state: dict) -> dict:
    return {
        "data": _mask_sensitive(data),
        "page": _mask_sensitive(state),
    }


# ---------------------------------------------------------------------------
# 浏览器与页面基础工具
# ---------------------------------------------------------------------------

def find_chrome_path() -> str:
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


def ensure_location_permission(profile_dir: Path) -> None:
    prefs = profile_dir / "Default" / "Preferences"
    if not prefs.is_file():
        return
    try:
        data = json.loads(prefs.read_text(encoding="utf-8", errors="ignore"))
        geo = (data.setdefault("profile", {})
                   .setdefault("content_settings", {})
                   .setdefault("exceptions", {})
                   .setdefault("geolocation", {}))
        stamp = str(int((time.time() + 11644473600) * 1000000))
        for origin in ("https://ehallxgdt.swu.edu.cn:443,*", "https://ehallxgdt.swu.edu.cn,*"):
            geo[origin] = {"setting": 1, "last_modified": stamp}
        prefs.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def build_options(profile_dir: Path, background: bool = False,
                  headless: bool = False) -> ChromiumOptions:
    ensure_location_permission(profile_dir)
    co = ChromiumOptions()

    chrome = find_chrome_path()
    if chrome:
        co.set_browser_path(chrome)

    # 固定调试端口，让 DrissionPage 自动生成 127.0.0.1:9222
    co.set_local_port(9222)

    for arg in BROWSER_ARGS:
        co.set_argument(arg)

    if headless:
        co.set_argument("--headless=new")
        co.set_argument("--disable-software-rasterizer")
        co.set_argument("--hide-scrollbars")
        co.set_argument(f"--user-agent={HEADLESS_UA}")
    elif background:
        co.set_argument("--window-position=-32000,-32000")

    profile_dir.mkdir(parents=True, exist_ok=True)
    co.set_user_data_path(str(profile_dir.resolve()))
    return co


def open_page(profile: Path, background: bool = False,
              headless: bool = False) -> ChromiumPage:
    dp = ChromiumPage(build_options(profile, background, headless))
    dp.get(TARGET)
    return dp


def page_text(dp: ChromiumPage) -> str:
    try:
        return str(dp.ele("tag:body", timeout=1).text or "")
    except DrissionError:
        return ""


def find_ele(dp: ChromiumPage, selector: str, timeout: float):
    try:
        return dp.ele(selector, timeout=timeout)
    except DrissionError:
        return None


def is_checkin_ready(dp: ChromiumPage) -> bool:
    parts = urlsplit(str(dp.url or ""))
    if parts.hostname != "ehallxgdt.swu.edu.cn" or "swmcqdkappswu" not in parts.path:
        return False
    try:
        return bool(dp.run_js(APP_READY_JS, as_expr=True))
    except DrissionError:
        return False


def wait_app_ready(dp: ChromiumPage, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_checkin_ready(dp):
            return True
        url = str(dp.url or "")
        if "uaaap.swu.edu.cn" in url or "idm.swu.edu.cn" in url:
            return False
        time.sleep(0.4)
    return is_checkin_ready(dp)


def wait_page_dom(dp: ChromiumPage, timeout: float = 12.0,
                  expect_in_time: bool = True) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        btn = find_ele(dp, "css:.action-button", timeout=0.5)
        if btn:
            text = str(btn.text or "")
            if text and (not expect_in_time or "不在打卡时间内" not in text):
                return
        time.sleep(0.3)


def wait_location_settled(dp: ChromiumPage, timeout: float = 12.0) -> dict:
    deadline = time.time() + timeout
    state = page_state(dp)
    while time.time() < deadline:
        state = page_state(dp)
        if state.get("curLng") and state.get("curLat"):
            break
        time.sleep(0.3)
    else:
        return state
    settle_deadline = time.time() + 3.0
    while time.time() < settle_deadline:
        state = page_state(dp)
        text = state.get("actionButtonText", "")
        if state.get("canSign") or any(k in text for k in ("今日已打卡", "不在打卡时间内")):
            break
        time.sleep(0.3)
    return state


def approx_distance_m(lng1, lat1, lng2, lat2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = p2 - p1
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


# ---------------------------------------------------------------------------
# 自动登录：DrissionPage + ddddocr 双模型验证码
# ---------------------------------------------------------------------------

def _require_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        try:
            import ddddocr
        except ImportError as exc:
            raise RuntimeError("缺少 ddddocr，请执行 pip install ddddocr") from exc
        _ocr_engine = ddddocr.DdddOcr(show_ad=False)
    return _ocr_engine


def _require_ocr_beta():
    global _ocr_beta_engine
    if _ocr_beta_engine is None:
        try:
            import ddddocr
            _ocr_beta_engine = ddddocr.DdddOcr(show_ad=False, beta=True)
        except (ImportError, ValueError):
            _ocr_beta_engine = False
    return _ocr_beta_engine or None


def _captcha_png_bytes(dp: ChromiumPage, *, timeout_s: float = 8.0) -> bytes:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            data_url = dp.run_js(CAPTCHA_JS) or ""
        except DrissionError:
            data_url = ""
        if data_url and "," in data_url:
            return base64.b64decode(data_url.split(",", 1)[-1])
        time.sleep(0.4)
    return b""


def _recognize_captcha(png: bytes) -> tuple[str, float]:
    ocr = _require_ocr()
    try:
        res = ocr.classification(png, probability=True)
    except (TypeError, ValueError):
        return str(ocr.classification(png) or "").strip(), 0.0
    if isinstance(res, dict):
        code = str(res.get("text") or "").strip()
        try:
            confidence = float(res.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return code, confidence
    return str(res or "").strip(), 0.0


def _refresh_idm_captcha(dp: ChromiumPage) -> None:
    try:
        for sel in ("text:确定", ".layui-layer-btn0", "@value=确定"):
            btn = dp.ele(sel, timeout=0.5)
            if btn:
                try:
                    btn.click()
                except DrissionError:
                    pass
                break
        img = dp.ele("#kaptchaImage", timeout=5)
        if img:
            try:
                img.click()
            except DrissionError:
                pass
        else:
            dp.run_js("getKaptcha && getKaptcha();")
    except DrissionError:
        pass
    time.sleep(1.5)


def _get_confident_captcha(dp: ChromiumPage) -> str:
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
                alt = str(beta.classification(raw) or "").strip()
            except (TypeError, ValueError):
                alt = code
            if alt and alt != code:
                last = code
                log.info("两个模型结果不一致（%s / %s），换一张", code, alt)
                _refresh_idm_captcha(dp)
                continue
        log.info("验证码 %s（置信度 %.2f，双模型一致）", code, confidence)
        return code
    log.warning("连续 %d 张验证码都认不准（最后一张 %r）", MAX_CAPTCHA_READS, last)
    return ""


def _human_like_move(dp: ChromiumPage, elem, *, steps: int = 4) -> None:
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
    except DrissionError:
        pass


def _click_unified_entry(dp: ChromiumPage, *, settle: float = 1.0,
                         timeout: float = 20.0) -> bool:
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

    time.sleep(settle)

    for approach in ("mouse", "mouse", "js"):
        try:
            if approach == "mouse":
                _human_like_move(dp, btn)
                btn.click()
            else:
                dp.run_js("_goLogin && _goLogin();")
        except DrissionError:
            log.debug("点击统一认证入口失败（%s）", approach)
        deadline = time.time() + min(timeout, 20.0)
        while time.time() < deadline:
            if dp.ele("#loginName", timeout=1):
                return True
            time.sleep(0.5)
        if not dp.ele("div.loginMethd", timeout=2):
            dp.get(TARGET)
            time.sleep(2.0)
            btn = (dp.ele("@src=img/unified_button.png", timeout=5)
                   or dp.ele("div.loginMethd", timeout=5))
            if not btn:
                break
    return False


def _login_page_hint(body: str) -> str:
    for kw in ("密码错误", "用户名或密码", "账号或密码", "锁定", "冻结",
               "验证码不正确", "验证码错误", "验证码输入不正确"):
        if kw in body:
            return kw
    return ""


def _looks_like_captcha_error(text: str) -> bool:
    return any(kw in text for kw in CAPTCHA_ERROR_HINTS)


def submit_login(dp: ChromiumPage, username: str, password: str,
                 max_captcha_attempts: int) -> tuple[bool, str]:
    last_error = "未提交登录表单"
    need_refill = True
    for attempt in range(1, max_captcha_attempts + 1):
        if need_refill:
            user_ele = dp.ele("#loginName", timeout=8)
            pass_ele = dp.ele("#password", timeout=8)
            if not user_ele or not pass_ele:
                return False, "登录页缺少账号或密码输入框（可能被瑞数拦截）"
            # 修复：clear() 返回 None，不能链式 .input()
            user_ele.clear()
            user_ele.input(username)
            pass_ele.clear()
            pass_ele.input(password)
            need_refill = False

        code = _get_confident_captcha(dp)
        if not code:
            last_error = "连续多张验证码都识别不确定，未提交"
            break

        cap = dp.ele("#validateCode", timeout=8)
        if not cap:
            return False, "登录页缺少验证码输入框"
        cap.clear()
        dp.actions.click(cap).type(code)
        dp.run_js(
            "var el=arguments[0];"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "el.dispatchEvent(new Event('blur',{bubbles:true}));", cap)

        button = (dp.ele("@style=vertical-align: top;", timeout=2)
                  or dp.ele(".btn.btn-default.blue", timeout=2)
                  or dp.ele("tag:input@type=submit", timeout=2))
        if button:
            button.click()
        else:
            dp.run_js("butOnClick && butOnClick();")

        deadline = time.time() + 40.0
        oauth_retries = 0
        while time.time() < deadline:
            if is_checkin_ready(dp):
                return True, f"第 {attempt} 次提交成功（验证码 {code}）"

            cur_url = str(dp.url or "")
            if "idm.swu.edu.cn" in cur_url or "oauth2/authorize" in cur_url:
                oauth_retries += 1
                if oauth_retries in (10, 22):
                    print(f"[提示] 停留在 IDM/OAuth2，尝试重新访问应用入口（第 {oauth_retries // 10} 次）")
                    try:
                        dp.get(TARGET)
                    except DrissionError:
                        pass
            time.sleep(0.4)

        body = page_text(dp)
        hint = _login_page_hint(body)
        if hint and any(k in hint for k in ("密码", "锁定", "冻结", "账号")):
            return False, f"统一认证拒绝登录：{hint}（请检查账号密码，勿反复重试）"
        if _looks_like_captcha_error(body):
            last_error = f"验证码错误（第 {attempt} 次，识别为 {code}）"
            print(f"[提示] {last_error}，在当前页面换图重试")
            _refresh_idm_captcha(dp)
            continue

        cur_url = _mask_url(str(dp.url or ""))
        try:
            title = str(dp.title or "")
        except Exception:
            title = ""
        snippet = body[:100].strip() if body else "页面空白"
        extra = ""
        if "oauth2/authorize" in str(dp.url):
            extra = " [停留在 OAuth2 授权页]"
        last_error = (
            f"第 {attempt} 次提交未进入打卡页：{hint or snippet}"
            f"（url={cur_url}, title={title!r}, body_len={len(body)}）{extra}"
        )
        print(f"[提示] {last_error}")

        if not dp.ele("#loginName", timeout=1):
            time.sleep(3.0)
            if is_checkin_ready(dp):
                return True, f"第 {attempt} 次提交成功（延迟跳转，验证码 {code}）"
            try:
                shot_path = ROOT / "login_fail.png"
                dp.get_screenshot(path=str(shot_path), full_page=False)
                print(f"[诊断] 已保存失败截图：{shot_path.name}")
            except Exception:
                pass
            break
        need_refill = True
    return False, last_error


def _run_login(dp: ChromiumPage, username: str, password: str,
               max_captcha_attempts: int, settle_seconds: float) -> tuple[bool, str]:
    t0 = time.monotonic()
    print(f"打开新版入口：{TARGET}")
    dp.get(TARGET)

    deadline = time.time() + 20.0
    login_ready = False
    while time.time() < deadline:
        if dp.ele("#loginName", timeout=0.8):
            login_ready = True
            break
        if dp.ele("@src=img/unified_button.png", timeout=0.8) or dp.ele("div.loginMethd", timeout=0.8):
            break
        if is_checkin_ready(dp):
            return True, "已有有效登录态，直接进入打卡页"
        time.sleep(0.3)

    if not login_ready:
        print("点击「统一认证登录」进入账号密码页……")
        if not _click_unified_entry(dp, settle=settle_seconds, timeout=20.0):
            return False, "点击「统一认证登录」后未进入 idm 登录页（疑似被瑞数拦截，稍后重试）"

    if not dp.ele("#loginName", timeout=5):
        return False, "未渲染出账号密码登录框"

    _require_ocr()
    ok, msg = submit_login(dp, username, password, max_captcha_attempts)
    if ok:
        elapsed = time.monotonic() - t0
        print(f"登录成功，耗时 {elapsed:.1f}s，页面：{_mask_url(dp.url)[:140]}")
    return ok, msg


def login_session(username: str, password: str, *,
                  background: bool = False,
                  profile: Path = DEFAULT_PROFILE_PATH,
                  max_captcha_attempts: int = 5, settle_seconds: float = 1.0,
                  headless: bool = False
                  ) -> tuple[ChromiumPage | None, bool, str]:
    profile.mkdir(parents=True, exist_ok=True)
    dp = None
    try:
        dp = ChromiumPage(build_options(profile, background, headless))
        ok, msg = _run_login(dp, username, password, max_captcha_attempts, settle_seconds)
    except Exception as exc:
        ok, msg = False, f"浏览器登录过程异常：{exc}"
        traceback.print_exc()
    if not ok:
        if dp is not None:
            try:
                dp.quit()
            except Exception:
                pass
        return None, False, msg
    return dp, True, msg


def login(username: str, password: str, *,
          background: bool = False,
          profile: Path = DEFAULT_PROFILE_PATH,
          max_captcha_attempts: int = 5, settle_seconds: float = 1.0,
          headless: bool = False) -> tuple[bool, str]:
    dp, ok, msg = login_session(
        username, password, background=background, profile=profile,
        max_captcha_attempts=max_captcha_attempts, settle_seconds=settle_seconds,
        headless=headless,
    )
    if dp is not None:
        try:
            dp.quit()
        except DrissionError:
            pass
    return ok, msg


def auto_login(profile: Path, background: bool, username: str, password: str,
               max_captcha_attempts: int = 5, settle_seconds: float = 1.0,
               headless: bool = False
               ) -> tuple[ChromiumPage | None, bool, str]:
    if not username or not password:
        return None, False, "自动登录需要 SWU_USERNAME / SWU_PASSWORD 或 --username / --password"
    return login_session(
        username, password, background=background, profile=profile,
        max_captcha_attempts=max_captcha_attempts, settle_seconds=settle_seconds,
        headless=headless,
    )


# ---------------------------------------------------------------------------
# 查询与直接提交
# ---------------------------------------------------------------------------

def call_get_kq(dp: ChromiumPage) -> dict:
    try:
        res = dp.run_js(GET_KQ_JS, as_expr=True)
    except DrissionError as exc:
        return {"error": f"执行页面请求失败：{exc}"}
    if not isinstance(res, dict):
        return {"error": "页面请求未返回数据（可能被瑞数拦截）"}
    if res.get("status") != 200:
        return {"error": f"HTTP {res.get('status')}"}
    try:
        body = json.loads(res["text"])
    except ValueError:
        return {"error": "响应不是 JSON（可能被瑞数拦截）"}
    if body.get("code") != "0":
        return {"error": body.get("msg") or "接口返回非成功", "raw": body}
    return body.get("data") or {}


def page_state(dp: ChromiumPage) -> dict:
    try:
        res = dp.run_js(PAGE_STATE_JS, as_expr=True)
    except DrissionError:
        return {"url": str(dp.url or ""), "title": "", "text": ""}
    return res if isinstance(res, dict) else {"url": str(dp.url or ""), "title": "", "text": ""}


def print_status(data: dict, state: dict) -> None:
    cfg = data.get("CONFIG_INFO") or {}
    qd = data.get("QD_INFO") or {}
    dd_list = data.get("DD_LIST") or []
    print(f"时间       : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"页面       : {state.get('title') or '(未加载)'}")
    print(f"服务端窗口 : IN_TIME={cfg.get('IN_TIME')}  {cfg.get('DKKSSJ', '?')}-{cfg.get('DKJSSJ', '?')}"
          f"  延迟至 {cfg.get('YCDKJSSJ', '?')}  日期 {cfg.get('CZRQ', '?')}")
    print(f"今日签到   : HAS_QD={qd.get('HAS_QD')} ({'已签到' if str(qd.get('HAS_QD')) == '1' else '未签到'})")
    print(f"打卡地点   : 共 {len(dd_list)} 个点位（名称/坐标已隐藏，范围 "
          f"{dd_list[0].get('YXFW', '?') if dd_list else '?'}m）")
    cur_lng, cur_lat = state.get("curLng"), state.get("curLat")
    if cur_lng and cur_lat:
        print("页面定位   : 已获取（经纬度与地址已隐藏）")
    else:
        print("页面定位   : 未获取")
    if state.get("actionButtonText"):
        print(f"打卡按钮   : {state['actionButtonText']}"
              f"{'（可点）' if state.get('canSign') else '（不可点）'}")
    if data.get("error"):
        print(f"异常       : {data['error']}")


def submit_direct(dp: ChromiumPage, lng: str, lat: str, addr: str,
                  dddm: str = "") -> tuple[bool, str]:
    if not (lng and lat and addr):
        return False, "缺少固定位置配置（SWU_LNG / SWU_LAT / SWU_ADDR 或 --lng/--lat/--addr）"

    data = call_get_kq(dp)
    dd_list = data.get("DD_LIST") or []
    if not dd_list:
        return False, "getKqInfo 未返回 DD_LIST，无法确定 DDDM"

    target = None
    if dddm:
        target = next((d for d in dd_list if str(d.get("DDDM")) == str(dddm)), None)
        if not target:
            return False, "指定的 DDDM 不在 DD_LIST 中"
    else:
        target = next((d for d in dd_list if addr and addr in str(d.get("QDDD", ""))), None)
        if not target:
            target = min(
                dd_list,
                key=lambda d: approx_distance_m(lng, lat, d.get("JDZB", 0), d.get("WDZB", 0)),
            )
            dist = approx_distance_m(lng, lat, target.get("JDZB", 0), target.get("WDZB", 0))
            yxfw = float(target.get("YXFW", 150))
            if dist > yxfw:
                return False, f"固定坐标距所有点位都超过 {yxfw}m（最近约 {dist:.0f}m）"

    if not target:
        return False, "未能在 DD_LIST 中匹配到点位"

    dddm_val = str(target.get("DDDM"))
    param = {
        "DDDM": dddm_val,
        "QDDZ": addr,
        "JDZB": str(lng),
        "WDZB": str(lat),
    }
    print(f"提交参数：DDDM={_mask_id(dddm_val)}  QDDZ/经纬度已隐藏")

    script = SUBMIT_KQ_JS_TEMPLATE % json.dumps(param, ensure_ascii=False)
    try:
        res = dp.run_js(script, as_expr=True)
    except DrissionError as exc:
        return False, f"提交请求执行失败：{exc}"
    if not isinstance(res, dict):
        return False, "提交请求未返回数据（可能被瑞数拦截）"
    if res.get("status") != 200:
        return False, f"提交失败 HTTP {res.get('status')}"
    try:
        body = json.loads(res["text"])
    except ValueError:
        return False, "提交响应非 JSON（可能被瑞数拦截）"
    if body.get("code") != "0":
        return False, f"提交被拒: {body.get('msg') or '未知错误'}"

    for _ in range(10):
        time.sleep(1)
        after = call_get_kq(dp)
        if str((after.get("QD_INFO") or {}).get("HAS_QD")) == "1":
            return True, "已回查确认：HAS_QD=1（已签到）"
    return False, "提交返回成功但回查 HAS_QD 仍非 1"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="新版 ehallxgdt 今日签到（脱敏版）")
    ap.add_argument("--dry-run", action="store_true", help="只读查询，不提交签到")
    ap.add_argument("--submit", action="store_true",
                    help="兼容旧参数：现在默认就会提交，无需再传")
    ap.add_argument("--wait", type=int, default=0,
                    help="最多等待 N 分钟直到进入打卡时段")
    ap.add_argument("--interval", type=int, default=60, help="等待轮询间隔秒数，默认 60")
    ap.add_argument("--profile", default=DEFAULT_PROFILE,
                    help=f"浏览器用户数据目录，默认 {DEFAULT_PROFILE}")
    ap.add_argument("--username", default="", help="学号（默认读环境变量 SWU_USERNAME）")
    ap.add_argument("--password", default="", help="统一认证密码（默认读环境变量 SWU_PASSWORD）")
    ap.add_argument("--auto-login", action="store_true", help="兼容旧参数：默认已启用自动登录")
    ap.add_argument("--manual", action="store_true", help="禁用自动登录（要求已有登录态）")
    ap.add_argument("--background", action="store_true",
                    help="后台运行：有头模式把窗口移出屏幕")
    ap.add_argument("--headless", action="store_true",
                    help="无头模式（GitHub Actions 等无 GUI 环境用）")
    ap.add_argument("--attempts", type=int, default=5, help="验证码提交最多重试次数")
    ap.add_argument("--settle", type=float, default=1.0, help="瑞数脚本就绪等待秒数，默认 1.0")
    ap.add_argument("--out", default="", help="把脱敏后的状态 JSON 保存到指定文件")
    ap.add_argument("--lng", default="", help="提交经度（优先读环境变量 SWU_LNG）")
    ap.add_argument("--lat", default="", help="提交纬度（优先读环境变量 SWU_LAT）")
    ap.add_argument("--addr", default="", help="提交地址（优先读环境变量 SWU_ADDR）")
    ap.add_argument("--dddm", default="", help="直接指定点位编号（默认按 addr/坐标匹配 DD_LIST）")
    args = ap.parse_args(argv)

    profile = ROOT / args.profile
    profile.mkdir(parents=True, exist_ok=True)
    username = (args.username or os.environ.get("SWU_USERNAME") or "").strip()
    password = (args.password or os.environ.get("SWU_PASSWORD") or "").strip()
    lng = (args.lng or os.environ.get("SWU_LNG") or "").strip()
    lat = (args.lat or os.environ.get("SWU_LAT") or "").strip()
    addr = (args.addr or os.environ.get("SWU_ADDR") or "").strip()

    dp = None
    try:
        try:
            dp = open_page(profile, args.background, args.headless)
        except Exception as exc:
            print(f"打开页面失败：{exc}")
            traceback.print_exc()
            return 1

        if not wait_app_ready(dp):
            print(f"登录态失效：当前停留在 {_mask_url(str(dp.url or ''))[:120]}")
            if args.manual:
                print("RESULT=--manual 模式未自动登录，请先完成浏览器登录")
                return 3
            try:
                dp.quit()
            except Exception:
                pass
            dp = None
            time.sleep(2.0)

            new_dp, ok, msg = auto_login(
                profile, args.background, username, password,
                max_captcha_attempts=args.attempts, settle_seconds=args.settle,
                headless=args.headless,
            )
            if not ok or new_dp is None:
                print(f"RESULT=自动登录未完成：{msg}")
                return 3
            dp = new_dp
            print("登录结果：", msg)

        do_submit = not args.dry_run
        deadline = time.time() + args.wait * 60
        while True:
            data = call_get_kq(dp)
            in_time = str((data.get("CONFIG_INFO") or {}).get("IN_TIME")) == "1"
            wait_page_dom(dp, expect_in_time=in_time)
            state = wait_location_settled(dp)
            print_status(data, state)
            safe = sanitize_result(data, state)
            result = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "data": safe["data"],
                "page": safe["page"],
                "fixed_submit_configured": bool(lng and lat and addr),
            }
            if args.out:
                Path(args.out).write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            has_qd = str((data.get("QD_INFO") or {}).get("HAS_QD")) == "1"
            if has_qd or not do_submit or in_time:
                break
            if time.time() >= deadline:
                print("等待超时：当前不在打卡时段，未提交。")
                return 2
            print(f"当前不在打卡时段，{args.interval} 秒后重查（最长等待 {args.wait} 分钟）…")
            time.sleep(args.interval)
            try:
                dp.refresh()
            except DrissionError:
                pass
            wait_app_ready(dp, timeout=10.0)

        if has_qd:
            print("RESULT=今日已签到（无需重复提交）")
            return 0
        if not do_submit:
            print("RESULT=只读查询完成（--dry-run 模式未提交）")
            return 0
        if str((data.get("CONFIG_INFO") or {}).get("IN_TIME")) != "1":
            print("RESULT=不在打卡时段，已拒绝提交")
            return 2

        ok, msg = submit_direct(dp, lng, lat, addr, args.dddm)
        after = call_get_kq(dp)
        safe_after = _mask_sensitive(after)
        final = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "submit_ok": ok,
            "submit_msg": msg,
            "after": safe_after,
            "fixed_submit_configured": bool(lng and lat and addr),
        }
        if args.out:
            Path(args.out).write_text(
                json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if ok and str((after.get("QD_INFO") or {}).get("HAS_QD")) == "1":
            print(f"RESULT=打卡成功；{msg}")
            return 0
        print(f"RESULT=打卡未确认；{msg}")
        print_status(after, page_state(dp))
        return 1
    finally:
        if dp is not None:
            try:
                dp.quit()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
