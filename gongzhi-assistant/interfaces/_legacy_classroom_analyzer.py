"""【已归档 · 不可导入】模块二「课堂行为分析」的接口。

> ### ⚠️ 本文件当前**无法导入**，这是有意为之
>
> 它 import 的 `ClassroomSessionInput` 已在 2026-09-23 的契约重写中被
> `LectureSession` 取代，且分析器协议对应的整个模块（课中行为分析）
> 已被 PRD V1.0 换成「飞书互动问答」。
>
> **保留原因**：本目录不在 git 版本控制下。
> 其中的 `DisabledAnalyzer` 模式（安静失败 + `submit()` 显式抛错）
> 是有价值的，已沿用到新的 `interfaces/qa_service.py`。
>
> 需要查阅时直接看本文件即可，**不要让它重新变成可导入状态**。

---

原文件头的说明：

    模块二的分析接口 —— 本期只有禁用实现。

    **应用层只能通过 `get_analyzer()` 拿到这个接口，不允许直接 import 任何具体实现。**
    这样模块二落地时只换这一个函数的返回值，其余代码零改动。

    调用方要处理 `is_available()` 为 False 的情况。UI 上建议**显示"课堂分析未启用"
    而不是隐藏入口**——让客户看到这是路线图的一部分，不是没有这个功能。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from contracts.classroom import ClassroomSessionInput, ClassroomSessionReport


@runtime_checkable
class ClassroomAnalyzer(Protocol):
    """课堂分析器协议。

    模块二落地时实现这个协议（教师侧 Flanders 互动分析，见决策 D2/D4），
    在 `get_analyzer()` 里替换即可。
    """

    name: str

    def capabilities(self) -> set[str]:
        """能力声明，如 {"flanders", "speech_rate", "attendance"}。"""

    def is_available(self) -> bool:
        """硬件与模型是否就绪。应用层据此决定 UI 状态。"""

    def submit(self, session: ClassroomSessionInput) -> str:
        """提交分析任务，返回 job_id。

        设计为异步——课堂分析是课后批处理，不需要实时。
        """

    def fetch(self, job_id: str) -> ClassroomSessionReport | None:
        """拉取结果。未完成返回 None。"""


class DisabledAnalyzer:
    """模块二未实现时的占位实现。

    所有方法都"安静地失败"：`is_available()` 返回 False，`fetch()` 返回 None。
    只有 `submit()` 抛异常——因为调用方本就不该在 unavailable 时提交。
    """

    name = "disabled"

    def capabilities(self) -> set[str]:
        return set()

    def is_available(self) -> bool:
        return False

    def submit(self, session: ClassroomSessionInput) -> str:
        raise NotImplementedError(
            "课堂分析模块尚未启用（本期只保留接口，见 实施计划 §6）"
        )

    def fetch(self, job_id: str) -> ClassroomSessionReport | None:
        return None


_analyzer: ClassroomAnalyzer = DisabledAnalyzer()


def get_analyzer() -> ClassroomAnalyzer:
    """应用层获取分析器的唯一入口。

    模块二落地后，只需在这里换成真实实现，调用方无需改动。
    """
    return _analyzer
