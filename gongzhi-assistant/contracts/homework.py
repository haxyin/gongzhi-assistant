"""③ 作业命题 + ④ 作业批改的契约。对应 PRD 6.3 / 6.4。

一条贯穿全模块的硬规矩：

    **AI 的分数绝不直接入库。** 必须经 `TeacherConfirmation` 后才产生
    `FinalGrade`。中文手写体单字 95% 的准确率，20 字一行推下来整行全对
    只剩约 36%——不设这道闸门，OCR 错误会直接变成评分事故。

另一条：

    **作业图片永不上云。** 学生作业照片上常直接写着姓名学号，图片一旦上云，
    文本层的脱敏全部失效。`Submission.image_uri` 是本地路径，
    上云的只有 OCR 之后的文本，且要过 RedactionGateway。

> 📌 **关于答疑**：决策 R3 把答疑**并入课中的飞书机器人**，不再是独立模块。
> 但 `QAQuery` / `QAAnswer` / `QACitation` 三个类型**留在本文件**——
> 它们由 `interfaces/qa_service.py` 使用，与批改共享同一套知识库底座。
> 门控与溯源两道闸门已用校验器强制（见 `QAAnswer`）。
"""

from __future__ import annotations

from datetime import datetime
from ._compat import StrEnum

from pydantic import BaseModel, Field, model_validator

from .common import CourseRef
from .redaction import RedactionReport


class AssignmentKind(StrEnum):
    OBJECTIVE = "objective"      # 客观题，规则判分
    SUBJECTIVE = "subjective"    # 主观题，LLM rubric 判分
    MIXED = "mixed"
    PROGRAMMING = "programming"  # 编程作业（后续）


class Assignment(BaseModel):
    """一次作业布置。"""

    assignment_id: str
    course: CourseRef
    title: str
    kind: AssignmentKind
    description: str
    total_score: float = 100.0
    due_at: datetime
    published_at: datetime | None = None
    allow_late: bool = False


class Submission(BaseModel):
    """学生提交。

    ⚠️ 这个模型**只在盒子本地流转**。它的任何字段都不允许直接送云端——
    送云端的是 OCR 文本经 RedactionGateway 处理后的产物。
    """

    submission_id: str
    assignment_id: str
    student_id: str                    # 本地标识，脱敏后不出现
    student_name: str                  # 本地标识，脱敏后不出现
    submitted_at: datetime
    # 本地路径，永不上云
    image_uri: str | None = None
    file_uri: str | None = None
    ocr_text: str | None = None        # OCR 结果，脱敏后的版本才可上云
    is_late: bool = False


class QuestionType(StrEnum):
    SINGLE_CHOICE = "single_choice"
    MULTI_CHOICE = "multi_choice"
    FILL_BLANK = "fill_blank"
    TRUE_FALSE = "true_false"
    SHORT_ANSWER = "short_answer"
    ESSAY = "essay"
    CALCULATION = "calculation"
    PROOF = "proof"


class RubricCriterion(BaseModel):
    """rubric 单条评分维度。"""

    criterion_id: str
    description: str
    max_score: float
    # 证据引用：CoT 判分要求每条给分都指回原文，防幻觉
    evidence_required: bool = True


class ItemScore(BaseModel):
    """单题判分结果。"""

    item_id: str
    question_type: QuestionType
    max_score: float
    # 建议分——注意命名，它不是最终分
    suggested_score: float | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    # 逐条 rubric 的给分依据，含证据引用
    criterion_scores: list[dict] = Field(default_factory=list)
    feedback: str | None = None        # 订正建议
    # 反偏见校验标记（长度/权威/啰嗦/位置/自我强化）
    bias_flags: list[str] = Field(default_factory=list)
    # 判分方式：规则 or LLM。客观题走规则，主观题走 LLM
    method: str = "llm"


class GradingResult(BaseModel):
    """一次批改的完整结果。"""

    grading_id: str
    submission_id: str
    items: list[ItemScore] = Field(default_factory=list)
    suggested_total: float | None = None
    redaction: RedactionReport | None = None   # 脱敏审计，可追溯
    needs_human_review: bool = True            # 默认必须人工确认
    reviewer_reasons: list[str] = Field(default_factory=list)
    created_at: datetime


class TeacherConfirmation(BaseModel):
    """教师确认。★ 分数入库的唯一合法路径。"""

    grading_id: str
    teacher_id: str
    confirmed_at: datetime
    final_scores: dict[str, float]              # item_id -> 最终分
    final_total: float
    modified: bool = False                      # 教师是否改动过建议分
    comment: str | None = None


class FinalGrade(BaseModel):
    """最终成绩。只有经过 TeacherConfirmation 才能产生。"""

    submission_id: str
    assignment_id: str
    total: float
    confirmed_by: str
    confirmed_at: datetime


class CalibrationReport(BaseModel):
    """κ 标定报告。

    这是唯一能证明"AI 判分靠不靠谱"的手段（见 实施计划 §5.3 要点 5）。
    用教师已评分的历史作业做标定，对学校汇报时必须拿得出这个。
    """

    sample_size: int
    cohens_kappa: float | None = None
    spearman_rho: float | None = None
    mean_absolute_deviation: float | None = None
    generated_at: datetime


# --------------------------------------------------------------------------
# 答疑
# --------------------------------------------------------------------------


class QAQuery(BaseModel):
    query_id: str
    course: CourseRef
    question: str
    asker_role: str = "student"       # student | teacher
    asked_at: datetime


class QACitation(BaseModel):
    """引用溯源。答疑必须能指回教材/讲义的具体位置。"""

    source_doc_id: str
    source_title: str
    locator: str                      # 页码 / 章节 / 时间戳
    snippet: str


class QAAnswer(BaseModel):
    """一次答疑的应答。

    ★ 两道闸门在这里被**强制**，不是靠实现自觉：

    - `answered=False` 时 **必须**给 `refusal_reason`（检索门控拒答）
    - `answered=True` 时 **必须**有 `citations`（引用溯源）

    这样"有答案但没有出处"的应答在类型上就构造不出来。
    机器人是学生直接对话的对象，**教育场景教错比不答严重得多**。
    """

    query_id: str
    answered: bool                    # False = 检索门控判定为无依据，拒答
    answer: str | None = None
    citations: list[QACitation] = Field(default_factory=list)
    # 门控：相似度不足时拒答，不硬编
    refusal_reason: str | None = None
    top_similarity: float | None = None
    redaction: RedactionReport | None = None

    @model_validator(mode="after")
    def _enforce_gates(self) -> "QAAnswer":
        if self.answered:
            if not self.citations:
                raise ValueError(
                    "answered=True 时必须给出 citations——"
                    "答疑的每条答案都要能指回教材/讲义的具体位置"
                )
            if not self.answer:
                raise ValueError("answered=True 时 answer 不能为空")
        else:
            if not self.refusal_reason:
                raise ValueError(
                    "answered=False 时必须给出 refusal_reason——"
                    "门控拒答要说明依据（通常是相似度不足）"
                )
        return self
