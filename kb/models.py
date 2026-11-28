"""核心数据模型：枚举与 dataclass（无外部依赖）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class UnitLevel(str, Enum):
    DOC = "doc"
    SECTION = "section"
    PARAGRAPH = "paragraph"


class ChangeKind(str, Enum):
    ADDED = "added"
    CHANGED = "changed"
    REMOVED = "removed"
    MOVED = "moved"


# 变更原因（changes.reason）
REASON_CONTENT = "content"
REASON_ANCESTOR_DIRTY = "ancestor-dirty"
REASON_FILE_RENAME = "file-rename"
REASON_ANCHOR_RENAME = "anchor-rename"
REASON_ORDINAL_RECONCILE = "ordinal-reconcile"
REASON_FILE_ADD = "file-add"
REASON_FILE_DELETE = "file-delete"

LEVEL_ORDER = {UnitLevel.DOC: 0, UnitLevel.SECTION: 1, UnitLevel.PARAGRAPH: 2}


@dataclass(frozen=True)
class UnitDraft:
    """chunker 输出：一个待入库的知识单元草稿。"""

    level: UnitLevel
    relpath: str
    anchor_path: str
    parent_anchor: str  # doc: ''（解析为无父）; 顶层 section: ''（父为 doc）
    ordinal: int
    heading: str | None
    text: str

    @property
    def natural_key(self) -> tuple[str, str]:
        return (self.relpath, self.anchor_path)


@dataclass(frozen=True)
class CurrentUnit:
    """一轮扫描中某单元的当前事实（已算 hash），diff 的「新」侧。"""

    level: UnitLevel
    relpath: str
    anchor_path: str
    parent_anchor: str
    ordinal: int
    heading: str | None
    content_hash: str
    preview: str
    content: str | None = None  # 规范化全文（v2；快路径可能为 None=待回填）

    @property
    def natural_key(self) -> tuple[str, str]:
        return (self.relpath, self.anchor_path)


@dataclass(frozen=True)
class UnitRow:
    """单元表中的一行，diff 的「旧」侧。"""

    unit_id: str
    level: UnitLevel
    relpath: str
    anchor_path: str
    parent_id: str | None
    ordinal: int
    heading: str | None
    content_hash: str
    preview: str | None
    first_seen_at: str
    last_seen_at: str
    content: str | None = None  # schema v2 全文列

    @property
    def natural_key(self) -> tuple[str, str]:
        return (self.relpath, self.anchor_path)


@dataclass(frozen=True)
class FileStat:
    relpath: str
    mtime_ns: int
    size: int
    content_hash: str
    last_scanned_at: str = ""


@dataclass
class Change:
    unit_id: str
    kind: ChangeKind
    level: UnitLevel
    relpath: str
    anchor_path: str
    parent_anchor: str
    ordinal: int
    heading: str | None
    preview: str | None
    old_hash: str | None
    new_hash: str | None
    reason: str
    leaf: bool = True
    # moved 时记录旧 natural_key（relpath/anchor 可能都变）；其余 kind 为 None
    old_relpath: str | None = None
    old_anchor: str | None = None
    # 本单元的新全文（added/changed/moved；schema v2 content 列用）
    new_content: str | None = None


@dataclass
class ChangeSet:
    added: list[Change] = field(default_factory=list)
    changed: list[Change] = field(default_factory=list)
    removed: list[Change] = field(default_factory=list)
    moved: list[Change] = field(default_factory=list)
    # 匹配成功且 hash 不变、仅序号漂移的静默校正（不计入变更）
    syncs: list[Change] = field(default_factory=list)
    # 本轮跳过的文件: relpath -> reason
    skipped: dict[str, str] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.changed or self.removed or self.moved)

    def all_changes(self) -> list[Change]:
        return self.added + self.changed + self.removed + self.moved

    def counts(self) -> dict[str, int]:
        return {
            "added": len(self.added),
            "changed": len(self.changed),
            "removed": len(self.removed),
            "moved": len(self.moved),
            "synced": len(self.syncs),
            "leaf": sum(1 for c in self.all_changes() if c.leaf),
        }


@dataclass
class ScanResult:
    scan_id: str
    trigger: str
    status: str  # 'ok' | 'failed'
    started_at: str
    finished_at: str
    stats: dict
    changes: ChangeSet
