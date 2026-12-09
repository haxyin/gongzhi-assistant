"""`contracts.kb` 的回归测试。

纯 Pydantic，不需要任何模型依赖——这些断言跑在开发机上，毫秒级。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from contracts.kb import (
    Chunk,
    CourseRecord,
    DocKind,
    IngestState,
    KBDocument,
    SearchHit,
    doc_kind_from_filename,
)
from contracts.common import SourceDoc
from contracts.homework import QAAnswer


def _chunk(**kw: object) -> Chunk:
    base: dict[str, object] = {
        "chunk_id": "d1:0",
        "doc_id": "d1",
        "course_id": "c1",
        "ordinal": 0,
        "text": "第三章 词法分析的教学目标是掌握正规式到 DFA 的转换。",
        "locator": "第 3 章 · 第 12 页",
        "page": 12,
    }
    base.update(kw)
    return Chunk(**base)  # type: ignore[arg-type]


# ── 类型映射 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("编译原理教材.pdf", DocKind.TEXTBOOK),
        ("第三章教案.docx", DocKind.LECTURE_NOTE),
        ("课件.PPTX", DocKind.SLIDE),          # 大小写要能认
        ("作业照片.JPG", DocKind.IMAGE),
        ("大纲.odt", DocKind.LECTURE_NOTE),
        ("作业.png", DocKind.IMAGE),
        ("随便什么.xyz", DocKind.OTHER),        # ★ 认不出不能抛异常
        ("没有扩展名", DocKind.OTHER),
        # 全角句点不是扩展名分隔符——不能把「教案。docx」这种名字误判
        ("奇怪的.名字.txt", DocKind.LECTURE_NOTE),
        # 路径穿越花招不能影响判断（真文件名在落盘时另有一套规则）
        ("../../etc/passwd.pdf", DocKind.TEXTBOOK),
    ],
)
def test_doc_kind_from_filename(filename: str, expected: DocKind) -> None:
    assert doc_kind_from_filename(filename) == expected


def test_doc_kind_values_fit_source_doc_kind() -> None:
    """★ `DocKind` 的每个值都要能直接塞进 `SourceDoc.kind`（那是个自由 str）。

    这条回归防的是「有人给 DocKind 加了个成员，忘了它要冒充 kind 字段」。
    """
    for kind in DocKind:
        doc = SourceDoc(
            doc_id="d1", course_id="c1", kind=kind.value, filename="x.pdf",
            uri="/tmp/x.pdf", size_bytes=1, uploaded_at=datetime.now(),
        )
        assert doc.kind == kind.value


# ── Chunk ───────────────────────────────────────────────────────────


def test_chunk_fills_char_len_when_omitted() -> None:
    """char_len 不给就按文本长度补——否则每次都是 0，统计全废。"""
    c = _chunk(text="一二三四五")
    assert c.char_len == 5


def test_chunk_keeps_explicit_char_len() -> None:
    assert _chunk(text="一二三四五", char_len=99).char_len == 99


def test_chunk_rejects_negative_ordinal() -> None:
    with pytest.raises(ValueError):
        _chunk(ordinal=-1)


# ── SearchHit → QACitation ──────────────────────────────────────────


def test_hit_to_citation_carries_provenance() -> None:
    """★ 命中必须能变出一条**能指回原文档**的引用。

    这是 `QAAnswer` 那道闸门能不能填满的前提：`answered=True` 必须有 citations，
    而引用里的 doc_id / locator / snippet 全从这条路径来。
    """
    hit = SearchHit(chunk=_chunk(), score=0.83, doc_title="编译原理教材.pdf")
    cite = hit.to_citation()

    assert cite.source_doc_id == "d1"
    assert cite.source_title == "编译原理教材.pdf"
    assert cite.locator == "第 3 章 · 第 12 页"
    assert "词法分析" in cite.snippet


def test_hit_to_citation_falls_back_to_doc_id_when_title_missing() -> None:
    """标题 join 不到时退回 doc_id，**不能是空串**——
    空标题的引用在界面上是一片空白，老师看不出这是哪份资料。"""
    cite = SearchHit(chunk=_chunk(), score=0.5).to_citation()
    assert cite.source_title == "d1"


def test_hit_accepts_negative_similarity() -> None:
    """余弦可以到 -1（反向），门控靠阈值判断，类型层不应该先把它挡掉。"""
    assert SearchHit(chunk=_chunk(), score=-0.9).score == -0.9


def test_hit_rejects_out_of_range_score() -> None:
    with pytest.raises(ValueError):
        SearchHit(chunk=_chunk(), score=1.5)


def test_hit_citations_satisfy_the_qa_answer_gate() -> None:
    """端到端接线：把命中变成 citations 后，`QAAnswer(answered=True)` 必须能构造。

    这条是真正的集成点——两边各自都对、拼起来不满足契约，是最难查的一类 bug。
    """
    hits = [
        SearchHit(chunk=_chunk(), score=0.8, doc_title="教材.pdf"),
        SearchHit(chunk=_chunk(ordinal=1, chunk_id="d1:1"), score=0.7, doc_title="教材.pdf"),
    ]
    ans = QAAnswer(
        query_id="q1",
        answered=True,
        answer="词法分析的教学目标是……",
        citations=[h.to_citation() for h in hits],
    )
    assert len(ans.citations) == 2


# ── CourseRecord ────────────────────────────────────────────────────


def test_course_record_to_ref_is_the_shape_qa_query_needs() -> None:
    """课程注册表要能直接喂给 `QAQuery.course`（`CourseRef`）。"""
    rec = CourseRecord(
        course_id="c1", name="编译原理", code="CS3001",
        term_year=2026, term_half=1, created_at=datetime.now(),
    )
    ref = rec.to_ref()
    assert ref.course_id == "c1"
    assert ref.term.label() == "2026-2027学年 第1学期"


# ── KBDocument ──────────────────────────────────────────────────────


def test_kb_document_wraps_source_doc_rather_than_duplicating_it() -> None:
    src = SourceDoc(
        doc_id="d1", course_id="c1", kind="textbook", filename="教材.pdf",
        uri="/home/inspur/gongzhi/data/files/d1.pdf", size_bytes=1024,
        uploaded_at=datetime.now(),
    )
    kbd = KBDocument(doc=src)
    assert kbd.doc.uri.startswith("/home/inspur/gongzhi/data/"), "uri 必须是盒子本地路径"
    assert kbd.state is IngestState.PENDING
    assert kbd.attempts == 0


def test_ingest_state_covers_the_whole_pipeline() -> None:
    """状态集合是流水线的骨架，改它要连着改 worker 与前端。"""
    assert {s.value for s in IngestState} == {
        "pending", "parsing", "embedding", "ready", "failed",
    }
