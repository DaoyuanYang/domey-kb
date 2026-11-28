"""Markdown → 三层知识单元（doc / section / paragraph）。

纯函数、确定性：同一输入两次 chunk 结果完全一致。

锚点（anchor_path）设计 —— 稳定性关键：
- doc:      ''
- section:  父锚 + '/' + 标题 slug（同父冲突 ~2, ~3…）
- paragraph: section 锚 + '/' + 首行 slug（同节冲突 ~2, ~3…）
段落锚取首行而非序号 → 中间插入一段，上下文各段 natural_key 不变（零伪变更）。

frontmatter 只计入 doc 单元 hash，不进 section/paragraph（改元数据不污染全库子单元）。
"""

from __future__ import annotations

import re

from kb.models import UnitDraft, UnitLevel

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_LIST_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S")
_TABLE_RE = re.compile(r"^[ \t]*\|")

_SLUG_SECTION_MAX = 64
_SLUG_PARAGRAPH_MAX = 60
IMPLICIT_SECTION_ANCHOR = "_body"


# ---------------------------------------------------------------- frontmatter

def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, str]:
    """文件以 `---` 开头则剥离并解析简单的 key: value / 列表；返回 (fm, body)。"""
    if not text.startswith("---\n"):
        return None, text
    lines = text.split("\n")
    for i in range(1, len(lines)):
        if lines[i] in ("---", "..."):
            fm_text = "\n".join(lines[1:i])
            body = "\n".join(lines[i + 1 :])
            return _parse_simple_yaml(fm_text), body
    return None, text


def _parse_simple_yaml(src: str) -> dict[str, str]:
    result: dict[str, str] = {}
    current_list_key: str | None = None
    for raw in src.split("\n"):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        stripped = raw.strip()
        if stripped.startswith("- ") or stripped == "-":
            if current_list_key is not None:
                item = stripped[2:].strip() if stripped.startswith("- ") else ""
                result[current_list_key] = (
                    result[current_list_key] + "\n" + item if result.get(current_list_key) else item
                )
            continue
        if ":" in stripped:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            if value == "":
                current_list_key = key
                result.setdefault(key, "")
            else:
                current_list_key = None
                result[key] = value.strip("\"'")
    return result


# ---------------------------------------------------------------- slug

def slugify(text: str, *, paragraph: bool = False) -> str:
    """轻量 slug：去行内 md 记号 → 小写 → 空白转 - → 保 word 字符(含 CJK)。"""
    s = text.strip()
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)  # [text](url) → text
    s = s.replace("`", "").replace("*", "")
    s = s.lower()
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"[^\w\-]+", "", s, flags=re.UNICODE)
    s = re.sub(r"-{2,}", "-", s)
    s = s.strip("-")
    limit = _SLUG_PARAGRAPH_MAX if paragraph else _SLUG_SECTION_MAX
    s = s[:limit].rstrip("-")
    return s


# ---------------------------------------------------------------- 解析辅助

def _fence_info(lines: list[str]) -> tuple[list[bool], list[bool]]:
    """返回 (in_fence_before[i], is_fence_line[i])。"""
    in_fence_before: list[bool] = []
    is_fence_line: list[bool] = []
    state = False
    for line in lines:
        in_fence_before.append(state)
        if _FENCE_RE.match(line):
            is_fence_line.append(True)
            state = not state
        else:
            is_fence_line.append(False)
    return in_fence_before, is_fence_line


def _find_headings(lines: list[str]) -> list[dict]:
    """扫描标题：ATX + Setext，围栏代码内忽略。返回按文档序的标题列表。"""
    in_fence_before, is_fence_line = _fence_info(lines)
    headings: list[dict] = []
    consumed_text_lines: set[int] = set()  # 已作为 Setext 文本行消费

    for i, line in enumerate(lines):
        if in_fence_before[i] or is_fence_line[i]:
            continue

        m = _HEADING_RE.match(line)
        if m:
            level = len(m.group(1))
            htext = (m.group(2) or "").strip()
            htext = re.sub(r"[ \t]+#+$", "", htext).strip()
            headings.append(
                {"start": i, "level": level, "text": htext, "kind": "atx"}
            )
            continue

        # Setext：当前行是下划线，上一行是非空段落文本
        if (
            _SETEXT_RE.match(line)
            and i > 0
            and i - 1 not in consumed_text_lines
            and i - 1 not in {h["start"] for h in headings}
            and not is_fence_line[i - 1]
            and not in_fence_before[i - 1]
            and lines[i - 1].strip() != ""
            and not _HEADING_RE.match(lines[i - 1])
            and not _SETEXT_RE.match(lines[i - 1])
            and not _LIST_RE.match(lines[i - 1])
            and not _TABLE_RE.match(lines[i - 1])
        ):
            level = 1 if line.strip().startswith("=") else 2
            headings.append(
                {"start": i - 1, "level": level, "text": lines[i - 1].strip(), "kind": "setext"}
            )
            consumed_text_lines.add(i - 1)
    headings.sort(key=lambda h: h["start"])
    return headings


def _split_paragraphs(lines: list[str]) -> list[list[str]]:
    """按空行分块；围栏代码内的空行不分块（连续列表项/表格行天然成块）。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            cur.append(line)
            in_fence = not in_fence
            continue
        if not in_fence and not line.strip():
            if cur:
                chunks.append(cur)
                cur = []
            continue
        cur.append(line)
    if cur:
        chunks.append(cur)
    return chunks


def _has_content(lines: list[str]) -> bool:
    return any(line.strip() for line in lines)


# ---------------------------------------------------------------- 主入口

def chunk_document(relpath: str, text: str) -> list[UnitDraft]:
    """把（已规范化的）md 文本切为 doc + section + paragraph 单元列表。"""
    _fm, body = parse_frontmatter(text)
    drafts: list[UnitDraft] = [
        UnitDraft(
            level=UnitLevel.DOC,
            relpath=relpath,
            anchor_path="",
            parent_anchor="",
            ordinal=0,
            heading=None,
            text=text,
        )
    ]

    lines = body.split("\n")
    headings = _find_headings(lines)

    # ---- 构建 section 区间 ----
    # 每个 section: start(标题起始行), subtree_end, direct_end, level, text, parent
    sections: list[dict] = []

    # 首个标题之前的非空内容 → 隐式 _body 章节
    if headings:
        first_start = headings[0]["start"]
        pre = lines[:first_start]
    else:
        first_start = len(lines)
        pre = lines
    if _has_content(pre):
        sections.append(
            {
                "start": 0,
                "direct_end": first_start,
                "level": 0,  # 顶层
                "text": None,
                "kind": "implicit",
                "parent": None,
            }
        )

    for idx, h in enumerate(headings):
        # 子树结束：下一个 level <= 自身 的标题
        subtree_end = len(lines)
        for nxt in headings[idx + 1 :]:
            if nxt["level"] <= h["level"]:
                subtree_end = nxt["start"]
                break
        direct_end = headings[idx + 1]["start"] if idx + 1 < len(headings) else len(lines)
        sections.append(
            {
                "start": h["start"],
                "direct_end": direct_end,
                "subtree_end": subtree_end,
                "level": h["level"],
                "text": h["text"],
                "kind": h["kind"],
                "parent": None,  # 稍后按栈计算
            }
        )

    # 仅标题的 section（无 pre-content 时 implicit 不在），按文档序重建索引
    # 计算 parent（栈）——只对真实标题 section；implicit 永远顶层
    title_sections = [s for s in sections if s["kind"] != "implicit"]
    stack: list[tuple[int, dict]] = []
    for s in title_sections:
        while stack and stack[-1][0] >= s["level"]:
            stack.pop()
        s["parent"] = stack[-1][1] if stack else None
        stack.append((s["level"], s))

    # ---- 锚点分配（同父 slug 冲突 ~2/~3） ----
    used_by_parent: dict[str | None, set[str]] = {}

    def _dedup(parent_key: str | None, slug: str) -> str:
        used = used_by_parent.setdefault(parent_key, set())
        if slug not in used:
            used.add(slug)
            return slug
        n = 2
        while f"{slug}~{n}" in used:
            n += 1
        used.add(f"{slug}~{n}")
        return f"{slug}~{n}"

    # 文档序遍历分配 anchor（implicit 先于所有标题）
    for s in sections:
        parent_anchor = s["parent"]["anchor"] if s["parent"] is not None else ""
        if s["kind"] == "implicit":
            slug = _dedup(parent_anchor or None, IMPLICIT_SECTION_ANCHOR)
        else:
            slug = _dedup(parent_anchor or None, slugify(s["text"] or "") or "sec")
        s["anchor"] = f"{parent_anchor}/{slug}" if parent_anchor else slug

    # ---- section 单元（先在 s 上分配同父序号，再一次构建 drafts） ----
    sibling_counter: dict[str, int] = {}
    for s in sections:
        parent_anchor = s["parent"]["anchor"] if s["parent"] is not None else ""
        s["parent_anchor"] = parent_anchor
        ordinal = sibling_counter.get(parent_anchor, 0)
        sibling_counter[parent_anchor] = ordinal + 1
        s["ordinal"] = ordinal
        start = s["start"]
        end = s.get("subtree_end", s["direct_end"])
        s["text_body"] = "\n".join(lines[start:end])
        drafts.append(
            UnitDraft(
                level=UnitLevel.SECTION,
                relpath=relpath,
                anchor_path=s["anchor"],
                parent_anchor=parent_anchor,
                ordinal=ordinal,
                heading=s["text"],
                text=s["text_body"],
            )
        )

    # ---- paragraph 单元（每 section 直接正文，围栏感知分块） ----
    for s in sections:
        body_lines = lines[s["start"] + (1 if s["kind"] != "implicit" else 0) : s["direct_end"]]
        # setext 标题占两行（文本行 + 下划线）：正文从 start+2 起
        if s["kind"] == "setext":
            body_lines = lines[s["start"] + 2 : s["direct_end"]]
        para_chunks = _split_paragraphs(body_lines)
        para_used: set[str] = set()
        for ordinal, chunk in enumerate(para_chunks):
            chunk_text = "\n".join(chunk)
            first_line = chunk[0].strip()
            slug = slugify(first_line, paragraph=True) or "para"
            if slug not in para_used:
                para_used.add(slug)
            else:
                n = 2
                while f"{slug}~{n}" in para_used:
                    n += 1
                slug = f"{slug}~{n}"
                para_used.add(slug)
            anchor = f"{s['anchor']}/{slug}"
            drafts.append(
                UnitDraft(
                    level=UnitLevel.PARAGRAPH,
                    relpath=relpath,
                    anchor_path=anchor,
                    parent_anchor=s["anchor"],
                    ordinal=ordinal,
                    heading=first_line[:160],
                    text=chunk_text,
                )
            )

    return drafts
