#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学自动打卡 —— 程序入口

运行结果统一归为 7 类（另有 3 个辅助状态），同时体现在：
    · 末尾的机器可读行   RESULT=打卡成功 / RESULT_KEY=checkin_success / EXIT_CODE=0
    · 退出码             （见下表）
    · GitHub Step Summary
    · --json 输出的 result / result_key 字段

结果分类与退出码：
    ┌──────────────┬─────────────────┬────────┐
    │ 分类          │ key             │ 退出码 │
    ├──────────────┼─────────────────┼────────┤
    │ 打卡成功      │ checkin_success │ 0      │
    │ 今日已签到    │ already_checked │ 0      │
    │ 无打卡任务    │ no_task         │ 0      │
    │ 登录失败      │ login_failed    │ 20     │
    │ token获取失败 │ token_fetch_failed │ 21  │
    │ token无效     │ token_invalid   │ 22     │
    │ 打卡失败      │ checkin_failed  │ 30     │
    ├──────────────┼─────────────────┼────────┤
    │ 演练模式      │ dry_run         │ 0      │ 辅助
    │ 窗口外跳过    │ skipped         │ 0      │ 辅助
    │ 状态检查完成  │ checked_only    │ 0      │ 辅助
    └──────────────┴─────────────────┴────────┘

用法：
    SWU_TOKEN=xxxx python main.py            # 正常打卡
    python main.py --check-only              # 只看 token / 今日任务状态
    python main.py --dry-run                 # 演练，不提交
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from swu_api import (
    DEFAULT_WINDOW,
    CheckinResult,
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

log = logging.getLogger("swu")


# ============================== 结果分类 ==============================
@dataclass(frozen=True)
class Outcome:
    key: str
    label: str
    icon: str
    code: int


# 7 个正式结果
CHECKIN_SUCCESS = Outcome("checkin_success", "打卡成功", "✅", 0)
ALREADY_CHECKED = Outcome("already_checked", "今日已签到", "✅", 0)
NO_TASK = Outcome("no_task", "无打卡任务", "ℹ️", 0)
LOGIN_FAILED = Outcome("login_failed", "登录失败", "❌", 20)
TOKEN_FETCH_FAILED = Outcome("token_fetch_failed", "token获取失败", "❌", 21)
TOKEN_INVALID = Outcome("token_invalid", "token无效", "❌", 22)
CHECKIN_FAILED = Outcome("checkin_failed", "打卡失败", "❌", 30)

# 辅助状态（只在调试参数下出现）
DRY_RUN = Outcome("dry_run", "演练模式（未提交）", "🧪", 0)
SKIPPED = Outcome("skipped", "窗口外跳过", "⏭️", 0)
CHECKED_ONLY = Outcome("checked_only", "状态检查完成", "ℹ️", 0)

OUTCOMES = {
    o.key: o for o in (
        CHECKIN_SUCCESS, ALREADY_CHECKED, NO_TASK, LOGIN_FAILED,
        TOKEN_FETCH_FAILED, TOKEN_INVALID, CHECKIN_FAILED,
        DRY_RUN, SKIPPED, CHECKED_ONLY,
    )
}

# 兼容旧调用方（原来是 EXIT_OK / EXIT_FAILED / EXIT_CONFIG）
EXIT_OK = 0
EXIT_FAILED = CHECKIN_FAILED.code
EXIT_CONFIG = TOKEN_FETCH_FAILED.code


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


# ============================== 输出 ==============================
def write_step_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:  # pragma: no cover
        log.warning("写入 Step Summary 失败：%s", exc)


def finish(
    outcome: Outcome,
    detail: str = "",
    *,
    as_json: bool = False,
    summary: bool = True,
    extra: Optional[dict] = None,
    result: Optional[CheckinResult] = None,
) -> int:
    """
    统一收尾：打印分类结果、写 Summary、返回退出码。
    `RESULT=` / `RESULT_KEY=` / `EXIT_CODE=` 三行是给外部程序（如 QQ 通知）解析的。
    """
    log.info("运行结果：%s", outcome.label)
    if detail:
        log.info("详情：%s", detail)

    print(f"RESULT={outcome.label}")
    print(f"RESULT_KEY={outcome.key}")
    print(f"EXIT_CODE={outcome.code}")

    if summary:
        lines = [
            f"## {outcome.icon} 西南大学自动打卡：{outcome.label}",
            "",
        ]
        if detail:
            lines += [f"- 详情：{detail}", ""]
        write_step_summary(lines)

    if as_json:
        payload = {
            "ok": outcome in (CHECKIN_SUCCESS, ALREADY_CHECKED, NO_TASK,
                              DRY_RUN, SKIPPED, CHECKED_ONLY),
            "result": outcome.label,
            "result_key": outcome.key,
            "exit_code": outcome.code,
            "message": detail,
            "verified": getattr(result, "verified", None),
            "task": getattr(result, "task", None) or {},
            "time": now_local().isoformat(timespec="seconds"),
        }
        if extra:
            payload.update(extra)
        print(json.dumps(payload, ensure_ascii=False))
    return outcome.code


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
        return finish(
            TOKEN_FETCH_FAILED, str(exc), as_json=as_json,
            summary=True,
        )
    except LoginError as exc:
        return finish(LOGIN_FAILED, str(exc), as_json=as_json, summary=True)

    log.info("token 来源：%s，值：%s", source, mask_token(token))
    if source in ("统一认证自动登录", "平台账号自动登录"):
        sync_target = token

    # ---------- 2. 客户端 ----------
    client = SwuClient(token)

    # ---------- 3. 校验 token / 查询 ----------
    try:
        subject = client.user()
    except TokenInvalid as exc:
        return finish(TOKEN_INVALID, str(exc), as_json=as_json, summary=True)
    except SwuError as exc:
        return finish(
            CHECKIN_FAILED, f"校验 token 时接口异常：{exc}",
            as_json=as_json, summary=True,
        )

    student_id = str(subject.get("username") or "")
    log.info("当前用户：%s", student_id)

    if args.check_only:
        try:
            task = client.today_task()
        except TokenInvalid as exc:
            return finish(TOKEN_INVALID, str(exc), as_json=as_json)
        except SwuError as exc:
            return finish(CHECKIN_FAILED, f"查询今日任务失败：{exc}",
                          as_json=as_json)
        status = (task or {}).get("qdzt") or "无任务"
        detail = f"学号 {student_id}，今日状态：{status}"
        if task:
            detail += f"（{describe_task(task)}）"
        return finish(CHECKED_ONLY, detail, as_json=as_json,
                      summary=True, extra={"student_id": student_id,
                                           "task": task,
                                           "today_status": status})

    # ---------- 4. 窗口检查 ----------
    inside, window_tip = check_window(window, now)
    if not inside:
        log.warning("%s —— 不在窗口内", window_tip)
        if strict_window:
            log.warning("已启用严格窗口，本次跳过打卡")
            return finish(SKIPPED, window_tip, as_json=as_json,
                          summary=True, extra={"student_id": student_id})
        log.warning("仍尝试提交（服务器可能拒绝，属正常现象）")
    else:
        log.info("%s —— 在窗口内", window_tip)

    # ---------- 5. 打卡 ----------
    try:
        result = client.checkin(window=window, dry_run=args.dry_run,
                                verify=not args.no_verify)
    except TokenInvalid as exc:
        return finish(TOKEN_INVALID, f"打卡过程中 token 失效：{exc}",
                      as_json=as_json, summary=True,
                      extra={"student_id": student_id})
    except SwuError as exc:
        return finish(CHECKIN_FAILED, str(exc), as_json=as_json,
                      summary=True, extra={"student_id": student_id})

    mapped = {
        "success": CHECKIN_SUCCESS,
        "already": ALREADY_CHECKED,
        "no_task": NO_TASK,
        "dry_run": DRY_RUN,
        "failed": CHECKIN_FAILED,
    }.get(result.status, CHECKIN_FAILED)

    # 自动登录拿到的新 token 回写 Secret（可选，失败不影响打卡）
    if mapped in (CHECKIN_SUCCESS, ALREADY_CHECKED) and sync_target:
        maybe_sync_secret(sync_target)

    detail = result.message
    if result.status == "success" and result.verified is False:
        detail += "；注意：回查仍显示未签到"
    return finish(mapped, detail, as_json=as_json, summary=True,
                  extra={"student_id": student_id}, result=result)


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
        return finish(CHECKIN_FAILED, "手动中断", as_json=args.json)
    except Exception as exc:  # 兜底：避免 Actions 里只剩 traceback
        log.exception("未预期的异常：%s", exc)
        return finish(CHECKIN_FAILED, f"未预期异常：{exc}", as_json=args.json)


if __name__ == "__main__":
    sys.exit(main())
