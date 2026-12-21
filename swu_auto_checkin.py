#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
import json
import argparse
import shutil
from typing import Tuple, Generator, Optional, Any
from contextlib import contextmanager

import requests
import ddddocr
from DrissionPage import ChromiumPage, ChromiumOptions

# ==================== 配置常量 ====================
MANUAL_TOKEN = ""
CHECKIN_TIME_RANGE = ["21:00", "23:30"]          # 固定时间，不随机
MAX_RETRIES = 3
LOGIN_URL = (
    'https://of.swu.edu.cn/cas/oauth/login/SWU_CAS2_FEDERAL'
    '?service=https%3A%2F%2Fof.swu.edu.cn%2Fgateway%2Ffighter-middle%2Fapi%2Fintegrate%2Fuaap%2Fcas%2Fresolve-cas-return'
    '%3Fnext%3Dhttps%253A%252F%252Fof.swu.edu.cn%252F%2523%252FcasLogin%253Ffrom%253D%25252FappCenter'
)
BASE_LOGIN_URL = 'https://idm.swu.edu.cn/am/UI/Login'
API_USER_URL = 'https://of.swu.edu.cn/gateway/fighter-middle/api/auth/user?appType=fighter-portal'
API_TASK_URL = 'https://of.swu.edu.cn/gateway/fighter-baida/api/cqtj/getTransitionByToday'
API_CHECKIN_URL = 'https://of.swu.edu.cn/gateway/fighter-baida/api/form-instance/save'
CAPTCHA_IMG_DIR = 'images'
CAPTCHA_IMG_PATH = os.path.join(CAPTCHA_IMG_DIR, 'captcha.png')
TIMEOUT_PAGE_LOAD = 20
TIMEOUT_API = 10


# ==================== CI 环境判断 ====================
def is_ci_environment() -> bool:
    """
    综合判断是否运行在 CI 环境，便于本地模拟测试。
    - GitHub Actions 托管 Runner 会设置 GITHUB_ACTIONS=true
    - 多数通用 CI 会设置 CI=true
    - 本地可用 DP_FORCE_HEADLESS=1 强制开启无头
    """
    return (
        os.environ.get('GITHUB_ACTIONS') == 'true'
        or os.environ.get('CI') == 'true'
        or os.environ.get('DP_FORCE_HEADLESS') == '1'
    )


# ==================== 工具函数（来自文件一） ====================
def get_chrome_path() -> str:
    env_path = os.environ.get('CHROME_PATH')
    if env_path and os.path.isfile(env_path):
        return str(env_path)
    possible_paths = [
        '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
        '/usr/bin/chromium-browser', '/usr/bin/chromium',
        '/opt/google/chrome/chrome',
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in possible_paths:
        if os.path.isfile(path):
            return path
    for cmd in ('google-chrome', 'chrome', 'chromium', 'chromium-browser'):
        chrome_cmd = shutil.which(cmd)
        if chrome_cmd:
            return str(chrome_cmd)
    raise RuntimeError("❌ 未找到 Chrome 浏览器")


def remove_captcha_image() -> None:
    if os.path.exists(CAPTCHA_IMG_PATH):
        try:
            os.remove(CAPTCHA_IMG_PATH)
        except OSError:
            pass
        try:
            os.rmdir(CAPTCHA_IMG_DIR)
        except OSError:
            pass


def _build_chrome_options(headless: bool = False) -> ChromiumOptions:
    """集中构造 ChromiumOptions，避免 login 与 browser_page 两处重复"""
    chrome_path = get_chrome_path()
    use_headless = headless or is_ci_environment()
    co = ChromiumOptions()
    co.set_browser_path(chrome_path)
    co.set_argument('--window-size=1920,1080')
    co.set_argument('--no-sandbox')
    co.set_argument('--disable-gpu')
    co.set_argument('--disable-dev-shm-usage')
    co.set_argument('--disable-cache')
    co.set_argument('--disable-application-cache')
    if use_headless:
        co.set_argument('--headless=new')
        co.set_argument('--disable-blink-features=AutomationControlled')
        co.set_argument(
            '--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        )
    return co


@contextmanager
def browser_page(headless: bool = False) -> Generator[ChromiumPage, None, None]:
    """创建浏览器页面（上下文管理器）"""
    co = _build_chrome_options(headless)
    page = ChromiumPage(co)
    try:
        yield page
    finally:
        try:
            page.quit()
        except Exception:
            pass


def find_element(page: ChromiumPage, *selectors: Any, timeout: int = 3):
    for sel in selectors:
        if callable(sel):
            el = sel(page)
        else:
            el = page.ele(sel, timeout=timeout)
        if el:
            return el
    return None


def api_request(method: str, url: str, token: str,
                params: Optional[dict] = None,
                data: Optional[dict] = None,
                json_data: Optional[dict] = None) -> dict:
    headers = {"fighter-auth-token": token}
    if json_data is not None:
        headers["Content-Type"] = "application/json;charset=UTF-8"
    try:
        resp = requests.request(
            method, url, headers=headers, params=params,
            data=data, json=json_data, timeout=TIMEOUT_API
        )
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        raise RuntimeError(f"API 请求失败: {e}") from e


# ==================== 验证码识别（来自文件一） ====================
def recognize_captcha(page: ChromiumPage, max_retries: int = 3) -> str:
    ocr = ddddocr.DdddOcr(show_ad=False)
    for attempt in range(max_retries):
        img = find_element(
            page,
            '@id=kaptchaImage',
            '@src=/am/validate.code',
            lambda p: next((el for el in p.eles('tag:img', timeout=2)
                            if 'captcha' in (el.attr('src') or '').lower() or
                               'code' in (el.attr('src') or '').lower()), None)
        )
        if not img:
            raise RuntimeError("❌ 未找到验证码图片元素")
        os.makedirs(CAPTCHA_IMG_DIR, exist_ok=True)
        img.save(path=CAPTCHA_IMG_DIR, name='captcha.png')
        with open(CAPTCHA_IMG_PATH, 'rb') as f:
            image_bytes = f.read()
        result = ocr.classification(image_bytes)
        print(f"识别到的验证码: {result}")
        if len(result) >= 4 and result.isalnum():
            return result
        print(f"⚠️ 验证码识别结果不合理（{result}），刷新重试...")
        try:
            img.click()
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError("❌ 验证码识别失败")


# ==================== 登录辅助函数（来自文件一） ====================
def _wait_for_login_redirect(page: ChromiumPage) -> Optional[str]:
    start_time = time.time()
    entered_target = False
    token = None
    while time.time() - start_time < TIMEOUT_PAGE_LOAD:
        current_url = page.url
        if 'of.swu.edu.cn' in current_url:
            if not entered_target:
                print("✅ 已进入目标域，开始轮询 localStorage...")
                entered_target = True
            token = page.run_js('return localStorage.getItem("access_token");')
            if token:
                print("✅ 从 localStorage 获取 token 成功，验证有效性...")
                try:
                    test_url = API_USER_URL
                    js_check = f'''
                        return fetch("{test_url}", {{
                            headers: {{"fighter-auth-token": "{token}"}}
                        }}).then(r => r.ok);
                    '''
                    ok = page.run_js(js_check)
                    if ok:
                        print("✅ localStorage 中的 token 有效")
                        return token
                    print("⚠️ token 无效，继续等待...")
                    token = None
                except Exception as e:
                    print(f"⚠️ 验证 token 异常: {e}")
                    token = None
        else:
            if entered_target:
                entered_target = False
        elapsed = time.time() - start_time
        if int(elapsed) % 5 == 0:
            print(f"⏳ 已等待 {elapsed:.0f}s，当前 URL: {current_url[:80]}...")
        time.sleep(0.2)
    return None


def _handle_iframe(page: ChromiumPage) -> None:
    iframes = page.eles('tag:iframe', timeout=3)
    if iframes:
        print(f"发现 {len(iframes)} 个 iframe，尝试切换")
        try:
            frame_method = getattr(page, 'to_frame', None) or getattr(page, 'switch_to_frame', None)
            if frame_method:
                frame_method(iframes[0])
        except Exception as e:
            print(f"⚠️ 切换 iframe 失败: {e}")


def _navigate_to_login(page: ChromiumPage) -> None:
    page.get(LOGIN_URL)
    print(f"当前页面标题: {page.title}")
    unified_btn = page.ele('@src=img/unified_button.png', timeout=5)
    if unified_btn:
        unified_btn.click()
        print("已点击统一认证按钮，等待跳转...")
        start_wait = time.time()
        while time.time() - start_wait < 8:
            time.sleep(0.5)
            if 'idm.swu.edu.cn' in page.url or 'Login' in page.url:
                print(f"✅ 跳转成功，当前URL: {page.url[:100]}...")
                break
        else:
            print("⚠️ 跳转超时，尝试刷新页面...")
            page.refresh()
            time.sleep(3)
            if 'idm.swu.edu.cn' not in page.url and 'Login' not in page.url:
                print("⚠️ 刷新后仍未进入登录页，尝试直接访问基础登录页...")
                page.get(BASE_LOGIN_URL)
                time.sleep(2)
    else:
        print("未找到统一认证按钮，直接访问基础登录页...")
        page.get(BASE_LOGIN_URL)
        time.sleep(2)


def _fill_login_form(page: ChromiumPage, username: str, password: str) -> str:
    username_input = find_element(
        page,
        '@name=username',
        '@name=j_username',
        lambda p: p.eles('tag:input@type=text', timeout=3)[0] if p.eles('tag:input@type=text', timeout=3) else None
    )
    if not username_input:
        raise RuntimeError("❌ 未找到用户名输入框")
    username_input.clear().input(username)
    print("✅ 已输入用户名")

    password_input = find_element(
        page,
        '@name=password',
        '@name=j_password',
        lambda p: p.eles('tag:input@type=password', timeout=3)[0] if p.eles('tag:input@type=password', timeout=3) else None
    )
    if not password_input:
        raise RuntimeError("❌ 未找到密码输入框")
    password_input.clear().input(password)
    print("✅ 已输入密码")

    captcha_code = recognize_captcha(page)
    print(f"最终识别验证码: {captcha_code}")

    captcha_input = find_element(
        page,
        '@name=captcha',
        '@name=verificationCode',
        lambda p: p.eles('tag:input@type=text', timeout=3)[-1] if len(p.eles('tag:input@type=text', timeout=3)) > 1 else None,
        'xpath://input[@type="text"][position()>2]'
    )
    if not captcha_input:
        raise RuntimeError("❌ 未找到验证码输入框")
    captcha_input.clear()
    page.actions.click(captcha_input).wait(0.1)
    for ch in captcha_code:
        page.actions.type(ch).wait(0.05)
    page.run_js('''
        var el = arguments[0];
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.dispatchEvent(new Event('blur', { bubbles: true }));
        el.dispatchEvent(new Event('keyup', { bubbles: true }));
        el.dispatchEvent(new Event('keydown', { bubbles: true }));
    ''', captcha_input)
    time.sleep(0.3)
    print("✅ 已输入验证码")
    return captcha_code


def _click_login_button(page: ChromiumPage) -> None:
    login_btn = find_element(
        page,
        '@style=vertical-align: top;',
        '.btn.btn-default.blue',
        'tag:input@type=submit',
        'text=登录'
    )
    if not login_btn:
        raise RuntimeError("❌ 未找到登录按钮")
    page.actions.move_to(login_btn).click().wait(0.5)
    print("✅ 已点击登录按钮")
    time.sleep(1)
    error_msgs = page.eles('.error, #err, .msg-error, .alert-danger', timeout=1)
    if error_msgs:
        raise RuntimeError(f"登录失败: {error_msgs[0].text}")


# ==================== 登录主函数（返回 page 和 token） ====================
def login_and_get_page(username: str, password: str, headless: bool = False) -> Tuple[ChromiumPage, str]:
    """
    使用文件一的登录逻辑，返回浏览器页面对象和 token。
    调用者需负责最终关闭 page。
    """
    last_exception = None
    for attempt in range(1, MAX_RETRIES + 1):
        print(f"\n--- 第 {attempt} 次尝试登录 ---")
        co = _build_chrome_options(headless)
        page = ChromiumPage(co)
        try:
            _navigate_to_login(page)
            _handle_iframe(page)
            _fill_login_form(page, username, password)
            _click_login_button(page)
            time.sleep(0.5)
            page.get(LOGIN_URL)
            time.sleep(2)
            print("等待登录成功后跳转...")
            token = _wait_for_login_redirect(page)
            if token:
                remove_captcha_image()
                return page, token
            raise RuntimeError("获取 token 超时或无效")
        except Exception as e:
            print(f"第 {attempt} 次尝试失败: {e}")
            remove_captcha_image()
            try:
                page.quit()
            except Exception:
                pass
            last_exception = e
            if attempt == MAX_RETRIES:
                break
            print("等待 2 秒后重试...")
            time.sleep(2)
    raise RuntimeError(f"登录失败，已重试 {MAX_RETRIES} 次。") from last_exception


# ==================== 任务查询和学号获取（来自文件一） ====================
def get_today_task(token: str) -> dict:
    """获取今日打卡任务，返回任务字典（可能为空）"""
    result = api_request('POST', API_TASK_URL, token, data={"pageNum": 1, "pageSize": 1})
    records = result.get("data", {}).get("records", [])
    return records[0] if records else {}


def get_student_id(token: str) -> str:
    result = api_request('GET', API_USER_URL, token)
    return result["data"]["subject"]["username"]


# ==================== 打卡方式1：浏览器 fetch 提交（来自文件一） ====================
def checkin_with_page(page: ChromiumPage, token: str) -> Tuple[bool, str]:
    try:
        print("正在导航到 of.swu.edu.cn 以建立同源环境...")
        page.get('https://of.swu.edu.cn')
        time.sleep(1)

        task = get_today_task(token)
        if not task:
            msg = "今日无打卡任务"
            print(f"ℹ️ {msg}")
            return True, msg

        if task.get("qdzt") == "已签到":
            msg = "今日已签到，无需重复"
            print(f"✅ {msg}")
            return True, msg

        student_id = get_student_id(token)
        print(f"当前用户学号: {student_id}")

        formid = task["formId"]
        record_id = task["id"]
        url = "https://of.swu.edu.cn/gateway/fighter-baida/api/form-instance/save"
        params = {"formId": formid, "isSubmitProcess": False}
        query = "&".join(f"{k}={v}" for k, v in params.items())
        full_url = f"{url}?{query}"

        headers = {
            "fighter-auth-token": token,
            "Content-Type": "application/json;charset=UTF-8"
        }
        payload = {
            "id": record_id,
            "formId": formid,
            "tsrq": time.strftime("%Y-%m-%d"),
            "xh": student_id,
            "qdsj": CHECKIN_TIME_RANGE,
        }

        js_code = f'''
            return fetch("{full_url}", {{
                method: "POST",
                headers: {json.dumps(headers)},
                body: JSON.stringify({json.dumps(payload)})
            }})
            .then(response => response.json())
            .catch(error => ({{ error: error.message }}));
        '''
        result = page.run_js(js_code)
        if result and result.get("error"):
            msg = f"打卡提交异常: {result['error']}"
            print(f"❌ {msg}")
            return False, msg

        if result.get("code") == 200 and result.get("data"):
            msg = "打卡成功！"
            print(f"✅ {msg}")
            return True, msg
        else:
            msg = f"打卡失败: {result.get('msg', '未知错误')}"
            print(f"❌ {msg}")
            return False, msg

    except Exception as e:
        msg = f"打卡过程中异常: {e}"
        print(f"❌ {msg}")
        return False, msg


# ==================== 打卡方式2（备用1）：api_request json= 方式（来自文件一） ====================
def checkin_with_requests(token: str) -> Tuple[bool, str]:
    try:
        task = get_today_task(token)
        if not task:
            return True, "今日无打卡任务"
        if task.get("qdzt") == "已签到":
            return True, "今日已签到，无需重复"

        student_id = get_student_id(token)
        payload = {
            "id": task["id"],
            "formId": task["formId"],
            "tsrq": time.strftime("%Y-%m-%d"),
            "xh": student_id,
            "qdsj": CHECKIN_TIME_RANGE,
        }
        params = {"formId": task["formId"], "isSubmitProcess": False}
        result = api_request('POST', API_CHECKIN_URL, token, params=params, json_data=payload)
        if result.get("code") == 200 and result.get("data"):
            return True, "打卡成功！"
        return False, f"打卡失败: {result.get('msg', '未知错误')}"
    except Exception as e:
        return False, f"异常: {e}"


# ==================== 打卡方式3（备用2）：文件二原版 data=json.dumps 方式 ====================
def checkin_with_requests_legacy(token: str) -> Tuple[bool, str]:
    """
    完全对应文件二的 checkin 逻辑：
      - 使用 requests 直接构造请求
      - 使用 data=json.dumps(payload) 而非 json= 方式提交
    作为第 3 级降级策略，可绕过某些对 Content-Type / body 格式敏感的网关行为。
    """
    try:
        task = get_today_task(token)
        if not task:
            return True, "今日无打卡任务"
        if task.get("qdzt") == "已签到":
            return True, "今日已签到，无需重复"

        student_id = get_student_id(token)
        print(f"当前用户学号(legacy): {student_id}")

        formid = task["formId"]
        record_id = task["id"]
        url = "https://of.swu.edu.cn/gateway/fighter-baida/api/form-instance/save"
        params = {"formId": formid, "isSubmitProcess": False}
        headers = {
            "fighter-auth-token": token,
            "Content-Type": "application/json;charset=UTF-8"
        }
        payload = {
            "id": record_id,
            "formId": formid,
            "tsrq": time.strftime("%Y-%m-%d"),
            "xh": student_id,
            "qdsj": CHECKIN_TIME_RANGE,
        }

        resp = requests.post(
            url,
            headers=headers,
            params=params,
            data=json.dumps(payload),
            timeout=TIMEOUT_API,
        )
        resp.raise_for_status()
        result = resp.json()
        if result.get("code") == 200 and result.get("data"):
            return True, "打卡成功！(legacy)"
        return False, f"打卡失败: {result.get('msg', '未知错误')}"
    except Exception as e:
        return False, f"异常: {e}"


# ==================== 主程序 ====================
def main():
    parser = argparse.ArgumentParser(description='西南大学自动打卡（合并版，适配 GitHub Actions）')
    parser.add_argument('--no-headless', action='store_true', help='禁用无头模式（仅本地调试时使用）')
    args = parser.parse_args()
    # 默认无头；CI 环境自动无头（is_ci_environment 判断），本地可通过 --no-headless 强制显示窗口
    headless_mode = not args.no_headless

    # 打印运行环境，便于排查
    print("=" * 60)
    print(f"运行环境: {'CI/无头' if (headless_mode or is_ci_environment()) else '本地/有头'}")
    print(f"GITHUB_ACTIONS={os.environ.get('GITHUB_ACTIONS')} "
          f"CI={os.environ.get('CI')} "
          f"DP_FORCE_HEADLESS={os.environ.get('DP_FORCE_HEADLESS')}")
    print("=" * 60)

    username = os.environ.get('SWU_USERNAME')
    password = os.environ.get('SWU_PASSWORD')
    if not username or not password:
        print("❌ 请设置环境变量 SWU_USERNAME 和 SWU_PASSWORD")
        sys.exit(1)

    token: Optional[str] = os.environ.get('SWU_TOKEN', '').strip() or MANUAL_TOKEN.strip()
    page = None

    if not token:
        print("未指定手动 token，将自动登录获取...")
        try:
            page, token = login_and_get_page(username, password, headless=headless_mode)
            print(f"\n✅ 获取到的 token: {token[:10]}...")
        except Exception as e:
            print(f"❌ 自动登录失败: {e}")
            sys.exit(1)
    else:
        print(f"使用手动指定的 token: {token[:10]}...")
        try:
            student_id = get_student_id(token)
            print(f"Token 有效，当前学号: {student_id}")
        except Exception as e:
            print(f"❌ Token 无效或已过期: {e}")
            sys.exit(1)

    print("\n--- 开始打卡 ---")
    success = False
    reason = ""

    # 三级降级策略
    if page is not None:
        success, reason = checkin_with_page(page, token)
        if not success:
            print(f"⚠️ 浏览器打卡失败（{reason}），切换到 requests 备用方式...")
            success, reason = checkin_with_requests(token)
    else:
        success, reason = checkin_with_requests(token)

    # 备用2：文件二原版 requests 方式
    if not success:
        print(f"⚠️ requests 方式失败（{reason}），切换到文件二原版 requests 方式...")
        success, reason = checkin_with_requests_legacy(token)

    # 清理浏览器资源
    if page:
        try:
            page.quit()
            print("✅ 浏览器已关闭")
        except Exception:
            pass

    if success:
        print(f"✅ 打卡流程完成：{reason}")
        sys.exit(0)
    else:
        print(f"❌ 打卡失败：{reason}")
        sys.exit(1)


if __name__ == "__main__":
    main()
