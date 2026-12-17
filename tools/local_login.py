#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地半自动获取 token（推荐方式）

为什么需要它：
    学校 CAS 登录页现在有瑞数动态防护 + 滑块验证码，服务器会直接拒绝
    GitHub Actions 里的无头浏览器。与其在 CI 里硬刚验证码，不如图省事：
    在你自己的电脑上开一个**真实**浏览器，人工完成一次登录，
    脚本把 access_token 取出来，顺手写进 GitHub Secret。

用法：
    # 1) 首次（会弹出浏览器，登录完自动收工）
    python tools/local_login.py

    # 2) 自动登录（用环境变量里的 SWU_USERNAME / SWU_PASSWORD）
    python tools/local_login.py --auto

    # 3) 登录后自动更新仓库 Secret（需要 GH_PAT）
    python tools/local_login.py --update-secret --repo 用户名/仓库名

    # 4) 已经有 token（比如从 F12 复制），直接保存
    python tools/local_login.py --token xxxxxxxxxxxxxxxx

    # 5) 不想弹窗，只是看看现在还能不能用
    python tools/local_login.py --check

依赖：
    pip install playwright && python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging

from swu_login import (
    CAS_ENTRY_URL,
    TOKEN_FILE,
    LoginError,
    LoginUnavailable,
    login_with_cas_browser,
    maybe_sync_secret,
    update_github_secret,
    validate_token,
    write_cached_token,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)-7s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("swu.local_login")

TOKEN_JS = 'return localStorage.getItem("access_token");'


def read_token_from_page(page) -> str:
    """从门户页面的 localStorage 读取 access_token（不主动跳转，避免打断登录）。"""
    try:
        if not page.url.startswith("https://of.swu.edu.cn"):
            return ""
        token = page.evaluate(TOKEN_JS)
        return (token or "").strip()
    except Exception as exc:  # 页面跳转中/跨域等都当"暂时没有"
        log.debug("读取 token 失败：%s", exc)
        return ""


def find_token_in_context(ctx) -> str:
    """登录可能开新标签页，遍历所有页面找 token。"""
    for page in reversed(ctx.pages):
        token = read_token_from_page(page)
        if token:
            return token
    return ""


def capture_with_browser(timeout: int) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.error("缺少 playwright。安装：pip install playwright "
                  "&& python -m playwright install chromium")
        return ""

    profile = Path(os.environ.get("SWU_BROWSER_PROFILE", ".browser_profile"))
    log.info("即将打开浏览器，请在页面里完成登录（%d 秒内）……", timeout)
    print("""
────────────────────────────────────────────────────────────
 操作提示：
   1. 在弹出的浏览器里选择「统一认证登录」，输入学号/密码，
      有验证码就自己拖/输一下；
   2. 登录成功后会自动跳回办事大厅，脚本会自动抓取 token；
   3. 抓取成功后浏览器会自己关闭，不需要手动操作。
────────────────────────────────────────────────────────────
""".strip())
    token = ""
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=False,
            viewport={"width": 1280, "height": 860},
            locale="zh-CN",
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(CAS_ENTRY_URL, wait_until="domcontentloaded", timeout=60000)
            deadline = time.time() + timeout
            while time.time() < deadline:
                token = find_token_in_context(ctx)
                if token and validate_token(token):
                    log.info("已获取有效 token")
                    break
                token = ""
                time.sleep(2)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
    return token


def save_and_report(token: str, *, update_secret: bool, repo: str,
                    pat: str, name: str) -> int:
    subject = validate_token(token)
    if not subject:
        log.error("这个 token 校验不通过，请重新获取")
        return 1
    write_cached_token(token)
    log.info("token 有效 | 学号：%s", subject.get("username"))
    print(f"\nSWU_TOKEN = {token}\n")

    updated = False
    if update_secret:
        updated = update_github_secret(repo=repo, name=name, value=token, pat=pat)
    elif maybe_sync_secret(token):
        updated = True

    if updated:
        print("✅ 已写入 GitHub Secret，下次 Actions 运行会自动使用新 token。")
    else:
        print("下一步：把上面的 SWU_TOKEN 填进仓库 "
              "Settings → Secrets and variables → Actions → New repository secret。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地获取 SWU token")
    parser.add_argument("--token", default="", help="直接保存给定的 token")
    parser.add_argument("--check", action="store_true", help="只校验当前缓存的 token")
    parser.add_argument("--auto", action="store_true",
                        help="用 SWU_USERNAME/SWU_PASSWORD 自动登录（无需人工）")
    parser.add_argument("--manual", action="store_true",
                        help="强制打开浏览器人工登录")
    parser.add_argument("--headless", action="store_true",
                        help="自动登录时使用无头浏览器（默认有头，成功率更高）")
    parser.add_argument("--timeout", type=int, default=600, help="等待登录的秒数")
    parser.add_argument("--update-secret", action="store_true",
                        help="把 token 写回 GitHub Secret（需 --pat 或 GH_PAT）")
    parser.add_argument("--repo", default=os.environ.get("GH_REPO", ""),
                        help="仓库，形如 user/repo")
    parser.add_argument("--pat", default=os.environ.get("GH_PAT", ""),
                        help="GitHub PAT（需 Actions secrets 写权限）")
    parser.add_argument("--name", default=os.environ.get("SWU_TOKEN_SECRET_NAME", "SWU_TOKEN"),
                        help="Secret 名称，默认 SWU_TOKEN")
    args = parser.parse_args(argv)

    if args.check:
        from swu_login import read_cached_token
        token = read_cached_token()
        if not token:
            log.error("本地没有缓存 token（%s）", TOKEN_FILE)
            return 1
        subject = validate_token(token)
        if subject:
            log.info("token 有效 | 学号：%s", subject.get("username"))
            return 0
        log.error("token 已失效，请重新运行本工具")
        return 1

    token = (args.token or "").strip()
    if not token:
        user = (os.environ.get("SWU_USERNAME") or "").strip()
        pwd = (os.environ.get("SWU_PASSWORD") or "").strip()
        want_auto = args.auto or (bool(user and pwd) and not args.manual)
        if want_auto and user and pwd:
            try:
                token = login_with_cas_browser(user, pwd, headless=args.headless)
                log.info("自动登录成功")
            except LoginUnavailable as exc:
                log.error("无法自动登录：%s", exc)
            except LoginError as exc:
                log.error("自动登录失败：%s", exc)
                if args.auto:
                    return 1
        elif args.auto:
            log.error("--auto 需要环境变量 SWU_USERNAME / SWU_PASSWORD")
            return 1
        if not token and not args.auto:
            token = capture_with_browser(args.timeout)
    if not token:
        log.error("没有获取到 token")
        return 1
    return save_and_report(token, update_secret=args.update_secret,
                           repo=args.repo, pat=args.pat, name=args.name)


if __name__ == "__main__":
    sys.exit(main())
