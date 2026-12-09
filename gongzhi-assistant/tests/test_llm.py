"""`edge/llm.py` —— 网关客户端。

这里只钉**一件事**：失败时那句报错里有没有**能照着做判断的数字**。

★ 为什么值得单开一个文件：`status` 在这个网关上是**会撒谎的**——
被 `max_output_tokens` 截断、和 agent 层真没产出，两种情况下它**都报
`completed`**（2026-09-27 实测）。2026-10-03 数据结构那门课的规划连挂 3 次，
就是靠"再拿真提示词量一遍、看 `output_tokens` 顶没顶上限"才查清是预算问题，
而不是提示词写坏了——**查了一轮**，因为当时的报错里没有这个数字。

跑法：.venv/Scripts/python.exe -m pytest tests/test_llm.py -q
"""

from __future__ import annotations

import pytest

from edge import llm
from edge.llm import LLMError, GatewayClient

FALLBACK = "⚠️ Agent couldn't generate a response. Please try again."


def _client(payload: dict) -> GatewayClient:
    """装配一个**不发网络**的客户端。"""
    return GatewayClient(
        url="http://127.0.0.1:1", transport=lambda url, raw, headers, timeout: payload,
    )


def _payload(*, text: str, output_tokens=None, input_tokens=19000) -> dict:
    usage: dict = {}
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    return {
        # ★ 故意写 completed：真实网关在这两种失败上都是这个值。
        "status": "completed",
        "usage": usage,
        "output": [{"content": [{"type": "output_text", "text": text}]}],
    }


@pytest.fixture(autouse=True)
def _fake_token(monkeypatch):
    """`generate()` 会去读令牌文件；开发机上没有它。"""
    monkeypatch.setattr(llm, "_read_token", lambda: "t")


def test_fallback_phrase_at_the_cap_names_the_number_and_the_fix() -> None:
    """★★ 顶到上限 → 报错里必须有 `output_tokens`、预算，和「加预算能解」。

    这是**唯一**能把"截断"和"agent 真没产出"分开的信号：两种情况的
    `status` 都是 `completed`，正文都是同一句兜底话术。
    """
    client = _client(_payload(text=FALLBACK, output_tokens=6000))
    with pytest.raises(LLMError) as caught:
        client.generate("随便一段提示词", max_output_tokens=6000)

    message = str(caught.value)
    assert "output_tokens=6000" in message, message
    assert "6000" in message and "顶到预算" in message, message
    assert "加预算能解" in message, message
    assert caught.value.retryable is True


def test_fallback_phrase_below_the_cap_says_it_is_not_the_budget() -> None:
    """★★ 没顶到上限 → 要**明确排除**预算，否则会照着"加预算"查错方向。

    这一条和上一条的处置是**反的**，所以两条都要钉住。
    """
    client = _client(_payload(text=FALLBACK, output_tokens=2119))
    with pytest.raises(LLMError) as caught:
        client.generate("随便一段提示词", max_output_tokens=12000)

    message = str(caught.value)
    assert "output_tokens=2119" in message, message
    assert "没顶到上限" in message, message
    assert "不是预算的事" in message, message


def test_missing_usage_says_so_instead_of_inventing_a_number() -> None:
    """回包里没有 `usage` 时**说没有**，不要编一个数出来。

    编的话最坏的结果是让人照着假数字去调预算。
    """
    client = _client(_payload(text=FALLBACK, output_tokens=None))
    with pytest.raises(LLMError) as caught:
        client.generate("随便一段提示词", max_output_tokens=12000)

    message = str(caught.value)
    assert "没有 output_tokens" in message, message
    assert "12000" in message, message


def test_empty_body_also_carries_the_budget_note() -> None:
    """空正文走的是**另一条**报错分支，但缺的是同一个数字。"""
    client = _client(_payload(text="", output_tokens=12000))
    with pytest.raises(LLMError) as caught:
        client.generate("随便一段提示词", max_output_tokens=12000)

    assert "output_tokens=12000" in str(caught.value), str(caught.value)


def test_a_normal_reply_is_returned_untouched() -> None:
    """反面：正常回复**不能**被这套诊断影响。"""
    client = _client(_payload(text="  《编译原理》大纲  ", output_tokens=100))
    assert client.generate("随便一段提示词", max_output_tokens=6000) == "《编译原理》大纲"
