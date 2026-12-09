"""`edge/prompt.py` —— 提示词构造、宽容抽取、草稿与契约的漂移。

三组：
1. **抽取**：围栏和寒暄要吃得了，**三种失败要分得开**
2. **漂移**：`LessonPlan` 加了字段而没人想过"模型要不要产出它" → 这里红
3. **提示词内容**：已覆盖清单要**编号**、缺的周要**显式说**

跑法：.venv/Scripts/python.exe -m pytest tests/test_lesson_prompt.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from contracts import INSUFFICIENT_MARK, Chunk, LearningOutcome, LessonPlan, SearchHit, VerbLevel
from edge.prompt import (
    COURSE_PLAN_MAX_TOKENS,
    DRAFT_TO_PLAN,
    INJECTED_FIELDS,
    LESSON_MAX_TOKENS,
    OUTCOME_REWRITE_MAX_TOKENS,
    REWRITE_SCHEMA,
    SLIDE_DRAFT_MAX_TOKENS,
    SLIDE_DRAFT_SCHEMA,
    JsonExtractionError,
    _CoursePlanDraft,
    _DraftOutcome,
    _LessonDraft,
    _OutcomeRewriteDraft,
    _SlideDraftDraft,
    build_course_plan_prompt,
    build_lesson_prompt,
    build_outcome_rewrite_prompt,
    build_slide_draft_prompt,
    extract_json,
)


def _hit(n: int = 1) -> SearchHit:
    return SearchHit(
        chunk=Chunk(
            chunk_id=f"d{n}:0", doc_id=f"d{n}", course_id="C-1", ordinal=0,
            text="词法分析的任务是把字符流转换成记号流。", locator=f"第 {n} 页",
        ),
        score=0.8, doc_title=f"编译原理课件{n}",
    )


def _outcomes() -> list[LearningOutcome]:
    return [
        LearningOutcome(outcome_id="O-1", statement="能写出正规式到 NFA 的转换",
                        verb_level=VerbLevel.APPLY),
        LearningOutcome(outcome_id="O-2", statement="能分析词法错误",
                        verb_level=VerbLevel.ANALYZE),
    ]


# ── 抽取 ──────────────────────────────────────────────────────────

def test_extracts_plain_json() -> None:
    assert extract_json('{"a": 1}') == '{"a": 1}'


def test_extracts_through_markdown_fence() -> None:
    """模型很爱加 ```json 围栏。"""
    raw = '```json\n{"title": "词法分析"}\n```'
    assert extract_json(raw) == '{"title": "词法分析"}'


def test_extracts_through_chatter() -> None:
    """也爱加寒暄。取第一个 `{` 到最后一个 `}`。"""
    raw = '好的，这是您要的教案：\n{"title": "词法分析"}\n希望对您有帮助！'
    assert extract_json(raw) == '{"title": "词法分析"}'


def test_no_braces_at_all() -> None:
    """回复里一个括号都没有——模型压根没打算给 JSON。"""
    with pytest.raises(JsonExtractionError) as err:
        extract_json("我无法完成这个任务。")
    assert "找不到" in str(err.value)


def test_closed_but_invalid_json_is_not_blamed_on_truncation() -> None:
    """★ 闭合但非法 = **模型写坏了**，不是截断。

    这一条是量出来的（`bench/preflight-lesson.py`）：模型确实会吐出
    "收尾括号齐全但中间少个逗号"的 JSON，而它的 token 用量**根本没顶到上限**。
    归因错的话，会去加预算——而加预算对"写坏了"一点用都没有。
    """
    bad = '{"title": "词法分析", "knowledge_points": ["记号" "正规式"]}'
    with pytest.raises(JsonExtractionError) as err:
        extract_json(bad, hit_cap=False)
    assert err.value.truncated is False
    assert "写坏了" in str(err.value)


def test_same_text_with_hit_cap_is_blamed_on_truncation() -> None:
    """同样的文本，但这次 `output_tokens` 顶到了上限 → 归因成截断。

    这就是为什么 `hit_cap` 要由**调用方**传进来：只有它拿得到 `usage`。
    """
    bad = '{"title": "词法分析", "knowledge_points": ["记号" "正规式"]}'
    with pytest.raises(JsonExtractionError) as err:
        extract_json(bad, hit_cap=True)
    assert err.value.truncated is True
    assert "截断" in str(err.value)


def test_agent_failure_mark_is_classified_as_truncation() -> None:
    """网关的兜底话术要**单独归因**，不能当成"模型没按 JSON 输出"。

    ⚠️ 这句英文在真机上就是这么出现的（`status` 还报 completed）。
    认清它，排查方向才是"加预算"而不是"改提示词"。
    """
    with pytest.raises(JsonExtractionError) as err:
        extract_json("⚠️ Agent couldn't generate a response. Please try again.")
    assert err.value.truncated is True
    assert "agent" in str(err.value).lower()


def test_does_not_use_closing_brace_to_rule_out_truncation() -> None:
    """★ 反向测试：截断在字符串中间时，抽出来的串**照样以 `}` 结尾**。

    `rfind("}")` 会落在更早的嵌套对象上。所以"有闭合括号"**不能**证明没截断——
    真正能证明的只有 `hit_cap`。这条钉住这个反直觉的事实，
    防止有人把判据改回"看结尾"。
    """
    truncated_mid_string = '{"title": "词法分析", "slides_outline": [{"title": "引言"}'
    with pytest.raises(JsonExtractionError) as err:
        extract_json(truncated_mid_string, hit_cap=True)
    assert err.value.truncated is True


# ── 草稿与契约不漂移 ──────────────────────────────────────────────

def _plan_field_names() -> set[str]:
    return set(LessonPlan.model_fields)


def test_draft_fields_map_onto_the_contract_exactly() -> None:
    """★★ **这是本文件最重要的一条。**

    `LessonPlan` 加了字段（比如以后要加 `references`），
    而没人想过"模型要不要产出它、还是我们注入" → 这里立刻红。

    不红的话，新字段会**永远默默是默认值**，而且没人会发现——
    比"报错"难查得多。
    """
    draft_fields = set(_LessonDraft.model_fields)
    assert draft_fields == set(DRAFT_TO_PLAN), (
        "草稿的字段集与 DRAFT_TO_PLAN 的键不一致："
        f"草稿多了 {draft_fields - set(DRAFT_TO_PLAN)}，"
        f"映射多了 {set(DRAFT_TO_PLAN) - draft_fields}"
    )
    missing = set(DRAFT_TO_PLAN.values()) - _plan_field_names()
    assert not missing, f"映射指向了 LessonPlan 上不存在的字段：{missing}"


def test_contract_fields_are_all_accounted_for() -> None:
    """`LessonPlan` 的每个字段，要么是模型产出的，要么是我们注入的——**没有第三种**。

    第三种就是"没人管"的字段，它会永远停在默认值上，
    而且**不会报错**——正是这条测试要拦的。
    """
    accounted = set(DRAFT_TO_PLAN.values()) | set(INJECTED_FIELDS)
    assert accounted == _plan_field_names(), (
        "有字段既不在 DRAFT_TO_PLAN 也不在 INJECTED_FIELDS："
        f"{_plan_field_names() - accounted}"
    )


def test_draft_does_not_let_the_model_control_identity_or_sources() -> None:
    """★ 出处与身份**不能**由模型产出。

    `citations` 一旦进了草稿，模型就能编 `doc_id`——"接地"这条线当场断掉；
    `lesson_id` / `course_id` / `week` 进了草稿，模型就能把教案写到别的周去。
    """
    for field in INJECTED_FIELDS:
        assert field not in _LessonDraft.model_fields, f"{field} 不该出现在草稿里"


def test_lesson_draft_validates_the_real_shape() -> None:
    raw = """{"title": "词法分析", "covered_outcome_ids": ["O-1"],
              "knowledge_points": ["记号", "正规式"], "slides_outline": [
                {"title": "引言", "bullets": ["编译器第一站"]}],
              "duration_min": 90}"""
    draft = _LessonDraft.model_validate_json(raw)
    assert draft.covered_outcome_ids == ["O-1"]
    assert draft.slides_outline[0].title == "引言"


def test_course_plan_draft_takes_covers_as_ordinals() -> None:
    """考核项用**序号**引用目标，不用 id——id 在模型回答时还不存在。"""
    raw = """{"title": "编译原理", "outcomes": [
                {"statement": "能转换正规式", "verb_level": "apply"}],
              "schedule": [{"week": 1, "topic": "引论", "knowledge_points": ["编译器结构"]}],
              "assessments": [{"name": "期中", "kind": "exam", "covers": [1],
                               "level": "apply"}]}"""
    draft = _CoursePlanDraft.model_validate_json(raw)
    assert draft.assessments[0].covers == [1]
    assert draft.assessments[0].level == VerbLevel.APPLY


def test_assessment_level_may_be_missing() -> None:
    """模型会漏申报层级。**允许缺省**，但要能看出来——审计会报 `level_undeclared`。"""
    raw = """{"title": "t", "outcomes": [], "schedule": [],
              "assessments": [{"name": "期中", "kind": "exam", "covers": []}]}"""
    draft = _CoursePlanDraft.model_validate_json(raw)
    assert draft.assessments[0].level is None


# ── 提示词内容 ────────────────────────────────────────────────────

def test_lesson_prompt_lists_covered_points_numbered() -> None:
    """★ 已覆盖清单要**编号**——这是"禁止重复"能被模型照做的关键。

    `covered_points` 是自由文本，字符串去重必然漏，所以提示词这一侧必须
    要求模型**复用原措辞**；编号清单是让"第几条"可被引用的最低要求。
    """
    prompt = build_lesson_prompt(
        course_name="编译原理", week=3, topic="词法分析",
        outcomes=_outcomes(), covered_points=["记号", "语法树"],
        covered_outcome_ids=["O-1"], hits=[_hit()],
    )
    assert "1. " in prompt and "2. " in prompt
    assert "禁止重复" in prompt
    assert "记号" in prompt and "语法树" in prompt


def test_lesson_prompt_offers_outcome_ids_to_choose_from() -> None:
    """目标要**带 id** 列出来——模型回报的是 id，那是覆盖折算唯一的硬保证。"""
    prompt = build_lesson_prompt(
        course_name="编译原理", week=3, topic="词法分析",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        hits=[_hit()],
    )
    assert "O-1" in prompt and "O-2" in prompt
    assert "只能从这里选" in prompt


def test_lesson_prompt_states_missing_weeks_explicitly() -> None:
    """★ 缺的周必须**显式告诉模型**，否则它会默默重讲。

    顺带钉住"不生成的时候不吭声"这个默认行为——缺的周为空时不该出现这句话。
    """
    with_gap = build_lesson_prompt(
        course_name="编译原理", week=5, topic="语法分析",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        missing_weeks=[4], hits=[_hit()],
    )
    assert "没有教案" in with_gap and "4" in with_gap

    without_gap = build_lesson_prompt(
        course_name="编译原理", week=5, topic="语法分析",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        hits=[_hit()],
    )
    assert "没有教案" not in without_gap


def test_lesson_prompt_carries_the_material_and_the_refusal_rule() -> None:
    """接地：资料片段要进去，且**没有依据时只回「资料不足」**，不许编。"""
    prompt = build_lesson_prompt(
        course_name="编译原理", week=3, topic="词法分析",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        hits=[_hit()],
    )
    assert "[1] 《编译原理课件1》第 1 页" in prompt
    assert INSUFFICIENT_MARK in prompt
    assert "一条都不要编" in prompt


def test_lesson_prompt_pins_the_week_and_topic() -> None:
    """周次与主题要落在提示词里——串周是最难查的错（教案内容对、周次错）。"""
    prompt = build_lesson_prompt(
        course_name="编译原理", week=7, topic="语义分析",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        hits=[_hit()],
    )
    assert "第 7 周" in prompt
    assert "语义分析" in prompt


def test_course_plan_prompt_demands_every_week() -> None:
    prompt = build_course_plan_prompt("编译原理", 16, [_hit()])
    assert "16" in prompt
    assert "week 从 1 到 16" in prompt
    assert "序号（从 1 开始）" in prompt


def test_course_plan_allows_laying_out_the_material_but_lesson_does_not() -> None:
    """★★ 规划必须**明确允许排布**，逐周必须**保持严格**。两条一起钉。

    2026-10-03 真事故（用户点了 9 次云端调用）：材料里明明有完整的九章学时分配表、
    考核方式、三维教学目标，整门课规划却回「【资料不足】」。真因是提示词结尾那句
    「资料里没有的内容只回复【资料不足】」——它把「**把章节排成 N 周**」和
    「编造」混成了一件事，而"第 5 周讲什么"材料里确实没写，模型于是缩回逃生口。

    修法是**给规划一份自己的输出纪律**（`_plan_output_rules`），把两件不是编造的事
    说清楚：① 排布 ② 把「掌握 X」改写成「能应用 X」。

    ⚠️ 本测试的第二半同样重要：**逐周教案那条路不能被放宽**。
    那一周该讲什么，材料里有就有、没有就没有，改宽了就会开始编——那正是
    「一条都不要编」要防的事。所以断言两份提示词**分道扬镳**。
    """
    plan = build_course_plan_prompt("数据结构", 16, [_hit()])
    lesson = build_lesson_prompt(
        course_name="数据结构", week=5, topic="树与二叉树",
        outcomes=_outcomes(), covered_points=[], covered_outcome_ids=[],
        hits=[_hit()],
    )

    # 规划：排布是合法的，且拿学时按周摊开这件事要说到
    assert "排布" in plan
    assert "不是编造" in plan
    assert "逐周怎么摊开本来就要你来安排" in plan
    # 规划：改写说法也要被明确允许（否则模型会因为材料里全是"掌握/理解"
    #   而以为必须新增目标，再一次缩回去——两条边界缺一条都不够）
    assert "改写" in plan
    # 规划：逃生口要**收窄到具体条件**，不能是一句无差别的话
    assert "要教什么" in plan

    # 逐周：那两条许可**必须不在**，且原始的严格纪律原样保留
    assert "排布" not in lesson
    assert "不是编造" not in lesson
    assert INSUFFICIENT_MARK in lesson
    assert "一条都不要编" in lesson

    # 两份都得带 `INSUFFICIENT_MARK`：判据是全文 `in`，两边不一致的话
    # 教案侧会把一段编出来的东西当成教案收下。
    assert INSUFFICIENT_MARK in plan


def test_budgets_have_headroom_over_the_measured_floor() -> None:
    """★ 生成预算必须**高于实测下限**。

    下限是量出来的，而且**必须用真提示词量**——2026-09-27 那轮用的是合成
    提示词（约 600 字、没有资料片段），量出「规划 6000 就够」，于是取了 6000；
    2026-10-04 用真课 + 真检索重测（`bench/repro-real-prompt.py`），同一门课
    在 6000 下**正好顶格**、正文变成兜底话术，12000 才过（只用了 2321）。

    这条测试是防有人"顺手省点 token"把它调小回那次错误的结论。
    """
    # 真提示词 6344 字 / 12 条资料：6000 **证明会挂**，12000 证明能过。
    # 所以 12000 不是"留了余量"，是"低于它已经实测失败"。
    assert COURSE_PLAN_MAX_TOKENS >= 12000
    # 真提示词 6189 字 / 6 条资料：6000 通过、用了 3424（余量只有 1.75×）。
    # ⚠️ 两种形状的提示词一样大（差 3%），而规划那种证明过推理能一个人烧光
    #    6000，所以教案这边**没有理由比规划小**——现在也是 12000。
    assert LESSON_MAX_TOKENS >= 6000


# ── 学习目标一键改写的提示词 ──────────────────────────────────────
#
# 这条提示词要防的不是"格式不对"，是**内容跑偏**。两种，都会静默发生：
# ① 模型把目标换了一个（「理解词法分析」→「理解语法分析」）——改完看着像成功；
# ② 模型认为改写是**编造**，回一句「资料不足」——于是每次改写都失败，
#    而失败信息说得头头是道（老师会去知识库里找一份并不存在的问题）。

def _rewrite_prompt(outcome: LearningOutcome | None = None) -> str:
    return build_outcome_rewrite_prompt(
        "编译原理",
        outcome or LearningOutcome(
            outcome_id="O-2", statement="理解词法分析", verb_level=VerbLevel.UNDERSTAND,
        ),
    )


def test_the_rewrite_prompt_carries_the_course_name_and_the_target() -> None:
    """课程名与**目标原文**都要在提示词里——模型没有别的依据。

    ⚠️ 目标要带 `outcome_id` 渲染（`_render_outcomes`）：提示词里出现编号，
    模型才不会自己编一个 id 回来。
    """
    prompt = _rewrite_prompt()
    assert "编译原理" in prompt
    assert "理解词法分析" in prompt
    assert "O-2" in prompt


def test_the_rewrite_prompt_forbids_changing_the_meaning() -> None:
    """★ 不许改变含义：只改措辞，不换主题、不增删知识点、不扩缩范围。

    不写这一条的话，模型会把「理解词法分析」改写成「理解语法分析」——
    一个**看似成功**的改写，而老师可能直接按它去备课。
    """
    prompt = _rewrite_prompt()
    assert "只改措辞" in prompt
    assert "不许改变含义" in prompt
    assert "绝不能" in prompt, "要给出反例，光说'不要跑偏'模型不知道什么叫跑偏"


def test_the_rewrite_prompt_only_allows_measurable_verbs() -> None:
    """★ 动词必须落在 `apply` 及以上那四个里，并给出中文说法。

    只写"动词要具体"是不行的：模型会写出「能理解词法分析」——中文看着很具体，
    层级还是 `understand`，照样考不了。所以枚举 + 中文对照表两样都要有。
    """
    prompt = _rewrite_prompt()
    for level in (VerbLevel.APPLY, VerbLevel.ANALYZE, VerbLevel.EVALUATE, VerbLevel.CREATE):
        assert level.value in prompt, f"允许的层级 {level.value} 没在提示词里"
    # ★ 低两层**不许**进 schema 的枚举——那是"可以选"的意思
    assert '"apply|analyze|evaluate|create"' in REWRITE_SCHEMA
    for banned in (VerbLevel.REMEMBER, VerbLevel.UNDERSTAND):
        assert banned.value not in REWRITE_SCHEMA, (
            f"{banned.value} 出现在 schema 的枚举里——等于告诉模型它可以选"
        )


def test_the_rewrite_prompt_forbids_the_insufficient_mark() -> None:
    """★★ 明确禁止回「资料不足」——**这条不写，每一次改写都会失败**。

    有现成先例：`_plan_output_rules` 也是为同一个原因写的
    （模型真的把「掌握 X」→「能应用 X」这种改写当成过编造而拒答）。
    拒答本身不报错，只是改写永远出不来结果。
    """
    prompt = _rewrite_prompt()
    assert INSUFFICIENT_MARK in prompt, "没提这个标记，模型就会用它"
    assert "不要" in prompt or "不许" in prompt
    assert "不需要材料" in prompt or "不需要任何材料" in prompt, (
        "要正面说清'改写不需要材料'，只说'不许回'模型还是会犹豫"
    )
    # ★ 光有"禁止"不够——要给它**理由**（这不是编造，是换一种说法）。
    #   下面那句是这条提示词独有的：`_OUTCOME_REWRITE_OUTPUT_RULES` 里
    #   只有禁令，删掉正文的 ③ 之后光看输出纪律，模型仍然不知道为什么。
    assert "不是编造" in prompt, (
        "只写了禁令、没写'为什么这不是编造'——模型会照样犹豫"
    )


def test_the_rewrite_prompt_does_not_reuse_the_generic_output_rules() -> None:
    """★★ 改写的输出纪律**不能**照抄 `_OUTPUT_RULES`——它带着一个反面逃生口。

    `_OUTPUT_RULES` 里那句「资料里没有的内容，**只回复**『资料不足』」是给
    **检索类**调用写的（那里资料才是依据）。搬到这条路上就直接和
    「不许回资料不足」自相矛盾，而模型会**照抄那一条**——
    于是每次改写都回一句"资料不足"，失败得还很有道理。

    （2026-10-03 同一个坑在规划那条路上浪费过 9 次云端调用。）
    """
    prompt = _rewrite_prompt()
    assert "资料里没有的内容" not in prompt
    assert INSUFFICIENT_MARK in prompt
    # 反过来说明它用的是自己那份规则：那句"没有别的逃生口"只在改写这份里
    assert "逃生口" in prompt


def test_the_rewrite_draft_has_exactly_two_fields() -> None:
    """★ 字段集钉死在两个上，而且**故意不复用** `_DraftOutcome`。

    复用的话，将来给规划草稿加一个字段（比如让模型同时报知识点）
    会**顺手改到改写这条路上**——多出来的字段没有落库位置，会被静默丢掉。
    """
    assert set(_OutcomeRewriteDraft.model_fields) == {"statement", "verb_level"}
    assert _OutcomeRewriteDraft is not _DraftOutcome
    assert _OutcomeRewriteDraft.model_fields["verb_level"].annotation is VerbLevel


def test_the_rewrite_budget_is_declared_unmeasured() -> None:
    """★ 2000 是**推断**出来的，不是量出来的——注释里必须写着这件事。

    不能量是因为这条提示词不带资料片段、不带日历（不到 1000 字），
    `edge/prompt.py` 顶部那批"6000 顶格"的数据对它不适用。
    哪天有人拿别的形状的数据来"证明" 2000 偏小、顺手改大，就会失去这份谨慎。
    """
    import edge.prompt as prompt_module

    assert OUTCOME_REWRITE_MAX_TOKENS == 2000
    source = Path(prompt_module.__file__).read_text(encoding="utf-8")
    # ★ 认准**定义那一行**（`__all__` 里也有一处同名，取第一处会取错）
    at = source.index("OUTCOME_REWRITE_MAX_TOKENS = ")
    nearby = source[max(0, at - 800):at]
    assert "没有实测" in nearby, (
        "常量旁边没写明它还没实测过——见 `bench/repro-real-prompt.py`"
    )
    assert "repro-real-prompt" in nearby, "要指名量它的脚本，不然没人知道怎么验"


# ── 课件大纲补内容的提示词 ────────────────────────────────────────
#
# 这条提示词的坑和改写那条**同源但更深**：它**一条资料片段都不带**
# （不检索、不碰知识库），依据只有这一周的教案。而 `_OUTPUT_RULES` 里
# 正好写着「资料里没有的内容，只回复【资料不足】」——照抄的话，
# **每一页都会失败**，而且失败得很有道理：老师会跑去知识库里补资料，
# 而这一页要的内容本来就该从他备好的那一周里拆出来。


def _slide_prompt(**over) -> str:
    base = dict(
        course_name="编译原理", week=7, topic="词法分析",
        page=2, title="正规式到 NFA",
        knowledge_points=["正规式", "NFA"],
        key_points=["子集构造法"],
        difficult_points=["ε-闭包"],
    )
    base.update(over)
    return build_slide_draft_prompt(**base)


def test_the_slide_prompt_carries_the_course_the_week_and_this_page() -> None:
    """课程名 / 周次与课题 / **这一页的标题**都要在——模型没有别的依据。"""
    prompt = _slide_prompt()
    assert "编译原理" in prompt
    assert "第 7 周" in prompt
    assert "词法分析" in prompt, "本周课题要在，不然它不知道这一周在讲什么"
    assert "正规式到 NFA" in prompt, "这一页的标题要在（标题决定这一页的范围）"
    assert "正规式" in prompt and "子集构造法" in prompt and "ε-闭包" in prompt


def test_the_slide_prompt_says_the_week_is_the_whole_basis() -> None:
    """★★ 必须**正面**写清「依据只有这一周的教案」「不许引入新术语」。

    只写输出格式是不行的：这个页面标题往往是个新说法（「案例分析」），
    模型很容易觉得"手上没有资料，我去补充点背景知识"——
    那它就**编**了，而产出的东西看着完全像那么回事，
    老师核对时不一定看得出来。
    """
    prompt = _slide_prompt()
    assert "依据" in prompt
    # ⚠️ 认**成句的**那一句，不认 `"不许引入"`——提示词里那个词被 `**` 加粗
    #    拆开了（这里是给模型看的 markdown，不是给老师看的文案）。
    assert "引入它以外的新知识点" in prompt
    assert "新术语" in prompt
    # 也要把"这一周就是全部依据"说成范围受限的**只有**
    assert "只有" in prompt


def test_the_slide_prompt_forbids_the_insufficient_mark() -> None:
    """★★ 这条不写，每一页都会回「资料不足」——**功能等于不存在**。

    同 `test_the_rewrite_prompt_forbids_the_insufficient_mark`，
    但这条路更容易踩：它真的一条资料都不带，「资料里没有」看起来更成立。
    所以既要给禁令，也要给理由（这不是编造，是把这一周的内容拆成几页）。
    """
    prompt = _slide_prompt()
    assert INSUFFICIENT_MARK in prompt, "没提这个标记，模型就会用它"
    assert "不要" in prompt or "不许" in prompt
    assert "逃生口" in prompt, "要正面说清'没有别的逃生口'"
    assert "不是编造" in prompt, "光有禁令不够——要告诉它为什么这不是编造"


def test_the_slide_prompt_does_not_reuse_the_generic_output_rules() -> None:
    """★★ 输出纪律**不能**照抄 `_OUTPUT_RULES`——它带着那个反面逃生口。

    这条是**突变守卫 9**：哪天有人图省事把 `_SLIDE_DRAFT_OUTPUT_RULES`
    换成 `_OUTPUT_RULES`，那句「资料里没有的内容，只回复【资料不足】」
    就进来了，和本条的禁令正面冲突，而模型会照抄那一句。
    """
    prompt = _slide_prompt()
    assert "资料里没有的内容" not in prompt


def test_the_slide_prompt_mentions_the_existing_pages_without_asking_to_rewrite() -> None:
    """已有的其它页标题只是"别写重了"用——**不是**让它去改那些页。"""
    prompt = _slide_prompt(existing_titles=["引言", "词法单元"])
    assert "引言" in prompt and "词法单元" in prompt
    assert "不要去改它们" in prompt


def test_the_slide_prompt_carries_the_pages_current_content() -> None:
    """老师已经敲的要点/备注要带进去——好让模型"接着写"而不是"重写一遍"。"""
    prompt = _slide_prompt(bullets=["先划出两个概念"], notes="这块讲慢一点")
    assert "先划出两个概念" in prompt
    assert "这块讲慢一点" in prompt


def test_the_slide_prompt_says_so_when_the_week_has_no_points() -> None:
    """★ 这一周教案里没有单列知识点时要**明说**，不能让模型自己猜。

    留白的话它会用世界知识补上——那就是编的，而且提示词里一句约束都没有。
    """
    prompt = _slide_prompt(knowledge_points=[], key_points=[], difficult_points=[])
    assert "没有单列知识点" in prompt
    assert "只依据上面的课题" in prompt


def test_the_slide_draft_has_exactly_two_fields() -> None:
    """★ 字段集钉死在 `{bullets, notes}` 上，**故意不复用** `_LessonDraft`。

    复用的话，将来给教案草稿加字段会顺手改到这条路上——多出来的字段没有
    落库位置（这条路的产出压根不落库），会被静默丢掉。
    ★ 而且**没有 `title`**：标题是老师自己敲的，模型只有权填内容，
    回标题会出现"老师改完又被覆盖回去"。
    """
    assert set(_SlideDraftDraft.model_fields) == {"bullets", "notes"}
    assert _SlideDraftDraft is not _LessonDraft
    assert "title" not in _SlideDraftDraft.model_fields
    assert "title" not in SLIDE_DRAFT_SCHEMA


def test_the_slide_budget_is_declared_unmeasured() -> None:
    """★ 2500 是**推断**出来的，不是量出来的——注释里必须写着这件事。

    同 `OUTCOME_REWRITE_MAX_TOKENS`：这条提示词不带资料片段，
    上面那批「6000 顶格」的实测数据对它不适用。
    """
    import edge.prompt as prompt_module

    assert SLIDE_DRAFT_MAX_TOKENS == 2500
    source = Path(prompt_module.__file__).read_text(encoding="utf-8")
    at = source.index("SLIDE_DRAFT_MAX_TOKENS = ")
    nearby = source[max(0, at - 900):at]
    assert "没有实测" in nearby, (
        "常量旁边没写明它还没实测过——见 `bench/repro-real-prompt.py`"
    )
    assert "repro-real-prompt" in nearby, "要指名量它的脚本，不然没人知道怎么验"
