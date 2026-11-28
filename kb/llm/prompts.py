"""prompt 加载与版本化（DESIGN §6）。

prompt 文件内容 hash 前 12 位 = prompt_version：
改 prompt 文件 → 所有依赖它的产物 derived_hash 对不上 → 按新版本全量失效重建。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent.parent / "prompts"  # kb/prompts/
_VERSION_RE = re.compile(r"^v(\d+)\.md$")


@dataclass(frozen=True)
class Prompt:
    name: str
    text: str
    version: str  # sha256(文件字节)[:12]


def load_prompt(name: str) -> Prompt:
    """加载 kb/prompts/<name>/ 下版本号最大的 v*.md。"""
    d = PROMPTS_DIR / name
    if not d.is_dir():
        raise FileNotFoundError(f"prompt 目录不存在: {d}")
    best: tuple[int, Path] | None = None
    for p in d.iterdir():
        m = _VERSION_RE.match(p.name)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), p)
    if best is None:
        raise FileNotFoundError(f"prompt 文件不存在: {d}/v*.md")
    data = best[1].read_bytes()
    return Prompt(
        name=name,
        text=data.decode("utf-8"),
        version=hashlib.sha256(data).hexdigest()[:12],
    )
