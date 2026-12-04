#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学自动打卡 —— GitHub Actions 稳定版
核心策略：全链路浏览器化，统一 TLS/UA 指纹，规避 WAF 对 requests 的静默挂起。
"""

import os
import sys
import time
import json
import shutil
import subprocess
import socket
import ddddocr
import requests
from DrissionPage import ChromiumPage, ChromiumOptions

# ==================== 配置 ====================
MANUAL_TOKEN = ""
CHECKIN_TIME_RANGE = ["21:00", "23:30"]
TIMEOUT_PAGE_LOAD = 30
TIMEOUT_FETCH_RETRY = 3          # 浏览器内 fetch 重试次数
TIMEOUT_FETCH_RETRY_DELAY = 3    # 每次重试间隔（秒）
TIMEOUT_REQUESTS = (5, 30)       # (连接, 读取) —— CI 环境跨境链路慢，读取给足 30s

API_USER_URL = "https://of.swu.edu.cn/gateway/fighter-middle/api/auth/user?appType=fighter-portal"
API_TASK_URL = "https://of.swu.edu.cn/gateway/fighter-baida/api/cqtj/getTransitionByToday"
API_CHECKIN_URL = "https://of.swu.edu.cn/gateway/fighter-baida/api/form-instance/save"


# ==================== 环境判断 ====================
def is_ci():
    return (os.environ.get("GITHUB_ACTIONS") == "true"
            or os.environ.get("CI") == "true")


# ==================== Chrome 路径 ====================
def get_chrome_path():
    env_path = os.environ.get("CHROME_PATH")
    if env_path and os.path.isfile(env_path):
        return env_path
    for p in [
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium-browser", "/usr/bin/chromium",
        "/opt/google/chrome/chrome",
    ]:
        if os.path.isfile(p):
            return p
    for cmd in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(cmd)
        if found:
            return found
    raise RuntimeError("❌ 未找到 Chrome/Chromium")


# ==================== 浏览器配置（CI 加固） ====================
def build_chrome_options(headless=True):
    co = ChromiumOptions()
    co.set_browser_path(get_chrome_path())
    co.set_argument("--window-size=1920,1080")
    co.set_argument("--no-sandbox")
    co.set_argument("--disable-gpu")
    co.set_argument("--disable-dev-shm-usage")
    co.set_argument("--disable-software-rasterizer")
    co.set_argument("--disable-setuid-sandbox")
    co.set_argument("--disable-cache")
    co.set_argument("--disable-application-cache")
    # 强制不走代理 —— GitHub Actions 环境可能注入 HTTP_PROXY/HTTPS_PROXY
    co.set_argument("--no-proxy-server")

    if headless or is_ci():
        co.headless(True)
        co.set_argument("--headless=new")
        co.set_argument("--disable-blink-features=AutomationControlled")
        co.set_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    return co


# ==================== 浏览器内 fetch（带重试） ====================
def browser_fetch(page, url, method="GET", headers=None, body=None, retries=None):
    """
    在浏览器中执行 fetch，自动重试。
    返回解析后的 dict，失败时抛出异常。
    """
    if retries is None:
        retries = TIMEOUT_FETCH_RETRY

    headers = headers or {}
    js = f"""
        (async () => {{
            try {{
                const resp = await fetch({json.dumps(url)}, {{
                    method: {json.dumps(method)},
                    headers: {json.dumps(headers)},
                    body: {json.dumps(body) if body is not None else 'null'}
                }});
                const text = await resp.text();
                try {{ return {{ ok: true, status: resp.status, data: JSON.parse(text) }}; }}
                catch (e) {{ return {{ ok: false, status: resp.status, raw: text.substring(0, 500) }}; }}
            }} catch (e) {{
                return {{ ok: false, error: e.message }};
            }}
        }})();
    """

    last_err = None
    for attempt in range(retries):
        try:
            result = page.run_js(js)
            if result.get("error"):
                last_err = f"fetch 异常: {result['error']}"
            elif not result.get("ok"):
                last_err = f"HTTP {result.get('status')}: {result.get('raw', '')[:200]}"
            else:
                return result["data"]
        except Exception as e:
            last_err = f"run_js 异常: {e}"

        if attempt < retries - 1:
            print(f"⚠️ browser_fetch 第 {attempt + 1} 次失败（{last_err}），{TIMEOUT_FETCH_RETRY_DELAY}s 后重试...")
            time.sleep(TIMEOUT_FETCH_RETRY_DELAY)

    raise RuntimeError(f"❌ browser_fetch 在 {retries} 次重试后仍失败: {last_err}")


# ==================== 登录 ====================
def login_and_get_page(username, password, headless=True):
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        print(f"\n--- 第 {attempt} 次登录尝试 ---")
        co = build_chrome_options(headless)
        page = ChromiumPage(co)

        try:
            login_url = (
                "https://of.swu.edu.cn/cas/oauth/login/SWU_CAS2_FEDERAL"
                "?service=https%3A%2F%2Fof.swu.edu.cn%2Fgateway%2Ffighter-middle"
                "%2Fapi%2Fintegrate%2Fuaap%2Fcas%2Fresolve-cas-return"
                "%3Fnext%3Dhttps%253A%252F%252Fof.swu.edu.cn%252F%2523"
                "%252FcasLogin%253Ffrom%253D%25252FappCenter"
            )
            page.get(login_url)
            print(f"页面标题: {page.title}")

            # 点击统一认证
            unified_btn = page.ele("@src=img/unified_button.png", timeout=5)
            if unified_btn:
                unified_btn.click()
                print("已点击统一认证按钮")
                time.sleep(3)

            # 确保进入登录页
            if "Login" not in page.url:
                page.get("https://idm.swu.edu.cn/am/UI/Login")
                time.sleep(2)

            # 处理 iframe
            iframes = page.eles("tag:iframe", timeout=3)
            if iframes:
                page.to_frame(iframes[0])
                time.sleep(1)

            # 用户名
            user_input = page.ele("@name=username", timeout=3) or page.ele("@name=j_username", timeout=3)
            if not user_input:
                inputs = page.eles("tag:input@type=text", timeout=3)
                user_input = inputs[0] if inputs else None
            if not user_input:
                raise RuntimeError("未找到用户名输入框")
            user_input.clear().input(username)
            print("✅ 已输入用户名")

            # 密码
            pwd_input = page.ele("@name=password", timeout=3) or page.ele("@name=j_password", timeout=3)
            if not pwd_input:
                inputs = page.eles("tag:input@type=password", timeout=3)
                pwd_input = inputs[0] if inputs else None
            if not pwd_input:
                raise RuntimeError("未找到密码输入框")
            pwd_input.clear().input(password)
            print("✅ 已输入密码")

            # 验证码
            img = (page.ele("@id=kaptchaImage", timeout=5)
                   or page.ele("@src=/am/validate.code", timeout=5))
            if not img:
                for i in page.eles("tag:img", timeout=3):
                    src = (i.attr("src") or "").lower()
                    if "captcha" in src or "code" in src:
                        img = i
                        break
            if not img:
                raise RuntimeError("未找到验证码图片")

            os.makedirs("images", exist_ok=True)
            img_path = "images/captcha.png"
            if os.path.exists(img_path):
                os.remove(img_path)
            img.save(path="images", name="captcha.png")

            ocr = ddddocr.DdddOcr(show_ad=False)
            with open(img_path, "rb") as f:
                captcha_code = ocr.classification(f.read())
            print(f"验证码识别: {captcha_code}")

            if len(captcha_code) < 3:
                raise RuntimeError(f"验证码识别结果过短: {captcha_code}")

            # 输入验证码
            cap_input = page.ele("@name=captcha", timeout=3) or page.ele("@name=verificationCode", timeout=3)
            if not cap_input:
                inputs = page.eles("tag:input@type=text", timeout=3)
                cap_input = inputs[-1] if len(inputs) > 1 else (inputs[0] if inputs else None)
            if not cap_input:
                cap_input = page.ele('xpath://input[@type="text"][position()>2]', timeout=3)
            if not cap_input:
                raise RuntimeError("未找到验证码输入框")

            cap_input.clear()
            page.actions.click(cap_input).wait(0.1)
            for ch in captcha_code:
                page.actions.type(ch).wait(0.05)
            page.run_js("""
                var el = arguments[0];
                ['input','change','blur','keyup','keydown'].forEach(function(ev){
                    el.dispatchEvent(new Event(ev, {bubbles: true}));
                });
            """, cap_input)
            time.sleep(0.3)

            # 登录按钮
            login_btn = (page.ele("@style=vertical-align: top;", timeout=3)
                         or page.ele(".btn.btn-default.blue", timeout=3)
                         or page.ele("tag:input@type=submit", timeout=3)
                         or page.ele("text=登录", timeout=3))
            if not login_btn:
                raise RuntimeError("未找到登录按钮")
            page.actions.move_to(login_btn).click().wait(0.5)
            print("✅ 已点击登录")
            time.sleep(2)

            # 错误检测
            errors = page.eles(".error, #err, .msg-error, .alert-danger", timeout=1)
            if errors:
                raise RuntimeError(f"登录失败: {errors[0].text}")

            # 轮询 token
            page.get(login_url)
            time.sleep(2)
            print("等待跳转并获取 token...")
            start = time.time()
            token = None
            while time.time() - start < TIMEOUT_PAGE_LOAD:
                if "of.swu.edu.cn" in page.url:
                    token = page.run_js('return localStorage.getItem("access_token");')
                    if token:
                        # 用浏览器 fetch 验证 token
                        check = page.run_js(f"""
                            return fetch("{API_USER_URL}", {{
                                headers: {{"fighter-auth-token": "{token}"}}
                            }}).then(r => r.ok).catch(() => false);
                        """)
                        if check:
                            print("✅ Token 有效")
                            remove_captcha_image()
                            return page, token
                        token = None
                time.sleep(0.5)

            raise RuntimeError("获取 token 超时")

        except Exception as e:
            print(f"❌ 第 {attempt} 次登录失败: {e}")
            remove_captcha_image()
            try:
                page.quit()
            except Exception:
                pass
            if attempt == max_retries:
                raise
            time.sleep(3)

    raise RuntimeError("登录失败，已达最大重试次数")


def remove_captcha_image():
    if os.path.exists("images/captcha.png"):
        try:
            os.remove("images/captcha.png")
        except OSError:
            pass
    if os.path.isdir("images"):
        try:
            os.rmdir("images")
        except OSError:
            pass


# ==================== 全浏览器打卡 ====================
def get_task_via_browser(page, token):
    data = browser_fetch(
        page, API_TASK_URL, method="POST",
        headers={"fighter-auth-token": token, "Content-Type": "application/x-www-form-urlencoded"},
        body="pageNum=1&pageSize=1"
    )
    records = data.get("data", {}).get("records", [])
    return records[0] if records else None


def get_student_id_via_browser(page, token):
    data = browser_fetch(page, API_USER_URL, headers={"fighter-auth-token": token})
    return data["data"]["subject"]["username"]


def checkin_via_browser(page, token):
    task = get_task_via_browser(page, token)
    if not task:
        return True, "今日无打卡任务", 0
    if task.get("qdzt") == "已签到":
        return True, "今日已签到，无需重复", 0

    student_id = get_student_id_via_browser(page, token)
    print(f"学号: {student_id}")

    formid = task["formId"]
    payload = {
        "id": task["id"],
        "formId": formid,
        "tsrq": time.strftime("%Y-%m-%d"),
        "xh": student_id,
        "qdsj": CHECKIN_TIME_RANGE,
    }
    url = f"{API_CHECKIN_URL}?formId={formid}&isSubmitProcess=false"

    result = browser_fetch(
        page, url, method="POST",
        headers={"fighter-auth-token": token, "Content-Type": "application/json;charset=UTF-8"},
        body=json.dumps(payload)
    )
    if result.get("code") == 200 and result.get("data"):
        return True, "打卡成功（浏览器）", 0
    return False, f"打卡失败: {result.get('msg', '未知错误')}", 20


# ==================== requests 加固兜底 ====================
def _safe_request(method, url, token, params=None, json_data=None):
    headers = {"fighter-auth-token": token, "Content-Type": "application/json;charset=UTF-8"}
    resp = requests.request(
        method, url, headers=headers, params=params,
        json=json_data, timeout=TIMEOUT_REQUESTS,
        proxies={"http": None, "https": None},  # 禁用 CI 代理
    )
    resp.raise_for_status()
    return resp.json()


def checkin_via_requests(token):
    try:
        task = _safe_request("POST", API_TASK_URL, token,
                             json_data=None)  # 用 params 方式避免 form 序列化歧义
    except Exception:
        # 兼容原接口要求的 form 格式
        task_data = requests.post(
            API_TASK_URL,
            headers={"fighter-auth-token": token},
            data={"pageNum": 1, "pageSize": 1},
            timeout=TIMEOUT_REQUESTS,
            proxies={"http": None, "https": None},
        ).json()
        task = (task_data.get("data", {}).get("records") or [None])[0]

    if not task:
        return True, "今日无打卡任务", 0
    if task.get("qdzt") == "已签到":
        return True, "今日已签到，无需重复", 0

    student_id = _safe_request("GET", API_USER_URL, token)["data"]["subject"]["username"]

    payload = {
        "id": task["id"],
        "formId": task["formId"],
        "tsrq": time.strftime("%Y-%m-%d"),
        "xh": student_id,
        "qdsj": CHECKIN_TIME_RANGE,
    }
    result = _safe_request(
        "POST", API_CHECKIN_URL, token,
        params={"formId": task["formId"], "isSubmitProcess": False},
        json_data=payload,
    )
    if result.get("code") == 200 and result.get("data"):
        return True, "打卡成功（requests 兜底）", 0
    return False, f"打卡失败: {result.get('msg')}", 20


# ==================== 主流程 ====================
def main():
    username = os.environ.get("SWU_USERNAME")
    password = os.environ.get("SWU_PASSWORD")
    if not username or not password:
        print("❌ 缺少 SWU_USERNAME / SWU_PASSWORD")
        sys.exit(1)

    token = (os.environ.get("SWU_TOKEN") or MANUAL_TOKEN).strip()
    page = None

    if token:
        print("使用手动 Token，跳过浏览器登录")
        try:
            _safe_request("GET", API_USER_URL, token)
            print("✅ Token 有效")
        except Exception as e:
            print(f"❌ Token 无效: {e}")
            sys.exit(1)
    else:
        print("自动登录...")
        try:
            page, token = login_and_get_page(username, password, headless=True)
        except Exception as e:
            print(f"❌ 登录失败: {e}")
            sys.exit(1)

    print("\n--- 开始打卡 ---")
    success, reason, code = False, "", 1

    if page:
        try:
            success, reason, code = checkin_via_browser(page, token)
        except Exception as e:
            print(f"⚠️ 浏览器打卡异常: {e}，切换到 requests 兜底")
            success, reason, code = checkin_via_requests(token)
    else:
        success, reason, code = checkin_via_requests(token)

    if page:
        try:
            page.quit()
        except Exception:
            pass
        print("浏览器已关闭")

    print(f"\n结果: {'✅ 成功' if success else '❌ 失败'} | {reason}")
    sys.exit(code)


if __name__ == "__main__":
    main()
