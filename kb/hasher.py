"""内容规范化与指纹：全部效率来源的第一层。

normalize_text 五步（幂等）：
  ① 去 BOM  ② CRLF/CR → LF  ③ Unicode NFC  ④ 每行去行尾空白  ⑤ 去首尾空行
不折叠内部空白/缩进 —— 保护代码块、表格、列表缩进。
"""

from __future__ import annotations

import hashlib
import unicodedata

from kb import KB_NS
import uuid


def normalize_text(text: str) -> str:
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFC", text)
    lines = [line.rstrip() for line in text.split("\n")]
    # 去首尾空行（保留中间结构）
    start = 0
    end = len(lines)
    while start < end and lines[start] == "":
        start += 1
    while end > start and lines[end - 1] == "":
        end -= 1
    return "\n".join(lines[start:end])


def content_hash(text: str) -> str:
    """规范化后内容的 sha256 hex（normalize 幂等，可传原始或已规范化文本）。"""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def unit_id_for(relpath: str, anchor_path: str) -> str:
    """出生 id：uuid5(namespace, relpath#anchor)，确定性、冷重建可复现。"""
    return str(uuid.uuid5(KB_NS, f"{relpath}#{anchor_path}"))
