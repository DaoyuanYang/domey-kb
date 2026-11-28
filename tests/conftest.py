"""kb 测试公共 fixture。"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def kb_root(tmp_path: Path) -> Path:
    """一个干净的知识库根目录（尚无 .kb）。"""
    (tmp_path / ".kb").mkdir(exist_ok=True)
    return tmp_path


def write_files(root: Path, files: dict[str, str]) -> None:
    """批量写入相对路径 → 内容 的 md 文件。"""
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
