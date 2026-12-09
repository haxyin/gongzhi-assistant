"""脱敏网关的数据契约。

这是本期最关键的组件（见 实施计划 §3）。因为 8GB / RK3588 跑不动本地 LLM，
生成必须上云，所以每一份离开盒子的内容都要先过这里。

设计上有两条不可动摇的规矩：

1. **mapping 绝不上云。** 占位符到原文的映射只存在于盒子本地，加密留存。
   上云的只有 payload。
2. **命中记录只记"拦了什么类型"，不记原文。** 审计日志要能给学校看，
   但不能因此变成一份新的敏感数据副本。
"""

from __future__ import annotations

from ._compat import StrEnum
from datetime import datetime

from pydantic import BaseModel, Field


class SensitiveKind(StrEnum):
    """敏感实体类型。三层检测（正则 / 词典 / 模型）各自擅长不同的取值。"""

    # 正则层
    ID_CARD = "id_card"
    PHONE = "phone"
    EMAIL = "email"
    STUDENT_ID = "student_id"          # 学号，各校格式不一，需可配规则

    # 词典层
    STUDENT_NAME = "student_name"
    TEACHER_NAME = "teacher_name"
    SCHOOL_NAME = "school_name"
    ORG_INTERNAL = "org_internal"      # 课程内部代号、项目代号

    # 模型层
    UNPUBLISHED_MARK = "unpublished_mark"  # 未发表成果标记（"内部资料""勿外传"等）
    PERSON_NAME = "person_name"            # 模型识别的、词典未覆盖的人名


class RedactionLayer(StrEnum):
    REGEX = "regex"
    DICTIONARY = "dictionary"
    MODEL = "model"


class RedactionHit(BaseModel):
    """一次命中。

    刻意不保存原文——审计只关心"拦了多少、什么类型"，保存原文会让这份审计
    日志本身变成敏感数据。需要还原时走 mapping，那条路径是加密且本地的。
    """

    kind: SensitiveKind
    layer: RedactionLayer
    placeholder: str
    span: tuple[int, int]      # 在原文中的位置，便于人工核查漏检
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class RedactionPolicy(BaseModel):
    """脱敏策略。按场景配置——判分场景要保留题目内容，只剥离学生身份。"""

    name: str
    enabled_kinds: set[SensitiveKind]
    # 命中这些类型时拒绝上云，改为降级处理
    refuse_on: set[SensitiveKind] = Field(default_factory=set)


# 判分场景：题目内容必须保留，只剥离身份信息
GRADING_POLICY = RedactionPolicy(
    name="grading",
    enabled_kinds={
        SensitiveKind.STUDENT_NAME,
        SensitiveKind.STUDENT_ID,
        SensitiveKind.TEACHER_NAME,
        SensitiveKind.ID_CARD,
        SensitiveKind.PHONE,
        SensitiveKind.EMAIL,
    },
    refuse_on={SensitiveKind.UNPUBLISHED_MARK},
)

# 备课场景：教师自己的材料，额外防未发表内容外流
LESSON_POLICY = RedactionPolicy(
    name="lesson",
    enabled_kinds={
        SensitiveKind.TEACHER_NAME,
        SensitiveKind.SCHOOL_NAME,
        SensitiveKind.ORG_INTERNAL,
        SensitiveKind.PERSON_NAME,
        SensitiveKind.PHONE,
        SensitiveKind.EMAIL,
    },
    refuse_on={SensitiveKind.UNPUBLISHED_MARK},
)


class RedactionReport(BaseModel):
    """脱敏审计记录。给学校看的就是这个——它证明网关确实在拦东西。"""

    policy: str
    hits: list[RedactionHit] = Field(default_factory=list)
    passed: bool = True        # False = 判定为高敏感，已拒绝上云
    refusal_reason: str | None = None
    created_at: datetime | None = None

    def summary(self) -> dict[str, int]:
        """按类型汇总命中数。UI 和审计导出都用这个。"""
        counts: dict[str, int] = {}
        for hit in self.hits:
            counts[hit.kind.value] = counts.get(hit.kind.value, 0) + 1
        return counts


class RedactedPayload(BaseModel):
    """过闸门的产物。

    payload 上云，mapping 留在本地。调用方要自己保证这个约束——
    把整个对象序列化发出去是错的，只发 payload。
    """

    payload: str
    mapping: dict[str, str] = Field(default_factory=dict)   # ⚠️ 本地加密留存
    report: RedactionReport

    def to_cloud(self) -> str:
        """唯一允许上云的出口。显式命名，避免误传整个对象。"""
        if not self.report.passed:
            raise PermissionError(
                f"内容被拒绝上云：{self.report.refusal_reason}"
            )
        return self.payload
