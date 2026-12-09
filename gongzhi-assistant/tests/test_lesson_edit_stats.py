"""`contracts.lesson.edit_stats` —— PRD 6.1「教案人工修改率」的定义本身。

## 这一层测什么

纯函数：**不碰库、不碰模型、不需要假服务**。测的是那个**定义**——
哪些字段参与比较、`None` 和 `0.0` 的区别、三个比率的分母各是谁。

★ 这个文件里最重要的是 `test_unreviewed_weeks_give_no_sample_not_a_zero`：
**分母为 0 时必须是 `None`，绝不是 `0.0`**。
「还没审过任何一周」和「审了 10 周、10 周都没改」是两件完全不同的事——
前者写成 `0.0`，页面就会给学校显示一个漂亮的「0% 达标」，而那是一门都没审。
"""

from __future__ import annotations

from typing import Any

from contracts.homework import QACitation
from contracts.lesson import (
    LESSON_DIFF_EXCLUDED_FIELDS,
    LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS,
    LearningOutcome,
    LessonPlan,
    LessonRecord,
    SlideOutline,
    _content_text,
    edit_stats,
    lesson_content_projection,
)


def _plan(week: int = 3, **over: Any) -> LessonPlan:
    base: dict[str, Any] = dict(
        lesson_id=f"C-1:W{week}",
        course_id="C-1",
        week=week,
        title="词法分析",
        outcomes=[
            LearningOutcome(
                outcome_id="O-1", statement="能写出词法分析器", verb_level="apply"
            )
        ],
        knowledge_points=["正则表达式"],
        key_points=["最长匹配"],
        slides_outline=[SlideOutline(title="引言", bullets=["字符流"], notes=None)],
        homework=None,
        citations=[
            QACitation(
                source_doc_id="d1", source_title="编译原理", locator="p.12", snippet="…"
            )
        ],
    )
    base.update(over)
    return LessonPlan(**base)


def _record(
    week: int, *, generated: LessonPlan | None = None, edited: LessonPlan | None = None
) -> LessonRecord:
    """`edited=None`（默认）= **老师还没看过**，不是「看过但没改」。"""
    return LessonRecord(
        lesson_id=f"C-1:W{week}",
        course_id="C-1",
        week=week,
        generated=generated if generated is not None else _plan(week),
        edited=edited,
    )


# ---------------------------------------------------------------------------
# 分母：None 与 0.0 的区别
# ---------------------------------------------------------------------------


def test_no_lessons_at_all() -> None:
    """一门课一份教案都没有。三个数都是 0，三个比率都是 `None`（没有样本）。"""
    stats = edit_stats([])
    assert (stats.weeks_generated, stats.weeks_reviewed, stats.weeks_changed) == (0, 0, 0)
    assert stats.edit_rate is None
    assert stats.review_coverage is None
    assert stats.avg_change is None


def test_unreviewed_weeks_give_no_sample_not_a_zero() -> None:
    """★★ 这个文件里最重要的一条。

    15 周生成了、0 周审阅（**盒子上今天就是这个状态**）：`edit_rate` 必须是
    `None`，**不是 `0.0`**。写成 `0.0` 的话页面会显示「人工修改率 0% ✓ 达标」,
    而事实是一门都没审——拿这个数去汇报就是**假证据**。
    """
    stats = edit_stats([_record(w) for w in range(1, 16)])
    assert stats.weeks_generated == 15
    assert stats.weeks_reviewed == 0
    assert stats.edit_rate is None
    assert stats.avg_change is None
    # ⚠️ 但**审阅覆盖率**是真的 0%——「15 周里 0 周被审过」是确定的事实，不是缺样本。
    assert stats.review_coverage == 0.0


def test_reviewed_and_unchanged_is_a_true_zero() -> None:
    """审过、原样通过（一次通过）。这里的 `0.0` 是**名副其实**的，和上一条必须区分。

    这也是 `LessonRecord` 的 docstring 特意把「没看过」和「看过没改」分开的理由。
    """
    stats = edit_stats([_record(3, edited=_plan(3))])
    assert stats.weeks_reviewed == 1
    assert stats.weeks_changed == 0
    assert stats.edit_rate == 0.0
    assert stats.avg_change == 0.0


def test_the_denominator_is_reviewed_not_generated() -> None:
    """★ 分母是「**已审阅**」周数。

    一门 10 周的课只审了 2 周、其中 1 周改过：
    - 按「已审阅」= `1/2` = 50%
    - 按「已生成」= `1/10` = 10% ← 看着达标，其实还有 8 周没人看过

    只有前者是对的。`review_coverage` 把「只审了 20%」这件事单独说出来，
    两个数一起看才不会用它糊弄过去。
    """
    records = [_record(1, edited=_plan(1, title="改过"))]  # 审过、改了
    records += [_record(2, edited=_plan(2))]  # 审过、没改
    records += [_record(w) for w in range(3, 11)]  # 8 周没审
    stats = edit_stats(records)
    assert stats.weeks_generated == 10
    assert stats.weeks_reviewed == 2
    assert stats.weeks_changed == 1
    assert stats.edit_rate == 0.5
    assert stats.review_coverage == 0.2


def test_edited_present_but_identical_body_is_still_reviewed() -> None:
    """`edited` 存在、内容与生成版完全一致 → 算**已审阅**（一次通过）。

    这正是「用两份相等表示没改过」会踩的坑：那样会把「看过没改」当成「没看过」。
    """
    records = [_record(1, edited=_plan(1)), _record(2)]
    stats = edit_stats(records)
    assert stats.weeks_reviewed == 1
    assert stats.weeks_changed == 0


# ---------------------------------------------------------------------------
# 哪些字段参与比较
# ---------------------------------------------------------------------------


def test_citations_alone_do_not_count_as_changed() -> None:
    """`citations` 是**生成之后注入的**，不是模型产出的文字（见 `LessonPlan`）。

    不排除的话，任何一次出处重算都会把整门课算成「全改过」；
    前端哪天漏传这个字段也会是同样的后果——**而且不报错**。
    """
    generated = _plan(3)
    edited = _plan(
        3,
        citations=[
            QACitation(
                source_doc_id="d9", source_title="另一本书", locator="p.99", snippet="…"
            )
        ],
    )
    stats = edit_stats([_record(3, generated=generated, edited=edited)])
    assert stats.weeks_reviewed == 1
    assert stats.weeks_changed == 0


def test_a_derived_measurable_flag_alone_does_not_count() -> None:
    """`measurable` 由 `verb_level` **派生**。算了就是同一处改动被数两遍。"""
    generated = _plan(3)
    edited = _plan(
        3,
        outcomes=[
            LearningOutcome(
                outcome_id="O-1",
                statement="能写出词法分析器",
                verb_level="apply",
                measurable=False,
            )
        ],
    )
    stats = edit_stats([_record(3, generated=generated, edited=edited)])
    assert stats.weeks_changed == 0


def test_changing_the_verb_level_does_count() -> None:
    """改了 `verb_level`（连着 `measurable` 一起变）→ **算一次**，不是两次。

    计到次数上是这两条断言；计到幅度上则看 `avg_change` 不会翻倍。
    """
    generated = _plan(3)
    edited = _plan(
        3,
        outcomes=[
            LearningOutcome(
                outcome_id="O-1", statement="能写出词法分析器", verb_level="create"
            )
        ],
    )
    stats = edit_stats([_record(3, generated=generated, edited=edited)])
    assert stats.weeks_changed == 1
    assert 0.0 < stats.avg_change < 1.0


def test_identity_fields_are_ignored() -> None:
    """`lesson_id` / `course_id` / `week` 是身份，路由本来就强制两边一致。"""
    stats = edit_stats(
        [_record(3, generated=_plan(3), edited=_plan(3, lesson_id="C-1:W3-改"))]
    )
    assert stats.weeks_changed == 0


def test_one_typo_counts_as_changed() -> None:
    """★ 判「改没改」**没有阈值**：老师改一个错别字**也是改过**。

    指标问的是「老师要不要动手」，不是「动了多大力」——幅度是另一个数。
    用相似度阈值来判「改没改」会引入一个**没人能解释**的截止点。
    """
    stats = edit_stats([_record(3, generated=_plan(3), edited=_plan(3, title="词法分折"))])
    assert stats.weeks_changed == 1
    assert 0.0 < stats.avg_change < 1.0


def test_a_full_rewrite_moves_the_average_more_than_a_typo() -> None:
    """幅度要**有区分度**：整段重写 > 改一个字。

    没有这条的话，「幅度」可以是个恒定值而测试照样全绿。
    """
    typo = edit_stats([_record(1, edited=_plan(1, title="词法分折"))])
    rewrite = edit_stats(
        [
            _record(
                1,
                edited=_plan(
                    1,
                    title="完全不同的标题",
                    knowledge_points=["完全不同的知识点"],
                    outcomes=[
                        LearningOutcome(
                            outcome_id="O-1", statement="毫不相干的说法", verb_level="create"
                        )
                    ],
                    slides_outline=[SlideOutline(title="别的", bullets=["别的"], notes=None)],
                ),
            )
        ]
    )
    assert typo.avg_change is not None and rewrite.avg_change is not None
    assert rewrite.avg_change > typo.avg_change


def test_reordering_knowledge_points_counts_as_changed() -> None:
    """**已知的**：列表顺序变了就算改过。

    老师调整知识点顺序是一次真实编辑，所以这是有意的。
    钉在这里，免得日后被当成 bug「顺手修掉」。
    """
    stats = edit_stats(
        [
            _record(
                3,
                generated=_plan(3, knowledge_points=["甲", "乙"]),
                edited=_plan(3, knowledge_points=["乙", "甲"]),
            )
        ]
    )
    assert stats.weeks_changed == 1


# ---------------------------------------------------------------------------
# 空串 vs None —— 「打开即保存」不许被算成改过
# ---------------------------------------------------------------------------


def test_an_empty_string_is_not_a_change_from_nothing() -> None:
    """★★ 老师打开抽屉、什么都没改、点保存 —— 必须算「一次通过」，**不能算改过**。

    服务端给的 `homework` 是 `None`，而 antd 的输入框保存回来的是 `""`；
    `slides_outline[].notes` 同理（`Lesson.tsx` 新增一页时写的就是 `notes: ''`）。

    不归一的话**每一次「打开即保存」都会被算成改过**，指标系统性偏高——
    而且前端没有测试框架，这条路径只有在真浏览器里点一遍才看得见。
    """
    stats = edit_stats([_record(3, generated=_plan(3, homework=None), edited=_plan(3, homework=""))])
    assert stats.weeks_reviewed == 1
    assert stats.weeks_changed == 0

    same_slides = _plan(
        3, slides_outline=[SlideOutline(title="引言", bullets=["字符流"], notes="")]
    )
    assert edit_stats([_record(3, generated=_plan(3), edited=same_slides)]).weeks_changed == 0


def test_clearing_the_homework_does_count() -> None:
    """归一**不影响真正的清空**：有作业 → 清成空，照样算改过。"""
    stats = edit_stats(
        [
            _record(
                3, generated=_plan(3, homework="做习题 1-3"), edited=_plan(3, homework="")
            )
        ]
    )
    assert stats.weeks_changed == 1


# ---------------------------------------------------------------------------
# 守卫：黑名单不许漏、也不许多
# ---------------------------------------------------------------------------


def test_no_lesson_plan_field_is_silently_dropped() -> None:
    """★ 投影必须覆盖**除了黑名单以外的每一个字段**。

    `LessonPlan` 加字段时默认是**参与比较**的（黑名单式），所以新增字段
    不需要改代码也不会被漏掉；这条测试钉的是**黑名单本身不许悄悄变长**——
    往里塞一个字段 = 那个字段上的改动永远不被计入，而这个指标的失效方向
    正是「少报改动」：少报不报错，只会让数字好看。
    """
    assert LESSON_DIFF_EXCLUDED_FIELDS == {
        "lesson_id",
        "course_id",
        "week",
        "citations",
    }
    assert LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS == {"measurable"}

    projection = lesson_content_projection(_plan(1))
    assert set(projection) == set(LessonPlan.model_fields) - LESSON_DIFF_EXCLUDED_FIELDS
    assert set(projection["outcomes"][0]) == (
        set(LearningOutcome.model_fields) - LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS
    )
    assert set(projection["slides_outline"][0]) == set(SlideOutline.model_fields)


def _optional_text_fields(model: type) -> set[str]:
    """模型里所有 `str | None` 的字段。

    两种写法都要认：`Optional[str]`（`typing.Union`）和 `str | None`（PEP 604）。
    """
    return {
        name
        for name, field in model.model_fields.items()
        if set(getattr(field.annotation, "__args__", ())) == {str, type(None)}
    }


def test_every_optional_text_field_is_normalized() -> None:
    """★ 「空串 = 没填」这条归一必须覆盖**每一个** `str | None` 字段。

    将来 `LessonPlan` 再加一个可空的文本框而忘了归一，
    上面那条「打开即保存不许算改过」就会静默失效，而这里会红。
    """
    assert _optional_text_fields(LessonPlan) == {"homework"}
    assert _optional_text_fields(SlideOutline) == {"notes"}


def test_the_magnitude_is_reproducible() -> None:
    """同一个改动必须永远算出同一个幅度。

    序列化不确定（键序、多余空白）的话，同一个改动会算出两个不同的数，
    这个指标就**不可复现**——写不进验收材料。
    """
    first = edit_stats([_record(3, generated=_plan(3), edited=_plan(3, title="改过"))])
    second = edit_stats(
        [_record(3, generated=_plan(3), edited=_plan(3, title="改过"))]
    )
    assert first.avg_change == second.avg_change


def test_the_canonical_text_does_not_depend_on_key_order() -> None:
    """★ `sort_keys=True` 是为这一条存在的（同一改动、两种键序，必须同一段文本）。

    `SequenceMatcher` 比的是**文本**。哪天有人把投影改写成
    `{**snap, "homework": ...}` 之类的拼接（`homework` 因此挪到末尾），
    键序变了、老师改的东西一个字没变，幅度却会**凭空涨**——而且不报错，
    只是这个数从此不可信。上面那条「可复现」用的是同一段代码走两遍，
    键序自然一样，**挡不住这个**。
    """
    content = lesson_content_projection(_plan(1))
    shuffled = dict(reversed(list(content.items())))
    assert list(shuffled) != list(content), "前提没成立：键序根本没被打乱"
    assert _content_text(shuffled) == _content_text(content)
