"""模块一：课前教案编写的契约。

高校场景与 K12 的区别体现在这里（见 实施计划 §4）：

- 备课单元是**一整门课**，不是单节课 → `CoursePlan` 是一等公民
- 核心产出是**讲义/课件**，教案次之 → 见 `LessonPlan.slides_outline`
- 课程级一致性靠**已覆盖知识点回写**保证 → 见 `CoverageState`

对齐审计（`AlignmentReport`）是本模块的质量门。没有它，16 周生成出来的东西
只是"看起来像教案"，无法回答"这门课到底要让学生学会什么"。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from ._compat import StrEnum

from pydantic import BaseModel, Field, model_validator

from .common import CourseRef, JobState, SourceDoc
# 引用的形状直接复用答疑的——`contracts/kb.py` 已有同样先例
# （底座引用授课模块的类型）。两处各造一个「引用」类型，只会多出两份要同步的字段。
from .homework import QACitation

# ★★ 任务种类。**全项目只此一份**（Python 侧），放在这里同 `VERB_LEVEL_CN` 的理由。
#
#   原先有两份字面量：`edge/lesson.py` 的 `COURSE_PLAN_KIND` 和
#   `web/backend/lesson.py` 的 `PLAN_KIND`——第二份是被迫的，因为 `web/` 不许
#   在顶层 import `edge`（会把 onnxruntime 拖进 Web 进程的导入路径）。
#   2026-10-04 加「删课程」时要用到同一个值（409 文案要把「课程教学计划」
#   和「第 N 周」分开报），再抄第三份就是三处各自漂移，而漂移是**静默**的。
#   `contracts/` 是两边都能 import 的唯一地方，所以它住在这里。
#
# ⚠️ `course_plan` 那个任务的 `week` 列存的是**总周数**（见 `enqueue_weeks`
#    的调用点），不是"第几周"——所以报给老师之前必须先认 kind，
#    只看 `week` 会念出「第 16 周」这种不存在的任务。
LESSON_KIND = "lesson"
COURSE_PLAN_KIND = "course_plan"


def job_where_cn(kind: str, week: int) -> str:
    """一条任务「在哪」的中文说法：`"第 3 周"` / `"课程教学计划"`。

    ★★ 认 `kind` 的**唯一**一处。409 文案、侧边栏任务队列面板都用它，
    谁都不要再自己写 `if kind == COURSE_PLAN_KIND`——那正是上面那段注释
    要防的「三处各自漂移」。

    ⚠️ `course_plan` 的任务**不报周次**：那个任务的 `week` 列存的是**总周数**，
    报出来就是「第 16 周」这种根本不存在的任务。所以这里连 `week` 都不用它
    ——参数收着只为下面那条教案分支，同时让调用点不必自己先判一次 kind。
    """
    if kind == COURSE_PLAN_KIND:
        return "课程教学计划"
    return f"第 {week} 周"


class VerbLevel(StrEnum):
    """Bloom 认知层级。用于校验教学目标的可测量性。"""

    REMEMBER = "remember"
    UNDERSTAND = "understand"
    APPLY = "apply"
    ANALYZE = "analyze"
    EVALUATE = "evaluate"
    CREATE = "create"


# ★★ 层级的中文名，**全项目只此一份**（Python 侧）。
#
#   为什么放在这里而不是各用各的：它原先有**两份**——
#   `edge/export.py::_LEVEL_CN`（写进导出的讲义）和
#   `web/frontend/src/pages/Lesson.tsx::LEVEL_TEXT`（画在页面上）。
#   本模块要往对账面的缺口说明里点名层级（"这项考核只要求到「应用」"），
#   再抄一份就是**第三份**——三份各自漂移，而漂移是**静默**的：
#   改了一处措辞，另外两处照旧显示旧词，没有测试会红。
#
#   `contracts/` 是唯一能被 `edge/` 和 `web/` 同时 import 的地方
#   （同下面 `PlanEditConflict` 的理由），所以它住在这里。
#   前端那一份（TS）跨语言没法共享，由 `tests/test_frontend_contract_drift.py`
#   静态钉住不许漂。
VERB_LEVEL_CN: dict[VerbLevel, str] = {
    VerbLevel.REMEMBER: "记忆",
    VerbLevel.UNDERSTAND: "理解",
    VerbLevel.APPLY: "应用",
    VerbLevel.ANALYZE: "分析",
    VerbLevel.EVALUATE: "评价",
    VerbLevel.CREATE: "创造",
}


def level_cn(level: VerbLevel | str | None) -> str:
    """认知层级的中文名。**认不出来就原样返回，不猜。**

    ⚠️ 返回原值而不是"未知"是有意的：真出现一个我们不认识的层级
    （后端加了新枚举、前端还是旧的），屏幕上显示 `design` 比显示「未知」
    **更有诊断价值**——「未知」会让排查的人以为数据是空的。
    """
    if level is None:
        return ""
    key = getattr(level, "value", level)
    return VERB_LEVEL_CN.get(key, str(key))     # type: ignore[arg-type]


class LearningOutcome(BaseModel):
    """一条学习目标。

    高校教学要求目标**可测量**——"了解XX"是不可测量的，"能推导XX"才是。
    `verb_level` 用于自动校验这一点。
    """

    outcome_id: str
    statement: str
    verb_level: VerbLevel
    measurable: bool = True    # 由质量门判定，False 的目标会被要求重写


class AssessmentItem(BaseModel):
    """一条考核项。用于与学习目标做对齐审计。"""

    item_id: str
    kind: str                  # exam | quiz | project | homework | presentation | lab
    description: str
    weight: float = Field(ge=0.0, le=1.0)
    covers_outcome_ids: list[str] = Field(default_factory=list)
    # ★ 这项考的是哪一层的认知能力。**由模型在生成时自报**，审计时与
    #   `LearningOutcome.verb_level` 做确定性比对（见 `edge/audit.py`）。
    #
    #   为什么是"自报"而不是"让 LLM 逐条判断"：后者要多花一次约 14 500 token
    #   的云端调用，而且判断结果不可复现、没法写回归测试。自报 + 比对是
    #   一次调用、可复现、确定性的。
    #
    #  ⚠️ 默认 `None` = **模型没申报**，不等于"对上了"。审计必须如实报
    #     `level_undeclared`，不能因为取不到值就跳过——那正是"空洞地通过"。
    level: VerbLevel | None = None


class AlignmentGap(BaseModel):
    """对齐缺口。审计输出的核心内容。"""

    kind: str                  # outcome_not_assessed | assessment_orphan | level_mismatch
    outcome_id: str | None = None
    item_id: str | None = None
    detail: str


class AlignmentReport(BaseModel):
    """目标-考核对齐审计结果（backward design 的可验证化）。

    这是本模块质量门的一部分：对齐通过率不达标时触发重生成。
    """

    passed: bool
    score: float = Field(ge=0.0, le=1.0)
    gaps: list[AlignmentGap] = Field(default_factory=list)
    created_at: datetime


class OutcomeRewrite(BaseModel):
    """**一条**学习目标的改写建议（还没落库）。

    老师看到「理解词法分析」被判不可测量，点「重新改写」，拿到这个对比，
    在框里改到满意再确认保存。

    ★ `original` 与 `proposed` 都带齐 `outcome_id` / `statement` /
    `verb_level` / `measurable` 四个字段：对比框一次拿全，不必再读一次计划。
    """

    course_id: str
    outcome_id: str
    original: LearningOutcome
    proposed: LearningOutcome
    # ★ 模型给的这条**仍然不可测量**时置位（合法产出，但没解决问题）。
    #   这时**不报错**——它是一个可以摆进对比框给老师看的答案，
    #   失败掉反而藏起它，还诱使老师再点一次（再花一次云端调用）。
    warning: str | None = None
    note: str = ""


class OutcomeRewriteApplied(BaseModel):
    """改写**已写入**的结果。

    ★ `alignment` 是**重算后**的：目标一改，原本存着的那份审计就过期了
    （它记的是旧措辞下的缺口）。路由把它一起返回，前端的面板不用再拉一次。
    """

    course_id: str
    outcome_id: str
    outcome: LearningOutcome
    alignment: AlignmentReport
    note: str = ""


class OutcomeAdded(BaseModel):
    """**新加**了一条学习目标之后的结果。

    ★ `alignment` 是**重算后**的：新目标一定没人考，所以这一步**必然**
    让它出现在 `outcome_not_assessed` 里。不重算的话，老师加了一条没人考的
    目标，而"期末考试能不能考到你教的东西"那个数**不动**——他会以为没加上。
    """

    course_id: str
    outcome: LearningOutcome
    alignment: AlignmentReport
    note: str = ""


class SlideDraft(BaseModel):
    """给课件大纲里**一页**补出来的内容。**草稿，不落库。**

    ★ 只回 `bullets` / `notes`——**不回 `title`**。标题是老师自己敲的那个，
    模型只有权填内容；回标题的话会出现"老师改完又被覆盖回去"。

    ★ **不落库是设计，不是省事**：它写进表单字段，老师核对后走**现有的**
    整对象 `PUT`（`saveLesson`）保存。所以存储层零改动，也不需要新的写入路径。
    ★ 关掉编辑抽屉 = 丢掉草稿，和页面别处（`calEditing`）一个规矩。

    ⚠️ 保存之后，这一页的 `citations`（依据）仍然是**生成那一刻**的来源，
    **不含这一页**——和手工编辑已有的局限同源。所以 UI **不许**暗示这一页"有依据"。
    """

    course_id: str
    week: int
    page: int
    bullets: list[str] = Field(default_factory=list)
    notes: str = ""
    note: str = ""


class OutcomeDeleted(BaseModel):
    """**删掉**一条学习目标之后的结果。

    ★ `orphaned_assessments` 是**引用过这条目标的考核项 `item_id`**。
    删目标**不清理**那些引用（页面上没有编辑它们的入口，清了就等于
    永远删不掉这条目标），所以受影响的那几项会挂在一条不存在的目标上——
    审计报 `assessment_orphan`，而**唯一会显示审计的面板目前是关着的**。
    所以必须点名到页面外：确认框里先说一遍，删完 toast 再说一遍。
    """

    course_id: str
    outcome_id: str
    alignment: AlignmentReport
    orphaned_assessments: list[str] = Field(default_factory=list)
    note: str = ""


class AssessmentWeightsApplied(BaseModel):
    """考核项权重**已保存**的结果。**整张表**原样返回，不是只回改过的那几项。

    ★ `total_weight` 是给老师看的合计。**它不是约束**：不等于 1 照样保存成功
    （页面提醒一句就够了）。服务端不做归一化，也不会替老师改数。
    """

    course_id: str
    assessments: list[AssessmentItem]
    total_weight: float
    #: 权重改动**不动审计**（审计压根不读 `weight`），所以这一格是**原样带过来的**，
    #: 可能是 `None`（老计划没算过审计）。不是"重算后的"。
    alignment: AlignmentReport | None = None
    note: str = ""


class SlideOutline(BaseModel):
    """一页课件的大纲。

    ★ **结构化（每页标题 + 分点），不是一行字符串。**
    原本这里是 `list[str]`（一页一行字），但那个形状**导不出像样的 ppt**——
    没有每页标题、没有分点，而教师实际用的最多的恰恰是课件。
    `edge/export.py` 的 pptx 渲染直接拿它当每页的标题与正文。
    """

    title: str
    bullets: list[str] = Field(default_factory=list)
    notes: str | None = None      # 备注页，老师试讲时要看


class LessonPlan(BaseModel):
    """单次课教案。

    ★ **`citations` 不是模型产出的，是生成之后注入的**——模型不可能知道 `doc_id`。
    流程是：检索 hits → 生成 → 解析成草稿 → **注入 citations** → 构造 `LessonPlan`。

    所以「必填且非空」表达的正是生成侧的纪律：`edge/lesson.py` 里**检索不到资料
    就不生成**（走拒答，job 落 FAILED），于是「有教案却没有出处」在类型上就构造不出来。
    和 `QAAnswer` 的两道闸门是同一个思路——**接地不靠实现自觉**。
    """

    lesson_id: str
    course_id: str
    week: int = Field(ge=1)
    title: str
    outcomes: list[LearningOutcome] = Field(default_factory=list)
    # ★ 知识点 ≠ 重点。`CoverageState.covered_points` 追的是**知识点**，
    #   而 key_points/difficult_points 是**重点/难点**——一个知识点可以是重点、
    #   也可以不是。混成一个字段就追不了「16 周不重复不遗漏」。
    knowledge_points: list[str] = Field(default_factory=list)
    key_points: list[str] = Field(default_factory=list)
    difficult_points: list[str] = Field(default_factory=list)
    activities: list[str] = Field(default_factory=list)
    # 高校教师的核心产出是讲义/课件，教案次之，所以这项必须有
    slides_outline: list[SlideOutline] = Field(default_factory=list)
    homework: str | None = None
    duration_min: int = 90      # 高校一次课通常两节连排
    # 见类 docstring：生成后注入，模型不产出
    citations: list[QACitation] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_citations(self) -> "LessonPlan":
        """没有出处的教案**不许构造**。

        用校验器而不是 `Field(min_length=1)`，是为了让报错**能照着做**——
        pydantic 自带的 "List should have at least 1 item" 不会告诉你
        「该去改生成侧走拒答」。写法对齐 `QAAnswer._enforce_gates`。
        """
        if not self.citations:
            raise ValueError(
                "教案必须带 citations——没有出处的教案不许构造。"
                "生成侧检索不到资料时应走拒答（job 落 FAILED），"
                "而不是造一份看起来像教案的东西"
            )
        return self


class CoverageState(BaseModel):
    """课程级已覆盖集合。16 周不重复不遗漏靠它。

    ⚠️ **两半的强度不一样，别当成同等保证**（见 实施计划 §4.2 要点 3）：

    - `covered_outcome_ids` —— **硬保证**。id 对 id，可精确去重。
    - `covered_points` —— **尽力而为**。这是模型的自由文本，字符串精确匹配
      **去不掉**「词法分析」与「词法分析器（Lexer）」这类同义异形，
      只能靠规范化（去空白/标点/括号内容）+ 提示词里渲染成编号的
      「已覆盖，禁止重复」清单来压。

    ⚠️ **本结构由「所有已生成的教案」折算得出，不是增量追加。**
    增量追加有个不报错的静默缺陷：老师重生成或删掉第 3 周后，那周的知识点
    **永远留在集合里**，「不遗漏」保证悄悄失效。（比删除更常见的是**同一周重试**——
    增量 append 会把两次尝试的知识点并起来，一周就污染了全集。）
    折算的纯函数是 `edge/audit.py` 的 `coverage_from_lessons()`，
    且取**生效版本**（`edited_json` 优先于 `generated_json`）。
    """

    course_id: str
    covered_points: set[str] = Field(default_factory=set)
    covered_outcome_ids: set[str] = Field(default_factory=set)
    last_week: int = 0


class CoursePlan(BaseModel):
    """整门课规划。模块一的一等公民。"""

    plan_id: str
    course: CourseRef
    outcomes: list[LearningOutcome] = Field(default_factory=list)
    assessments: list[AssessmentItem] = Field(default_factory=list)
    # 教学日历：week -> 主题
    schedule: dict[int, str] = Field(default_factory=dict)
    lessons: list[LessonPlan] = Field(default_factory=list)
    alignment: AlignmentReport | None = None
    coverage: CoverageState | None = None


class PlanEditConflict(Exception):
    """改教学日历时，有教案会掉到新课表外面，而调用方没说要连它们一起删。

    ## ⚠️★ 为什么这个异常住在 `contracts/` 而不是 `edge/store.py`

    它**必须跨层**：`edge/store.py` 抛它，`web/backend/lesson.py` 接住它转 409，
    而 `web/` **不许** import `edge.*`（`tests/test_kb_imports.py` 有静态检查
    钉着这条纪律——那样会把 onnxruntime 拖进 Web 进程的导入路径）。
    `contracts/` 是两边都能 import 的**唯一**地方，所以领域错误放这里。

    ## ⚠️ 为什么是异常而不是返回值里的一个哨兵

    这件事必须被路由层转成 409 并把**周次**报给老师。混进返回值里的话，
    调用方一个 `if result:` 就当成"改成功了"，而老师看到的是周次表
    **悄悄少了几周**——那种失败不报错，等发现时改过的教案已经没了。
    """

    def __init__(self, weeks: list[int]) -> None:
        self.weeks = list(weeks)
        super().__init__(
            f"第 {'、'.join(map(str, self.weeks))} 周会掉到新的周数之外"
        )


class UnknownAssessmentItems(Exception):
    """改权重时带了**这门课现在没有的**考核项编号。→ 路由 409。

    怎么发生：页面打开之后计划被**重新生成**过（`item_id` 是 `A-1`、`A-2`…
    按位置编的，重生成一次全变），或者老师开着一个旧标签页。

    ★ 为什么是 409 而不是 422：这不是"你写错了"，是"你看到的和库里不是一回事"。
    和 `PlanEditConflict`（改日历撞上去）、`CloudCallError("stale")`
    （改写撞上去）**同一类**，那两条都回 409。三种"你的页面过期了"
    回同一个状态码，前端才能用一套话术（刷新重试）。

    ## 为什么值得一个新异常类

    混进返回值里（比如"部分成功"）的话，调用方一个 `if result:` 就当成成功了，
    而老师填的三个权重里有两个还停在旧数上——**页面却已经显示成他填的数**。
    而用裸 `ValueError` 兜的话，路由就得 `except ValueError` → 422，
    那会把服务层任何一个真的写错了的 `ValueError` 也伪装成"你的请求不对"，
    排查方向当场被带偏。所以窄一点好。
    """

    def __init__(self, item_ids: list[str]) -> None:
        self.item_ids = list(item_ids)
        super().__init__(f"考核项编号对不上：{'、'.join(self.item_ids)}")


class CloudCallError(Exception):
    """**同步付费云调用**失败了。`kind` 决定路由回哪个状态码。

    「同步」= 老师点了按钮就在那儿等（3–10 秒量级），没有 `job` 可以承载失败，
    所以失败只能走 HTTP 状态码。目前有两条这样的路：
    改学习目标的措辞（`rewrite_outcome` / `update_course_plan_outcome`）、
    给一页课件补内容（`draft_slide`）。

    ⚠️ 名字**不叫** `OutcomeRewriteError`（2026-10-04 改的）：课件那条路也抛它，
    再顶着"改写错误"的名字就是**名字在说谎**，而改错的 kind 会被当成另一回事排查。
    改名时一次改到底、没留别名——一个东西两个名字正是这个仓库一路在防的歧义。

    ## 为什么带 `kind` 而不是每类错误一个异常类

    路由层要把四类**不同状态码**的错误分开（`edge/lesson.py` 抛、
    `web/backend/lesson.py` 接），而四类里有两类（`redaction` / `model`）
    是"这条提示词这次不行"，另两类（`stale` / `unmeasurable`）是
    "你这个请求不行"。分成四个类会让 `except` 链变长，而 `kind` 一张表就够。
    ⚠️ 但**不能**把 `kind` 当自由字符串用——下面 `KINDS` 是唯一合法值域。

    | kind | 含义 | 路由回 | 谁会抛 |
    |---|---|---|---|
    | `redaction` | 脱敏闸门拦住（提示词里有「内部资料」这类标记） | 422 | 全部 |
    | `model` | 模型两次都没产出合法 JSON / 网关故障 | 502 | 全部 |
    | `stale` | 预览到确认之间计划被别人改过（`base_statement` 对不上） | 409 | **只有改目标** |
    | `unmeasurable` | 提交的动词层级低于可测量下限 | 422 | **只有改目标** |

    ★ 后两类是**改目标那两条路专用的**，课件那条永远不会抛。这里**不把它们删掉**：
    删了就要动那张状态码表，而表里少一个 kind 会让它静默退回 502
    （`tests/test_lesson_api.py` 有一条测试钉着"表覆盖 `KINDS` 全集"）。

    ⚠️ 住在 `contracts/` 而不是 `edge/lesson.py` 的理由同 `PlanEditConflict`：
    `web/` 不许 import `edge.*`（`tests/test_kb_imports.py` 有静态检查）。
    """

    KINDS = ("redaction", "model", "stale", "unmeasurable")

    def __init__(self, kind: str, message: str) -> None:
        if kind not in self.KINDS:
            # 拼错 kind 的后果是路由静默回 500（那张表 `dict.get` 兜底），
            # 而一个 500 会把排查方向指向"服务器出错"——错得离谱。
            raise ValueError(f"未知的 kind：{kind!r}，只能是 {self.KINDS}")
        self.kind = kind
        super().__init__(message)


class LessonGenRequest(BaseModel):
    """生成请求。"""

    course: CourseRef
    # ⚠️ `ge=1` 是和 `LessonPlan.week` 对齐的**边界防线**，别删。
    #    不设的话 `week=0` 的请求会一路放行：检索、拼提示词、发云端（一次约 14 500
    #    输入 token）、拿到回复、构造 `LessonPlan` 时才炸——**错在最贵的那一步之后**。
    week: int = Field(ge=1)
    topic: str
    duration_min: int = 90
    # 教师历史材料，用于文风画像（few-shot）
    style_sources: list[SourceDoc] = Field(default_factory=list)
    # 课程级约束——没有它生成出来的东西会前后矛盾
    course_plan_id: str | None = None
    # ⚠️ **服务端一定会重算这个字段，传什么都没用、也不被采信。**
    #    留着是给客户端拿它渲染「已覆盖」提示用。不采信的理由很实在：
    #    采信的话，一个 HTTP 请求就能注入**空集合**（强制重复已讲过的内容）
    #    或**满集合**（压制本该讲的内容），而且不报错。
    #    权威来源只有一个：`coverage_from_lessons(所有已生成教案)`。
    coverage: CoverageState | None = None


class QualityGateResult(BaseModel):
    """质量门结果。不达标触发自动重试。"""

    passed: bool
    alignment: AlignmentReport | None = None
    style_match_score: float | None = Field(default=None, ge=0.0, le=1.0)
    retry_count: int = 0
    issues: list[str] = Field(default_factory=list)


class LessonRecord(BaseModel):
    """一份教案的**两版**：模型生成的，和老师改过的。

    ★ 存两份是为了让 PRD 的验收指标「教案人工修改率 ≤ 20%」**第一次可计算**。

    ⚠️ `edited is None` 表示**老师还没看过**，不是"看过但没改"。
    这两件事必须分开：
    - "没看过" —— 老师还没来得及审，指标里不该算它通过
    - "看过、改完正好和生成的一样" —— **真实且重要的信号**（等于一次通过）

    用"两份相等"表示没改过会把后者误判成前者，把指标算好看。
    """

    lesson_id: str
    course_id: str
    week: int = Field(ge=1)
    generated: LessonPlan
    edited: LessonPlan | None = None
    # ★ **生成这一周时教学日历上写的主题**。判断"这一周过没过期"就靠它：
    #   `source_topic != 当前 schedule[week]` 就是过期，精确、零猜测。
    #
    # ⚠️ 放在 `LessonRecord` 上而不是 `LessonPlan` 上——它是**行元数据**，
    #   不是教案内容。放进 `LessonPlan` 的话，老师在编辑抽屉里保存时
    #   会把整个 `LessonPlan` 原样 PUT 回来（见 `Lesson.tsx` 的 `doSave`），
    #   而抽屉根本不认识这个字段，于是每次编辑都把它**冲成 NULL**，
    #   症状是"改过内容的周突然全员变成需重新生成"。
    #
    # ⚠️ `None` = **不知道**（v3 迁移之前生成的老教案），调用方**不许猜**：
    #   猜"老教案都过期"会让老师把十几周全部重生成（十几次云端调用），
    #   猜"都没过期"会漏掉真的过期的。同 `_state_of` 的纪律。
    source_topic: str | None = None

    @property
    def effective(self) -> LessonPlan:
        """**生效版本**：老师改过就用改过的。

        覆盖折算必须用它——老师删掉第 7 周的一个重点后，
        第 8 周就不该再回避一个**没人教**的知识点。
        """
        return self.edited if self.edited is not None else self.generated


class EditStats(BaseModel):
    """PRD 6.1 验收指标「教案人工修改率」的**原料**。

    ★ **绝不落库**：它是 [`LessonRecord`][LessonRecord] 列表的纯函数，
      读取时现算。派生值一旦落库就是第二个真相来源（同 `CoverageState`、
      `AlignmentReport` 的既定纪律）。

    ★ 也**不住 `edge/`**：`GET /courses/{id}/lessons` 的路由手上本来就有 `records`，
      放边缘层就得新增一个 Protocol 方法——那个方法要么白再读一次库（**两个快照**），
      要么收 `records` 当参数（那它就不是 service 方法，放 Protocol 上是仪式感）。

    ## ★★ 分母为 0 时是 `None`，**绝不是 `0.0`**

    「还没审过任何一周」和「审了 10 周、10 周都没改」是**完全不同的两件事**：

    - 后者是**好消息**（一次通过），`0.0` 名副其实；
    - 前者是**没有样本**。`0.0` 会让页面显示一个漂亮的「修改率 0% ✓ 达标」，
      而事实是一门都没审——**那是最坏的一种谎**。

    所以三个比率的类型都是 `float | None`。调用方**必须**处理 `None`
    （前端显示「还没有审过任何一周」，不许显示 0%）。

    ## 分母为什么是「已审阅」而不是「已生成」

    `edit_rate` 的分母是 `weeks_reviewed`。契约自己已经定了这件事——
    `LessonRecord` 的 docstring 写着「"没看过"……**指标里不该算它通过**」。
    按「已生成」当分母的话，一门 16 周只审了 2 周的课会算出 `0%` 达标，
    而事实是**还有 14 周没人看过**。

    `review_coverage` 单独报出来，正是为了让这种情形**看得出来**——
    「16 周只审了 2 周」时单看 `edit_rate` 是误导的，两个数一起看才完整。
    """

    weeks_generated: int
    #: `edited is not None` 的周数——老师**看过**的。
    weeks_reviewed: int
    #: 看过且内容**真的变了**。看过但原样通过的**不计入**（那是好消息）。
    weeks_changed: int
    #: `weeks_reviewed / weeks_generated`。**分母为 0 时是 `None`。**
    review_coverage: float | None
    #: ★ **PRD 6.1 那个数**：`weeks_changed / weeks_reviewed`。分母为 0 时是 `None`。
    edit_rate: float | None
    #: 改动**幅度**：已审阅的周里，内容平均变了多少（没改的周按 0 计入）。
    #:
    #: ★ 它和 `edit_rate` 是**同一根线的两种读法**，所以要放在一起看：
    #:   修改率说「多少周要动手」，它说「整体动了多少」。「每周改一个错别字」
    #:   在 `edit_rate` 上是 100%（严重超标），在这里却接近 0（基本没动）
    #:   ——把两个数一起摆出来，就不会用那个好看的数糊弄过去。
    #:   周数为 0 时是 `None`。
    avg_change: float | None


#: ★ 比较「人工修改率」时**不参与**的字段。
#:
#: 默认是**参与**的——这一条是刻意的：`LessonPlan` 将来加了老师能改的新字段，
#: 它会自动进入比较。反过来（默认不参与、要求逐个人工登记）的话，
#: 新字段会被**静默漏掉**，而这个指标的失效方向恰恰是「少报改动」——
#: 少报不会报错，只会让数字好看。
#:
#: 排除的三类，逐条有理由（不排就会算错）：
#:
#: - `lesson_id` / `course_id` / `week` —— **身份**。路由已强制两边一致
#:   （`tests/test_lesson_api.py::test_editing_with_a_mismatched_body_is_rejected`），
#:   留着只会制造假阳性。
#: - `citations` —— ★ **不是模型产出的，是生成之后注入的**（见 `LessonPlan`
#:   的 docstring）。它是出处记录，不是老师要改的文字；而前端 PUT 会**整份回传**，
#:   哪天前端把这个字段丢了，每一周都会被误判成「改过」——指标直接报废。
#:
#: `LearningOutcome` 上的排除另见 `LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS`。
LESSON_DIFF_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {"lesson_id", "course_id", "week", "citations"}
)

#: `LearningOutcome` 里不参与比较的字段。`measurable` 由 `verb_level`
#: 经 `edge/audit.py` 的 `with_derived_measurability` 派生，算了就是
#: **同一处改动被数两遍**。
#:
#: ⚠️ `outcome_id` **留着**——它是这条目标在教案内的身份。丢掉它的后果是
#:   「删掉 O-2、又加一条措辞完全相同的新目标」会被报成「没改」。
LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS: frozenset[str] = frozenset({"measurable"})


def lesson_content_projection(plan: LessonPlan) -> dict[str, Any]:
    """把一份教案压成「老师实际能改的那些字段」。**做投影，不是做摘要。**

    用的是 `model_dump(exclude=…)` 而不是手写字段清单：手写清单在
    `LessonPlan` 加字段时会漏（见 `LESSON_DIFF_EXCLUDED_FIELDS` 的说明）。

    ## ★ 空串与 `None` 视为同一件事

    `homework` 和 `slides_outline[].notes` 是 `str | None`。老师没填时服务端
    给的是 `None`，而表单保存回来的可能是 `""`——antd 的输入框天然产空串
    （`Lesson.tsx` 新增一页时就写着 `notes: ''`）。

    不归一的话，**每一次「打开抽屉 → 什么都不改 → 点保存」都会被算成改过**，
    指标系统性偏高——而且**没有任何测试能发现它**（前端没有测试框架，
    这条路径只有在真浏览器里走一遍才看得见）。所以在这里一次抹平：
    「作业栏是空的」和「没有作业」对老师本来就是同一件事。

    ⚠️ 这不影响真正的「清空」：从 `"做习题 1-3"` 清成空，归一后是
      `"做习题 1-3"` → `None`，**照样算改过**。
    """
    snap: dict[str, Any] = plan.model_dump(
        mode="json", exclude=LESSON_DIFF_EXCLUDED_FIELDS
    )
    for outcome in snap["outcomes"]:
        for field in LESSON_DIFF_EXCLUDED_OUTCOME_FIELDS:
            outcome.pop(field, None)
    snap["homework"] = snap["homework"] or None
    for page in snap["slides_outline"]:
        page["notes"] = page["notes"] or None
    return snap


def _content_text(content: dict[str, Any]) -> str:
    """投影序列化成文本，供相似度计算。

    ★ **必须是确定性的**：`sort_keys=True` 保证键序不影响数字，`separators`
      去掉多余的空白，两者合起来保证同一份内容永远序列化成同一个串——
      否则同一个改动会算出两个不同的幅度，**不可复现**。
    """
    return json.dumps(
        content, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def edit_stats(records: Sequence[LessonRecord]) -> EditStats:
    """PRD 6.1 验收指标「教案人工修改率」。**读时现算，不落库。**

    见 `EditStats` 的 docstring：这是 `LessonRecord` 列表的纯函数。
    """
    weeks_generated = len(records)
    weeks_reviewed = 0
    changes: list[float] = []

    for record in records:
        edited = record.edited
        # ★ `edited is None` = 老师**还没看过**，不是「看过但没改」——
        #   这一条是整套定义的根，见 `LessonRecord` 的 docstring。
        if edited is None:
            continue
        weeks_reviewed += 1

        before = lesson_content_projection(record.generated)
        after = lesson_content_projection(edited)
        if before == after:
            # 审过、原样通过（一次通过）。这是**好消息**，不是「没改」。
            continue
        changes.append(
            1.0
            - SequenceMatcher(None, _content_text(before), _content_text(after)).ratio()
        )

    return EditStats(
        weeks_generated=weeks_generated,
        weeks_reviewed=weeks_reviewed,
        weeks_changed=len(changes),
        # ★ 三个比率在**分母为 0 时一律 None**，绝不是 0.0——理由见 `EditStats`。
        review_coverage=(weeks_reviewed / weeks_generated) if weeks_generated else None,
        edit_rate=(len(changes) / weeks_reviewed) if weeks_reviewed else None,
        # ★ `avg_change` 的分母也是**已审阅**周数（没改的周按 0 计入），
        #   这样它才和 `edit_rate` 可比——同一根 ≤20% 的线有两种读法。
        #   没改的周**不需要跑相似度**：0.0 是定义出来的、不是算出来的，
        #   所以「一周都没改」和「一周都没审」这两种常见情形
        #   一次 `SequenceMatcher` 都不会跑。
        avg_change=(sum(changes) / weeks_reviewed) if weeks_reviewed else None,
    )


class LessonJob(BaseModel):
    """一条教案生成任务。

    ★ **为什么不用 `common.Job`**：那个模型只有 `job_id/module/state/...`，
    而教案任务必须说清"**哪门课的哪一周**"——前端周次表要按周显示状态，
    老师要能看出"第 4 周失败了"。缺了这两个字段，界面上就只剩一排
    「失败」而不知道失败在哪。

    ⚠️ **生成类操作全部异步**（同 `common.Job` 的 docstring）：一次云端调用
    实测 16–52 秒，整门课 16 周是十几分钟，同步接口在浏览器里必然超时。

    `kind` 目前两个值：`lesson`（逐周教案）/ `course_plan`（整门课规划）。
    """

    job_id: str
    course_id: str
    week: int = Field(ge=1)
    kind: str
    state: JobState = JobState.PENDING
    # ★ 和 `documents.attempts` 一样：**认领时就 +1**，不是失败时再加。
    #   进程被 SIGKILL 时失败分支根本没机会跑，attempts 永远是 0 就成了死循环。
    attempts: int = 0
    error: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
