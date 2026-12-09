"""跨模块共享的基础类型。

这一层刻意保持极薄——只放三个模块都认识的东西。任何只被一个模块用到的
类型都应该待在它自己那个文件里，不要往这里塞。
"""

from __future__ import annotations

from datetime import date, datetime
from ._compat import StrEnum

from pydantic import BaseModel, Field


class ModuleId(StrEnum):
    """模块标识。用于日志、能力探测、功能开关。

    与 PRD §4「智能体能力层」的五个模块一一对应（2026-09-23 对齐）。
    """

    LESSON = "lesson"          # ① 课前教案编写
    CLASSROOM = "classroom"    # ② 课中飞书互动问答
    AUTHORING = "authoring"    # ③ 课后作业命题（基于授课音视频）
    GRADING = "grading"        # ④ 作业智能批改
    ANALYTICS = "analytics"    # ⑤ 学情分析（学生库与评级）


class Term(BaseModel):
    """学期。高校排课与课程周期都以此为界。"""

    year: int                      # 起始年份，如 2026 表示 2026-2027 学年
    half: int = Field(ge=1, le=2)  # 1 = 秋季学期，2 = 春季学期

    def label(self) -> str:
        return f"{self.year}-{self.year + 1}学年 第{self.half}学期"


class CourseRef(BaseModel):
    """课程引用。三个模块共用同一套课程标识。"""

    course_id: str
    name: str
    code: str | None = None       # 教务系统课程号
    term: Term
    credits: float | None = None
    hours_total: int | None = None


class SourceDoc(BaseModel):
    """教师上传的原始文档。教材 / 讲义 / 教学大纲 / 历史教案均走这个类型。

    注意 uri 永远指向盒子本地路径——原始文档不上云（见 实施计划 §3.3）。
    """

    doc_id: str
    course_id: str
    kind: str                      # textbook | lecture_note | syllabus | past_lesson_plan
    filename: str
    uri: str                       # 本地路径
    size_bytes: int
    uploaded_at: datetime
    parsed: bool = False           # 解析管线是否已处理


class JobState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Job(BaseModel):
    """异步任务。生成类操作全部异步——云端 LLM 的延迟不可控。"""

    job_id: str
    module: ModuleId
    state: JobState = JobState.PENDING
    created_at: datetime
    finished_at: datetime | None = None
    error: str | None = None
    progress: float = Field(default=0.0, ge=0.0, le=1.0)


class ScheduleSlot(BaseModel):
    """课表条目。

    模块一的进度对齐它，模块二的触发也依赖它——所以即使模块二本期不实现，
    这个模型也必须现在就做（见 实施计划 §6.4）。
    """

    slot_id: str
    course_id: str
    weekday: int = Field(ge=1, le=7)
    start_time: str                # "08:00"
    end_time: str                  # "09:40"
    location: str | None = None
    effective_from: date
    effective_to: date | None = None
    weeks: list[int] = Field(default_factory=list)  # 第几周上课
