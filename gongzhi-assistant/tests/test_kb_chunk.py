"""`edge.chunk` 的回归测试。

纯函数，不碰模型——**毫秒级，不需要 numpy**。这是把切块单独拆成一个模块的
主要理由：它是整条流水线里唯一能在这台开发机上被穷举测试的部分。

重点盯三类会静默出错的地方（不报错，只是结果悄悄坏掉）：
1. 空块 —— 前端会显示一条没有内容的引用
2. 超长块 —— 会被 tokenizer 截断到 512 token，后半段内容丢失
3. 章节标错 —— 老师按章节筛选时会筛出无关的东西
"""

from __future__ import annotations

import pytest

from edge.chunk import (
    MAX_CHARS,
    OVERLAP_CHARS,
    TARGET_CHARS,
    TextBlock,
    chunk_blocks,
    detect_chapter,
    normalize,
    split_sentences,
)

DOC = "d1"
COURSE = "c1"


def _text(chunks: list) -> str:
    return "".join(c.text for c in chunks)


# ── 空输入 ──────────────────────────────────────────────────────────


def test_empty_input_produces_no_chunks() -> None:
    assert chunk_blocks([], DOC, COURSE) == []


@pytest.mark.parametrize("junk", ["", "   ", "\n\n\n", "\t \r\n ", "。", "，，，", "（）【 】"])
def test_blank_input_produces_no_chunks(junk: str) -> None:
    """★ 不能产出空块，**也不能产出只有标点的块**。

    PDF 转出来的文本里到处是孤立的标点残片。它们命中后，前端显示的引用
    是一片空白——老师会以为检索坏了。所以「有没有内容」要在切块层就判掉。
    """
    assert chunk_blocks([TextBlock(text=junk)], DOC, COURSE) == []


def test_prose_survives_the_content_filter() -> None:
    """过滤只针对纯标点，不能误伤正常文本（含中英数混排）。"""
    for text in ["词法分析", "DFA", "3.14", "第三章 词法分析。", "a+b 的推导"]:
        assert chunk_blocks([TextBlock(text)], DOC, COURSE), f"{text!r} 被误过滤了"


def test_blank_blocks_are_skipped_but_real_ones_kept() -> None:
    blocks = [TextBlock(""), TextBlock("第三章 词法分析。"), TextBlock("   \n  ")]
    chunks = chunk_blocks(blocks, DOC, COURSE)
    assert len(chunks) == 1
    assert "词法分析" in chunks[0].text


# ── 硬上限（最要紧的一条）──────────────────────────────────────────


def test_no_chunk_exceeds_the_hard_cap_plain_text() -> None:
    """★ 一万字**没有任何标点**的文本，也不能产出超长块。

    最坏情况：tokenizer 把超长块截断到 512 token，后半段内容
    **静默丢失**（不报错）。所以这个上限必须在切块层堵死。
    """
    text = "编" * 10000
    chunks = chunk_blocks([TextBlock(text)], DOC, COURSE)
    assert chunks
    assert max(c.char_len for c in chunks) <= MAX_CHARS


def test_no_chunk_exceeds_the_hard_cap_with_punctuation() -> None:
    text = "这是一个很长的句子。" * 800
    chunks = chunk_blocks([TextBlock(text)], DOC, COURSE)
    assert max(c.char_len for c in chunks) <= MAX_CHARS


def test_hard_split_does_not_lose_content() -> None:
    """强切之后**内容一个字都不能少**——丢内容比切得难看严重得多。"""
    text = "编" * 10000
    chunks = chunk_blocks([TextBlock(text)], DOC, COURSE)
    # 块之间有重叠，所以拼接后长度 ≥ 原文；但每一个原文位置都必须被覆盖到
    assert len(_text(chunks)) >= len(text)
    assert _text(chunks).count("编") >= 10000


# ── 块长分布 ────────────────────────────────────────────────────────


def test_chunks_are_packed_near_the_target() -> None:
    """正常中文材料：块长应该在目标附近，不能碎成一句一块。"""
    text = "词法分析器读入源程序的字符流，输出记号流。它有两种接口形式。" * 40
    chunks = chunk_blocks([TextBlock(text)], DOC, COURSE)
    assert len(chunks) > 1
    # 除最后一块外，都应该接近目标长度（允许因为句子粒度低于目标）
    for c in chunks[:-1]:
        assert c.char_len > TARGET_CHARS * 0.4, f"块太碎：{c.char_len} 字"


def test_short_input_produces_exactly_one_chunk() -> None:
    chunks = chunk_blocks([TextBlock("第三章 词法分析。教学目标：掌握正规式。")], DOC, COURSE)
    assert len(chunks) == 1
    assert chunks[0].ordinal == 0


# ── 重叠 ────────────────────────────────────────────────────────────


def test_adjacent_chunks_overlap() -> None:
    """★ 相邻块必须有重叠，否则跨块的答案会被腰斩。

    「子集构造法的步骤」这类问题常常一半在第 N 块、一半在第 N+1 块，
    块尾没有重叠的话，只命中后一块会缺前提。
    """
    sentences = [f"第{i}句：这是用来测试重叠的句子，长度大约二十个字。" for i in range(60)]
    chunks = chunk_blocks([TextBlock("".join(sentences))], DOC, COURSE)
    assert len(chunks) >= 3

    for prev, nxt in zip(chunks, chunks[1:]):
        assert prev.text != nxt.text
        # 前一块的尾巴应该能在后一块的开头找到
        tail = prev.text[-OVERLAP_CHARS // 2:]
        assert tail in nxt.text, f"块 {prev.ordinal}→{nxt.ordinal} 之间没有重叠"


def test_overlap_never_swallows_a_whole_chunk() -> None:
    """重叠不能把上一块整个搬过来——那会产出近乎重复的块，挤掉检索多样性。

    ⚠️ 句子必须是**互不相同**的。全是同一句时，「块 A 的文本 == 块 B 的文本」
    是文字内容的必然结果，跟重叠算法没关系，测了等于没测。
    """
    sentences = [f"这是第{i}句用来测试重叠的句子。" for i in range(200)]
    chunks = chunk_blocks([TextBlock("".join(sentences))], DOC, COURSE)
    assert len(chunks) >= 3
    for prev, nxt in zip(chunks, chunks[1:]):
        assert prev.text not in nxt.text, f"块 {prev.ordinal} 被整块搬进了下一块"
        assert prev.text != nxt.text


def test_ordinals_are_contiguous_from_zero() -> None:
    chunks = chunk_blocks([TextBlock("测试句子。" * 300)], DOC, COURSE)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


def test_chunk_id_is_deterministic() -> None:
    """★ chunk_id 必须可重建。

    同一份文档重新入库时 id 不变，重跑才是幂等的——
    随机 uuid 会让每次重试都留下一批孤儿向量。
    """
    blocks = [TextBlock("测试句子。" * 300)]
    first = chunk_blocks(blocks, DOC, COURSE)
    again = chunk_blocks(blocks, DOC, COURSE)
    assert [c.chunk_id for c in first] == [c.chunk_id for c in again]
    assert first[0].chunk_id == f"{DOC}:0"


# ── 页码与引用定位 ──────────────────────────────────────────────────


def test_page_numbers_survive_into_chunks() -> None:
    """★ 引用要能指回「第 12 页」，页码就必须一路带到块上。"""
    blocks = [TextBlock(f"第 {p} 页的正文内容。" * 20, page=p) for p in (10, 11, 12)]
    chunks = chunk_blocks(blocks, DOC, COURSE)
    pages = {c.page for c in chunks}
    assert pages <= {10, 11, 12}
    assert len(pages) > 1, "三页的内容被并成了一块，页码信息就丢了"
    for c in chunks:
        assert "页" in c.locator


def test_locator_reports_a_page_range_when_a_chunk_spans_pages() -> None:
    """跨页的块，定位串要给出**区间**——只写起始页会让老师翻错页。

    区间用的是全角连接号「–」而不是 `-`，所以断言要按区间形态写，
    不能去匹配「第 10 页」这种单页写法（它在这里根本不该出现）。
    """
    blocks = [TextBlock("跨页的正文。" * 60, page=10), TextBlock("接着上一页。" * 60, page=11)]
    chunks = chunk_blocks(blocks, DOC, COURSE)
    joined = " ".join(c.locator for c in chunks)
    assert "第 10–11 页" in joined
    # 页码字段取的是最小页——引用要用它跳转，指向第一页才对
    assert chunks[0].page == 10


def test_locator_falls_back_when_there_is_no_page() -> None:
    """纯文本文档没有页的概念，定位串不能是空的。"""
    chunks = chunk_blocks([TextBlock("没有页码的纯文本。", page=None)], DOC, COURSE)
    assert chunks[0].locator == "全文"
    assert chunks[0].page is None


# ── 章节识别 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "heading,expected",
    [
        ("第三章 词法分析", "第三章 词法分析"),
        ("第 3 章 词法分析", "第 3 章 词法分析"),
        ("第二节 正规式与有限自动机", "第二节 正规式与有限自动机"),
        ("Chapter 3 Lexical Analysis", "Chapter 3 Lexical Analysis"),
    ],
)
def test_detect_chapter_accepts_real_headings(heading: str, expected: str) -> None:
    assert detect_chapter(heading + "\n正文开始。") == expected


@pytest.mark.parametrize(
    "not_heading",
    [
        "1. 简述词法分析器在编译过程中的作用。",
        "3.1 词法分析",
        "（3）子集构造法",
        "教学目标：掌握正规式。",
    ],
)
def test_detect_chapter_rejects_numbered_list_items(not_heading: str) -> None:
    """★ 题号不是章标题。

    作业里的「1. 简述词法分析器的作用」如果被认成章，老师按章节筛选时
    会筛出一堆题号。**宁可漏，不可错。**
    """
    assert detect_chapter(not_heading) is None


def test_chapter_propagates_to_following_chunks() -> None:
    """章标题之后的内容都要归到那一章——直到下一个标题。"""
    blocks = [
        TextBlock("第三章 词法分析\n本章讲词法分析器的构造。" * 30),
        TextBlock("第四章 语法分析\n本章讲语法分析。" * 30),
    ]
    chunks = chunk_blocks(blocks, DOC, COURSE)
    chapters = {c.chapter for c in chunks}
    assert "第三章 词法分析" in chapters
    assert "第四章 语法分析" in chapters
    # 第一个块必须是第三章
    assert chunks[0].chapter == "第三章 词法分析"
    assert chunks[-1].chapter == "第四章 语法分析"


def test_locator_includes_chapter() -> None:
    blocks = [TextBlock("第三章 词法分析\n正文内容。" * 40, page=12)]
    chunks = chunk_blocks(blocks, DOC, COURSE)
    assert "第三章" in chunks[0].locator


# ── 句子切分 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text,count",
    [
        ("一句话。", 1),
        ("第一句。第二句。第三句。", 3),
        ("问句？感叹！陈述。", 3),
        ("分号；也算；边界。", 3),
        ("", 0),
    ],
)
def test_split_sentences_counts(text: str, count: int) -> None:
    assert len(split_sentences(text)) == count


def test_split_sentences_keeps_closing_quotes_with_the_sentence() -> None:
    """「他说：「好。」」——句末的引号必须跟着走，
    否则下一句会以引号开头，看着像排版坏了。"""
    got = split_sentences("他说：「好。」然后走了。")
    assert got[0].endswith("」")


def test_split_sentences_does_not_break_on_decimal_point() -> None:
    """小数点不是句号。`3.14` 不能切成两句。"""
    assert len(split_sentences("圆周率约等于 3.14 这个值。")) == 1


def test_split_sentences_breaks_on_newline() -> None:
    """`pdftotext -layout` 的输出一行一个视觉行，不认换行会把整页粘成一句。"""
    assert len(split_sentences("第一行\n第二行\n第三行")) == 3


def test_split_sentences_round_trips() -> None:
    """切片拼回去必须等于原文——这是「不丢内容」的底层保证。"""
    text = "第一句。第二句！\n第三句？他说：「好。」最后一句。"
    assert "".join(split_sentences(text)) == text


# ── 空白压平 ────────────────────────────────────────────────────────


def test_normalize_collapses_layout_whitespace() -> None:
    """`pdftotext -layout` 的连续对齐空格不压掉，块长统计会被灌水。"""
    assert normalize("第三章    词法分析\n\n  教学目标") == "第三章 词法分析 教学目标"


def test_normalize_preserves_chinese_spacing() -> None:
    assert normalize("词法分析") == "词法分析"


# ── 中英混排 ────────────────────────────────────────────────────────


def test_mixed_chinese_english_chunking() -> None:
    text = (
        "Lexical analysis is the first phase of a compiler. "
        "它把字符流转换为记号流。"
        "The parser then consumes these tokens. "
        "语法分析器消费这些记号。"
    ) * 30
    chunks = chunk_blocks([TextBlock(text)], DOC, COURSE)
    assert chunks
    assert max(c.char_len for c in chunks) <= MAX_CHARS
    assert all(c.text.strip() for c in chunks)
    assert "Lexical" in _text(chunks)
    assert "记号流" in _text(chunks)


def test_realistic_lesson_plan_chunks_sanely() -> None:
    """一份贴近真实教案的文本，走完整条路：块数合理、每块有定位、没有空块。"""
    page = (
        "第三章 词法分析\n"
        "教学目标：\n"
        "一、掌握词法分析器的功能与在编译器中的位置，理解它如何把字符流转换为记号流。\n"
        "二、掌握正规式与有限自动机的等价关系，能够根据正规式手工构造 NFA，"
        "再用子集构造法转换为 DFA，最后做 DFA 最小化。\n"
        "三、了解 Lex 等词法分析器生成工具的使用方法。\n"
        "教学重点：正规式到 DFA 的转换过程。\n"
        "教学难点：子集构造法中 ε-闭包的计算，学生容易漏掉 ε 边导致状态集合不完整。\n"
        "课堂互动设计：给出正规式 (a|b)*abb，让学生在纸上逐步构造 NFA 与 DFA。\n"
    )
    blocks = [TextBlock(page, page=i) for i in range(1, 6)]
    chunks = chunk_blocks(blocks, DOC, COURSE)

    assert len(chunks) >= 3
    assert all(c.text.strip() for c in chunks)
    assert all(c.locator for c in chunks)
    assert all(c.course_id == COURSE and c.doc_id == DOC for c in chunks)
    assert all(c.chapter == "第三章 词法分析" for c in chunks)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    # 检索的关键词必须至少在某一块里完整出现（不能被切散）
    assert any("子集构造法" in c.text for c in chunks)
    # 页码只可能落在真实存在的页上
    assert {c.page for c in chunks} <= {1, 2, 3, 4, 5}


def test_a_document_with_only_punctuation_yields_nothing() -> None:
    """整份文件都是标点 → 0 块。

    ★ 这个结果**必须**如实返回 0，让入库层去判「没抽到文本」并标失败。
    如果这里硬造一个空块出来，扫描件判定就失效了——一份 PPT 导出的图片版
    PDF 会变成「入库成功但检索不到任何东西」，老师只会觉得检索坏了。
    """
    junk = "。，、；：（）【】《》" * 50
    assert chunk_blocks([TextBlock(junk, page=i) for i in range(1, 4)], DOC, COURSE) == []
