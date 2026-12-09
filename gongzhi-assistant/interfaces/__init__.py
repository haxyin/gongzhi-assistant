"""模块抽象的接口层。

`get_qa_service()` 是应用层接触答疑的唯一入口，`get_kb_service()` 是接触
知识库的唯一入口。其余代码永远不应该 import 任何具体的实现。

已归档、不再导出：
- `_legacy_classroom_analyzer`  课中行为分析的接口（PRD V1.0 未采用，且当前不可导入）
"""

from .kb_service import (
    KBService,
    UnavailableKBService,
    get_kb_service,
    set_kb_service,
)
from .lesson_service import (
    LessonService,
    UnavailableLessonService,
    get_lesson_service,
    set_lesson_service,
)
from .qa_service import QAService, UnavailableQAService, get_qa_service

__all__ = [
    "KBService", "UnavailableKBService", "get_kb_service", "set_kb_service",
    "LessonService", "UnavailableLessonService",
    "get_lesson_service", "set_lesson_service",
    "QAService", "UnavailableQAService", "get_qa_service",
]
