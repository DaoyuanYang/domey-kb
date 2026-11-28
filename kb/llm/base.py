"""LLM Provider 协议与产物缓存口径（M1 只定义，不调用）。

derived_hash 计算口径（README §2.3 依赖指纹的落地）：
    sha256(kind || prompt_version || model || canonical_params || sorted(upstream_hashes))
- 单元产物（摘要/归类/embedding）：upstream = [unit_hash]
- 桶综述（M3+）：upstream = 桶内全部成员 unit_hash 排序拼接
- prompt 文件内容 hash 前 12 位 = prompt_version：改 prompt 即产物全失效
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class LLMRequest:
    system: str
    user: str
    max_tokens: int
    temperature: float = 0.0
    purpose: str = ""  # 'summarize' | 'classify'（账单归因）


@dataclass(frozen=True)
class LLMResponse:
    text: str
    model: str
    tokens_in: int
    tokens_out: int


@runtime_checkable
class LLMProvider(Protocol):
    name: str

    def generate(self, req: LLMRequest) -> LLMResponse: ...

    def healthy(self) -> bool: ...


def derived_hash(
    kind: str,
    prompt_version: str,
    model: str,
    params: dict,
    upstream_hashes: list[str],
) -> str:
    """派生产物指纹：任一上游变化 / 规则版本变化 → hash 必变 → 失效重建。"""
    canonical_params = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    payload = "\n".join(
        [
            kind,
            prompt_version,
            model,
            canonical_params,
            "\n".join(sorted(upstream_hashes)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
