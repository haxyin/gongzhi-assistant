"""中文切块。**纯函数，不碰任何模型**，所以能在开发机上直接测。

切块粒度不是拍脑袋定的：XLM-R（BGE-M3 的分词器，25 万词表）对中文的
token/字符比实测是 **0.58–0.73**（2026-09-24，目标盒子上量的）。
400 字 ≈ 230–290 token，离 `MAX_LEN=512` 还有一半余量——
所以 400 字是**保守取值**，检索太碎的话放宽到 600–700 也不必动 MAX_LEN。

## 为什么按句子装，而不是按段落切

段落长度方差极大：大纲里的「一、课程性质」三个字成段，教材里的一个自然段
能有两千字。按段落切会同时产生大量空块和超长块。所以做法是
**先把文本拆成句子，再贪心装到 400 字**——段落长就自然多装几条句子，
段落短就跟后面的句子合并。段落边界因此是「软」的，只影响句子的划分，
不影响最终的块长分布。

## 重叠为什么是 80 字

问题的场景：答案横跨块边界。比如「子集构造法的步骤」在第 3 块末尾讲了一半、
第 4 块开头讲另一半，块尾没有重叠的话，只命中第 4 块会缺前提。
80 字约等于两个短句，够把跨界的指代（「这个算法」「上述过程」）带过去，
又不至于让相邻块过于雷同、把检索结果的多样性挤掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contracts.kb import Chunk

# 目标块长（字符）。见模块 docstring：这是量过的保守值。
TARGET_CHARS = 400
# 相邻块的重叠长度（字符）
OVERLAP_CHARS = 80
# 单块硬上限。超过就强切——**必须有这个上限**，
# 否则一整页没有任何标点的文本会产出几万字的巨块，嵌入时被 tokenizer
# 截断到 512 token，后面的内容静默丢失（不报错，最坏的一种失败）。
MAX_CHARS = 900


@dataclass(frozen=True)
class TextBlock:
    """解析层交出来的一段文本 + 它来自哪。

    `page` 让引用能指回「第 12 页」——`QACitation.locator` 要的就是这个。
    纯文本文件没有页的概念，`page=None`。
    """

    text: str
    page: int | None = None


# ── 句子边界 ────────────────────────────────────────────────────────
#
# 中文句末标点 + 英文句末标点。分号也算边界：中文分号分隔的是小句，
# 作为装填单位比整段更灵活，装不下时能更早断开。
_ENDERS = "。！？；…!?;"
# 句末标点后面跟着的收尾符号，必须一起吃掉——
# 「他说：「好。」」如果只切到「好。」，那个」会变成下一句的开头。
_CLOSERS = "」』”’\"'）)】〕》〉］]"
# 换行也是边界：`pdftotext -layout` 的输出是一行一个视觉行，
# 不认换行的话一整页会变成一句「话」。
_BREAKS = "\n\r"

# 章标题：「第三章」「第 3 节」「Chapter 3」。
# 中了就在后续块上打 chapter 标记——PRD 6.5 要求课程元数据可检索，
# 而 SourceDoc 上没有 chapter 字段（见契约层 docstring），只能在块级补。
#
# ⚠️ 刻意**不认**「3.1 词法分析」这种编号小标题：它和作业里的题号
# 「1. 简述词法分析器的作用」在字面上无法区分，认了会把每道题都变成一章。
# 宁可漏，不可错——chapter 是要给老师做筛选用的，标错了比没有更坏。
_CHAPTER_RE = re.compile(
    r"^\s*(第\s*[0-9一二三四五六七八九十百]+\s*[章节讲]|Chapter\s+\d+)"
)


def _is_boundary(text: str, i: int) -> bool:
    """位置 i 是不是一个句子边界。"""
    ch = text[i]
    if ch in _BREAKS:
        return True
    if ch in _ENDERS:
        return True
    if ch == ".":
        # 小数点不能当句号：`3.14` 里的点两边都是数字。
        # 缩写（`Dr.`）会误判，但中文教学材料里罕见，不值得为它加一张缩写表。
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < len(text) else ""
        return not (prev.isdigit() and nxt.isdigit())
    return False


def split_sentences(text: str) -> list[str]:
    """切成句子片段。**返回的是原始切片**——拼回去等于原文。"""
    spans: list[tuple[int, int]] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        if _is_boundary(text, i):
            j = i + 1
            while j < n and text[j] in _CLOSERS:
                j += 1
            spans.append((start, j))
            start = j
            i = j
            continue
        i += 1
    if start < n:
        spans.append((start, n))
    return [text[a:b] for a, b in spans]


def normalize(text: str) -> str:
    """压平空白。

    `pdftotext -layout` 的输出里充满用来对齐版面的连续空格，
    不压掉它们的话块长统计会被灌水（真实内容可能只有一半）。
    换行压成一个空格——块是要喂给嵌入模型的，版面在这里没有意义。
    """
    return re.sub(r"\s+", " ", text)


def _hard_split(text: str, limit: int) -> list[str]:
    """无标点长文本的兜底强切。

    按 `limit` 硬切，但尽量往后找一个空格/逗号再断，免得把英文单词劈两半。
    找不到就真的硬切——**必须有产出**，静默丢内容比切得难看严重得多。
    """
    out: list[str] = []
    while len(text) > limit:
        cut = limit
        window = text.rfind(" ", limit // 2, limit)
        if window > 0:
            cut = window
        out.append(text[:cut])
        text = text[cut:]
    if text:
        out.append(text)
    return out


def _has_content(text: str) -> bool:
    """这段文字里有没有「字」。**只判标点和空白的片段不算内容。**

    为什么值得单独一个函数：PDF 转出来的文本里到处是孤立的标点残片
    （表格边框、项目符号、被拆散的括号）。它们会变成一个个只有
    「。」或「，，」的块，检索命中后前端显示的引用是一片空白——
    老师完全看不出这条命中是什么，只会觉得检索坏了。

    `\\w` 在 Python 3 里是 Unicode 感知的，中日韩汉字算 `\\w`，
    而 `。，、；（）` 不算，正好是我们要的判据。
    """
    return re.search(r"\w", text) is not None


def detect_chapter(raw: str) -> str | None:
    """认章标题。认不出返回 None——**不做猜测**。

    ★ 传进来的必须是**未压平空白**的原始切片。压平会把换行变成空格，
    标题就和后面的正文粘成一句，取整行时会把正文一起吃进去。
    """
    if not _CHAPTER_RE.match(raw):
        return None
    line = raw.split("\n", 1)[0].strip()
    return line[:40] or None


@dataclass(frozen=True)
class _Unit:
    """装填单位 = 一句（或强切出来的一段）+ 它的出处。"""

    text: str
    page: int | None
    chapter: str | None


def _flatten(blocks: list[TextBlock]) -> list[_Unit]:
    units: list[_Unit] = []
    chapter: str | None = None
    for block in blocks:
        for raw_sentence in split_sentences(block.text):
            # ★ 在压平空白**之前**认标题，理由见 detect_chapter
            found = detect_chapter(raw_sentence)
            if found:
                chapter = found
            sentence = normalize(raw_sentence)
            if not _has_content(sentence):
                continue
            for piece in (
                _hard_split(sentence, MAX_CHARS) if len(sentence) > MAX_CHARS else [sentence]
            ):
                if _has_content(piece):
                    units.append(_Unit(piece, block.page, chapter))
    return units


def _tail_for_overlap(units: list[_Unit], overlap: int) -> list[_Unit]:
    """从块尾倒着取，凑够 overlap 个字符。

    至少留一条在上一块里（否则上一块会整个被搬走，产出重复块）。
    """
    carried: list[_Unit] = []
    total = 0
    for unit in reversed(units):
        if carried and total + len(unit.text) > overlap:
            break
        carried.append(unit)
        total += len(unit.text)
    carried.reverse()
    return carried


def _locator(units: list[_Unit]) -> str:
    """人看的定位串。`QACitation.locator` 直接用它。"""
    pages = [u.page for u in units if u.page is not None]
    chapter = next((u.chapter for u in units if u.chapter), None)
    parts: list[str] = []
    if chapter:
        parts.append(chapter)
    if pages:
        lo, hi = min(pages), max(pages)
        parts.append(f"第 {lo} 页" if lo == hi else f"第 {lo}–{hi} 页")
    return " · ".join(parts) if parts else "全文"


def _make_chunk(units: list[_Unit], doc_id: str, course_id: str, ordinal: int) -> Chunk:
    text = "".join(u.text for u in units).strip()
    pages = [u.page for u in units if u.page is not None]
    return Chunk(
        chunk_id=f"{doc_id}:{ordinal}",
        doc_id=doc_id,
        course_id=course_id,
        ordinal=ordinal,
        text=text,
        locator=_locator(units),
        page=min(pages) if pages else None,
        char_len=len(text),
        chapter=next((u.chapter for u in units if u.chapter), None),
    )


def chunk_blocks(
    blocks: list[TextBlock],
    doc_id: str,
    course_id: str,
    target: int = TARGET_CHARS,
    overlap: int = OVERLAP_CHARS,
) -> list[Chunk]:
    """把解析出来的文本块切成可检索的 `Chunk`。

    ★ 保证：**永远不产出空块**，也永远不产出超过硬上限的块。
    空块会让检索返回一个没有内容的引用（前端显示一片空白），
    超长块会被 tokenizer 静默截断。两个都得从源头堵掉。
    """
    units = _flatten(blocks)
    if not units:
        return []

    chunks: list[Chunk] = []
    current: list[_Unit] = []
    current_len = 0

    for unit in units:
        if current and current_len + len(unit.text) > target:
            chunks.append(_make_chunk(current, doc_id, course_id, len(chunks)))
            carried = _tail_for_overlap(current, overlap)
            carried_len = sum(len(u.text) for u in carried)
            # 带了重叠也放不下这一句 → 干脆不带。
            # 否则这一句会和重叠一起超硬上限，被 tokenizer 静默截断。
            if carried_len + len(unit.text) > target:
                carried, carried_len = [], 0
            current, current_len = carried, carried_len
        current.append(unit)
        current_len += len(unit.text)

    if current:
        chunks.append(_make_chunk(current, doc_id, course_id, len(chunks)))

    return chunks
