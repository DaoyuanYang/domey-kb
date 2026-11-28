"""配置加载：`.kb/config.toml` → KBConfig，缺失时用默认值。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_INCLUDE = ["*.md", "*.markdown"]
# 除显式 exclude 外，任何以 '.' 开头的路径段一律排除（.kb/.remember/.git/隐藏文件…）
DEFAULT_EXCLUDE_SEGMENTS = [".kb", ".remember", ".git"]
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_LEVELS = ["doc", "section", "paragraph"]


@dataclass(frozen=True)
class KBConfig:
    include: tuple[str, ...] = tuple(DEFAULT_INCLUDE)
    exclude_segments: tuple[str, ...] = tuple(DEFAULT_EXCLUDE_SEGMENTS)
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    levels: tuple[str, ...] = tuple(DEFAULT_LEVELS)
    # LLM（M2+ 生效；key 只从环境变量读，不落盘）
    llm_provider: str = "none"
    llm_model: str = "claude-opus-5-5"
    max_tokens_per_scan: int = 200_000
    buckets: dict[str, list[str]] = field(default_factory=dict)
    drift_threshold: float = 0.2
    # auto_rehash：漂移超阈值时下次 scan 自动全量重归类（会花 LLM → 必须 opt-in）
    auto_rehash: bool = False
    # Web 服务
    server_host: str = "127.0.0.1"
    server_port: int = 8765
    # watch 自动监听
    watch_interval_s: float = 2.0
    watch_debounce_s: float = 0.5
    watch_notify: bool = True
    # 语义搜索（OpenAI 兼容 /v1/embeddings）
    embedding_provider: str = "none"  # none | openai_compat
    embedding_base_url: str = ""
    embedding_model: str = ""


def default_config_toml() -> str:
    return """\
# domey 知识库配置（kb init 生成）
[kb]
include = ["*.md", "*.markdown"]
exclude_segments = [".kb", ".remember", ".git"]
max_file_bytes = 2097152
levels = ["doc", "section", "paragraph"]

[llm]
# provider: "none" | "anthropic"；key 只读环境变量 ANTHROPIC_API_KEY，不落盘
provider = "none"
model = "claude-opus-5-5"
max_tokens_per_scan = 200000

[server]
host = "127.0.0.1"
port = 8765

[watch]
interval_s = 2.0
debounce_s = 0.5
notify = true

[embedding]
# provider: "none" | "openai_compat"（OpenAI 兼容 /v1/embeddings，可指 Ollama/LM Studio/Voyage）
provider = "none"
base_url = ""
model = ""

[drift]
# M4 生效：归类漂移超过该比例时建议全库 rehash
rehash_threshold = 0.2
# true 时：漂移超阈值的下一次 scan 自动执行 rehash（会调用 LLM，按需开启）
auto_rehash = false

[buckets]
# 主题桶目录（M2+ 规则/LLM 归类的目标集合）：
# "示例桶" = ["关键词1", "关键词2"]
"""


def load_config(root: Path) -> KBConfig:
    path = root / ".kb" / "config.toml"
    if not path.is_file():
        return KBConfig()
    with open(path, "rb") as f:
        data = tomllib.load(f)
    kb = data.get("kb", {})
    llm = data.get("llm", {})
    drift = data.get("drift", {})
    server = data.get("server", {})
    watch = data.get("watch", {})
    embedding = data.get("embedding", {})
    buckets_raw = data.get("buckets", {})
    buckets = {
        str(k): [str(x) for x in (v if isinstance(v, list) else [])]
        for k, v in buckets_raw.items()
    }
    return KBConfig(
        include=tuple(str(x) for x in kb.get("include", DEFAULT_INCLUDE)),
        exclude_segments=tuple(
            str(x) for x in kb.get("exclude_segments", DEFAULT_EXCLUDE_SEGMENTS)
        ),
        max_file_bytes=int(kb.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES)),
        levels=tuple(str(x) for x in kb.get("levels", DEFAULT_LEVELS)),
        llm_provider=str(llm.get("provider", "none")),
        llm_model=str(llm.get("model", "claude-opus-5-5")),
        max_tokens_per_scan=int(llm.get("max_tokens_per_scan", 200_000)),
        buckets=buckets,
        drift_threshold=float(drift.get("rehash_threshold", 0.2)),
        auto_rehash=bool(drift.get("auto_rehash", False)),
        server_host=str(server.get("host", "127.0.0.1")),
        server_port=int(server.get("port", 8765)),
        watch_interval_s=float(watch.get("interval_s", 2.0)),
        watch_debounce_s=float(watch.get("debounce_s", 0.5)),
        watch_notify=bool(watch.get("notify", True)),
        embedding_provider=str(embedding.get("provider", "none")),
        embedding_base_url=str(embedding.get("base_url", "")),
        embedding_model=str(embedding.get("model", "")),
    )
