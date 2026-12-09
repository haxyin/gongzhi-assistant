"""教案契约的**减速带测试**。

不是覆盖率测试。目的只有两个：

1. **「没有出处的教案」在类型上构造不出来。** 这是教案模块的接地保证，
   和 `QAAnswer` 的两道闸门同一个思路——不能靠实现自觉。
2. 逐周生成与覆盖折算依赖的那几个字段**形状是对的**：
   `knowledge_points` 与 `key_points` 分开、`slides_outline` 是结构化的。

⚠️ **改动 `LessonPlan` 的字段时这里会红，那是故意的。**
特别是 `edge/prompt.py` 的 `_LessonDraft`——它是模型的产出形状，
必须跟着 `LessonPlan` 走（漂移测试在 `test_lesson_prompt.py`）。

跑法：.venv/Scripts/python.exe -m pytest tests/test_lesson_contract.py -q
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from contracts import (
    CourseRef,
    CoverageState,
    LessonGenRequest,
    LessonPlan,
    QACitation,
    SlideOutline,
    Term,
)


def _course() -> CourseRef:
    return CourseRef(course_id="C-1", name="编译原理", term=Term(year=2026, half=1))


def _citation(n: int = 1) -> QACitation:
    return QACitation(
        source_doc_id=f"doc{n}",
        source_title=f"编译原理课件{n}.pdf",
        locator=f"第 {n} 页",
        snippet="词法分析的任务是把字符流转换成记号流。",
    )


def _plan(**overrides) -> LessonPlan:
    """一份最小的合法教案。测试要改哪一项就 override 哪一项。

    ⚠️ `knowledge_points` **故意不在 base 里**——`test_knowledge_points_default_to_empty`
    要测的就是「不传时的默认值」。放进 base 会让那条测试永远测不到东西。
    """
    base = dict(
        lesson_id="L-3",
        course_id="C-1",
        week=3,
        title="词法分析",
        key_points=["正规式到 NFA 的转换"],
        citations=[_citation()],
    )
    base.update(overrides)
    return LessonPlan(**base)


# ── 减速带 ────────────────────────────────────────────────────────

def test_lesson_without_citations_cannot_be_constructed() -> None:
    """★ 没有 citations 的 `LessonPlan` 构造不出来。

    这条钉住的是一条**生成侧纪律**：`edge/lesson.py` 检索不到资料时必须走拒答
    （job 落 FAILED），而不是造一份看起来像教案的东西。
    教案会被老师直接拿去上课，**没有依据的教案比没有教案更糟**。
    """
    with pytest.raises(ValidationError) as excinfo:
        LessonPlan(
            lesson_id="L-3", course_id="C-1", week=3, title="词法分析",
        )
    # 报错必须**能照着做**——只说「字段缺失」不够，要说清该去改哪儿
    assert "citations" in str(excinfo.value)
    assert "拒答" in str(excinfo.value)


def test_empty_citations_is_also_rejected() -> None:
    """空列表和缺字段一样拒——`default_factory=list` 不能变成后门。"""
    with pytest.raises(ValidationError):
        _plan(citations=[])


def test_one_citation_is_enough() -> None:
    """下限是 1，不是「越多越好」——一条课件页码也足以溯源。"""
    assert len(_plan(citations=[_citation()]).citations) == 1


def test_reused_citation_carries_the_qa_shape() -> None:
    """引用复用答疑的 `QACitation`，不是另造一个。

    `contracts/kb.py` 已有先例（底座引用授课模块的类型）。
    两处各造一个「引用」类型只会多出两份要同步的字段。
    """
    plan = _plan()
    cite = plan.citations[0]
    assert isinstance(cite, QACitation)
    # 四个字段一个都不能少——少一个 `locator` 就没法指回「第几页」
    for field in ("source_doc_id", "source_title", "locator", "snippet"):
        assert getattr(cite, field)


def test_citations_survive_a_json_roundtrip() -> None:
    """教案要存进 `lessons` 表、还要从表里读回来，序列化不能丢引用。"""
    plan = _plan()
    back = LessonPlan.model_validate_json(plan.model_dump_json())
    assert back.citations == plan.citations


# ── 形状：知识点 / 重点 / 课件页 ──────────────────────────────────

def test_knowledge_points_are_not_key_points() -> None:
    """★ 知识点与重点/难点是**三个独立字段**，不是一回事。

    一个知识点可以是重点、也可以不是。`CoverageState.covered_points` 追的是
    **知识点**；混进 key_points 就追不了「16 周不重复不遗漏」——
    老师标重点的取舍会让覆盖集合忽大忽小。
    """
    plan = _plan(
        knowledge_points=["记号", "正规式", "有限自动机"],
        key_points=["正规式到 NFA 的转换"],
        difficult_points=["子集构造法的闭包运算"],
    )
    assert plan.knowledge_points == ["记号", "正规式", "有限自动机"]
    assert plan.key_points != plan.knowledge_points
    assert plan.difficult_points != plan.knowledge_points


def test_knowledge_points_default_to_empty() -> None:
    """老教案（或手工造的）没有这一项时不能炸——但要能看出是空的。"""
    assert _plan().knowledge_points == []


def test_slides_outline_is_structured() -> None:
    """★ 课件页是 `{title, bullets}`，**不是一行字符串**。

    原来这里是 `list[str]`，那个形状导不出像样的 ppt（没有每页标题、没有分点），
    而教师实际用得最多的恰恰是课件。改在**没有消费者的时候**是零代价的。
    """
    plan = _plan(slides_outline=[
        SlideOutline(title="什么是词法分析", bullets=["字符流 → 记号流", "编译器的第一站"],
                     notes="用编译器报错信息引入"),
        SlideOutline(title="记号的种类"),
    ])
    assert all(isinstance(s, SlideOutline) for s in plan.slides_outline)
    assert plan.slides_outline[0].bullets == ["字符流 → 记号流", "编译器的第一站"]
    assert plan.slides_outline[0].notes == "用编译器报错信息引入"
    # bullets / notes 可省——模型漏字段不该让整份教案作废，前端补空即可
    assert plan.slides_outline[1].bullets == []
    assert plan.slides_outline[1].notes is None


def test_slide_outline_requires_a_title() -> None:
    """但 `title` 不能省——没标题的一页课件等于没有这一页。"""
    with pytest.raises(ValidationError):
        SlideOutline(bullets=["无标题"])


def test_plain_strings_are_rejected_for_slides() -> None:
    """老形状（一行字符串）必须**明确报错**，不能被 pydantic 悄悄转掉。

    否则老数据读进来会变成一堆无标题的页，导出 ppt 时才发现——
    「静默降级」比「直接报错」难查得多。
    """
    with pytest.raises(ValidationError):
        _plan(slides_outline=["什么是词法分析"])


# ── 覆盖状态 ──────────────────────────────────────────────────────

def test_coverage_is_a_set_not_a_list() -> None:
    """覆盖集合用 `set`：重复知识点自动合一，正是「不重复」要的语义。"""
    cov = CoverageState(course_id="C-1",
                        covered_points=["记号", "记号", "正规式"],
                        covered_outcome_ids=["O-1", "O-1"])
    assert cov.covered_points == {"记号", "正规式"}
    assert cov.covered_outcome_ids == {"O-1"}


def test_coverage_defaults_to_empty_and_week_zero() -> None:
    """还没生成过任何一周时，覆盖是空的、`last_week` 是 0。"""
    cov = CoverageState(course_id="C-1")
    assert cov.covered_points == set()
    assert cov.covered_outcome_ids == set()
    assert cov.last_week == 0


# ── 生成请求 ──────────────────────────────────────────────────────

def test_request_keeps_coverage_but_it_is_advisory() -> None:
    """`coverage` 字段保留（客户端要拿它渲染提示），但**服务端一定重算**。

    这里只能钉住「字段还在、能传」；「传了不被采信」是服务层的行为，
    由 `test_lesson_service.py` 钉。放在这里是为了让读者知道**这两件事是分开的**，
    免得看到字段还在就以为它是权威来源。

    ⚠️ 采信的后果很实在：一个 HTTP 请求就能注入**空集合**（强制重复已讲过的内容）
    或**满集合**（压制本该讲的内容），而且不报错。
    """
    cov = CoverageState(course_id="C-1", covered_points={"记号"}, last_week=2)
    req = LessonGenRequest(
        course=_course(), week=3, topic="词法分析", coverage=cov,
    )
    assert req.coverage is not None
    assert req.coverage.covered_points == {"记号"}
    # 不传也行——它不是必填
    assert LessonGenRequest(course=_course(), week=3, topic="词法分析").coverage is None


def test_week_must_be_positive_on_both_types() -> None:
    """周次从 1 起。0 或负数会让覆盖折算的排序出怪事。

    ★ **两处都要拦，缺一不可。** `LessonPlan` 拦的是"造不出坏教案"，
    `LessonGenRequest` 拦的是**"别花冤枉钱"**——请求侧不拦的话，
    `week=0` 会一路走到云端调用（一次约 14 500 输入 token）之后才炸。
    """
    with pytest.raises(ValidationError):
        _plan(week=0)
    with pytest.raises(ValidationError):
        _plan(week=-1)
    with pytest.raises(ValidationError):
        LessonGenRequest(course=_course(), week=0, topic="x")
    with pytest.raises(ValidationError):
        LessonGenRequest(course=_course(), week=-1, topic="x")


# ── 导出面 ────────────────────────────────────────────────────────

def test_plan_dumps_to_json_with_chinese_intact() -> None:
    """导出链路以 JSON 为唯一中间形态（用户已拍板），中文不能变成 `\\uXXXX`。

    `ensure_ascii=False` 是 `model_dump_json` 的默认行为，但这条**依赖**值得钉住：
    哪天有人为了「稳妥」改成 ascii，导出的 docx/pptx 与页面预览就会不一致。
    """
    raw = _plan().model_dump_json()
    assert "词法分析" in raw
    assert json.loads(raw)["citations"][0]["source_title"] == "编译原理课件1.pdf"
