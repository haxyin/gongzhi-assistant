"""`web.backend.status` 的回归测试。

**这里只测一件事**：探测云端模型时，无论网络怎么坏，接口都必须按时返回。

为什么值得单独写测试：2026-09-24 在盒子上实测踩到——教室没有外网时
`/api/status` 卡了 10 秒以上，首页每 15 秒轮询一次，请求全堆起来，
老师看到的是一个转圈的页面。

根因是 `socket.create_connection(timeout=)` 与 `urlopen(timeout=)`
**都管不住 DNS 解析**——`getaddrinfo` 是阻塞调用，没有超时参数。
所以这个测试**专门打 DNS 这条路**，而不是打 TCP 连接。
"""

from __future__ import annotations

import concurrent.futures
import socket
import time

import pytest

from web.backend import status as st


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从干净的缓存和**全新的线程池**开始。

    必须换新池子：`_probe_pool` 是单线程的（刻意的，见源码注释），
    上一个用例里卡住的探测会占着这个线程，污染后面的用例。
    """
    monkeypatch.setattr(st, "_probe_cache", None)
    monkeypatch.setattr(st, "_probe_cache_at", 0.0)
    monkeypatch.setattr(
        st,
        "_probe_pool",
        concurrent.futures.ThreadPoolExecutor(max_workers=1),
    )


def _hang_forever(*_args: object, **_kwargs: object) -> None:
    """装作 DNS 解析卡死。真实现里这会阻塞到解析器放弃（实测 >10 秒）。"""
    time.sleep(30)


def test_dns_hang_does_not_block_the_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 核心回归：DNS 卡死时，探测仍须在预算内返回「不可用」，而不是一起卡住。"""
    monkeypatch.setattr(socket, "create_connection", _hang_forever)

    t0 = time.monotonic()
    result = st._probe_cloud_model()
    elapsed = time.monotonic() - t0

    assert elapsed < st.PROBE_TIMEOUT_S + 1.0, (
        f"探测花了 {elapsed:.1f}s，超过预算 {st.PROBE_TIMEOUT_S}s——DNS 又会卡住首页"
    )
    assert result["available"] is False
    assert "超时" in result["detail"]


def test_collect_status_stays_fast_when_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """端到端：整个 /api/status 的数据采集也不能被网络拖住。"""
    monkeypatch.setattr(socket, "create_connection", _hang_forever)

    t0 = time.monotonic()
    payload = st.collect_status()
    elapsed = time.monotonic() - t0

    assert elapsed < st.PROBE_TIMEOUT_S + 1.0
    # 网断了，但页面该有的东西一个都不能少——不能因为探测失败就整个 500
    assert {"hostname", "time", "memory", "disk", "generation", "modules"} <= payload.keys()
    assert payload["generation"]["available"] is False


def test_failed_probe_is_cached_to_stop_pile_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """失败的探测也要缓存几秒——否则 15 秒轮询会把卡住的请求叠起来。"""
    calls = 0

    def counting_hang(*_a: object, **_k: object) -> None:
        nonlocal calls
        calls += 1
        time.sleep(30)

    monkeypatch.setattr(socket, "create_connection", counting_hang)

    st._probe_cloud_model()
    st._probe_cloud_model()  # 第二次应命中缓存，不再去提交任务

    assert calls == 1, "第二次探测没走缓存，又去打了网络"


def test_cache_expires_so_recovery_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    """缓存必须过期——网络恢复了要能重新探出来，不能一直显示不可用。"""
    calls = 0

    def ok(*_a: object, **_k: object) -> socket.socket:
        nonlocal calls
        calls += 1
        raise OSError("假装连不上")  # 走失败分支，够用

    monkeypatch.setattr(socket, "create_connection", ok)

    st._probe_cloud_model(now=1000.0)
    st._probe_cloud_model(now=1001.0)
    assert calls == 1, "缓存期内不该重复探测"

    # 越过失败态的 TTL（5 秒）后，必须重新探测
    st._probe_cloud_model(now=1000.0 + st._CACHE_TTL_FAIL_S + 1)
    assert calls == 2, "缓存过期后没有重新探测，页面会一直卡在旧状态"
