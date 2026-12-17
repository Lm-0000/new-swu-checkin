#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
西南大学自动打卡 —— 核心 API 客户端

设计目标：在 GitHub Actions 等无人值守环境里"稳"，因此：
  * 纯 HTTP（requests），不依赖浏览器、不需要瑞数验证码；
  * 一切时间按 Asia/Shanghai 计算（Runner 默认 UTC，直接 strftime 会错一天）；
  * 网络抖动自动重试（指数退避 + 抖动），鉴权失效立即失败，不浪费额度；
  * 幂等：已签到直接返回成功；提交后回查任务状态做二次确认；
  * 所有接口错误统一成 SwuError 子类，方便上层给出可操作的提示。

模块只做业务，不读命令行参数、不读环境变量里的凭据。
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any, Dict, Iterable, Optional
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("swu")

# ============================== 常量 ==============================
API_BASE = "https://of.swu.edu.cn/gateway"
USER_PATH = "/fighter-middle/api/auth/user"
TASK_PATH = "/fighter-baida/api/cqtj/getTransitionByToday"
SAVE_PATH = "/fighter-baida/api/form-instance/save"

TOKEN_HEADER = "fighter-auth-token"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 服务端约定的签到时间段，格式 [开始, 结束]
DEFAULT_WINDOW = ("21:00", "23:30")
CHECKED_STATUS = "已签到"

TZ_NAME = "Asia/Shanghai"

# 网络类异常：可重试
RETRYABLE_EXC = (requests.Timeout, requests.ConnectionError)


# ============================== 时间工具 ==============================
def get_tz(name: str = TZ_NAME) -> tzinfo:
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - 理论上有 tzdata 就不会走到
        log.warning("系统缺少时区数据（%s），回退到固定 UTC+8", name)
        from datetime import timedelta, timezone

        return timezone(timedelta(hours=8))


def now_local(tz: Optional[tzinfo] = None) -> datetime:
    return datetime.now(tz or get_tz())


def today_str(tz: Optional[tzinfo] = None) -> str:
    """返回学校所在时区的今天，格式 YYYY-MM-DD。"""
    return now_local(tz).strftime("%Y-%m-%d")


def parse_window(value: Optional[str]) -> tuple[str, str]:
    """解析 "21:00-23:30" 形式的签到时间段，非法值回退默认。"""
    if not value:
        return DEFAULT_WINDOW
    raw = value.strip().replace("~", "-").replace("—", "-").replace("－", "-")
    parts = [p.strip() for p in raw.split("-") if p.strip()]
    if len(parts) != 2:
        log.warning("签到时间段格式不正确：%r，使用默认 %s", value, DEFAULT_WINDOW)
        return DEFAULT_WINDOW
    try:
        for p in parts:
            hh, mm = p.split(":")
            assert 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59
    except Exception:
        log.warning("签到时间段格式不正确：%r，使用默认 %s", value, DEFAULT_WINDOW)
        return DEFAULT_WINDOW
    return parts[0], parts[1]


# ============================== 异常 ==============================
class SwuError(Exception):
    """业务异常基类，message 直接面向用户展示。"""


class TokenInvalid(SwuError):
    """token 缺失/过期/被踢下线，需要重新登录。"""


class ApiError(SwuError):
    def __init__(self, message: str, *, code: Optional[int] = None,
                 status: Optional[int] = None, payload: Any = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.payload = payload


# ============================== 结果 ==============================
@dataclass
class CheckinResult:
    ok: bool
    status: str          # success | already | no_task | dry_run | failed | invalid_token
    message: str
    task: Dict[str, Any] = field(default_factory=dict)
    response: Dict[str, Any] = field(default_factory=dict)
    verified: Optional[bool] = None

    def __str__(self) -> str:  # 方便日志/摘要
        return f"[{self.status}] {self.message}"


# ============================== 客户端 ==============================
class SwuClient:
    """西南大学办事大厅打卡接口客户端。"""

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        timeout: tuple[float, float] = (5.0, 20.0),
        retries: int = 3,
        backoff: float = 1.5,
        session: Optional[requests.Session] = None,
        user_agent: str = DEFAULT_UA,
    ) -> None:
        self.token = (token or "").strip()
        self.timeout = timeout
        self.retries = max(0, retries)
        self.backoff = max(0.0, backoff)
        self.session = session or self._new_session(user_agent)

    # ------------------------- 基础设施 -------------------------
    @staticmethod
    def _new_session(user_agent: str) -> requests.Session:
        s = requests.Session()
        # Runner 上常注入代理环境变量，学校域名走直连更稳
        s.trust_env = False
        s.headers.update({
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": "https://of.swu.edu.cn",
            "Referer": "https://of.swu.edu.cn/",
        })
        return s

    def _sleep(self, attempt: int) -> None:
        delay = self.backoff * (2 ** attempt) + random.uniform(0, 0.5)
        if delay > 0:
            time.sleep(delay)

    def _send(self, method: str, path: str, *, params=None, body=None,
              expect_json: bool = True, **kwargs) -> requests.Response:
        """带重试的单次 HTTP 调用；不解析业务 code。"""
        url = path if path.startswith("http") else API_BASE + path
        headers = dict(kwargs.pop("headers", {}) or {})
        token = kwargs.pop("token", self.token)
        if token:
            headers[TOKEN_HEADER] = token

        last_err: Optional[BaseException] = None
        for attempt in range(self.retries + 1):
            try:
                resp = self.session.request(
                    method, url, headers=headers, params=params,
                    data=body, timeout=self.timeout, **kwargs,
                )
            except RETRYABLE_EXC as exc:
                last_err = exc
                log.warning(
                    "网络异常（%s），第 %d/%d 次重试：%s",
                    type(exc).__name__, attempt + 1, self.retries, exc,
                )
                if attempt < self.retries:
                    self._sleep(attempt)
                    continue
                raise SwuError(
                    f"网络请求失败（已重试 {self.retries} 次）：{exc}"
                ) from exc

            if resp.status_code >= 500 or resp.status_code == 429:
                last_err = ApiError(
                    f"服务端暂时不可用（HTTP {resp.status_code}）",
                    status=resp.status_code,
                )
                log.warning(
                    "服务端 %d，第 %d/%d 次重试", resp.status_code,
                    attempt + 1, self.retries,
                )
                if attempt < self.retries:
                    self._sleep(attempt)
                    continue
                raise last_err

            if expect_json:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "json" not in ctype and not resp.text.lstrip().startswith(("{", "[")):
                    snippet = " ".join(resp.text.split())[:200]
                    raise ApiError(
                        f"接口返回了非 JSON 内容（HTTP {resp.status_code}）：{snippet}",
                        status=resp.status_code,
                    )
            return resp

        raise SwuError(f"请求失败：{last_err}")

    @staticmethod
    def _json(resp: requests.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as exc:
            snippet = " ".join(resp.text.split())[:200]
            raise ApiError(
                f"响应不是合法 JSON（HTTP {resp.status_code}）：{snippet}",
                status=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise ApiError(
                f"响应结构异常：{type(data).__name__}", status=resp.status_code,
                payload=data,
            )
        return data

    def _check(self, data: Dict[str, Any], *, status: int = 200) -> Dict[str, Any]:
        """统一校验业务 code：401 → TokenInvalid；其他非 200 → ApiError。"""
        code = data.get("code")
        msg = (data.get("msg") or "").strip()
        if code == 401 or status in (401, 403) or "登录信息失效" in msg:
            raise TokenInvalid(msg or "登录信息已失效，请更新 SWU_TOKEN")
        try:
            code_int = int(code) if code is not None else 200
        except (TypeError, ValueError):
            code_int = 200
        if code_int != 200:
            raise ApiError(msg or f"接口返回 code={code}", code=code_int,
                           status=status, payload=data)
        return data

    def call(self, method: str, path: str, *, params=None, json_body=None,
             raw_body: Optional[str] = None, token: Optional[str] = None,
             **kwargs) -> Dict[str, Any]:
        """调用接口并返回已校验业务 code 的完整 JSON。"""
        headers = dict(kwargs.pop("headers", {}) or {})
        body = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False)
            headers.setdefault("Content-Type", "application/json;charset=UTF-8")
        if token is None:
            token = self.token
        resp = self._send(method, path, params=params, body=body,
                          headers=headers, token=token, **kwargs)
        return self._check(self._json(resp), status=resp.status_code)

    # ------------------------- 业务接口 -------------------------
    def user(self) -> Dict[str, Any]:
        """校验 token 并返回当前用户信息。"""
        if not self.token:
            raise TokenInvalid("未提供 token")
        data = self.call("GET", USER_PATH + "?appType=fighter-portal")
        subject = ((data.get("data") or {}).get("subject") or {})
        if not subject.get("username"):
            raise ApiError("用户信息缺少学号，接口可能已变更：%s" % data.get("msg"))
        return subject

    def student_id(self) -> str:
        return str(self.user().get("username") or "")

    def today_task(self) -> Optional[Dict[str, Any]]:
        """今日打卡任务；没有任务时返回 None。"""
        resp = self._send(
            "POST", TASK_PATH,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body={"pageNum": 1, "pageSize": 1},
        )
        data = self._check(self._json(resp), status=resp.status_code)
        records = ((data.get("data") or {}).get("records") or [])
        if not isinstance(records, list) or not records:
            return None
        return records[0] or None

    def _submit(self, task: Dict[str, Any], student_id: str,
                window: Iterable[str]) -> Dict[str, Any]:
        form_id = task.get("formId")
        record_id = task.get("id")
        if not form_id or not record_id:
            raise ApiError(f"任务数据缺少 formId/id：{task}")
        # 注意：isSubmitProcess 必须是 JSON 里的 false（小写），
        # 用 requests 的 params=dict 会被序列化成 "False"。
        params = f"formId={form_id}&isSubmitProcess=false"
        payload = {
            "id": record_id,
            "formId": form_id,
            "tsrq": today_str(),
            "xh": student_id,
            "qdsj": list(window),
        }
        log.info("提交打卡：tsrq=%s xh=%s formId=%s recordId=%s",
                 payload["tsrq"], student_id, form_id, record_id)
        return self.call("POST", SAVE_PATH, params=params, json_body=payload)

    def verify_checked(self, attempts: int = 3, delay: float = 2.0) -> Optional[bool]:
        """提交后回查任务状态，返回是否已签到；查询失败返回 None。"""
        for i in range(max(1, attempts)):
            try:
                task = self.today_task()
            except TokenInvalid:
                raise
            except SwuError as exc:
                log.warning("回查任务失败（%s），稍后重试", exc)
            else:
                if task and (task.get("qdzt") or "").strip() == CHECKED_STATUS:
                    return True
            if i + 1 < attempts:
                time.sleep(delay)
        return False

    def checkin(
        self,
        *,
        window: tuple[str, str] = DEFAULT_WINDOW,
        dry_run: bool = False,
        verify: bool = True,
    ) -> CheckinResult:
        """完整打卡流程：查任务 → 判断 → 提交 → 回查。"""
        task = self.today_task()
        if not task:
            return CheckinResult(True, "no_task", "今日暂无打卡任务")

        status = (task.get("qdzt") or "").strip()
        if status == CHECKED_STATUS:
            return CheckinResult(True, "already", "今日已签到，无需重复打卡",
                                 task=task)

        student_id = self.student_id()
        if dry_run:
            return CheckinResult(
                True, "dry_run",
                f"演练模式：将提交打卡（tsrq={today_str()}，学号={student_id}）",
                task=task,
            )

        try:
            resp = self._submit(task, student_id, window)
        except TokenInvalid:
            raise
        except ApiError as exc:
            return CheckinResult(False, "failed", f"打卡提交失败：{exc}",
                                 task=task, response=exc.payload or {})

        verified: Optional[bool] = None
        message = "打卡成功"
        if verify:
            verified = self.verify_checked()
            if verified:
                message = "打卡成功（已回查确认：已签到）"
            elif verified is False:
                message = "提交成功，但回查仍显示未签到，请手动确认"
        return CheckinResult(True, "success", message, task=task,
                             response=resp, verified=verified)


def mask_token(token: Optional[str], keep: int = 4) -> str:
    if not token:
        return "(空)"
    token = token.strip()
    if len(token) <= 4:
        return "***"
    k = min(keep, max(1, len(token) // 4))
    return f"{token[:k]}...{token[-k:]}"


def describe_task(task: Optional[Dict[str, Any]]) -> str:
    if not task:
        return "无任务"
    keys = ("qdzt", "tsrq", "formId", "id")
    return " ".join(f"{k}={task.get(k)}" for k in keys if k in task) or str(task)
