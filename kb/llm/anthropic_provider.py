"""Anthropic Messages API 实现 LLMProvider（官方 anthropic SDK，可选依赖）。

按 claude-api skill 口径：
- 默认模型 claude-opus-5-5；不发 temperature/top_p/top_k（2026-10-21 起 400）
- 非流式 max_tokens=16000（skill 默认，防中途截断）
- 检查 stop_reason == 'refusal'
- server-side fallbacks 默认开启（betas + fallbacks="default"），SDK 不支持时自动降级
- key 只从环境解析（ANTHROPIC_API_KEY / AUTH_TOKEN / ant auth profile），不落盘
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from kb.llm.base import LLMRequest, LLMResponse
from kb.llm.errors import LLMUnavailable

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000


def sdk_available() -> bool:
    return importlib.util.find_spec("anthropic") is not None


def _profile_exists() -> bool:
    return (Path.home() / ".config" / "anthropic").exists()


class AnthropicLLM:
    """LLMProvider 的 Anthropic 实现；未装 SDK / 无凭据时 configured=False。"""

    name = "anthropic"

    def __init__(self, model: str = DEFAULT_MODEL, timeout_s: float = 60.0):
        self.model = model
        self.timeout_s = timeout_s
        self._client = None

    @property
    def configured(self) -> bool:
        if not sdk_available():
            return False
        return bool(
            os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")
            or _profile_exists()
        )

    def _get_client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(timeout=self.timeout_s)
        return self._client

    def generate(self, req: LLMRequest) -> LLMResponse:
        if not self.configured:
            raise LLMUnavailable("Anthropic 未配置（缺 SDK 或凭据）")
        import anthropic

        client = self._get_client()
        kwargs = dict(
            model=self.model,
            max_tokens=min(req.max_tokens or MAX_TOKENS, MAX_TOKENS),
            system=req.system,
            messages=[{"role": "user", "content": req.user}],
        )
        try:
            # 默认启用 server-side fallbacks（skill 要求；拒绝时自动换 fallback 模型）
            response = client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **kwargs
            )
        except TypeError:
            response = client.messages.create(**kwargs)
        except anthropic.BadRequestError as e:
            if "fallback" in str(e).lower() or "beta" in str(e).lower():
                try:
                    response = client.messages.create(**kwargs)
                except anthropic.APIError as e2:
                    raise LLMUnavailable(f"Anthropic 请求失败: {e2}") from e2
            else:
                raise LLMUnavailable(f"Anthropic 请求被拒绝: {e}") from e
        except anthropic.APIError as e:
            raise LLMUnavailable(f"Anthropic 请求失败: {e}") from e

        # 只取 text 块（thinking 块 display 默认 omitted/空）
        text = "".join(
            block.text for block in response.content
            if getattr(block, "type", None) == "text"
        )
        if response.stop_reason == "refusal":
            text = "模型拒绝了该请求（safety 分类器）。请换一种问法。"
        usage = getattr(response, "usage", None)
        return LLMResponse(
            text=text,
            model=getattr(response, "model", self.model),
            tokens_in=getattr(usage, "input_tokens", 0) or 0,
            tokens_out=getattr(usage, "output_tokens", 0) or 0,
        )


def make_llm(cfg):
    """从 KBConfig 构造 provider；provider='none' 或未装 SDK/凭据 → None。"""
    if cfg.llm_provider != "anthropic":
        return None
    llm = AnthropicLLM(model=cfg.llm_model)
    return llm if llm.configured else None
