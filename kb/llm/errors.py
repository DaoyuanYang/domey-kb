"""LLM 运行时错误（与「未配置」区分：故障 → 502，未配置 → 200 降级）。"""

from __future__ import annotations


class LLMUnavailable(RuntimeError):
    """provider 已配置但调用失败（网络/HTTP/限流）。"""
