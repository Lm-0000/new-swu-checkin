#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DES 实现单元测试（与浏览器端 strEnc 的已知向量比对）。"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import swu_des  # noqa: E402

KEY = "NkSkGP75nzBTchufImZ3sw=="

# 由浏览器端同款算法（参考实现）算出的标准输出，防止改坏。
# 这里全部使用**合成数据**：本仓库是公开的，测试里绝不允许出现真实学号/密码。
VECTORS = {
    "student-id-0001": "9EC86DBEDB77B399CAF0929011BEF0E6B91C1C0B14837FD1FA42431FB6A0EF30",
    "fake-pass-9x7": "93EBF3FC8A7C365EFD3EAC6BCE93C54D3B3A3B1DFFBEC40C82229600296B703A",
    "a": "F85A2748C6C1E596",
    "abcd": "15BF74A0E6D0C0CD",
    "中文密码": "7B781F1AA82EF4B0",
}


class TestDes(unittest.TestCase):
    def test_known_vectors(self):
        for text, expected in VECTORS.items():
            self.assertEqual(swu_des.encrypt(text, KEY), expected, text)

    def test_roundtrip(self):
        for text in VECTORS:
            enc = swu_des.encrypt(text, KEY)
            self.assertEqual(swu_des.strDec(enc, KEY, "", ""), text)

    def test_output_is_uppercase_hex(self):
        enc = swu_des.encrypt("x", KEY)
        self.assertEqual(enc, enc.upper())
        int(enc, 16)

    def test_requires_key(self):
        with self.assertRaises(ValueError):
            swu_des.encrypt("x", "")

    def test_different_key_gives_different_result(self):
        self.assertNotEqual(swu_des.encrypt("abcd", KEY),
                            swu_des.encrypt("abcd", "AAAAAAAAAAAAAAAAAAA=="))


if __name__ == "__main__":
    unittest.main(verbosity=2)
