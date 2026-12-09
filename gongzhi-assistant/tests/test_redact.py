"""`edge/redact.py` —— 脱敏闸门。

这里只钉**拒绝上云那一条路**上的两件事，都不是脱敏本身的对错：

1. 拒了之后，**老师读到的那句话**是不是人话、有没有下一步。
2. `has_unpublished_mark()` 和闸门的判断**是不是同一个判断**——
   它专门给调用方做归因（"是哪份资料撞的"），和闸门对不上的话，
   报出来的文件名就是假的。

跑法：.venv/Scripts/python.exe -m pytest tests/test_redact.py -q
"""

from __future__ import annotations

import pytest

from contracts.redaction import LESSON_POLICY, SensitiveKind
from edge.redact import Redactor, has_unpublished_mark

MARKED = "词法分析讲义（内部资料，请勿外传）：正则表达式到 NFA 的构造。"
CLEAN = "词法分析讲义：正则表达式到 NFA 的构造。本章共三节。"


def _refuse(text: str):
    return Redactor().redact(text, LESSON_POLICY)


def test_marked_material_is_refused() -> None:
    """前提：这段话确实过不去。下面几条测的都是"过不去之后"的事。"""
    payload = _refuse(MARKED)
    assert payload.report.passed is False
    assert payload.report.hits


def test_refusal_message_is_written_for_a_teacher() -> None:
    """★★ 报错是**给老师看的**，不能漏内部标识符，也不能只报不教。

    改之前那句是「资料被标记为内部/未公开内容（命中：unpublished_mark），
    按规定不上云。」——`unpublished_mark` 是代码里的字段名（老师既不认识、
    也没法照着办），而「不上云」是我们的说法，不是他能采取的动作。
    """
    message = _refuse(MARKED).report.refusal_reason or ""

    # 1) 不许出现任何内部标识符
    assert "unpublished_mark" not in message, message
    for kind in SensitiveKind:
        assert kind.value not in message, f"漏了内部字段名 {kind.value}：{message}"

    # 2) 要说清"是什么"（用户看到的标记就长这样）
    assert "内部资料" in message, message

    # 3) 要给下一步动作——否则老师只能反复点「再试一次」
    assert "移出这门课" in message, message

    # 4) 顺带说清"删掉那几个字重传没用"，否则他会白试一轮
    assert "重传" in message, message


def test_a_clean_document_passes() -> None:
    """反面：普通讲义**不能**被拦住。拦错了是"整门课生成不了"。"""
    payload = _refuse(CLEAN)
    assert payload.report.passed is True
    assert payload.report.refusal_reason is None
    assert payload.to_cloud() == CLEAN


# --------------------------------------------------------------------------
# 归因：和闸门必须是同一个判断
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "内部资料",
    "请勿外传",
    "试卷启用前不得外传",
    "命题人名单按内部文件管理",
    "仅供内部参考",
    "尚未发表的实验结果",
])
def test_has_unpublished_mark_sees_every_marker_the_gate_refuses(text: str) -> None:
    """★★ 只要闸门会因为这几个字拒绝，`has_unpublished_mark()` 就必须认得。

    它俩对不上的后果很具体：报错里点了一个**没撞**的文件名，
    老师照着去改，改完还是生成不了——比不报文件名更坏。
    """
    payload = _refuse(text)
    assert payload.report.passed is False, f"闸门没拦 {text!r}，这条参数就该删掉"
    assert has_unpublished_mark(text) is True, f"闸门拦了但归因认不出：{text!r}"


def test_has_unpublished_mark_is_quiet_on_clean_text() -> None:
    """反面：干净文本上不能说有标记，否则会点错文件名。"""
    assert has_unpublished_mark(CLEAN) is False
    assert has_unpublished_mark("") is False


def test_has_unpublished_mark_tolerates_none() -> None:
    """逐周教案那边传的是 `chunk.text or ""`，但调用方漏了 `or` 也不该炸——
    归因是**尽力而为**的一步，不能让它把整条生成路径弄崩。"""
    assert has_unpublished_mark(None) is False       # type: ignore[arg-type]
