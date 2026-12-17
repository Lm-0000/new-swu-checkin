#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学自动打卡 —— 程序入口

典型用法：
    # GitHub Actions（token 已放在 Secret 里）
    SWU_TOKEN=xxxx python main.py

    # 只检查 token / 今日任务状态，不提交
    SWU_TOKEN=xxxx python main.py --check-only

    # 本地演练（走完整流程但不真正提交）
    SWU_TOKEN=xxxx python main.py --dry-run

退出码：
    0  成功 / 今日已签到 / 无任务 / 演练模式 / 窗口外跳过
    1  打卡失败（接口报错、回查未通过等）
    2  配置或 token 问题（需要人工处理）
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime

from swu_api import (
    DEFAULT_WINDOW,
    SwuClient,
    SwuError,
    TokenInvalid,
    describe_task,
    get_tz,
    mask_token,
    now_local,
    parse_window,
)
from swu_login import (
    LoginError,
    LoginUnavailable,
    maybe_sync_secret,
    resolve_token,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

log = logging.getLogger("swu")


# ============================== 日志 ==============================
def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"
    ))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    # 第三方库降噪
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# ============================== 签到窗口 ==============================
def minutes_of_day(hhmm: str) -> int:
    hh, mm = hhmm.split(":")
    return int(hh) * 60 + int(mm)


def check_window(window: tuple[str, str], now: datetime) -> tuple[bool, str]:
    """判断当前时间是否在签到窗口内（含端点）。"""
    start, end = minutes_of_day(window[0]), minutes_of_day(window[1])
    cur = now.hour * 60 + now.minute
    inside = start <= cur <= end
    tip = f"当前 {now:%H:%M}，签到窗口 {window[0]}-{window[1]}"
    return inside, tip


# ============================== 结果输出 ==============================
def write_step_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:  # pragma: no cover
        log.warning("写入 Step Summary 失败：%s", exc)


def emit(result, *, as_json: bool, extra: dict | None = None) -> None:
    payload = {
        "status": result.status,
        "ok": result.ok,
        "message": result.message,
        "verified": result.verified,
        "task": result.task,
        "time": now_local().isoformat(timespec="seconds"),
    }
    if extra:
        payload.update(extra)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))


# ============================== 主流程 ==============================
def run(args: argparse.Namespace) -> int:
    username = (os.environ.get("SWU_USERNAME") or "").strip()
    cas_password = (os.environ.get("SWU_PASSWORD") or "").strip()
    platform_password = (os.environ.get("SWU_PLATFORM_PASSWORD") or "").strip()
    window = parse_window(os.environ.get("SWU_CHECKIN_WINDOW"))
    as_json = bool(args.json)
    strict_window = args.strict_window or os.environ.get(
        "SWU_STRICT_WINDOW", ""
    ).lower() in ("1", "true", "yes")
    browser_login = not args.no_browser_login and os.environ.get(
        "SWU_AUTO_LOGIN", "1"
    ).lower() not in ("0", "false", "no")

    tz = get_tz(os.environ.get("SWU_TZ", "Asia/Shanghai"))
    now = now_local(tz)
    log.info("==== 西南大学自动打卡 ====")
    log.info("时间：%s（%s）", now.strftime("%Y-%m-%d %H:%M:%S"), tz)
    log.info("签到窗口：%s - %s", window[0], window[1])
    if os.environ.get("GITHUB_ACTIONS") == "true":
        log.info("运行环境：GitHub Actions")

    # ---------- 1. 取 token ----------
    sync_target = None
    try:
        token, source = resolve_token(
            explicit=args.token or "",
            username=username,
            password=cas_password,
            platform_password=platform_password,
            allow_browser_login=browser_login,
            allow_platform_login=not args.no_platform_login,
        )
    except LoginUnavailable as exc:
        log.error("无法获取 token：%s", exc)
        write_step_summary([
            "## ❌ 西南大学自动打卡：无法登录",
            "",
            f"{exc}",
            "",
            "> 检查 Secrets：`SWU_USERNAME` + `SWU_PASSWORD`（统一认证）可用于全自动登录；",
            "> 或在本地运行 `python tools/local_login.py --update-secret` 刷新 token。",
        ])
        if as_json:
            print(json.dumps({"ok": False, "status": "config_error",
                              "message": str(exc)}, ensure_ascii=False))
        return EXIT_CONFIG
    except LoginError as exc:
        log.error("自动登录失败：%s", exc)
        write_step_summary([
            "## ❌ 西南大学自动打卡：登录失败",
            "", f"{exc}",
        ])
        if as_json:
            print(json.dumps({"ok": False, "status": "login_failed",
                              "message": str(exc)}, ensure_ascii=False))
        return EXIT_CONFIG

    log.info("token 来源：%s，值：%s", source, mask_token(token))
    if source in ("统一认证自动登录", "平台账号自动登录"):
        sync_target = token

    # ---------- 2. 客户端 ----------
    client = SwuClient(token)

    # ---------- 3. 校验 token / 查询 ----------
    try:
        subject = client.user()
    except TokenInvalid as exc:
        log.error("token 无效：%s", exc)
        write_step_summary(["## ❌ 西南大学自动打卡：token 失效", "", f"{exc}"])
        return EXIT_CONFIG
    except SwuError as exc:
        log.error("校验 token 时接口异常：%s", exc)
        write_step_summary(["## ❌ 西南大学自动打卡：接口异常", "", f"{exc}"])
        return EXIT_FAILED

    student_id = str(subject.get("username") or "")
    log.info("当前用户：%s", student_id)

    if args.check_only:
        try:
            task = client.today_task()
        except SwuError as exc:
            log.error("查询今日任务失败：%s", exc)
            return EXIT_FAILED
        log.info("今日任务：%s", describe_task(task))
        status = (task or {}).get("qdzt") or "无任务"
        write_step_summary([
            "## ℹ️ 西南大学自动打卡：状态检查",
            "",
            f"- 学号：`{student_id}`",
            f"- 今日状态：**{status}**",
            f"- token：有效（来源：{source}）",
        ])
        if as_json:
            print(json.dumps({"ok": True, "status": "checked",
                              "student_id": student_id, "task": task},
                             ensure_ascii=False))
        return EXIT_OK

    # ---------- 4. 窗口检查 ----------
    inside, window_tip = check_window(window, now)
    if not inside:
        log.warning("%s —— 不在窗口内", window_tip)
        if strict_window:
            log.warning("已启用严格窗口，本次跳过打卡")
            write_step_summary([
                "## ⏭️ 西南大学自动打卡：窗口外跳过",
                "", f"- {window_tip}",
            ])
            if as_json:
                print(json.dumps({"ok": True, "status": "skipped",
                                  "message": window_tip}, ensure_ascii=False))
            return EXIT_OK
        log.warning("仍尝试提交（服务器可能拒绝，属正常现象）")
    else:
        log.info("%s —— 在窗口内", window_tip)

    # ---------- 5. 打卡 ----------
    try:
        result = client.checkin(window=window, dry_run=args.dry_run,
                                verify=not args.no_verify)
    except TokenInvalid as exc:
        log.error("打卡过程中 token 失效：%s", exc)
        write_step_summary(["## ❌ 西南大学自动打卡：token 中途失效", "", f"{exc}"])
        return EXIT_CONFIG
    except SwuError as exc:
        log.error("打卡失败：%s", exc)
        write_step_summary(["## ❌ 西南大学自动打卡：失败", "", f"{exc}"])
        return EXIT_FAILED

    log.info("%s", result)
    if not result.ok:
        write_step_summary([
            "## ❌ 西南大学自动打卡：失败",
            "",
            f"- 学号：`{student_id}`",
            f"- 原因：{result.message}",
        ])
        emit(result, as_json=as_json, extra={"student_id": student_id})
        return EXIT_FAILED

    # 自动登录拿到的新 token 回写 Secret（可选，失败不影响打卡）
    if sync_target:
        maybe_sync_secret(sync_target)

    icon = {"success": "✅", "already": "✅", "no_task": "ℹ️",
            "dry_run": "🧪"}.get(result.status, "✅")
    write_step_summary([
        f"## {icon} 西南大学自动打卡：{result.message}",
        "",
        f"- 学号：`{student_id}`",
        f"- 日期：`{now:%Y-%m-%d %H:%M}`",
        f"- 状态：`{result.status}`",
        f"- token 来源：{source}",
        *([f"- 回查：{'已签到' if result.verified else '未确认'}"]
          if result.verified is not None else []),
    ])
    emit(result, as_json=as_json, extra={"student_id": student_id})
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="西南大学自动打卡（GitHub Actions 友好）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--token", default="", help="fighter-auth-token（优先于环境变量）")
    p.add_argument("--check-only", action="store_true",
                   help="只校验 token 并输出今日任务状态，不提交")
    p.add_argument("--dry-run", action="store_true",
                   help="演练：走完查询流程但不真正提交")
    p.add_argument("--no-verify", action="store_true",
                   help="提交后不回查任务状态")
    p.add_argument("--no-platform-login", action="store_true",
                   help="禁止使用平台账号密码自动登录")
    p.add_argument("--no-browser-login", action="store_true",
                   help="禁止使用浏览器走统一认证自动登录（SWU_AUTO_LOGIN=0 同效）")
    p.add_argument("--strict-window", action="store_true",
                   help="不在签到窗口内则直接跳过（默认仅告警）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        return run(args)
    except KeyboardInterrupt:
        log.warning("已被手动中断")
        return EXIT_FAILED
    except Exception as exc:  # 兜底：避免 Actions 里只剩 traceback
        log.exception("未预期的异常：%s", exc)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
