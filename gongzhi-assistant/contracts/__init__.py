"""跨模块数据契约。

五个能力模块的边界都在这里定义。**先定契约，后写实现。**

- `common`     共享基础类型（课程引用、课表、异步任务）
- `redaction`  脱敏网关（最关键组件）
- `lesson`     ① 课前教案编写
- `classroom`  ② 课中互动问答（2026-09-23 重写，原为行为分析）
- `homework`   ③ 作业命题 + ④ 作业批改
- `student`    ⑤ 学生库与综合评级
- `kb`         知识库底座（上传 / 切块 / 检索 / 引用，三个模块共用）

已归档、不再导出：
- `_legacy_behavior`  课中学生行为分析的旧设计（PRD V1.0 未采用）

决策依据见 `决策记录-PRD对齐.md`。
"""

from .common import CourseRef, Job, JobState, ModuleId, ScheduleSlot, SourceDoc, Term
from .lesson import (
    AlignmentGap,
    AlignmentReport,
    AssessmentItem,
    CoursePlan,
    CoverageState,
    LearningOutcome,
    LessonGenRequest,
    LessonJob,
    LessonPlan,
    LessonRecord,
    AssessmentWeightsApplied,
    OutcomeAdded,
    OutcomeDeleted,
    OutcomeRewrite,
    OutcomeRewriteApplied,
    SlideDraft,
    CloudCallError,
    PlanEditConflict,
    QualityGateResult,
    SlideOutline,
    VERB_LEVEL_CN,
    VerbLevel,
    level_cn,
)
from .classroom import (
    ActiveQuiz,
    AnswerNotUnderstood,
    AnswerOutcome,
    QuizAnswerView,
    BindingRole,
    BindingState,
    FeishuBinding,
    KnowledgePoint,
    KnowledgePointStat,
    LectureSession,
    LiveDashboard,
    MediaAsset,
    NoActiveQuiz,
    NotBound,
    QuizAnswer,
    QuizQuestion,
    QuizSession,
    StudentParticipation,
    StudentQuestion,
    StudentResponse,
)
from .homework import (
    Assignment,
    CalibrationReport,
    FinalGrade,
    GradingResult,
    ItemScore,
    QAAnswer,
    QACitation,
    QAQuery,
    Submission,
    TeacherConfirmation,
)
from .student import (
    AcademicRecord,
    ActivityRecord,
    AppealState,
    AwardLevel,
    AwardRecord,
    CompositeRating,
    ConfigVersion,
    DimensionScore,
    FREEZING_APPEAL_STATES,
    freezes_rating,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportMappingError,
    ImportRow,
    ImportRowError,
    IMPORT_SUFFIX_HINT,
    IMPORT_SUFFIXES,
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ROWS,
    ImportState,
    ImportUnresolved,
    KIND_OF_MODEL,
    MatchState,
    PositionLevel,
    PositionRecord,
    RECORD_MODELS,
    RatingAppeal,
    RatingConfig,
    RatingDisputed,
    RatingGrade,
    RatingWeights,
    RECORD_FIELDS,
    RecordSource,
    Resolution,
    RowDecision,
    StudentHasRecords,
    StudentProfile,
    StudentRating,
    VerificationStatus,
    compute_rating,
    grade_for,
)
from .redaction import (
    GRADING_POLICY,
    LESSON_POLICY,
    RedactedPayload,
    RedactionHit,
    RedactionPolicy,
    RedactionReport,
    SensitiveKind,
)
from .kb import (
    DEFAULT_TOP_K,
    INSUFFICIENT_MARK,
    MAX_TOP_K,
    MIN_SIMILARITY,
    Chunk,
    CourseRecord,
    DocKind,
    IngestState,
    KBDocument,
    KBStats,
    SearchHit,
    doc_kind_from_filename,
    utcnow,
)

__all__ = [
    # common
    "CourseRef", "Job", "JobState", "ModuleId", "ScheduleSlot", "SourceDoc", "Term",
    # lesson —— ① 教案
    "AlignmentGap", "AlignmentReport", "AssessmentItem", "CoursePlan",
    "CoverageState", "LearningOutcome", "SlideOutline", "VerbLevel",
    "LessonGenRequest", "LessonJob", "LessonPlan", "LessonRecord",
    "PlanEditConflict",
    "QualityGateResult",
    # 学习目标一键改写（发信人：`edge/lesson.py`，收信人：`web/backend/lesson.py`）
    "OutcomeRewrite", "OutcomeRewriteApplied", "CloudCallError",
    # 老师直接改规划：加/删目标、改考核权重（同一个发信人/收信人）
    "OutcomeAdded", "OutcomeDeleted", "AssessmentWeightsApplied",
    # 给一页课件补内容（同步，不落库）
    "SlideDraft",
    "VERB_LEVEL_CN", "level_cn",
    # classroom —— ② 课中互动问答
    "KnowledgePoint", "KnowledgePointStat", "LectureSession", "LiveDashboard",
    "MediaAsset", "QuizQuestion", "QuizSession", "StudentParticipation",
    "StudentResponse",
    # classroom —— ② 飞书私聊作答（2026-10-12 新增，见 classroom.py 那段注释）
    "BindingRole", "BindingState", "FeishuBinding",
    "StudentQuestion", "ActiveQuiz", "QuizAnswer", "AnswerOutcome",
    "NoActiveQuiz", "NotBound", "AnswerNotUnderstood",
    # homework —— ③ 命题 + ④ 批改
    "Assignment", "CalibrationReport", "FinalGrade", "GradingResult", "ItemScore",
    "QAAnswer", "QACitation", "QAQuery", "Submission", "TeacherConfirmation",
    # student —— ⑤ 学生库与评级
    "AcademicRecord", "ActivityRecord", "AppealState", "AwardLevel", "AwardRecord",
    "CompositeRating", "ConfigVersion", "DimensionScore", "PositionLevel",
    "PositionRecord", "RatingAppeal", "RatingConfig", "RatingGrade", "RatingWeights",
    "RecordSource", "StudentProfile", "StudentRating", "VerificationStatus",
    "compute_rating", "grade_for",
    # 申诉是否正在冻结评级——路由 / SQL 部分索引 / 模型方法共用这一份判据
    "FREEZING_APPEAL_STATES", "freezes_rating",
    # student —— 批量导入（只有名册与成绩两类）
    "ImportBatch", "ImportCounts", "ImportKind", "ImportRow", "ImportState",
    "MatchState", "Resolution", "RowDecision",
    # 导入的硬边界与扩展名白名单：**解析层与路由层共用这一份**，
    # 不顺带说一句，两处就会各写各的
    "IMPORT_SUFFIXES", "IMPORT_SUFFIX_HINT", "MAX_IMPORT_BYTES", "MAX_IMPORT_ROWS",
    # 四维记录的 `kind` ↔ 模型，以及逐条补录允许的字段——
    # 存储层的列/JSON 拆分与路由层的入参校验**共用这一份**，不许各写各的
    "RECORD_MODELS", "KIND_OF_MODEL", "RECORD_FIELDS",
    # student —— 领域异常（路由翻成 409 / 400）
    "ImportUnresolved", "RatingDisputed", "StudentHasRecords",
    "ImportMappingError", "ImportRowError",
    # redaction
    "GRADING_POLICY", "LESSON_POLICY", "RedactedPayload", "RedactionHit",
    "RedactionPolicy", "RedactionReport", "SensitiveKind",
    # kb —— 知识库底座（教案 / 批改 / 评级共用）
    "Chunk", "CourseRecord", "DocKind", "IngestState", "KBDocument", "KBStats",
    "SearchHit", "doc_kind_from_filename", "utcnow",
    "DEFAULT_TOP_K", "INSUFFICIENT_MARK", "MAX_TOP_K", "MIN_SIMILARITY",
]
