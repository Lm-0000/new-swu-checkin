#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
密钥防回归测试：仓库是公开的，任何真实学号 / 密码 / token 都不能进代码。

2026-12-20 发现 tests/test_des.py 里曾以明文出现真实学号和 CAS 密码，
当时仓库已公开约一天。这个测试用"形状"匹配兜住同类问题，而不是把
真值写进断言（那只会再泄露一次）。
"""

from __future__ import annotations

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "legacy_images"}
SCAN_SUFFIXES = {".py", ".md", ".yml", ".yaml", ".json", ".txt", ".cfg", ".ini"}

PATTERNS = {
    # 学号应为 15 位纯数字；地址、时间戳之类不会命中
    "疑似学号（15 位数字）": re.compile(r"(?<!\d)\d{15}(?!\d)"),
    # 只在"语句级赋值"上判定，避免误伤 password="x" 这类函数实参
    "硬编码密码赋值": re.compile(
        r"""(?ix)^\s*[a-z_][a-z0-9_]*(?:password|passwd|pwd|secret)[a-z0-9_]*"""
        r"""\s*=\s*["'][^"'\s]{4,}["']\s*,?\s*$"""),
    # token 形如 16 位以上纯字母数字（带连字符的多半是字段名，不算）
    "硬编码 token 赋值": re.compile(
        r"""(?ix)^\s*[a-z_][a-z0-9_]*(?:token|api_key|apikey)[a-z0-9_]*"""
        r"""\s*=\s*["'][A-Za-z0-9]{16,}["']\s*,?\s*$"""),
    # Authorization: token xxxxx （真实的会很长）
    "硬编码 Authorization 头": re.compile(
        r"""(?i)authorization\s*[:=]\s*["']?(?:token|bearer)\s+[A-Za-z0-9_\-]{20,}"""),
}

# 明确允许的例外（必须写清原因，避免无限放宽）
ALLOWED_FRAGMENTS = (
    "PLACEHOLDER",           # 文档里的占位示例
    "offline-test-token",    # 离线测试占位
    "xxxxxxxxxxxxxxxx",      # 文档示例
    "fake-",                 # 约定：以 fake- 开头的一律是合成测试数据
)


def iter_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if os.path.splitext(name)[1].lower() not in SCAN_SUFFIXES:
                continue
            yield os.path.join(base, name)


class TestNoSecrets(unittest.TestCase):
    def test_repository_contains_no_hardcoded_credentials(self):
        findings = []
        for path in iter_files():
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for line_no, line in enumerate(fh, 1):
                        if any(frag in line for frag in ALLOWED_FRAGMENTS):
                            continue
                        for label, pattern in PATTERNS.items():
                            if pattern.search(line):
                                findings.append(
                                    f"{os.path.relpath(path, ROOT)}:{line_no} "
                                    f"[{label}] {line.strip()[:80]}")
            except OSError:
                continue
        self.assertEqual(
            findings, [],
            "发现疑似真实凭据，请改成占位/合成数据：\n" + "\n".join(findings))


if __name__ == "__main__":
    unittest.main(verbosity=2)
