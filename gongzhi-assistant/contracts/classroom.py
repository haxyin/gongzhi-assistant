"""模块二：课中互动问答的契约。对应 PRD 6.2。

> ⚠️ **本模块在 2026-09-23 被重写。**
> 原设计是「课中学生行为分析」（摄像头 + Flanders 互动分析，见文件末尾停用区）。
> PRD V1.0 把它整个换成了「**飞书课堂互动问答**」：
> 教师推送问题 → 学生在飞书作答 → 机器人即时答疑 → 实时看板。
> 决策依据见 `决策记录-PRD对齐.md`。

本文件承载两条约束：

**① 采集与存储要真做（保留自旧设计）**
`MediaAsset` / `LectureSession` 现在就落地。PRD 6.3 的「基于课堂音视频自动命题」
直接消费它们，届时不用迁移历史数据。

**② ★ 新的减速带：课堂作答数据默认不进评级**

旧设计的减速带是 `Actor` 枚举（学生侧没有个体），已被 PRD 6.2 推翻——
PRD 明确要求"记录每位学生的作答内容"。

但原来的风险没有消失，只是转移了位置：

    旧风险：偷偷给学生打分
    新风险：**学生作答数据无约束地流进综合评级**

所以减速带改装在数据流上：`QuizSession.feeds_rating` **默认为 False**。
课堂作答想参与学生评级，必须显式打开这个开关，而不是靠默认行为悄悄流过去。

第三处约束（与模块三共用）：

    ⚠️ 课堂音视频是敏感数据，`MediaAsset.uri` 恒为盒子本地路径，不上云。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ._compat import StrEnum
from .common import CourseRef


# --------------------------------------------------------------------------
# 采集层 —— 保留自旧设计，PRD 6.3 命题链路要用
# --------------------------------------------------------------------------


class MediaAsset(BaseModel):
    """采集资源引用。★ 本期就要实现采集与存储。

    uri 恒为盒子本地路径——课堂音视频是敏感数据，不上云。
    """

    asset_id: str
    session_id: str
    kind: Literal["audio", "video", "screen"]
    uri: str
    started_at: datetime
    duration_s: float
    channels: int | None = None
    sample_rate: int | None = None


class KnowledgePoint(BaseModel):
    """知识点。★ 带时间片段——这是 PRD 6.3「题干可回溯」的前提。

    验收要求「题干可回溯到具体知识点 / 时间片段」，所以时间戳是必填的，
    不是可选装饰。
    """

    kp_id: str
    session_id: str
    title: str
    summary: str | None = None
    t_start: float                       # 相对课时开始的秒数
    t_end: float
    # 对齐到知识库的哪个条目（PRD 6.3 的「与知识库对齐」环节）
    source_doc_id: str | None = None
    source_locator: str | None = None    # 页码 / 章节
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class LectureSession(BaseModel):
    """一次授课。课中互动的容器，也是课后音视频命题的输入。

    原名为 `ClassroomSessionInput`（行为分析的输入）。PRD 之后它的角色变了——
    课中用来挂互动问答，课后用来喂 ASR 命题。
    """

    session_id: str
    course: CourseRef
    slot_id: str | None = None          # 关联课表条目
    started_at: datetime
    duration_s: float
    assets: list[MediaAsset] = Field(default_factory=list)
    # 本次课覆盖的知识点（PRD 6.3 命题的依据，由 ASR 链路回填）
    knowledge_points: list[KnowledgePoint] = Field(default_factory=list)


# --------------------------------------------------------------------------
# 课中互动问答 —— 对应 PRD 6.2
# --------------------------------------------------------------------------


class QuizQuestion(BaseModel):
    """课堂提问里的一道题。

    来源可以是教案 / 知识库抽取，也可以是教师自定义（PRD 6.2 教师动作）。
    """

    question_id: str
    stem: str
    # 客观题走规则判分，主观题需要人工或 LLM 判定
    kind: Literal["single_choice", "multi_choice", "true_false", "short_answer"]
    options: list[str] = Field(default_factory=list)
    answer_key: str | None = None        # 客观题的标准答案
    # 出自哪个知识点 —— 便于看板聚合"薄弱知识点"
    kp_id: str | None = None
    source_doc_id: str | None = None     # 若从知识库抽取
    time_limit_s: int | None = None      # 限时（PRD 9 章支持限时）


class QuizSession(BaseModel):
    """一次课堂问答。教师一键发起，推送给全班。"""

    quiz_id: str
    session_id: str
    course: CourseRef
    started_at: datetime
    closed_at: datetime | None = None
    questions: list[QuizQuestion] = Field(default_factory=list)
    launched_by: str | None = None       # 教师 id

    # ★ 新的减速带
    feeds_rating: bool = False
    """本次课堂作答是否允许进入学生综合评级。

    **默认 False。** 想让它参与评级必须显式打开。

    理由：课堂作答是"课堂表现"性质的即时数据，与课程成绩是两回事。
    PRD 6.2 要求记录它们，但**记录 ≠ 可用于评优**。
    默认关掉，是为了让"作答数据流进评级"成为一个需要被看见的决定，
    而不是一个默认发生的副作用。
    """


class StudentResponse(BaseModel):
    """单个学生对单道题的作答。对应 PRD 6.2「过程记录」。

    PRD 要求记录：作答内容、正确率、响应时长、参与次数。

    ⚠️ 这是**个体学生数据**。旧设计的 `Actor` 枚举曾刻意排除个体学生，
    PRD 6.2 推翻了这个约束。相关风险与新的约束位置见文件头。
    """

    response_id: str
    quiz_id: str
    question_id: str
    student_id: str
    answered_at: datetime
    response_s: float                    # 响应时长（秒）
    raw_answer: str
    is_correct: bool | None = None       # 客观题由规则判定；主观题为 None
    # 主观题的 AI 判定只作参考，与批改模块同样的规矩：不直接入库
    ai_hint: str | None = None


class KnowledgePointStat(BaseModel):
    """按知识点聚合的答题统计。看板用它提示薄弱知识点。"""

    kp_id: str
    kp_title: str
    question_count: int
    response_count: int
    correct_rate: float | None = None    # 只有客观题有值
    avg_response_s: float | None = None


class StudentParticipation(BaseModel):
    """单个学生的课堂参与度汇总。对应 PRD 6.2 的「参与次数」。"""

    student_id: str
    answered_count: int
    correct_count: int
    correct_rate: float | None = None
    avg_response_s: float | None = None


class LiveDashboard(BaseModel):
    """教师端实时看板（PRD 6.2）。

    教师用它当场判断"哪里没讲明白"。应短周期轮询，不走完整 RAG 链路。
    """

    quiz_id: str
    generated_at: datetime
    total_students: int
    responded_students: int
    by_knowledge_point: list[KnowledgePointStat] = Field(default_factory=list)
    by_student: list[StudentParticipation] = Field(default_factory=list)
    # 无人答对 / 正确率最低的知识点，直接提示教师
    weak_knowledge_points: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# 飞书私聊作答 —— 2026-10-12 新增
# --------------------------------------------------------------------------
#
# ★ **与上面那段的区别只在"入口"，不在"数据"。**
#
# 上面那段是 PRD 6.2 的原设计：老师推卡片到**群**里，学生**在群里**作答。
# 这一段的形态是「**学生主动私聊机器人**」——因为实测确认
# **机器人不能主动私聊**（2026-10-12，见 `工智助手-盒子实测` §10），
# 所以"推题"这个动作只能由学生发起。
#
# 两段**共用** `QuizQuestion` / `StudentResponse` / `LiveDashboard`，
# 所以这里不重复定义它们，只补私聊形态特有的那几个。
# 形态与取舍见 `实施计划-M2-课堂私聊作答.md` §3.5。


class BindingRole(StrEnum):
    """飞书身份绑定的角色。

    ★ 老师和学生**共用一张表**：两者的形状完全一样（`open_id` ↔ 一个内部 id），
    分两张表就等于把绑定逻辑抄两遍，将来改一处漏一处。
    """

    TEACHER = "teacher"
    STUDENT = "student"


class BindingState(StrEnum):
    """绑定状态。

    ★ **学生自报的学号一律先落 `PENDING`，老师确认后才 `CONFIRMED`。**
    这是照评级模块那条既有纪律——**「建议挂到谁」从不自动采纳**。
    理由一样：学生可能报错学号，也可能是别人替他报的，
    而这两种错**都会把分数记到别人头上**。
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    REVOKED = "revoked"


class FeishuBinding(BaseModel):
    """一条飞书身份绑定。

    ⚠️ `open_id` 是**应用级 + 租户内**的（飞书官方口径）：换一所学校 = 换一个应用
    = **映射全部重建**。这是部署时每校都要做一次的事，不是缺陷。
    """

    open_id: str
    role: BindingRole
    subject_id: str
    """绑到谁。`role=student` 时是 `students.student_id`；`teacher` 时是教师内部 id。"""
    subject_name: str | None = None
    """飞书给的显示名（如「尹」）。**只用于显示，不用于匹配。**"""
    state: BindingState = BindingState.PENDING
    bound_at: datetime
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None
    """确认这条绑定的老师的 `open_id`。老师自绑时为 None。"""
    note: str | None = None


class StudentQuestion(BaseModel):
    """★ **给学生看的那道题 —— 结构上没有答案字段。**

    为什么不直接复用 `QuizQuestion`（它带 `answer_key`）：
    那样"给学生的那份"就是 `QuizQuestion` 的一个副本，**答案就在同一个对象里**，
    哪天某条路径忘了清空，答案就发出去了——而且**不会报错**，只是学生提前知道答案。

    这里让 `answer_key` **在类型上根本不存在**，
    ⟹ 泄漏不是"记得别发"，而是**发不出来**。
    和 `LessonPlan._require_citations`、`QAAnswer` 的两道闸门是同一个思路：
    **接地不靠实现自觉。**

    ⚠️ 构造只走 `from_quiz_question()`——那是唯一知道怎么从完整题目取字段的地方，
    而它**没有取 `answer_key`**。
    """

    question_id: str
    stem: str
    kind: Literal["single_choice", "multi_choice", "true_false", "short_answer"]
    options: list[str] = Field(default_factory=list)
    time_limit_s: int | None = None

    @classmethod
    def from_quiz_question(cls, question: QuizQuestion) -> "StudentQuestion":
        """从完整题目构造"给学生看的那一份"。"""
        return cls(
            question_id=question.question_id,
            stem=question.stem,
            kind=question.kind,
            options=list(question.options),
            time_limit_s=question.time_limit_s,
        )


class ActiveQuiz(BaseModel):
    """**当前活跃的那一道题**（每个班级同时最多一道）。

    ★ 「一次一道」由 `quiz_sessions` 上的**部分唯一索引**在库里保证，
    不是应用层"先查再写"——那是 TOCTOU，两人同时出题会双双成功。
    用户 2026-10-12 拍板，见 `实施计划-M2-课堂私聊作答.md` §7 规则 3。

    ⚠️ `question` 是 `StudentQuestion`（**不含答案**）。老师要看答案走另一条路。
    """

    quiz_id: str
    class_name: str
    """★ 按**班级**而不是课程：一个班可能有多位老师上不同的课。"""
    course_id: str | None = None
    question: StudentQuestion
    launched_by: str
    """出题老师的 `open_id`。★ 有了它才追得到"谁给这个班出的题"。"""
    started_at: datetime
    closed_at: datetime | None = None
    """非 `None` = **已关闭**。

    ★ 工作台靠它区分「还开着的题」和「历史题」——一个班同时最多一道
    活跃题，但**不同班可以各有一道**。少了这个字段，页面就分不出
    "另一道还开着"和"那是上节课的"，而两者对老师的意义完全不同。
    """


class QuizAnswer(BaseModel):
    """**一条作答** —— 私聊形态自己的作答记录。

    ★ **为什么不复用 `StudentResponse`**：那个是 PRD 6.2 群内作答的形状——
    `student_id` 必填、带 `response_s`（响应时长）、键是 `quiz_id`。
    而私聊这条路上：
      - 学生**可能在绑定之前**就答了，所以 `student_id` 必须可空；
      - 没有"题目下发时刻"可算响应时长（学生是**自己**发起的）；
      - 幂等键是飞书的 `message_id`。
    硬套过去只有两条路：把 `student_id` 改成可空（**破坏已有契约**），
    或者丢掉未归属的作答（**学生答了等于没答**）。两条都不行。

    ⟹ 所以它自己一个类型，**一张表一个诚实的形状**。

    ⚠️ `student_id is None` = **还没归属**。这种作答**要留着**
    （不然他白答了），但**不判对错、不计入统计** ——
    不知道是谁，就别给他判分。
    """

    answer_id: str
    session_id: str
    question_id: str
    open_id: str
    student_id: str | None = None
    """`None` = 还没绑到学生。等绑定被老师确认后回填（见 `Store.adopt_answers`）。"""
    raw_answer: str
    normalized: str | None = None
    is_correct: bool | None = None
    """★ 三态：`None`=未判 / `False`=答错 / `True`=答对。
    「未判」与「答错」混不得——混了就是**班里凭空多一个答错的人**。"""
    answered_at: datetime
    message_id: str
    """飞书消息 id。★ **幂等键**——事件是「至少一次」，同一条会重推；
    飞书官方明确说**不要用 `event_id`**。"""

    @property
    def is_attributed(self) -> bool:
        """归到具体学生了吗。**没归属的不许进统计。**"""
        return self.student_id is not None


class QuizAnswerView(BaseModel):
    """给老师看的**一条作答**（逐人明细）。

    ## ★★ 为什么它只走工作台、不走飞书

    这里有**姓名 + 他对错的答案** = **个体学生数据**。
    老师能在飞书里问「答题情况怎么样」，机器人回的是**聚合数字**
    （名册 N 人、已参与 M 人）—— 那条链经过**厂商云 LLM**。

    ⟹ 逐人明细**只能**在这个页面上看。这不是"UI 锦上添花"，
       是「个体数据不出盒」那条红线的落点。

    ⚠️ `student_name` 可空：未归属的作答没有学生，只有 `open_id`。
    但本类型**只用于老师看**，所以这里出现姓名是**对的**——
    和 `PendingAnswer`（会回给模型）是完全不同的两条出口。
    """

    student_id: str | None = None
    student_name: str | None = None
    open_id: str
    raw_answer: str
    normalized: str | None = None
    is_correct: bool | None = None
    """★ 三态：`None` = **没判**（归不了 / 身份没确认），不是答错。"""
    answered_at: datetime


class AnswerOutcome(BaseModel):
    """一次作答的判定结果。

    ⚠️ **只说对错，绝不含正确答案。** 想给"正确答案"也留个位置的话，
    它迟早会被拼进发给学生的那条消息里。
    """

    accepted: bool
    """False = 收下了但没判（未绑定 / 没看懂 / 已答过）。"""
    is_correct: bool | None = None
    """`None` = **未判**。与 `False`（判了，答错）是两回事，不能混。"""
    normalized: str | None = None
    """归一后的答案。留痕用——学生说「选 A」和「A」应当归一成同一个。"""
    reason: str | None = None
    """给学生的一句人话（"你已答过"这类）。"""


# ── 领域异常：路由层按它翻状态码 ──────────────────────────────────


class NoActiveQuiz(Exception):
    """当前班级没有活跃题目。

    学生私聊但老师还没出题（或已关闭）时抛它——**这不是错误，是正常状态**，
    路由翻 404 并回一句"现在没有题目"。
    """


class NotBound(Exception):
    """这个 `open_id` 还没绑定到任何学生。

    ★ 也是**正常状态**，不是错误。而且它是**转述出错的兜底**：
    模型把 `open_id` 抄错一位时，结果必然落到这里（随手错一位不可能撞上
    另一个真实 `open_id`），于是流程退化成"请先绑定"——
    **张冠李戴在概率上不成立。**
    """


class AnswerNotUnderstood(Exception):
    """答案归一不了（比如多选题回了一串看不懂的东西）。

    抛它而不是猜一个答案：**猜错等于替学生答错**。
    """


# --------------------------------------------------------------------------
# 停用区：旧设计已归档到 `_legacy_behavior.py`
# --------------------------------------------------------------------------
#
# 「课中学生行为分析」的契约（`EventKind` / `Actor` / `FlandersMatrix` /
# `ClassroomEvent` / `ClassroomMetrics` / `ClassroomSessionReport`）
# 已整体移入 `contracts/_legacy_behavior.py`，**不再从本包导出**。
#
# 为什么保留而不删除：本目录不在 git 版本控制下，删掉就没了；
# 且「评教师」在教学督导场景仍有学术价值，未来可能复用。
#
# ⚠️ 新代码不要引用它们。需要查阅时显式
#    `from contracts._legacy_behavior import ...` —— 这个显式动作本身就是提醒。
