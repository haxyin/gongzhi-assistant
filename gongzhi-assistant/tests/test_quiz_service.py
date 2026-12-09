"""`interfaces/quiz_service.py`：服务层与它的降级替身。

## 这份测试守的是**降级时的读写划分**

判据只有一条：**返回一个假值会不会骗人？**

- `list_bindings()` 返 `[]` —— 不骗人，"没有绑定"就是当前真相
- `stats()` 返一个"0 人参与"的看板 —— **骗人**：老师会以为全班都没答，
  而实际上是服务没起来。**"等学生"和"修服务"是完全不同的处置**
- `submit()` 静默吞掉 —— **最坏**：学生以为答上了，老师那边什么也没有，
  而**两边都不会发现**

（仓里已有同一条判据：`UnavailableRatingService.compute` 不许返回 0 分，
`deletion_preview` 不许返回 None。）
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from contracts.classroom import BindingRole, BindingState
from interfaces.quiz_service import (
    QUIZ_CAPABILITIES,
    QuizService,
    UnavailableQuizService,
    get_quiz_service,
    set_quiz_service,
)

ROOT = Path(__file__).resolve().parent.parent

#: 在子进程里把 `edge.quiz` 换成一个"模块**在**、但导不出 `QuizStudio`"的替身，
#: 用来验 `_build()` 对两种 `ImportError` 的处置是分开的。
#: ⚠️ 用 `.replace()` 而不是 `%` 格式化：脚本里本来就有 `%` 号。
_BROKEN_IMPORT_PROBE = r'''
import sys, json, types
sys.path.insert(0, __ROOT__)

class _Broken(types.ModuleType):
    """模块在，但取任何属性都抛 ImportError —— 模拟 "cannot import name"。"""
    def __getattr__(self, name):
        raise ImportError("cannot import name " + repr(name) + " from 'edge.quiz'")

sys.modules["edge.quiz"] = _Broken("edge.quiz")

from interfaces.quiz_service import get_quiz_service
s = get_quiz_service()
print(json.dumps({"klass": type(s).__name__, "reason": getattr(s, "reason", "")},
                 ensure_ascii=False))
'''


@pytest.fixture()
def degraded() -> UnavailableQuizService:
    return UnavailableQuizService("测试用的原因")


@pytest.fixture(autouse=True)
def _clean_singleton():
    """每条测试前后都把单例清掉 —— 否则上一条注入的假实现会漏到下一条。"""
    set_quiz_service(None)
    yield
    set_quiz_service(None)


# --------------------------------------------------------------------------
# 降级替身
# --------------------------------------------------------------------------


def test_capabilities_is_empty_when_unavailable(degraded) -> None:
    """★ 不可用时**返回空集**，不是把真实的那组照报一遍。

    前端靠这个字段决定渲不渲染那组按钮。报全了的后果是
    **渲染出一堆点了就报 503 的按钮** —— 老师会以为是自己操作错了。
    """
    assert degraded.capabilities() == set()
    assert QUIZ_CAPABILITIES, "真实现的能力集不该是空的（否则上面那条没意义）"


def test_reads_are_quiet_but_truthful(degraded) -> None:
    """读 / 列表**安静返空** —— 页面能渲染，"暂无数据"是诚实的。"""
    assert degraded.list_bindings() == []
    assert degraded.list_sessions() == []
    assert degraded.is_available() is False


@pytest.mark.parametrize("call", [
    lambda s: s.ask(teacher_open_id="o", class_name="c", stem="s", kind="single_choice",
                    options=["a"], answer_key="A"),
    lambda s: s.submit(open_id="o", raw_answer="A", message_id="m"),
    lambda s: s.stats("z-1"),
    lambda s: s.current_question("o"),
    lambda s: s.bind_student(open_id="o", subject_id="2023001"),
    lambda s: s.confirm_student(teacher_open_id="t", open_id="o"),
    lambda s: s.close_quiz("z-1"),
    lambda s: s.delete_binding("o"),
])
def test_writes_and_point_lookups_raise_explicitly(degraded, call) -> None:
    """★ 写 / "问某一个"**显式抛**，绝不静默。

    静默的两种后果都很难查：

    - `submit` 吞掉 ⟹ 学生以为答上了，老师那边什么也没有，**两边都不报错**
    - `current_question` 返 None ⟹ 路由翻 404「现在没有题目」，
      而真相是服务没起来。**学生被误导成"老师还没出题"**
    """
    with pytest.raises(NotImplementedError) as ei:
        call(degraded)
    assert "尚未就绪" in str(ei.value)


def test_stats_does_not_fake_a_zero_dashboard(degraded) -> None:
    """★★ 统计**不能返回一个"0 人参与"的看板**。

    老师看到"全班都没答"会去催学生——而实际上是服务没起来。
    **等学生 vs 修服务，处置完全相反。**
    """
    with pytest.raises(NotImplementedError):
        degraded.stats("z-1")


def test_the_reason_is_carried_through() -> None:
    """★ 降级时**必须带上原因**。

    只说「不可用」而不说为什么，排查的人只能上盒子猜。
    """
    s = UnavailableQuizService("数据目录建不出来")
    assert "数据目录建不出来" in s.reason
    with pytest.raises(NotImplementedError) as ei:
        s.submit(open_id="o", raw_answer="A", message_id="m")
    assert "数据目录建不出来" in str(ei.value)


def test_a_blank_reason_still_says_something() -> None:
    assert UnavailableQuizService("").reason
    assert UnavailableQuizService().reason


def test_lifecycle_hooks_do_not_raise(degraded) -> None:
    """`start()` / `stop()` 必须是空实现 —— `app.py` 的 lifespan 会一视同仁地调。"""
    assert degraded.start() is None
    assert degraded.stop() is None


# --------------------------------------------------------------------------
# 协议一致性
# --------------------------------------------------------------------------


@pytest.mark.parametrize("impl", [
    lambda: UnavailableQuizService("x"),
    lambda: get_quiz_service(),
])
def test_both_implementations_satisfy_the_protocol(impl) -> None:
    """★ **两个实现都要结构性匹配 `QuizService`。**

    `runtime_checkable` 按**方法名**匹配 —— 少一个、或者改了个名，
    这里会立刻红。而少了它的后果是运行到那一句才 `AttributeError`，
    在一条只有上课时才跑的路径上。
    """
    assert isinstance(impl(), QuizService)


def test_the_real_implementation_is_not_degraded() -> None:
    """`get_quiz_service()` 在没有模型栈的开发机上**必须**给真实现。

    ★ 这条和探针里那条是同一件事的两个入口：这里查的是当前进程，
    探针查的是模型栈被拦光的子进程。
    """
    assert not isinstance(get_quiz_service(), UnavailableQuizService)
    assert get_quiz_service().name == "edge-quiz"


def test_get_quiz_service_never_raises() -> None:
    """★ **绝不抛异常** —— 它抛出去就是 `/api/status` 500，
    一个课堂问答的问题让老师的知识库页面也打不开。
    """
    set_quiz_service(None)
    assert get_quiz_service() is not None


def test_injecting_a_service_replaces_the_singleton() -> None:
    """测试注入假实现、将来手工装配都走它。"""
    fake = UnavailableQuizService("注入的")
    set_quiz_service(fake)
    assert get_quiz_service() is fake
    set_quiz_service(None)
    assert get_quiz_service() is not fake


# --------------------------------------------------------------------------
# `_build()` 的两种 ImportError 分开报
# --------------------------------------------------------------------------


def test_build_does_not_confuse_missing_module_with_broken_import(tmp_path) -> None:
    """★ 两种 `ImportError` 的**处置是反的**，必须分开报。

    - `ModuleNotFoundError` —— 模块**根本不在**，给安装命令是对的
    - 普通 `ImportError`（"cannot import name"）—— 模块**在**，
      但导不出那个名字。这时给安装命令是**指错方向**：
      照着敲一遍不会有任何变化，因为模块本来就在

    混成一条的话，`edge/quiz.py` 里一个拼错的 import 会被当成
    「没装依赖」，变成一条查不出来的暗病。

    这里用一个子进程把 `edge.quiz` 弄成"存在但导不出名字"来验——
    在父进程里改 sys.modules 会影响别的测试。
    """
    script = _BROKEN_IMPORT_PROBE.replace("__ROOT__", repr(str(ROOT)))
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True,
                          text=True, encoding="utf-8", cwd=str(ROOT), timeout=120,
                          env={"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
                               "GONGZHI_DATA_DIR": str(tmp_path / "data")})
    if proc.returncode != 0:
        pytest.fail(f"子进程失败：\n{proc.stdout}\n{proc.stderr}")
    import json

    out = json.loads(proc.stdout)
    assert out["klass"] == "UnavailableQuizService"
    # ★ 不能提"pip install"——那会把排查的人引到错方向
    assert "pip install" not in out["reason"], (
        "把'模块里的 import 写错'误报成了'没装依赖'：%s" % out["reason"]
    )


def test_service_does_not_touch_redis_or_mysql(tmp_path) -> None:
    """这一层只用 SQLite。★ 钉的是"顺手接个缓存/队列"这类改动。

    盒子上那两个是**厂商的**容器（见 `工智助手-盒子实测`），
    接上去等于把我们的功能挂到别人的依赖上。
    """
    from edge.quiz import QuizStudio
    from edge.store import Store

    studio = QuizStudio(store=Store(tmp_path / "d"))
    assert studio.is_available() is True
    assert studio.capabilities() == set(QUIZ_CAPABILITIES)
    # 能力集里不该出现任何指向外部依赖的名字
    for forbidden in ("redis", "mysql", "queue", "worker"):
        assert not any(forbidden in c for c in studio.capabilities())
