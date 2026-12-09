"""【已停用】课中学生行为分析的契约 —— 原 `classroom.py` 的内容，原样归档。

> ### ⚠️ 不要在新代码里引用本文件
>
> **停用原因**：PRD V1.0（2026-09-22）把课中模块从「学生行为分析」
> 整个换成了「飞书课堂互动问答」。本文件的设计不再启用。
> 决策依据见 `决策记录-PRD对齐.md`。
>
> **保留原因**：
> 1. 本目录**不在 git 版本控制下**，删掉就没了
> 2. 「评教师」方向在教学督导场景仍有学术价值（Flanders 是 1960 年代
>    成熟方法论，清华 SimClass 论文即用它做评估），未来可能复用
>
> 文件名以 `_` 开头表示内部归档，**不从 `contracts/__init__.py` 导出**。
> 需要用的话显式 `from contracts._legacy_behavior import ...`，
> 这个显式动作本身就是一道提醒。

---

原文件头的说明（保留以示当时的意图）：

    「留接口」在这里有两层含义：
    1. **采集与存储要真做。**
    2. **分析层只留抽象。**
    有一条刻意的设计约束：**`Actor` 枚举里没有个体学生的取值。**

    ⚠️ 这条约束已被 PRD 6.2 推翻——它要求"记录每位学生的作答内容"。
    新的减速带改装在数据流上（`classroom.QuizSession.feeds_rating`
    默认为 False），见 `contracts/classroom.py` 文件头。
"""

from __future__ import annotations

from datetime import datetime
from ._compat import StrEnum

from pydantic import BaseModel, Field

from .common import CourseRef


class EventKind(StrEnum):
    """课堂事件类型。对应 Flanders 互动分析的分类。"""

    TEACHER_TALK = "teacher_talk"
    TEACHER_QUESTION_OPEN = "teacher_question_open"      # 开放性问题
    TEACHER_QUESTION_CLOSED = "teacher_question_closed"  # 封闭性问题
    STUDENT_TALK = "student_talk"
    STUDENT_QUESTION = "student_question"
    SILENCE = "silence"
    ACTIVITY = "activity"                                # 小组活动 / 课堂练习


class Actor(StrEnum):
    """事件主体。

    ⚠️ 刻意的约束：**没有个体学生的取值**。
    学生侧只到班级聚合。要加个人必须先改这个枚举。

    ⚠️ 已停用——见文件头。
    """

    TEACHER = "teacher"
    CLASS_AGGREGATE = "class_aggregate"


class ClassroomEvent(BaseModel):
    event_id: str
    session_id: str
    t_start: float                     # 相对课时开始的秒数
    t_end: float
    kind: EventKind
    actor: Actor
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: dict = Field(default_factory=dict)


class FlandersMatrix(BaseModel):
    """Flanders 互动分析矩阵（10×10）。

    1960 年代成熟的教学评估方法论，清华 SimClass 论文即用它做评估。
    """

    cells: list[list[int]]

    def teacher_talk_ratio(self) -> float:
        total = sum(sum(row) for row in self.cells)
        if not total:
            return 0.0
        # Flanders 分类 1-7 为教师话语
        teacher = sum(sum(row) for row in self.cells[:7])
        return teacher / total

    def student_talk_ratio(self) -> float:
        total = sum(sum(row) for row in self.cells)
        if not total:
            return 0.0
        # Flanders 分类 8-9 为学生话语
        student = sum(sum(row) for row in self.cells[7:9])
        return student / total

    def i_d_ratio(self) -> float:
        """间接影响 / 直接影响。比值越高，课堂越偏向引导式而非讲授式。"""
        indirect = sum(sum(row) for row in self.cells[0:4])
        direct = sum(sum(row) for row in self.cells[4:7])
        if direct == 0:
            return float("inf") if indirect else 0.0
        return indirect / direct


class ClassroomMetrics(BaseModel):
    """课堂指标汇总。"""

    teacher_talk_ratio: float
    student_talk_ratio: float
    question_count_open: int
    question_count_closed: int
    silence_ratio: float
    speech_rate_cpm: float | None = None    # 语速（字/分）
    attendance_count: int | None = None     # 班级聚合人数，非名单


class ClassroomSessionReport(BaseModel):
    session_id: str
    duration_s: float
    generated_at: datetime
    analyzer: str                            # 产出该报告的 analyzer 名称
    metrics: ClassroomMetrics
    flanders: FlandersMatrix | None = None
    events: list[ClassroomEvent] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ClassroomSessionInput(BaseModel):
    """（停用）一次课时的采集产物。已由 `classroom.LectureSession` 取代。"""

    session_id: str
    course: CourseRef
    slot_id: str | None = None
    started_at: datetime
    duration_s: float
    assets: list = Field(default_factory=list)
