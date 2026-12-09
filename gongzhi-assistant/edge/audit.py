"""对齐审计 + 覆盖折算 —— 两个**纯函数**模块。不碰数据库、不碰模型、不碰网络。

## 为什么单独拎出来

这两件事是本模块**最容易写错、而且错了不报错**的地方：

1. **对齐审计**：目标与考核对不上，生成出来的东西照样"看起来像教案"。
   没有它，16 周跑完也无法回答「这门课到底要让学生学会什么」。
2. **覆盖折算**：增量回写会留下**幽灵知识点**，"16 周不重复不遗漏"悄悄失效。

所以这两件事必须是**确定性、可复现、能写回归测试**的纯函数。
凡是需要"判断"的地方，一律改成让模型在生成时**自报**，这里只做集合运算与比对。

## ★★ 审计通过 ≠ 对齐成立（不许含糊）

审计只能审计**模型自己申报的对应关系**（`AssessmentItem.covers_outcome_ids` 与
`.level`）。模型若把它们填得很乐观，审计会**空洞地通过**。

确定性检查拦得住的是**结构性**不一致：目标没人考、考核项引用了不存在的目标、
考核项层级明显低于目标要求、模型压根没申报层级。**拦不住**"这个考核项其实
考不到那个目标"——那需要读懂题目内容，不是集合运算能做的。

这句话要同时出现在 UI 和交付说明里。

## 三个我们**自己定**的东西（PRD 只给了数字，没给算法）

- `AlignmentReport.score` 的公式
- `measurable` 从 `verb_level` 推的规则（`APPLY` 及以上算可测量）
- "人工修改率"的定义（在 `contracts/lesson.py` 的 `edit_stats`：剔掉身份字段
  和派生字段之后，**结构不等就算改过**——判"改没改"不用相似度阈值；
  另一个数「改动幅度」才用相似度）

都是**我们的**启发式，不是标准。写进交付说明。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
import re

from contracts.kb import utcnow
from contracts.lesson import (
    AlignmentGap,
    AlignmentReport,
    AssessmentItem,
    CoverageState,
    LearningOutcome,
    LessonPlan,
    VerbLevel,
    level_cn,
)

# ── 缺口种类 ──────────────────────────────────────────────────────
# ⚠️ `AlignmentGap.kind` 在契约里是**裸字符串**（合法值只写在注释里）。
#    所以这里把它固化成常量元组，测试断言在这几个字面量上。
#    契约里注释写的是三个，**实际有五个**——多出来的两个是量出来的：
#    模型会漏申报层级、会写出不可测量的目标动词，那两种都必须报出来，
#    不能因为它们不在注释里就悄悄跳过（那正是"空洞地通过"）。
GAP_OUTCOME_NOT_ASSESSED = "outcome_not_assessed"   # 目标没有任何考核项覆盖
GAP_OUTCOME_NOT_MEASURABLE = "outcome_not_measurable"  # 目标动词不可测量
GAP_ASSESSMENT_ORPHAN = "assessment_orphan"         # 考核项没覆盖目标 / 引用了不存在的目标
GAP_LEVEL_MISMATCH = "level_mismatch"               # 考核项层级低于它覆盖的目标
GAP_LEVEL_UNDECLARED = "level_undeclared"           # 考核项没申报层级，判不了

GAP_KINDS = (
    GAP_OUTCOME_NOT_ASSESSED,
    GAP_OUTCOME_NOT_MEASURABLE,
    GAP_ASSESSMENT_ORPHAN,
    GAP_LEVEL_MISMATCH,
    GAP_LEVEL_UNDECLARED,
)

# Bloom 六层的**序**。`VerbLevel` 是 StrEnum，本身没有大小关系，
# 而 `level_mismatch` 要比较高低，所以显式排出序来。
# 名字排错会让层级判定整体反向，且**不会报错**——所以下面有一条测试专门钉住这个顺序。
VERB_ORDER: dict[VerbLevel, int] = {
    VerbLevel.REMEMBER: 0,
    VerbLevel.UNDERSTAND: 1,
    VerbLevel.APPLY: 2,
    VerbLevel.ANALYZE: 3,
    VerbLevel.EVALUATE: 4,
    VerbLevel.CREATE: 5,
}

# ★ 从 APPLY 起算可测量：低两层是"知道/理解"，没法出题考。
#   ⚠️ **这是我们的启发式，PRD 没定义。**
#   为什么不能信 `LearningOutcome.measurable` 字段：它的默认值是 `True`，
#   模型只要**省略这个字段**就白过质量门。所以这里自己推。
MEASURABLE_FROM = VerbLevel.APPLY


def is_measurable(level: VerbLevel) -> bool:
    """这个认知层级能不能出题考。

    `REMEMBER`（"了解XX"）和 `UNDERSTAND` 考不了——出题只能出成默写，
    那考的是记忆不是能力。高校教学要求目标可测量，就是从 `APPLY` 起。
    """
    return VERB_ORDER[level] >= VERB_ORDER[MEASURABLE_FROM]


def with_derived_measurability(outcome: LearningOutcome) -> LearningOutcome:
    """返回一份 `measurable` **由 `verb_level` 推出来**的副本。

    ⚠️ 不要图省事在审计里就地改 `outcome.measurable`：调用方可能还拿着
    原来的对象（比如正要存库）。返回副本，让调用方自己决定采信哪一份。
    """
    return outcome.model_copy(update={"measurable": is_measurable(outcome.verb_level)})


# ── 知识点规范化 ──────────────────────────────────────────────────

# 全角/半角括号及其内容：「词法分析器（Lexer）」→「词法分析器」
_PAREN = re.compile(r"[（(][^）)]*[）)]")
# 中英文标点与所有空白
_PUNCT = re.compile(r"[\s，。、；：！？,.;:!?·—\-_/\\\"'“”‘’《》<>\[\]{}]+")


def normalize_point(text: str) -> str:
    """知识点文本的规范化形式，用于**字符串级**去重。

    ⚠️ **这只能减轻、不能解决。** `covered_points` 是模型的自由文本，
    「词法分析」与「词法分析器（Lexer）」规范化后**仍然不同**
    （后者去掉括号内容是「词法分析器」）。字符串去重**必然漏**——
    所以硬保证只有 id 对 id 的 `covered_outcome_ids`。

    这里做的是把**明显相同的**合起来：大小写、空白、标点、括号里的英文注释。
    提示词那边还有一道：把已覆盖集合渲染成编号的「禁止重复」清单，
    要求模型**复用原措辞**。
    """
    text = _PAREN.sub("", text or "")
    text = _PUNCT.sub("", text)
    return text.casefold()


def coverage_from_lessons(
    course_id: str, lessons: Iterable[LessonPlan]
) -> CoverageState:
    """把**所有已生成的教案**折算成覆盖状态。

    ★★ **这是纯折算，不是增量回写。** 计划里原本写的是"每生成一周就回写"，
    但增量写回有个不报错的静默缺陷：

    - 老师**重生成**第 3 周 → 两次尝试的知识点被并起来，一周就污染了全集
    - 老师**删掉**第 3 周 → 那周的知识点**永远留在集合里**，"不遗漏"保证悄悄失效

    两种都不报错。所以权威来源只有这一个函数，输入是**当前实际存在的教案**。

    ⚠️ 调用方要传**生效版本**（`edited_json` 优先于 `generated_json`）——
    老师删掉第 7 周的一个重点后，第 8 周就不该再回避一个没人教的知识点。
    这件事由 `edge/lesson.py` 在取教案时决定，本函数只吃 `LessonPlan`。
    """
    points: set[str] = set()
    outcome_ids: set[str] = set()
    last_week = 0
    for plan in lessons:
        points.update(normalize_point(p) for p in plan.knowledge_points if p.strip())
        outcome_ids.update(o.outcome_id for o in plan.outcomes)
        last_week = max(last_week, plan.week)
    return CoverageState(
        course_id=course_id,
        covered_points=points,
        covered_outcome_ids=outcome_ids,
        last_week=last_week,
    )


def missing_weeks(lessons: Iterable[LessonPlan], total_weeks: int) -> list[int]:
    """1..`total_weeks` 里**没有教案**的周次。

    ★ 不生成的周要**显式告知模型**，否则它会默默重讲上一周的内容。
    也要**报给老师**——第 4 周永久失败后第 5 周仍会（带着缺口）继续生成，
    这是对的（一个坏周不该卡死 12 周），但必须说出来，不能悄悄跳过。
    """
    have = {plan.week for plan in lessons}
    return [w for w in range(1, total_weeks + 1) if w not in have]


# ── 对齐审计 ──────────────────────────────────────────────────────

def audit_alignment(
    outcomes: Sequence[LearningOutcome],
    assessments: Sequence[AssessmentItem],
    *,
    now: datetime | None = None,
) -> AlignmentReport:
    """目标 ↔ 考核的对齐审计。**纯集合运算 + 层级比对，不用模型。**

    五类缺口（见 `GAP_KINDS`）：

    | 缺口 | 怎么判 |
    |---|---|
    | `outcome_not_assessed` | `outcome_id` 不在任何 `covers_outcome_ids` 的并集里 |
    | `outcome_not_measurable` | `verb_level` 低于 `APPLY`（动词不可考） |
    | `assessment_orphan` | 考核项没覆盖任何目标，**或引用了不存在的 `outcome_id`** |
    | `level_mismatch` | 申报的层级低于它所覆盖目标的最高层级 |
    | `level_undeclared` | 考核项没申报层级——**判不了，如实报，不许跳过** |

    最后两类是**量出来的补充**：契约注释里只写了三类，
    但模型确实会漏申报层级、也确实会写出不可测量的目标动词。
    不报出来就等于悄悄放过。
    """
    gaps: list[AlignmentGap] = []
    by_id: dict[str, LearningOutcome] = {o.outcome_id: o for o in outcomes}

    # ── 考核项侧：孤立引用 + 层级 ────────────────────────────
    covered: set[str] = set()
    for item in assessments:
        if not item.covers_outcome_ids:
            gaps.append(AlignmentGap(
                kind=GAP_ASSESSMENT_ORPHAN, item_id=item.item_id,
                detail=f"考核项「{item.description}」没有覆盖任何学习目标——"
                       f"它考的东西不在目标里，要么补目标要么删考核",
            ))
            continue

        target_levels: list[int] = []
        for oid in item.covers_outcome_ids:
            target = by_id.get(oid)
            if target is None:
                # 引用了不存在的目标。这条**必须报**：它会让目标侧看起来"有人考"，
                # 实际考的是个不存在的东西——不报就双重失真（那边凭空通过、这边也不响）
                gaps.append(AlignmentGap(
                    kind=GAP_ASSESSMENT_ORPHAN, item_id=item.item_id, outcome_id=oid,
                    detail=f"考核项「{item.description}」挂在了一个已经不存在的"
                           f"学习目标上（{oid}）——它实际上没在考任何东西",
                ))
                continue
            covered.add(oid)
            target_levels.append(VERB_ORDER[target.verb_level])

        if item.level is None:
            gaps.append(AlignmentGap(
                kind=GAP_LEVEL_UNDECLARED, item_id=item.item_id,
                detail=f"考核项「{item.description}」没说这项考核要达到什么程度，"
                       f"所以判断不了它考得够不够深",
            ))
        elif target_levels and VERB_ORDER[item.level] < max(target_levels):
            highest = max(target_levels, key=lambda n: n)
            hard = [o for o in outcomes if VERB_ORDER[o.verb_level] == highest]
            # ★★ 这里**必须走 `level_cn`**，不能直接插 `item.level`。
            #   枚举值是 `apply` / `create` 这种英文——老师看到的是
            #   「考核项层级是 create，低于它覆盖的目标要求的 apply」，
            #   一句话里两个看不懂的词，而它完全可以写成
            #   「只要求到「应用」，但目标要求「创造」」。
            #   这是本次术语改造里**唯一一处真的会把内部标识符印到屏幕上**
            #   的地方（页面上别处都由前端那份 `LEVEL_TEXT` 兜着）。
            gaps.append(AlignmentGap(
                kind=GAP_LEVEL_MISMATCH, item_id=item.item_id,
                outcome_id=hard[0].outcome_id if hard else None,
                detail=f"这项考核只要求到「{level_cn(item.level)}」，"
                       f"但它对应的目标要求「"
                       f"{level_cn(hard[0].verb_level) if hard else '更高水平'}」"
                       f"——考不到那个水平",
            ))

    # ── 目标侧：没人考 + 不可测量 ────────────────────────────
    for outcome in outcomes:
        if outcome.outcome_id not in covered:
            gaps.append(AlignmentGap(
                kind=GAP_OUTCOME_NOT_ASSESSED, outcome_id=outcome.outcome_id,
                detail=f"目标「{outcome.statement}」没有任何考核项覆盖——"
                       f"学生学没学会无法验证",
            ))
        if not is_measurable(outcome.verb_level):
            # ★ 同上，`verb_level` 与 `MEASURABLE_FROM` 都是英文枚举。
            #   换成「层级 + 怎么改」的说法，并**点名是哪一句**——
            #   老师看到的应该是他能直接动手的那句话。
            gaps.append(AlignmentGap(
                kind=GAP_OUTCOME_NOT_MEASURABLE, outcome_id=outcome.outcome_id,
                detail=f"「{outcome.statement}」这个说法没法直接出题考"
                       f"（「{level_cn(outcome.verb_level)}」只能出成默写）"
                       f"——改成「能分析…」「能应用…」这样的说法就能考了",
            ))

    # ── 打分 ────────────────────────────────────────────────
    # ★ 公式是**我们定的**，PRD 没给。定义：**完全达标的目标占比**。
    #   一个目标达标 = 有人考 且 动词可测量。
    #   目标为空时给 0 分而不是满分——**没有目标不等于对齐了**，
    #   给满分会让一份空规划"通过审计"，那是最恶劣的空洞通过。
    total = len(outcomes)
    ok = sum(
        1 for o in outcomes
        if o.outcome_id in covered and is_measurable(o.verb_level)
    )
    score = (ok / total) if total else 0.0

    return AlignmentReport(
        passed=not gaps and total > 0,
        score=score,
        gaps=gaps,
        created_at=now or utcnow(),
    )
