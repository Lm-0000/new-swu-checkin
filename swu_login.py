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
import time
from typing import Optional

import requests

log = logging.getLogger("swu")

PLATFORM_BASE = "https://of.swu.edu.cn/gateway"
CAPTCHA_PATH = "/fighter-middle/api/captcha"
LOGIN_PATH = "/fighter-middle/api/login"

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
    allow_platform_login: bool = True,
    cache_path: str = TOKEN_FILE,
) -> tuple[str, str]:
    """
    返回 (token, 来源)。失败抛 LoginError。
    token 为空字符串表示需要人工获取。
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

    if allow_platform_login and username and password:
        log.info("尝试平台本地账号自动登录……")
        token = login_with_password(username, password)
        write_cached_token(token, cache_path)
        return token, "平台账号自动登录"

    if not (username and password) and allow_platform_login:
        raise LoginUnavailable(
            "没有可用的 token，且未配置平台账号密码。\n"
            "  · 推荐：在本地运行 tools/local_login.py 获取 token，"
            "写入 GitHub Secret SWU_TOKEN；\n"
            "  · 或：设置 SWU_PLATFORM_PASSWORD（平台本地密码）后自动登录。"
        )
    raise LoginUnavailable("token 已失效且无法自动登录，请更新 SWU_TOKEN")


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
    return update_github_secret(
        repo=(os.environ.get("GH_REPO") or "").strip(),
        name=(os.environ.get("SWU_TOKEN_SECRET_NAME") or "SWU_TOKEN").strip(),
        value=token,
        pat=(os.environ.get("GH_PAT") or "").strip(),
    )


def dump_debug(token: str) -> None:  # pragma: no cover - 调试辅助
    log.debug("token=%s", json.dumps(token[:4] + "..."))
