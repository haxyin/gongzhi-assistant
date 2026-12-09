"""答疑接口 —— 课中飞书机器人的应答后端。

> 决策 R3：答疑**不再做成独立模块**，并入课中的飞书机器人。
> 但这不意味着可以省掉它的两道闸门——机器人是学生直接对话的对象，
> **教育场景教错比不答严重得多。**

**应用层只能通过 `get_qa_service()` 拿接口，不允许直接 import 具体实现。**
这样后续换模型、换检索后端时，只改这一个函数的返回值。

---

## ★ 两道闸门写进协议，而不是写在文档里

`answer()` 的返回值 `QAAnswer` 有两个字段是**强制**的：

- `answered=False` + `refusal_reason` —— 检索门控。相似度不足时**必须**拒答
- `citations` —— 引用溯源。`answered=True` 时**必须非空**

第二条用 `QAAnswer` 的校验器强制（见 `contracts/homework.py`）。
**一个能返回"有答案但没有引用"的实现，在类型上就不该通过。**
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from contracts.homework import QAAnswer, QAQuery


@runtime_checkable
class QAService(Protocol):
    """答疑服务协议。"""

    name: str

    def capabilities(self) -> set[str]:
        """能力声明，如 {"gate", "citation", "rerank"}。"""

    def is_available(self) -> bool:
        """检索后端与模型是否就绪。"""

    def answer(self, query: QAQuery) -> QAAnswer:
        """回答一个问题。

        ⚠️ 实现必须遵守门控：

        - 检索相似度低于阈值 → 返回 `answered=False` 并填 `refusal_reason`，
          **不允许硬编一个答案**
        - 正常作答 → `citations` 必须非空，且每条能指回知识库的具体位置
        """
        ...


class UnavailableQAService:
    """未就绪时的占位实现。

    沿用旧 `DisabledAnalyzer` 的模式：安静地声明不可用，
    但被真正调用时**显式报错**——调用方本就不该在 unavailable 时提问。
    """

    name = "unavailable"

    def capabilities(self) -> set[str]:
        return set()

    def is_available(self) -> bool:
        return False

    def answer(self, query: QAQuery) -> QAAnswer:
        raise NotImplementedError(
            "答疑服务尚未就绪（检索底座见 实施计划-v3 M1）"
        )


_service: QAService = UnavailableQAService()


def get_qa_service() -> QAService:
    """应用层获取答疑服务的唯一入口。

    真实实现就位后，只需在这里换掉返回值，调用方无需改动。
    """
    return _service
