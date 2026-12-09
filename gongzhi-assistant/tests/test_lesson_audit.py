"""`edge/audit.py` —— 对齐审计与覆盖折算。

这两件事**错了不报错**，所以测的是"错了会不会被发现"：
审计必须报出每一类结构性缺口，折算必须**不留幽灵**。

跑法：.venv/Scripts/python.exe -m pytest tests/test_lesson_audit.py -q
"""

from __future__ import annotations

from contracts import AssessmentItem, LearningOutcome, LessonPlan, QACitation, VerbLevel
from edge.audit import (
    GAP_ASSESSMENT_ORPHAN,
    GAP_KINDS,
    GAP_LEVEL_MISMATCH,
    GAP_LEVEL_UNDECLARED,
    GAP_OUTCOME_NOT_ASSESSED,
    GAP_OUTCOME_NOT_MEASURABLE,
    MEASURABLE_FROM,
    VERB_ORDER,
    audit_alignment,
    coverage_from_lessons,
    is_measurable,
    missing_weeks,
    normalize_point,
)


def _outcome(oid: str, level: VerbLevel, *, measurable: bool = True) -> LearningOutcome:
    return LearningOutcome(
        outcome_id=oid, statement=f"目标 {oid}", verb_level=level, measurable=measurable,
    )


def _item(item_id: str, covers: list[str], level: VerbLevel | None = None) -> AssessmentItem:
    return AssessmentItem(
        item_id=item_id, kind="exam", description=f"考核 {item_id}",
        weight=0.5, covers_outcome_ids=covers, level=level,
    )


def _plan(week: int, points: list[str], outcome_ids: list[str] | None = None) -> LessonPlan:
    return LessonPlan(
        lesson_id=f"L-{week}", course_id="C-1", week=week, title=f"第 {week} 周",
        knowledge_points=points,
        outcomes=[_outcome(o, VerbLevel.APPLY) for o in (outcome_ids or [])],
        citations=[QACitation(source_doc_id="d1", source_title="课件",
                              locator="第 1 页", snippet="…")],
    )


# ── 层级序：排错会让判定整体反向，且不报错 ───────────────────────

def test_verb_order_is_monotonic() -> None:
    """★ Bloom 六层的序必须是递进的。

    错一个位置，`level_mismatch` 的判定就整体偏向一边，而且**不会报错**——
    考核项层级明明够，却被判成不够（或反过来）。所以直接把顺序钉住。
    """
    assert [VERB_ORDER[lv] for lv in (
        VerbLevel.REMEMBER, VerbLevel.UNDERSTAND, VerbLevel.APPLY,
        VerbLevel.ANALYZE, VerbLevel.EVALUATE, VerbLevel.CREATE,
    )] == [0, 1, 2, 3, 4, 5]
    assert VERB_ORDER[MEASURABLE_FROM] == 2


def test_measurable_starts_at_apply() -> None:
    """从 APPLY 起算可测量——低两层出不了题，只能出成默写。"""
    assert not is_measurable(VerbLevel.REMEMBER)
    assert not is_measurable(VerbLevel.UNDERSTAND)
    for lv in (VerbLevel.APPLY, VerbLevel.ANALYZE, VerbLevel.EVALUATE, VerbLevel.CREATE):
        assert is_measurable(lv)


# ── 五类缺口 ──────────────────────────────────────────────────────

def test_outcome_not_assessed() -> None:
    """目标没有任何考核项覆盖——学生学没学会无法验证。"""
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.APPLY), _outcome("O-2", VerbLevel.APPLY)],
        [_item("A-1", ["O-1"], VerbLevel.APPLY)],
    )
    kinds = [g.kind for g in report.gaps]
    assert GAP_OUTCOME_NOT_ASSESSED in kinds
    missed = [g for g in report.gaps if g.kind == GAP_OUTCOME_NOT_ASSESSED]
    assert [g.outcome_id for g in missed] == ["O-2"]
    assert not report.passed


def test_outcome_not_measurable_is_derived_not_trusted() -> None:
    """★ 可测量性**从 `verb_level` 推**，不采信 `measurable` 字段。

    `LearningOutcome.measurable` 的默认值是 `True`，模型只要**省略这个字段**
    就白过质量门。所以这里造一个"字段说 True、动词是 remember"的目标，
    审计必须照样报出来。
    """
    tricky = _outcome("O-1", VerbLevel.REMEMBER, measurable=True)
    assert tricky.measurable is True          # 字段在撒谎
    report = audit_alignment([tricky], [_item("A-1", ["O-1"], VerbLevel.REMEMBER)])
    kinds = [g.kind for g in report.gaps]
    assert GAP_OUTCOME_NOT_MEASURABLE in kinds
    assert not report.passed


def test_assessment_orphan_without_any_coverage() -> None:
    """考核项没覆盖任何目标——它考的东西不在目标里。"""
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.APPLY)],
        [_item("A-1", [], VerbLevel.APPLY)],
    )
    assert GAP_ASSESSMENT_ORPHAN in [g.kind for g in report.gaps]


def test_assessment_orphan_for_dangling_reference() -> None:
    """★ 引用了**不存在的**目标——这条必须报，否则双重失真。

    不报的话：目标侧会因为没人引用它而报 `outcome_not_assessed`（对），
    但考核项侧看起来"覆盖了东西"（错），两边加起来就说不清了。
    """
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.APPLY)],
        [_item("A-1", ["O-999"], VerbLevel.APPLY)],
    )
    orphans = [g for g in report.gaps if g.kind == GAP_ASSESSMENT_ORPHAN]
    assert [g.outcome_id for g in orphans] == ["O-999"]


def test_level_mismatch_when_item_is_too_shallow() -> None:
    """考核项层级低于它覆盖的目标要求的层级——考不到那个层次。"""
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.ANALYZE)],
        [_item("A-1", ["O-1"], VerbLevel.REMEMBER)],   # 要分析，却只考记忆
    )
    mismatches = [g for g in report.gaps if g.kind == GAP_LEVEL_MISMATCH]
    assert len(mismatches) == 1
    assert mismatches[0].item_id == "A-1"
    assert not report.passed


def test_matching_or_higher_level_is_not_a_gap() -> None:
    """持平或更高都不算缺口——考得比要求深不是问题。"""
    for level in (VerbLevel.ANALYZE, VerbLevel.EVALUATE):
        report = audit_alignment(
            [_outcome("O-1", VerbLevel.ANALYZE)], [_item("A-1", ["O-1"], level)],
        )
        assert GAP_LEVEL_MISMATCH not in [g.kind for g in report.gaps]


def test_level_undeclared_is_reported_not_skipped() -> None:
    """★ 模型没申报层级时**如实报 `level_undeclared`**，不许悄悄跳过。

    跳过就等于"判不了"变成了"没问题"——正是审计最容易出现的空洞通过。
    """
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.ANALYZE)], [_item("A-1", ["O-1"], None)],
    )
    kinds = [g.kind for g in report.gaps]
    assert GAP_LEVEL_UNDECLARED in kinds
    assert GAP_LEVEL_MISMATCH not in kinds    # 没值就没法判高低，不能瞎报
    assert not report.passed


def test_every_gap_kind_is_in_the_constant_tuple() -> None:
    """审计报出来的每一种 kind 都要在 `GAP_KINDS` 里。

    `AlignmentGap.kind` 在契约里是**裸字符串**，这些常量是唯一的约束。
    漏登记的 kind 会让消费方（前端、导出）静默漏掉一整类问题。
    """
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.REMEMBER)],
        [_item("A-1", [], None), _item("A-2", ["O-999"], VerbLevel.REMEMBER)],
    )
    assert report.gaps
    for gap in report.gaps:
        assert gap.kind in GAP_KINDS, f"未登记的缺口种类：{gap.kind}"


# ── 打分 ──────────────────────────────────────────────────────────

def test_perfect_alignment_scores_one() -> None:
    report = audit_alignment(
        [_outcome("O-1", VerbLevel.APPLY)],
        [_item("A-1", ["O-1"], VerbLevel.APPLY)],
    )
    assert report.passed
    assert report.score == 1.0
    assert report.gaps == []


def test_empty_outcomes_is_not_a_pass() -> None:
    """★ 没有目标**不是**对齐了。

    给满分会让一份空规划"通过审计"——**那是最恶劣的空洞通过**。
    """
    report = audit_alignment([], [])
    assert not report.passed
    assert report.score == 0.0
    assert report.created_at is not None


def test_score_counts_fully_ok_outcomes() -> None:
    """分数 = **完全达标的目标占比**（有人考 且 动词可测量）。公式是我们定的。"""
    report = audit_alignment(
        [
            _outcome("O-1", VerbLevel.APPLY),       # 有人考、可测量 → 达标
            _outcome("O-2", VerbLevel.REMEMBER),    # 有人考，但动词不可测量
            _outcome("O-3", VerbLevel.APPLY),       # 没人考
            _outcome("O-4", VerbLevel.APPLY),
        ],
        [_item("A-1", ["O-1", "O-2", "O-4"], VerbLevel.APPLY)],
    )
    assert report.score == 0.5


# ── 覆盖折算 ──────────────────────────────────────────────────────

def test_coverage_folds_what_exists_now() -> None:
    """折算的是**当前存在的教案**，不是历史追加。"""
    cov = coverage_from_lessons("C-1", [_plan(1, ["记号"]), _plan(2, ["语法树"])])
    assert cov.covered_points == {normalize_point("记号"), normalize_point("语法树")}
    assert cov.last_week == 2


def test_regenerating_a_week_leaves_no_ghost() -> None:
    """★ 重生成第 3 周，**旧版本的知识点必须消失**。

    这正是不能用"增量回写"的原因：增量 append 会把两次尝试的知识点**并起来**，
    一周就污染了全集，而且**不报错**。"不重复不遗漏"就此悄悄失效。
    """
    first = coverage_from_lessons("C-1", [_plan(3, ["旧知识点", "共有的"])])
    assert normalize_point("旧知识点") in first.covered_points

    second = coverage_from_lessons("C-1", [_plan(3, ["新知识点", "共有的"])])
    assert normalize_point("旧知识点") not in second.covered_points
    assert normalize_point("新知识点") in second.covered_points


def test_deleting_a_week_removes_its_points() -> None:
    """删掉第 2 周后，它的知识点要跟着消失。

    不消失的话，第 3 周会**回避一个根本没人教的知识点**——
    老师不会收到任何提示，只会觉得生成的教案莫名其妙。
    """
    with_week2 = coverage_from_lessons("C-1", [_plan(1, ["A"]), _plan(2, ["B"])])
    without = coverage_from_lessons("C-1", [_plan(1, ["A"])])
    assert normalize_point("B") in with_week2.covered_points
    assert normalize_point("B") not in without.covered_points
    assert without.last_week == 1


def test_coverage_collects_outcome_ids_across_weeks() -> None:
    """`covered_outcome_ids` 是**唯一的硬保证**——id 对 id，可精确去重。"""
    cov = coverage_from_lessons("C-1", [
        _plan(1, [], ["O-1", "O-2"]),
        _plan(2, [], ["O-2", "O-3"]),   # O-2 重复覆盖，集合里只应有一个
    ])
    assert cov.covered_outcome_ids == {"O-1", "O-2", "O-3"}


def test_empty_coverage_for_no_lessons() -> None:
    cov = coverage_from_lessons("C-1", [])
    assert cov.covered_points == set()
    assert cov.covered_outcome_ids == set()
    assert cov.last_week == 0


def test_missing_weeks_reports_gaps() -> None:
    """★ 缺的周要**报出来**，不是悄悄跳过。

    第 4 周永久失败后第 5 周仍会生成（这是对的，一个坏周不该卡死 12 周），
    但老师必须知道第 4 周是空的。
    """
    assert missing_weeks([_plan(1, []), _plan(3, [])], 4) == [2, 4]
    assert missing_weeks([_plan(w, []) for w in range(1, 6)], 5) == []


# ── 知识点规范化 ──────────────────────────────────────────────────

def test_normalize_point_handles_whitespace_and_punctuation() -> None:
    assert normalize_point("  词法 分析 ") == normalize_point("词法分析")
    assert normalize_point("词法分析。") == normalize_point("词法分析")
    assert normalize_point("Lexer") == normalize_point("lexer")


def test_normalize_point_strips_parenthesised_english() -> None:
    """「词法分析器（Lexer）」→「词法分析器」。"""
    assert normalize_point("词法分析器（Lexer）") == normalize_point("词法分析器")
    assert normalize_point("词法分析器(Lexer)") == normalize_point("词法分析器")


def test_normalize_point_does_not_pretend_to_solve_synonyms() -> None:
    """★ 「词法分析」与「词法分析器」规范化后**仍然不同**。

    这条测试是**反向**的：它钉住"字符串去重解决不了同义异形"这个事实，
    防止有人看到 `normalize_point` 就以为覆盖折算已经很可靠了。
    硬保证只有 `covered_outcome_ids`。
    """
    assert normalize_point("词法分析") != normalize_point("词法分析器")
