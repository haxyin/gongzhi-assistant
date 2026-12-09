"""学生库与综合评级的契约。对应 PRD 6.6 与第 7 章。

这是本期**风险最高的模块**——评级结果用于评优与助教选拔，属于
《个人信息保护法》第 24 条所称"对个人权益有重大影响的自动化决策"。

因此本文件把三条法律义务**直接写进类型系统**，而不是写在文档里等人自觉：

1. **可核验** — 每条记录必须带 `source`（谁提供的）与 `verification`（核验状态）。
   未核验记录可被整体排除（`RatingConfig.verified_only`）。
   理由：PRD 6.6 的数据来源是"学生自评"，而结果用于评优——激励虚报。
   不可信的输入做加权求和，得到的是"精确的错误"。

2. **可解释** — `CompositeRating.breakdown` 是**必填字段**，
   每个维度都要能回答"加了哪几条记录、各贡献了多少分"。
   没有 breakdown 的评级结果在类型上就构造不出来。

3. **可申诉** — `RatingAppeal`。申诉期间 `CompositeRating.disputed=True`，
   结果不应对外使用。

另有一条数据流约束：

    ⚠️ 学科成绩只接受 `FinalGrade`（已过教师确认的最终成绩），
    **不接受 `GradingResult`（AI 建议分）**。评级的数据源必须是已确认的事实。

关于赋分与权重：四维加权本身没有问题（各维度归一化到 0–100 再加权，
是复合指数的标准做法）。需要校方确认的是**参数取值是否合理**——
那是标定问题、价值判断，不是数学问题。见 `RatingConfig` 的注释。

（更正记录：本文档曾断言 PRD 默认赋分导致"参加 7 次活动 = 学生会主席团"，
并称"四维量纲不可比、加权求和数学上不成立"。**两条都是错的，已撤回**，
详见 `决策记录-PRD对齐.md §3.1`。）
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ._compat import StrEnum

from pydantic import BaseModel, Field, model_validator

from .common import Term


# --------------------------------------------------------------------------
# 来源与核验 —— 「可核验」的载体
# --------------------------------------------------------------------------


class RecordSource(StrEnum):
    """一条记录的来源。决定它有多可信。"""

    SELF_REPORTED = "self_reported"   # 学生自评 —— 可信度最低
    ORGANIZER = "organizer"           # 活动组织方记录
    CERTIFICATE = "certificate"       # 证书/佐证材料核验
    COUNSELOR = "counselor"           # 辅导员 / 团委审核
    REGISTRAR = "registrar"           # 教务系统
    TEACHER = "teacher"               # 教师录入


class VerificationStatus(StrEnum):
    UNVERIFIED = "unverified"
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"


class _RecordBase(BaseModel):
    """四维记录的公共字段。

    刻意把 source / verification / evidence_uri 放进基类——
    这样**任何一条记录都不可能不带来源与核验状态**。
    """

    record_id: str
    student_id: str
    term: Term
    source: RecordSource
    verification: VerificationStatus = VerificationStatus.UNVERIFIED
    verified_by: str | None = None        # 审核人（辅导员/教师 id）
    verified_at: datetime | None = None
    # 佐证材料本地路径。**不上云**——同 SourceDoc 的规矩
    evidence_uri: str | None = None
    note: str | None = None

    def counted(self, verified_only: bool = False) -> bool:
        """这条记录是否计入评级。"""
        if self.verification is VerificationStatus.REJECTED:
            return False
        if verified_only and self.verification is not VerificationStatus.VERIFIED:
            return False
        return True


# --------------------------------------------------------------------------
# 四维明细 —— 对应 PRD 6.6 的四个维度
# --------------------------------------------------------------------------


class StudentProfile(BaseModel):
    """学生档案。仅本地存储，含姓名学号等标识。"""

    student_id: str
    name: str
    class_name: str | None = None
    major: str | None = None
    enrolled_year: int | None = None


class AcademicRecord(_RecordBase):
    """① 学科成绩（PRD 6.6①）。

    ⚠️ 数据来源必须是 `FinalGrade`——即经过教师确认的成绩。
    不接受 AI 的 `GradingResult` 建议分。
    """

    course_id: str
    score_100: float = Field(ge=0.0, le=100.0)   # 归一化到百分制
    gpa: float | None = None
    # 成绩来源凭据：关联到已确认的 FinalGrade
    final_grade_ref: str | None = None


class PositionLevel(StrEnum):
    """学生职务层级（PRD 7.2②）。"""

    PRESIDIUM = "presidium"   # 学生会主席团 / 会长
    MINISTER = "minister"     # 部门部长 / 副会长
    MEMBER = "member"         # 干事 / 普通成员
    NONE = "none"             # 无职务


class PositionRecord(_RecordBase):
    """② 学生职务（PRD 6.6②）。"""

    title: str
    level: PositionLevel
    organization: str | None = None


class ActivityRecord(_RecordBase):
    """③ 校园活动（PRD 6.6③）。一条记录 = 一次参与。"""

    activity_name: str
    activity_type: str | None = None
    hours: float | None = None


class AwardLevel(StrEnum):
    """活动奖励级别（PRD 7.2④）。"""

    NATIONAL = "national"
    PROVINCIAL = "provincial"
    SCHOOL = "school"
    COLLEGE = "college"
    NONE = "none"


class AwardRecord(_RecordBase):
    """④ 活动奖励（PRD 6.6④）。"""

    award_name: str
    level: AwardLevel


#: 四维记录的 `kind` ↔ 模型。**这是唯一一份定义**：`edge/store.py` 的
#: 列/JSON 拆分、逐条补录接口、以及读回时的模型组装全部从它推出来。
#:
#: 从**模型类型**反推 `kind`（而不是接受调用方传一个）是刻意的：传进来的话
#: 就多了一条「两者对不上」的路径，比如把 `PositionRecord` 标成 academic，
#: 读的时候 `model_validate` 直接炸，而那条记录从此在列表里凭空消失。
#: 从类型推，这种状态在库里根本表示不出来。
RECORD_MODELS: dict[str, type[Any]] = {
    "academic": AcademicRecord,
    "position": PositionRecord,
    "activity": ActivityRecord,
    "award": AwardRecord,
}
KIND_OF_MODEL: dict[type, str] = {m: k for k, m in RECORD_MODELS.items()}

#: 逐条补录时**每个维度允许填的字段**。路由拿它做校验与错误提示，
#: 于是「多传了一个字段」不会安静地被 pydantic 丢掉。
RECORD_FIELDS: dict[str, tuple[str, ...]] = {
    "academic": ("course_id", "score_100", "gpa", "final_grade_ref"),
    "position": ("title", "level", "organization"),
    "activity": ("activity_name", "activity_type", "hours"),
    "award": ("award_name", "level"),
}


# --------------------------------------------------------------------------
# 评级配置 —— 对应 PRD 7.1 / 7.2，全部可配置
# --------------------------------------------------------------------------


class RatingWeights(BaseModel):
    """四维权重（PRD 7.1 默认值）。"""

    academic: float = 0.50
    position: float = 0.20
    activity: float = 0.15
    award: float = 0.15

    @model_validator(mode="after")
    def _sum_to_one(self) -> "RatingWeights":
        total = self.academic + self.position + self.activity + self.award
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"四项权重之和必须为 1.0，当前为 {total}")
        return self


class RatingConfig(BaseModel):
    """评级引擎配置。

    PRD 7.2 明确写了"示例，可配置"——所以整个赋分规则都做成配置，
    而不是硬编码在算法里。

    ## 关于四维量纲不同（常见误解，先澄清）

    四个维度的原始量纲确实不同：成绩是连续百分制、职务是 4 档、
    活动是次数、奖励是 5 档。**但这不构成问题。**

    加权求和模型的标准做法就是先把每个维度归一化到统一的 0–100 区间，
    再加权。这与 HDI、信用评分等复合指数的构造方式一致，数学上是良定义的。

    ⚠️ 另需澄清一个容易犯的错：**不同维度的原始分都是 0–100，
    不代表它们可以互相比较或等同。** 职务的 100 分和活动的 100 分
    各自只在自己的维度内有效，且权重不同（20% vs 15%），
    对总分的贡献分别是 20 分和 15 分。

    ## 真正需要校方确认的

    不是"量纲能不能相加"，而是**赋分与权重是否合理**——
    例如"干事 = 55 分"依据是什么、活动满分门槛定在几次合适。
    这些是**价值判断与标定问题**，不是数学问题，算法裁定不了。

    引擎通过 `calibration_notes()` 把这类事实陈述出来，供人核对。

    ⚠️ **在权重与赋分被校方确认之前，评级结果不应对外使用。**
    """

    version: str = "prd-v1.0-default"

    weights: RatingWeights = Field(default_factory=RatingWeights)

    # ② 职务赋分（PRD 7.2②）
    position_scores: dict[PositionLevel, float] = Field(
        default_factory=lambda: {
            PositionLevel.PRESIDIUM: 100.0,
            PositionLevel.MINISTER: 80.0,
            PositionLevel.MEMBER: 55.0,
            PositionLevel.NONE: 0.0,
        }
    )

    # ③ 活动：每次参与计分 + 封顶（PRD 7.2③）
    activity_points_per: float = 15.0
    activity_cap: float = 100.0

    # ④ 奖励赋分（PRD 7.2④）
    award_scores: dict[AwardLevel, float] = Field(
        default_factory=lambda: {
            AwardLevel.NATIONAL: 100.0,
            AwardLevel.PROVINCIAL: 80.0,
            AwardLevel.SCHOOL: 60.0,
            AwardLevel.COLLEGE: 40.0,
            AwardLevel.NONE: 0.0,
        }
    )

    # 是否只采用已核验记录。默认 False = 全部计入但标记；
    # 正式对外使用评级时应置 True。
    verified_only: bool = False

    def calibration_notes(self) -> list[str]:
        """输出**标定相关的事实**，供校方在启用评级前核对。

        这里刻意**不判断对错**——赋分与权重是价值判断，算法裁定不了。
        只陈述"这套配置实际会产生什么效果"，让人看得出是否符合本意。

        （本方法曾名为 `validate_config()` 并输出"告警"，但那时它包含了一条
        错误判断：把"职务与活动两个维度都封顶在 100"当成了设计矛盾。
        实际两者权重不同、独立计分，不存在矛盾。改名以反映真实语义。）
        """
        notes: list[str] = []

        if self.activity_points_per > 0:
            saturate_at = self.activity_cap / self.activity_points_per
            notes.append(
                f"活动维度：每次参与 {self.activity_points_per:g} 分，"
                f"第 {saturate_at:g} 次即达封顶 {self.activity_cap:g}，"
                f"此后继续参与不再增加得分。"
            )

        # 各维度对总分的最大贡献 —— 权重换算成绝对分，比百分比直观
        notes.append(
            "各维度对总分的最大贡献："
            f"成绩 {100 * self.weights.academic:g} 分、"
            f"职务 {100 * self.weights.position:g} 分、"
            f"活动 {100 * self.weights.activity:g} 分、"
            f"奖励 {100 * self.weights.award:g} 分。"
        )

        # 职务档位跨度 —— 离散档位最容易在事后引起争议，单列出来
        member = self.position_scores.get(PositionLevel.MEMBER, 0.0)
        none_level = self.position_scores.get(PositionLevel.NONE, 0.0)
        if member > none_level:
            notes.append(
                f"职务维度档位跨度较大：无职务（{none_level:g}）到干事（{member:g}）"
                f"带来 {member * self.weights.position:g} 分的总分差，"
                f"请确认该跨度符合预期。"
            )

        return notes


# --------------------------------------------------------------------------
# 评级结果 —— 「可解释」的载体
# --------------------------------------------------------------------------


class DimensionScore(BaseModel):
    """单个维度的得分分解。★ 可解释性的最小单位。"""

    dimension: str
    raw_score: float = Field(ge=0.0, le=100.0)   # 归一化后的维度分
    weight: float
    contribution: float                          # raw_score * weight
    # 参与计算与未参与计算的记录，都可追溯到具体 record_id
    included_records: list[str] = Field(default_factory=list)
    excluded_records: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class RatingGrade(StrEnum):
    """等级映射（PRD 7.3）。"""

    A_PLUS = "A+"    # ≥90 卓越
    A = "A"          # 80-89 优秀
    B = "B"          # 70-79 良好
    C = "C"          # 60-69 合格
    D = "D"          # <60 待提升


def grade_for(total: float) -> RatingGrade:
    if total >= 90:
        return RatingGrade.A_PLUS
    if total >= 80:
        return RatingGrade.A
    if total >= 70:
        return RatingGrade.B
    if total >= 60:
        return RatingGrade.C
    return RatingGrade.D


class CompositeRating(BaseModel):
    """综合评级结果。

    `breakdown` 是**必填**——构造不出没有分解的评级。
    每一条都能回答"哪一项、加了多少、为什么"（PIPL 第 24 条的可解释义务）。
    """

    student_id: str
    term: Term
    computed_at: datetime
    config_version: str
    total: float = Field(ge=0.0, le=100.0)
    grade: RatingGrade
    breakdown: list[DimensionScore] = Field(min_length=1)
    verified_only: bool
    # 配置的事实陈述，供核对 —— 不是"告警"，不含对错判断
    calibration_notes: list[str] = Field(default_factory=list)

    # 「可申诉」——申诉期间结果不应对外使用
    disputed: bool = False
    appeal_id: str | None = None

    def explain(self) -> str:
        """给人看的分解说明。学生申诉时可以直接展示这个。"""
        lines = [
            f"综合评级 {self.grade.value}（{self.total:.2f} 分）"
            f"｜配置版本 {self.config_version}",
            f"学期：{self.term.label()}",
            "",
        ]
        for d in self.breakdown:
            lines.append(
                f"  {d.dimension:<8} {d.raw_score:>6.2f} × {d.weight:.0%}"
                f" = {d.contribution:>5.2f} 分"
                f"（计入 {len(d.included_records)} 条，"
                f"排除 {len(d.excluded_records)} 条）"
            )
            for n in d.notes:
                lines.append(f"      · {n}")
        if self.calibration_notes:
            lines.append("")
            lines.append("  标定核对事项：")
            for note in self.calibration_notes:
                lines.append(f"      · {note}")
        if self.disputed:
            lines.append("")
            lines.append(f"  ⚠️ 该结果处于申诉中（{self.appeal_id}），不应对外使用。")
        return "\n".join(lines)


class StudentRating(BaseModel):
    """一个学生的评级结果，**带「有没有样本」这一层信息**。

    ★★ 为什么不能直接用 `CompositeRating`：

    `compute_rating()` 对一个**没有任何记录**的学生会返回
    `total=0.0, grade=D`（见它在四个维度里的 `else 0.0` 分支）。
    那是个**假数字**——它把「没数据」显示成「考了 0 分」，而 D 等是要
    影响评优的。同一个道理：`record_count > 0` 但一条都没被计入
    （全是未核验记录，或 `verified_only=True` 时）**同样是「无样本」**。

    这与 `contracts/lesson.py` 的 `EditStats` 是同一条纪律：
    **分母为 0 时给 `None`，绝不给 `0.0`**；`0.0` 只允许表示
    「真的有样本、而且真的是零」。

    所以这层包装不是装饰：`rating is None` 时，界面必须显示
    「暂无记录——无法评级」，而不是 0 分、也不是 D 等。
    """

    student_id: str
    name: str
    class_name: str | None = None
    term: Term
    #: 该学期该生的全部记录条数（不论是否计入）
    record_count: int = 0
    #: 其中真正参与计算的条数。为 0 ⇒ `rating` 必为 None
    counted_count: int = 0
    #: ★ None = **没有样本**，不是 0 分
    rating: CompositeRating | None = None
    #: `rating is None` 时说明为什么没有样本（给老师看的一句话）
    reason: str | None = None

    @model_validator(mode="after")
    def _no_sample_must_not_look_like_a_score(self) -> "StudentRating":
        """把「无样本 ≠ 0 分」钉在类型上，而不是靠调用方自觉。

        ★ 这条校验是**故意**做成硬约束的：任何一条走到「有 rating 却
        一条记录都没计入」的路径，都在这里当场炸掉，而不是安静地给
        学校报一个 0 分出去。
        """
        if self.counted_count == 0 and self.rating is not None:
            raise ValueError(
                "没有任何记录被计入时不许给出评级——那等于把「无样本」"
                "显示成 0 分"
            )
        if self.counted_count > 0 and self.rating is None:
            raise ValueError(
                f"有 {self.counted_count} 条记录被计入，却给了 None——"
                "那会把「有样本」显示成「没数据」"
            )
        if self.rating is None and not self.reason:
            raise ValueError("没有样本时必须写清原因，否则界面只能显示空白")
        return self


class ConfigVersion(BaseModel):
    """评级配置的一个历史版本。

    ★ 配置**不可变**：改权重或赋分是**新增一版**，旧版一个字节不动。
    这是「配置改版之后历史评级仍可回溯」的全部答案——重算要得到与当初
    一致的结果，光记下 `config_version` 不够，**那一版本身必须还在**。
    """

    version: str
    created_at: datetime
    created_by: str | None = None
    note: str | None = None
    is_active: bool = False


class AppealState(StrEnum):
    OPEN = "open"
    UNDER_REVIEW = "under_review"
    UPHELD = "upheld"        # 维持原评级
    ADJUSTED = "adjusted"    # 调整
    REJECTED = "rejected"    # 申诉不成立


#: 正在冻结评级的申诉状态。
#:
#: ★★ 这是一处**跨层共享的判据**，所以它必须只有一份定义。
#:   路由层、`edge/store.py` 的部分索引、以及 `RatingAppeal.freezes()`
#:   都要用同一个集合。三处各写一遍 `('open','under_review')` 的话，
#:   迟早有一处会漏掉新加的状态，而症状是**一份正在被申诉的结果
#:   被当成有效数据报了出去**——那正是这款软件最不能出的事。
FREEZING_APPEAL_STATES: tuple[AppealState, ...] = (
    AppealState.OPEN,
    AppealState.UNDER_REVIEW,
)


def freezes_rating(state: AppealState) -> bool:
    """这个申诉状态是否冻结评级。见 `FREEZING_APPEAL_STATES`。"""
    return state in FREEZING_APPEAL_STATES


class RatingAppeal(BaseModel):
    """评级申诉（PIPL 第 24 条「可拒绝 / 可申诉」的载体）。

    申诉期间 `CompositeRating.disputed=True`，结果冻结。

    ## 这一版只做**教师侧代录**

    学生提异议 → 找老师/辅导员 → 老师在这个界面上代录一条申诉。
    所以有 `filed_by`（代录人）而没有「学生提交入口」。
    「可发起 / 可冻结 / 可回溯」三项验收都要拿得到分，这是其中一种实现。

    ## ★★ `disputed_rating` 是一份**冻结快照**，不是当前值

    申诉是**法律事件**，要回答的是「学生提出异议那一刻，数字是多少」；
    而读接口的重算是「现在是多少」。申诉期间老师又核验了一条记录，
    重算就会变——**学生被冻结时看到的那个数字就再也找不回来了**。

    所以发起申诉时把当时的 `CompositeRating` 整份存下来，一个字节不改。
    它与教案的「两版留痕」是同一个模式：留一份不可变的历史版本来对照，
    但**永远不把它当当前值对外**——详情页里两者并排显示。
    """

    appeal_id: str
    student_id: str
    #: ★ 必须有学期：评级是**按学期**算的，不知道是哪个学期就说不清
    #:   冻结的是哪一份结果。原来没这个字段，是设计上的一个洞。
    term: Term
    #: 代录这条申诉的老师/辅导员。教师侧代录的留痕。
    filed_by: str | None = None
    rating_config_version: str
    filed_at: datetime
    reason: str
    disputed_dimensions: list[str] = Field(default_factory=list)
    state: AppealState = AppealState.OPEN
    #: 发起那一刻的评级快照。见类文档。
    disputed_rating: CompositeRating | None = None
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None

    def freezes(self) -> bool:
        """这条申诉是否正在冻结该生的评级。判据只此一处，见 `freezes_rating`。"""
        return freezes_rating(self.state)


# --------------------------------------------------------------------------
# 评级计算
# --------------------------------------------------------------------------


def compute_rating(
    *,
    student_id: str,
    term: Term,
    computed_at: datetime,
    config: RatingConfig,
    academic: list[AcademicRecord] | None = None,
    positions: list[PositionRecord] | None = None,
    activities: list[ActivityRecord] | None = None,
    awards: list[AwardRecord] | None = None,
) -> CompositeRating:
    """按配置计算综合评级，并产出可解释的分解。

    每个维度取"该维度内最强的一条"而非求和——
    这是 PRD 7.2 的语义（职务取最高职务、奖励取最高奖项），
    活动维度按次数累计后封顶。
    """
    vo = config.verified_only
    academic = academic or []
    positions = positions or []
    activities = activities or []
    awards = awards or []

    breakdown: list[DimensionScore] = []

    # ① 学科成绩：取均分
    inc = [r.record_id for r in academic if r.counted(vo)]
    exc = [r.record_id for r in academic if not r.counted(vo)]
    scored = [r for r in academic if r.counted(vo)]
    s_academic = sum(r.score_100 for r in scored) / len(scored) if scored else 0.0
    breakdown.append(
        DimensionScore(
            dimension="学科成绩",
            raw_score=min(s_academic, 100.0),
            weight=config.weights.academic,
            contribution=min(s_academic, 100.0) * config.weights.academic,
            included_records=inc,
            excluded_records=exc,
            notes=[f"基于 {len(scored)} 门课程均分"] if scored else ["无已确认成绩记录"],
        )
    )

    # ② 学生职务：取最高档
    inc = [r.record_id for r in positions if r.counted(vo)]
    exc = [r.record_id for r in positions if not r.counted(vo)]
    scored = [r for r in positions if r.counted(vo)]
    if scored:
        best = max(scored, key=lambda r: config.position_scores.get(r.level, 0.0))
        s_position = config.position_scores.get(best.level, 0.0)
        pnote = [f"取最高职务：{best.title}（{best.level.value}）"]
    else:
        s_position = 0.0
        pnote = ["无已核验职务记录"]
    breakdown.append(
        DimensionScore(
            dimension="学生职务",
            raw_score=min(s_position, 100.0),
            weight=config.weights.position,
            contribution=min(s_position, 100.0) * config.weights.position,
            included_records=inc,
            excluded_records=exc,
            notes=pnote,
        )
    )

    # ③ 校园活动：次数累计后封顶
    inc = [r.record_id for r in activities if r.counted(vo)]
    exc = [r.record_id for r in activities if not r.counted(vo)]
    n_act = len(inc)
    s_activity = min(n_act * config.activity_points_per, config.activity_cap)
    anote = [
        f"{n_act} 次有效参与 × {config.activity_points_per} 分"
        f" = {n_act * config.activity_points_per:.0f}，封顶 {config.activity_cap:.0f}"
    ]
    if n_act * config.activity_points_per > config.activity_cap:
        anote.append("已达封顶——继续参与不再增加得分")
    breakdown.append(
        DimensionScore(
            dimension="校园活动",
            raw_score=min(s_activity, 100.0),
            weight=config.weights.activity,
            contribution=min(s_activity, 100.0) * config.weights.activity,
            included_records=inc,
            excluded_records=exc,
            notes=anote,
        )
    )

    # ④ 活动奖励：取最高级别
    inc = [r.record_id for r in awards if r.counted(vo)]
    exc = [r.record_id for r in awards if not r.counted(vo)]
    scored = [r for r in awards if r.counted(vo)]
    if scored:
        best = max(scored, key=lambda r: config.award_scores.get(r.level, 0.0))
        s_award = config.award_scores.get(best.level, 0.0)
        aw_note = [f"取最高奖项：{best.award_name}（{best.level.value}）"]
    else:
        s_award = 0.0
        aw_note = ["无已核验奖励记录"]
    breakdown.append(
        DimensionScore(
            dimension="活动奖励",
            raw_score=min(s_award, 100.0),
            weight=config.weights.award,
            contribution=min(s_award, 100.0) * config.weights.award,
            included_records=inc,
            excluded_records=exc,
            notes=aw_note,
        )
    )

    total = round(sum(d.contribution for d in breakdown), 2)
    return CompositeRating(
        student_id=student_id,
        term=term,
        computed_at=computed_at,
        config_version=config.version,
        total=total,
        grade=grade_for(total),
        breakdown=breakdown,
        verified_only=vo,
        calibration_notes=config.calibration_notes(),
    )


# --------------------------------------------------------------------------
# 批量导入 —— 名册与成绩
#
# ★ 只做两类：**名册**（学号 + 姓名）与**成绩**（学号 + 姓名 + 分数）。
#   职务 / 活动 / 奖励**刻意不做导入**：它们没有自然键，重导会重复计分
#   （一次活动会被数两次）。那三维只做逐条录入。
# --------------------------------------------------------------------------

#: 能导入的扩展名。★ `.xls`（97-2003 的老二进制格式）**明确不支持**——
#: 它不是 zip，是 OLE 复合文档，解析它要另写一套几百行的东西，
#: 而老师手上任何一台机器都能「另存为 .xlsx」。所以给一条指名道姓的提示。
#:
#: ★★ **定义在这里，因为两边都要用**：`edge/tabular.py` 拿它挡文件，
#: 而路由层要在**收文件之前**就挡一次（先收完 20MB 再回 400 等于白写一遍磁盘）。
#: 各写一份的话症状是**静默的**：某天 `tabular` 放行了一种新格式，
#: 而路由层还在按旧白名单拒——文件根本进不来，且报的是「格式不支持」。
IMPORT_SUFFIXES: frozenset[str] = frozenset({".csv", ".xlsx", ".xlsm"})

#: 被拒时给老师的那句话。`.xls` 与「别的什么格式」共用。
IMPORT_SUFFIX_HINT = "请用 Excel 或 WPS 打开后「另存为」.xlsx 或 .csv 再上传。"

#: 单文件上限。教务系统导出的整班成绩表远小于这个数；
#: 拦在这里是为了别让一个 200MB 的文件把 8GB 的盒子拖垮。
MAX_IMPORT_BYTES = 20 * 1024 * 1024

#: 单批行数上限。整校的名册不该从这条路进来。
MAX_IMPORT_ROWS = 5000


class ImportKind(StrEnum):
    ROSTER = "roster"    # 学生名册：学号 + 姓名
    SCORES = "scores"    # 成绩表：学号 + 姓名 + 分数（课程与学期在界面上选）


class ImportState(StrEnum):
    STAGED = "staged"          # 已解析，等老师确认列名
    REVIEWING = "reviewing"    # 老师在逐行处置
    CONFIRMED = "confirmed"    # 已入库，记录已核验
    DISCARDED = "discarded"    # 丢弃


class MatchState(StrEnum):
    """一行与已有名册的匹配结局。

    ★ 四种结局里**只有 `MATCHED` 会自动落库**（且落成 UNVERIFIED，等
    整批确认时才刷成 VERIFIED）。其余三种都必须老师逐行处置——
    这就是「绝不静默接受」的执行机制。
    """

    MATCHED = "matched"                # 学号命中 + 姓名一致
    NAME_MISMATCH = "name_mismatch"    # ★ 学号命中但姓名不一致——绝不自动接受
    UNMATCHED = "unmatched"            # 学号不在名册里
    DUPLICATE = "duplicate"            # 该键已有记录


class Resolution(StrEnum):
    """老师对一行的处置。任何一行是 `PENDING` 时，整批不许确认。"""

    PENDING = "pending"
    ACCEPT = "accept"    # 以学号为准（可能只是名字打错）
    IGNORE = "ignore"    # 跳过这一行
    CREATE = "create"    # 当新学生建档
    REMAP = "remap"      # 改指到另一名学生（可能学号打错）


class ImportBatch(BaseModel):
    """一次名册/成绩导入的批次——**「老师确认整批置 VERIFIED」的锚点**。

    ★ 为什么必须有「批次」这个概念：`_RecordBase.verification` 默认是
    `UNVERIFIED`，而 `RatingConfig.verified_only` 打开时未核验记录
    **不计分**。如果导入默认落在 UNVERIFIED、又没有整批确认这一步，
    老师辛辛苦苦导完一个班、评级还是 0——那是**静默失败**。
    批次把「谁在什么时候确认了哪份文件」留成一条可查的记录
    （`confirmed_by` / `confirmed_at`），顺带满足「可核验」那条义务。
    """

    import_id: str
    kind: ImportKind
    filename: str
    state: ImportState = ImportState.STAGED
    #: 只有成绩批次有：这份成绩属于哪门课
    course_id: str | None = None
    #: 只有成绩批次有
    term: Term | None = None
    #: 这批记录的 `source`。老师录的就是 `teacher`；教务导出的可标 `registrar`
    default_source: RecordSource = RecordSource.TEACHER
    total_rows: int = 0
    #: 文件表头的原文，给列名映射界面用
    detected_columns: list[str] = Field(default_factory=list)
    #: 老师确认过的列名映射 {表头原文: 语义字段}
    column_map: dict[str, str] = Field(default_factory=dict)
    created_by: str | None = None
    created_at: datetime
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None
    note: str | None = None


class ImportRow(BaseModel):
    """批次里的一行，以及它与名册的匹配结局。

    ★ 这张表是**老师的复核台面**，也是「绝不静默接受」的载体：
    `MATCHED` 之外的行**只活在这里**，确认之前绝不进 `student_records`。
    这一点很关键——因为 `verified_only` 的默认值是 `False`，未解析的
    同名行一旦落了库，就会在**默认配置下被计入**。
    """

    row_id: str
    import_id: str
    #: 原文件里的行号（含表头偏移）——报错要指得到具体哪一行
    row_number: int
    #: 文件里原样的值（归一化之前）
    raw_student_id: str | None = None
    raw_name: str | None = None
    #: 归一化之后的值——**匹配用的是这两个**
    norm_student_id: str | None = None
    norm_name: str | None = None
    #: ★ 归一化**改变了**值。这类行即使匹配上了也要留痕，老师要看得见
    normalized: bool = False
    match_state: MatchState
    #: 学号命中的那名学生
    matched_student_id: str | None = None
    #: 名册外、但姓名唯一命中时的**建议**——★ 建议不是采纳，仍要老师点头
    suggested_student_id: str | None = None
    resolution: Resolution = Resolution.PENDING
    #: 只有成绩行有
    score: float | None = None
    #: ★ 只有名册行有：文件里那一列「班级」。
    #:   `None` 表示这份名册没写班级（或没有这一列）——确认时**保持原样**，
    #:   不会把已有学生的班级抹成空（空串和 `None` 是两回事，见 `store.py` 确认段）。
    class_name: str | None = None
    #: 已落成的记录 id；没落成就是 None
    record_id: str | None = None
    #: 给老师看的一句话（姓名不符时含两端的差异）
    message: str | None = None


class RowDecision(BaseModel):
    """老师对一行给出的处置。"""

    row_id: str
    resolution: Resolution
    #: 只有 `REMAP` 用得上
    student_id: str | None = None


class ImportCounts(BaseModel):
    """批次的复核进度。★ `pending` 不为 0 时不许确认整批。"""

    matched: int = 0
    name_mismatch: int = 0
    unmatched: int = 0
    duplicate: int = 0
    #: `resolution` 还是 PENDING 的行数——这就是「还没处置」的唯一定义
    pending: int = 0
    total: int = 0

    @classmethod
    def from_rows(cls, rows: list[ImportRow]) -> "ImportCounts":
        counts = cls(total=len(rows))
        for r in rows:
            if r.match_state is MatchState.MATCHED:
                counts.matched += 1
            elif r.match_state is MatchState.NAME_MISMATCH:
                counts.name_mismatch += 1
            elif r.match_state is MatchState.UNMATCHED:
                counts.unmatched += 1
            elif r.match_state is MatchState.DUPLICATE:
                counts.duplicate += 1
            if r.resolution is Resolution.PENDING:
                counts.pending += 1
        return counts


# --------------------------------------------------------------------------
# 领域异常 —— 由 `edge/rating.py` 抛，由 `web/backend/rating.py` 翻成 409
#
# ⚠️ 异常消息里**刻意不带姓名与学号**：这些消息会进 traceback，
#    而 traceback 进 journalctl 就等于把学生个人信息写进日志。
#    需要定位时带 id 的有 `student_id` 属性，路由自己取。
# --------------------------------------------------------------------------


class ImportMappingError(Exception):
    """文件里的表头对不上——找不到必需的列。

    ★ **消息里只有列名，没有单元格内容**。表头不是个人信息，可以进日志；
    这一行**下面的东西**才是，一个字都不许带出来。

    为什么整批拒绝而不是「少一列就当空」：少一列的症状是导进去的每一行
    都缺同一个字段，而文件看起来完全正常、没有一行报错。
    """

    def __init__(self, missing: list[str], columns: list[str]) -> None:
        self.missing = list(missing)
        self.columns = list(columns)
        super().__init__(
            f"文件里找不到这几列：{'、'.join(missing)}"
            f"（读到的表头是：{'、'.join(columns[:8])}"
            f"{'…' if len(columns) > 8 else ''}）。"
            "请把表头改成「学号 / 姓名 / 成绩」，或在导入界面上手工指定。"
        )


class ImportRowError(Exception):
    """某一行的某个格子不能用——**指名道姓地报出来**。

    ★ 只带行号与列名，**绝不带格子里的内容**：那可能是学号或姓名，
    而这条消息会经 `_fail` 的 hint 一路回到浏览器、也会进 journalctl。
    """

    def __init__(self, row_number: int, column: str, why: str) -> None:
        self.row_number = row_number
        self.column = column
        self.why = why
        super().__init__(f"第 {row_number} 行的「{column}」列{why}")


class ImportUnresolved(Exception):
    """批次里还有没处置的行，不许确认。

    ★ 这是「绝不静默接受」的最后一道闸门：只要有一行没被老师明确处置，
    **整批一行都不写**。
    """

    def __init__(self, counts: ImportCounts) -> None:
        self.counts = counts
        super().__init__(
            f"还有 {counts.pending} 行没有处置"
            f"（姓名不符 {counts.name_mismatch}、名册外 {counts.unmatched}、"
            f"重复 {counts.duplicate}）"
        )


class StudentHasRecords(Exception):
    """学生名下还有记录，不许删除。"""

    def __init__(self, student_id: str, count: int) -> None:
        self.student_id = student_id
        self.count = count
        super().__init__(f"该学生名下还有 {count} 条记录，先删记录再删学生")


class RatingDisputed(Exception):
    """该生该学期正在申诉中，冻结期间不许改记录。

    ★ 不设这道闸门的话，申诉期间删一条记录会让「重算结果」与
    `RatingAppeal` 里的冻结快照分叉——那张快照就再也对不上了。
    """

    def __init__(self, student_id: str, appeal_id: str) -> None:
        self.student_id = student_id
        self.appeal_id = appeal_id
        super().__init__(f"该生正在申诉中（{appeal_id}），先裁决申诉再改记录")
