"""课中私聊作答服务接口。

**应用层只能通过 `get_quiz_service()` 拿接口，不允许直接 import `edge.*`。**
形状严格照搬 `rating_service.py` / `lesson_service.py`。

---

## ★ 与教案服务最大的不同：这一层**不依赖知识库，也不依赖模型栈**

`lesson_service._build()` 第一件事是问知识库（教案复用检索），知识库不可用就降级。
**这里没有那一步，一个字都不许加。**

理由：客观题判分是纯规则字符串匹配（`edge/quiz.py` 的 `normalize_answer` /
`judge_answer`，**没有 LLM、没有网络**），落库是 SQLite。
**整条链上一行 numpy / onnxruntime / 云端调用都没有。**

直接后果，而且是**真实部署才能验证的好处**：盒子上模型栈坏了、嵌入模型没下完、
后厂云断了——教案和批改全趴下，**课堂问答照常能答**。
上课铃响了学生就在等着，这个功能不该跟着模型一起死。

所以 `_build()` 的 `ImportError` 兜底**只可能被一种情况触发**：
`edge/` 整个没部署，或者 `edge/quiz.py` 顶层多了一句模型相关的 import。
**后者是这层最该防的退化**——有人为了"以后要判简答题"在顶上写一句
`import numpy`，盒子上没事，开发机上课堂问答就直接降级了，
而症状是「作答页面全空」而不是报错。
`tests/test_kb_imports.py` 的模块名清单里有 `quiz`，就是钉这个的。

---

## ★★ 降级时的读写划分（照 `kb_service.py` 的规矩）

- **读 / 列表** → 安静地返空（页面能渲染，"暂无数据"是诚实的）
- **问某一个 / 写** → 显式抛 `NotImplementedError`

判据是**返回一个假值会不会骗人**：

- `list_bindings()` 返 `[]` —— 不骗人，"没有绑定"是当前真相
- `stats()` 返一个"0 人参与"的看板 —— **骗人**：老师会以为全班都没答，
  而实际上是服务没起来。这两种情况的处置完全不同（等学生 vs 修服务）
- `submit()` 静默吞掉 —— **最坏**：学生以为答上了，老师那边什么也没有

    （仓里已有同一条判据：`UnavailableRatingService.compute` 不许返回 0 分，
      `deletion_preview` 不许返回 None，都是同一个理由。）
"""
from __future__ import annotations

import threading
from typing import Any, Protocol, runtime_checkable

from contracts.classroom import (
    ActiveQuiz,
    AnswerOutcome,
    BindingRole,
    BindingState,
    FeishuBinding,
    LiveDashboard,
    QuizAnswerView,
)

__all__ = [
    "QuizService",
    "UnavailableQuizService",
    "get_quiz_service",
    "set_quiz_service",
]

#: 能力声明。★ 粒度照 `edge/ingest.py` 的 `{"ingest", "search", ...}`——
#: **每条对应一组前端门控 UI**，不是按方法数铺开。
#: 多报一条的代价是前端渲染出一个点了就报 503 的按钮。
QUIZ_CAPABILITIES = frozenset({"quiz", "ask", "answer", "stats", "bind"})


@runtime_checkable
class QuizService(Protocol):
    """课中私聊作答服务协议。出题 / 作答 / 绑定 / 统计都走这里。"""

    name: str

    def capabilities(self) -> set[str]:
        """能力声明，见 `QUIZ_CAPABILITIES`。不可用时返回**空集**。"""

    def is_available(self) -> bool:
        """数据目录与库文件是否就绪。**不加载任何模型**（见模块 docstring）。"""

    def start(self) -> None:
        """生命周期钩子。**空实现**——这一层没有后台 worker。"""

    def stop(self) -> None:
        """见 `start()`。"""

    # ── 老师侧 ──────────────────────────────────────────────

    def ask(
        self, *, teacher_open_id: str, class_name: str, stem: str, kind: str,
        options: list[str], answer_key: str | None,
        explanation: str | None = None, course_id: str | None = None,
    ) -> ActiveQuiz:
        """出一道题，**并顶掉这个班上一道活跃题**。

        ⚠️ 不是已确认的老师就抛（`edge.quiz.NotATeacher`）——
        这是 M2 的那道门槛，没有它"谁私聊机器人谁就能给全班出题"。
        """

    def close_quiz(self, session_id: str) -> bool:
        """关掉一次出题。返回是否真改到了（`False` = 已经关过了）。"""

    def confirm_student(
        self, *, teacher_open_id: str, open_id: str, subject_id: str | None = None
    ) -> int:
        """老师确认一条学生绑定，**并回填 + 补判**他之前的作答。返回补判条数。

        ★ `subject_id` 可选：老师可以**改正**学生报错的学号。
        这正是"待确认"存在的意义，不是走个过场。
        """

    def list_bindings(
        self, *, role: BindingRole | None = None, state: BindingState | None = None
    ) -> list[FeishuBinding]:
        """绑定列表。降级时安静返空。"""

    def delete_binding(self, open_id: str) -> bool:
        """解除一条绑定。⚠️ **已有的作答不动**——删它们等于篡改历史。"""

    # ── 学生侧（主链路）──────────────────────────────────────

    def bind_student(
        self, *, open_id: str, subject_id: str, display_name: str | None = None
    ) -> FeishuBinding:
        """学生报学号 → 落一条**待确认**的绑定。

        ★ 学号必须先在名册里，否则抛（`edge.quiz.StudentNotFound`）：
        学号错了的话后面每一步都会错，**而最糟的是它不报错**。
        """

    def current_question(self, open_id: str) -> ActiveQuiz:
        """这个学生现在该答哪道题。

        没绑定 / 没有活跃题 → 抛对应领域异常（**都是正常状态，不是错误**）。
        """

    def submit(
        self, *, open_id: str, raw_answer: str, message_id: str
    ) -> AnswerOutcome:
        """学生作答 —— **整条链路的主入口**。

        ★ 幂等由 `message_id` 保证（飞书事件是「至少一次」）。
        ★ 归不了就说"没看懂"并**落库但不判**，绝不猜。
        """

    # ── 统计 ────────────────────────────────────────────────

    def stats(self, session_id: str) -> LiveDashboard:
        """老师看的统计。★ **分母是名册人数**，不是答题人数。"""

    def answers(self, session_id: str) -> list[QuizAnswerView]:
        """**逐人明细**（含姓名）。⚠️ 含个体学生数据，**只给工作台**。

        飞书那条链回给模型的是**聚合数字**——逐人明细一发进聊天
        就经过厂商云 LLM 了。这两条出口在类型上就是分开的。"""

    def list_sessions(self, *, class_name: str | None = None) -> list[ActiveQuiz]:
        """历史出题。降级时安静返空。"""


class UnavailableQuizService:
    """课中问答不可用时的替身。**读写划分见模块 docstring。**"""

    name = "unavailable-quiz"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or "课中问答后端尚未就绪。"

    def capabilities(self) -> set[str]:
        # ★ 空集：前端据此不渲染那组按钮，而不是渲染出来、点了才报错。
        return set()

    def is_available(self) -> bool:
        return False

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    # ── 读 / 列表：**安静返空** ────────────────────────────

    def list_bindings(
        self, *, role: BindingRole | None = None, state: BindingState | None = None
    ) -> list[FeishuBinding]:
        return []

    def list_sessions(self, *, class_name: str | None = None) -> list[ActiveQuiz]:
        return []

    def answers(self, session_id: str) -> list[QuizAnswerView]:
        # ★ 读：安静返空。页面显示"暂无明细"是诚实的——
        #   而 `stats` 那边**不能**这么干（返 0 人参与会骗老师）。
        return []

    # ── 问某一个 / 写：**显式抛** ──────────────────────────

    def ask(self, **kwargs: Any) -> ActiveQuiz:
        self._unavailable()

    def close_quiz(self, session_id: str) -> bool:
        self._unavailable()

    def confirm_student(self, **kwargs: Any) -> int:
        # ★ 绝不能"回一个成功、其实一条没确认"——老师会以为处理完了。
        self._unavailable()

    def delete_binding(self, open_id: str) -> bool:
        self._unavailable()

    def bind_student(self, **kwargs: Any) -> FeishuBinding:
        self._unavailable()

    def current_question(self, open_id: str) -> ActiveQuiz:
        # ★ 不能返回 None：那在路由里就是 404「现在没有题目」，
        #   而真相是"服务没起来"——学生会被误导成"老师还没出题"。
        self._unavailable()

    def submit(self, **kwargs: Any) -> AnswerOutcome:
        # ★★ 这条最不能静默：吞掉的话，学生以为答上了，
        #    老师那边什么也没有，而**两边都不会发现**。
        self._unavailable()

    def stats(self, session_id: str) -> LiveDashboard:
        # ★★ 不能返回一个"0 人参与"的看板：老师会以为全班都没答，
        #    而实际上是服务没起来。**等学生 vs 修服务，处置完全不同。**
        self._unavailable()

    def _unavailable(self) -> None:
        # 带上 `reason`——构造失败的原因（数据目录建不出来 / 库文件权限不对 /
        # `edge` 没部署）比一句笼统的「尚未就绪」有用得多。
        raise NotImplementedError(f"课中问答功能尚未就绪：{self.reason}")


_service: QuizService | None = None
_service_lock = threading.Lock()


def _build() -> QuizService:
    """构造真实实现。**这里是全项目唯一允许知道 `edge.quiz` 存在的地方**。

    延迟到第一次调用才构造，不在 import 时构造 —— `QuizStudio()` 会建数据目录，
    那是 import 的副作用，不该发生在一个「只是被 import 到」的模块上。

    ⚠️ **两层兜底，都不能省**（同 `rating_service._build`）：

    - `ImportError` —— `edge/` 整个没部署，或 `edge/quiz.py` 顶层混进了
      模型相关的 import（见模块 docstring：**这是本层最该防的退化**）
    - 构造抛异常 —— 数据目录建不出来、库文件权限不对

    第二层尤其重要：`QuizStudio()` 的构造会跑**数据库迁移**
    （`Store(data_dir)`）。如果它抛出去，**整个应用都起不来**——
    课堂问答的问题让老师的知识库页面也打不开。

    ★ 这里**没有**「先问知识库」那一步（教案有），刻意的：判分是纯规则，
    不依赖检索。加上的话，盒子上模型栈一坏，课堂问答就跟着降级——
    而它本来完全不受影响。
    """
    try:
        from edge.quiz import QuizStudio
    except ImportError as exc:
        # ★★ 两种 ImportError 的**处置是反的**，所以要分开报：
        #
        # 1. `ModuleNotFoundError` —— 那个模块**根本不在**。给安装命令是对的。
        # 2. 普通 `ImportError`（"cannot import name X from Y"）—— 模块**在**，
        #    但它导不出那个名字。这时给安装命令是**指错方向**：照着敲一遍
        #    不会有任何变化，因为模块本来就在，问题在源码里。
        #
        # 混成一条的话，`edge/quiz.py` 里一个拼错的 import 会被当成
        # 「没装依赖」，变成一条查不出来的暗病。
        missing = getattr(exc, "name", "") or "edge.quiz"
        if isinstance(exc, ModuleNotFoundError):
            return UnavailableQuizService(
                f"课堂问答后端不可用：找不到模块 {missing}。"
                '在盒子上装：venv/bin/pip install -e ".[local]"'
            )
        return UnavailableQuizService(
            f"课堂问答后端不可用：{missing} 导入失败（{exc}）。"
            "多半是 edge/quiz.py 里有个 import 写错、或它依赖的东西没装。"
        )
    try:
        return QuizStudio()
    except Exception as exc:
        return UnavailableQuizService(
            f"课堂问答初始化失败：{exc.__class__.__name__}: {exc}"
        )


def get_quiz_service() -> QuizService:
    """应用层获取课堂问答服务的唯一入口。

    构造失败时返回 `UnavailableQuizService`，**不抛异常**——
    应用要能起来，只是课堂问答显示为不可用。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = _build()
    return _service


def set_quiz_service(service: QuizService | None) -> None:
    """替换服务实例。测试注入假实现、以及将来手工装配时用。

    传 `None` 会把单例清掉，下次 `get_quiz_service()` 重新构造。
    """
    global _service
    with _service_lock:
        _service = service
