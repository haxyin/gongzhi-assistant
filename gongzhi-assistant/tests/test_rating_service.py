"""`interfaces/rating_service.py` —— 降级契约与读写划分。

（编排本身在 `tests/test_student_import.py`，路由在 `tests/test_rating_api.py`。）

这里钉的每一件事，**错了都不报错**，只表现成"页面上一片空白"或"人不见了"：

- `get_rating_service()` 抛出去 → `/api/status` 500，**评级的问题让概览页也打不开**
- 降级时读接口抛异常 → 页面渲染不出来
- 降级时「问某一个」的接口返回 `None` → 路由翻成 **404「没这个学生」**，
  等于告诉老师**这个人不存在**（人明明在名册里，只是后端没起来）
- 降级时 `compute` 返回一个 0 分 → **凭空编一个要影响评优的数字**

★ 还有一个**这一层独有**的：协议加了方法、占位实现忘了补。
`isinstance` 只查方法的**有无**不查签名，所以这条能抓住；抓不住的话症状是
路由层在**降级之后**才 `AttributeError`，那时错误信息里已经看不出
"是因为后端没起来"。

跑法：.venv/Scripts/python.exe -m pytest tests/test_rating_service.py -q
"""

from __future__ import annotations

import sys
import types

import pytest

from contracts import RatingConfig, StudentProfile, Term
from interfaces.rating_service import (
    RatingService,
    UnavailableRatingService,
    get_rating_service,
    set_rating_service,
)

_TERM = Term(year=2026, half=1)
_PROFILE = StudentProfile(student_id="S-1", name="张三")


@pytest.fixture(autouse=True)
def _clean_singleton():
    """每个用例前后都清掉单例——不然一个用例注入的假实现会漏给下一个。"""
    set_rating_service(None)
    try:
        yield
    finally:
        set_rating_service(None)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """★ 把数据目录指到临时目录。

    `RatingStudio()` **会跑数据库迁移**（`Store(data_dir)`）。不隔离的话，
    这一整个文件就在**开发机 `data/`** 上建表——那正是
    「绝不在生产/开发数据库上构造 `Store()`」那条纪律要避免的事。
    """
    monkeypatch.setenv("GONGZHI_DATA_DIR", str(tmp_path / "data"))
    yield tmp_path / "data"


# ── 协议与降级实现 ────────────────────────────────────────────────

def test_unavailable_impl_satisfies_the_protocol() -> None:
    """★ 占位实现必须**真的**满足协议。

    `isinstance` 只查方法的**有无**。所以只要有人加了一个协议方法却忘了在
    `UnavailableRatingService` 上补一个，这里就会红——否则症状是路由层在
    **降级之后**才 `AttributeError`，那时错误信息里已经看不出
    "是因为少了 `edge/`"。
    """
    assert isinstance(UnavailableRatingService(), RatingService)


def test_the_real_impl_satisfies_the_protocol(_isolated_data_dir) -> None:
    """★ 真实现也得满足，方向相反：协议加了方法而 `RatingStudio` 没跟上。"""
    assert isinstance(get_rating_service(), RatingService)


def test_get_rating_service_never_raises(_isolated_data_dir) -> None:
    """★ `get_rating_service()` 必须**总能返回一个对象**，绝不抛异常。

    它抛出去的后果是 `/api/status` 500——一个评级的问题让老师的
    概览页也打不开。
    """
    service = get_rating_service()
    assert isinstance(service, RatingService)


def test_rating_without_the_model_stack_is_available(_isolated_data_dir) -> None:
    """★★ 评级**不依赖知识库、不依赖模型栈**——开发机上就得是**真实现**。

    这是评级与教案最要紧的一处不同（见模块 docstring）。教案
    `_build()` 第一件事是问知识库，知识库不可用就整体降级；**评级没有那一步，
    一个字都不许加**。

    钉住的退化有两条，而且两条都**只在开发机/盒子上症状不同**：

    1. 有人在 `_build()` 里顺手加一句「先问知识库」——盒子上模型栈一坏，
       评级就跟着降级，而它本来完全不受影响；
    2. 有人在 `edge/rating.py` **顶层**加一句模型相关的 import
       （比如图省事 `import numpy`）——于是 `ImportError` 兜底被触发，
       评级在**任何**没装模型栈的机器上静默变成空页面。

    ⚠️ 第二条是这条测试**唯一**能抓住的形式：`tests/test_kb_imports.py` 的
    子进程探针只拦`MODEL_DEPS` 里点名的几个模块，拦不住别的。
    """
    service = get_rating_service()
    assert not isinstance(service, UnavailableRatingService), (
        "开发机上（无模型栈）评级降级了——它本来一行模型依赖都不该有。"
        f"理由：{getattr(service, 'reason', '')}"
    )
    assert service.is_available() is True
    assert "rating" in service.capabilities()


def test_capabilities_match_between_the_two_impls(_isolated_data_dir) -> None:
    """★ 协议注释里点名的那七项，真实现必须一条不少地报出来。

    少报一条的症状是**按钮不见了**——老师不会说"能力声明缺了 appeal"，
    他只会说"我发起不了申诉"，而页面上什么错都没有。
    """
    assert get_rating_service().capabilities() >= {
        "roster", "records", "rating", "explain", "appeal", "config",
        "import",
    }


def test_unavailable_reason_is_a_sentence_and_keeps_the_root_cause() -> None:
    """★ 默认理由得是一句人话；给了具体原因要**原样带上**。

    空理由会让前端弹出一个空提示框；吞掉根因（数据目录建不出来 /
    `edge` 没部署）则让排查的人只能上盒子猜。
    """
    assert UnavailableRatingService().reason.strip()
    service = UnavailableRatingService("数据目录不可写")
    assert "数据目录不可写" in service.reason
    with pytest.raises(NotImplementedError, match="数据目录不可写"):
        service.get_config()


def test_missing_edge_package_falls_back_and_names_the_module(monkeypatch) -> None:
    """★★ `edge/` 没部署 → 降级，且**把缺的模块名写进 reason**。

    不写模块名的话，`edge/rating.py` 里一个拼错的 import 会被当成
    「没装依赖」，变成一条查不出来的暗病。

    ★ 用**真的** `ImportError` 触发（塞一个没有 `RatingStudio` 的假模块），
    而不是 monkeypatch 掉 `_build` —— 后者测的是测试自己。
    """
    from interfaces.rating_service import _build

    monkeypatch.setitem(sys.modules, "edge.rating", types.ModuleType("edge.rating"))
    service = _build()
    assert isinstance(service, UnavailableRatingService)
    assert "edge.rating" in service.reason
    assert "RatingStudio" in service.reason, (
        f"没指名缺的是什么，排查的人只能猜：{service.reason!r}"
    )
    # ★ 这一支**不该**给安装命令：模块在，问题在源码里。照着敲一遍
    #   `pip install -e .` 不会有任何变化，老师只会以为"装了也没用"。
    assert "pip install" not in service.reason, (
        f"把源码里的 import 错误指成「没装依赖」了：{service.reason!r}"
    )


class _HideRating:
    """让 `edge.rating` 导入时抛 `ModuleNotFoundError`。

    ⚠️ **不能**靠「把 `edge` 换成一个 `__path__` 为空的假包」来造这个场景。
    本项目是 **editable 安装**，`sys.meta_path` 末尾那个
    `_EditableFinder` 是**按名字解析子模块**的，根本不看父包的 `__path__`
    ——于是 `from edge.rating import RatingStudio` 照样成功（实测）。
    直接在 `find_spec` 里抛才是真的模拟"这个模块不在这台机器上"。
    """

    def find_spec(self, name, path=None, target=None):
        if name == "edge.rating":
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


def test_a_missing_module_gets_the_install_hint(monkeypatch) -> None:
    """★★ 「模块不在」和「模块在但导不出名字」**处置是反的**，必须分开报。

    这一条是上一条的配套（「只钉一边都是假绿」）：只有两边都钉住，
    才说明这个分支**真的在分支**，而不是碰巧两条路都写对了。

    ★ 这一条同时就是**盒子上没部署 `edge/` 时的样子**；上一条是
      「`edge/rating.py` 里 import 写错了」的样子。
    """
    from interfaces.rating_service import _build

    monkeypatch.setattr(sys, "meta_path", [_HideRating(), *sys.meta_path])
    monkeypatch.delitem(sys.modules, "edge.rating", raising=False)

    service = _build()
    assert isinstance(service, UnavailableRatingService)
    assert "edge.rating" in service.reason
    assert "pip install" in service.reason, (
        f"模块真的不在时该给安装提示，实际是：{service.reason!r}"
    )


def test_a_broken_constructor_falls_back_instead_of_taking_the_app_down(
    monkeypatch,
) -> None:
    """★★ 构造抛异常也必须降级——**这一层兜底不能省**。

    `RatingStudio()` 的构造会跑数据库迁移。它抛出去的话，**整个应用都起不来**：
    评级的一个库文件权限问题，让老师的知识库页面也打不开。
    宁可降级成「不可用 + 原因」，也不能让首页 500。
    """
    from interfaces.rating_service import _build

    module = types.ModuleType("edge.rating")

    class Exploding:
        def __init__(self) -> None:
            raise PermissionError("库文件不可写")

    module.RatingStudio = Exploding          # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge.rating", module)

    service = _build()
    assert isinstance(service, UnavailableRatingService)
    assert "PermissionError" in service.reason, (
        f"吞掉了异常类型，排查时会少一条最关键的线索：{service.reason!r}"
    )
    assert "库文件不可写" in service.reason


# ── ★★ 读写划分：每一种方法都得站队，一个都不许漏 ────────────────────
#
# 这三张表就是这条纪律的**全部内容**，而且它们要满足一个硬条件：
# 合起来必须**恰好等于**协议上的公开方法集。
# 少一个 → 有人加了协议方法却没在这里站队，测试当场红。
#
# ⚠️ 这也是本文件最值钱的一条：新增接口时最容易犯的错就是
#   「给它写了个 `return None`」——那在路由里就是 404「没这个人」。

#: 安静返空：**确定性的列表**才可以。返回空集合说的是"列表是空的"，
#: 这个事实在后端不可用时**是真的**。
_QUIET: dict[str, tuple[tuple, dict]] = {
    "list_students": ((), {}),
    "list_classes": ((), {}),
    "records_for": (("S-1",), {}),
    "list_appeals": ((), {}),
    "list_imports": ((), {}),
    "import_rows": (("I-1",), {}),
    "config_versions": ((), {}),
    "compute_all": ((_TERM,), {}),
    # 诊断口子：读不出来时「一条坏行都没有」是真的（连表都读不到）。
    "unreadable_rows": ((), {}),
}

#: 显式报错：**写接口**，加上**「问某一个」的接口**。
#:
#: ★ 后者为什么归这边：返回 `None` 到了路由里就是 **404「没这个学生」**
#: ——那是在告诉老师这个人不存在。人明明在名册里，只是后端没起来。
_RAISING: dict[str, tuple[tuple, dict]] = {
    "get_config": ((), {}),
    # 假版本号比 `None` 更糟：它会一路写进 `RatingAppeal.rating_config_version`
    # 存起来，变成一条**查不到版本的申诉留痕**。
    "config_version": ((), {}),
    "get_config_version": (("prd-v1.0-default",), {}),
    "get_student": (("S-1",), {}),
    "get_appeal": (("A-1",), {}),
    "get_import": (("I-1",), {}),
    # 全 0 的计数会让「确认本批」按钮**变成可以点的**——老师点下去得到
    # 一次成功返回，而什么都没有发生。
    "import_counts": (("I-1",), {}),
    # ★★ 编一个 0 分是最坏的一种谎：0 分 + D 等要影响评优，
    #    而它凭空出现在页面上，看不出是假的。
    "compute": ((_PROFILE, _TERM), {}),
    "compute_one": (("S-1", _TERM), {}),
    "explain": (("S-1", _TERM), {}),
    "build_record": (("academic",), {}),
    "upsert_student": ((_PROFILE,), {}),
    "delete_student": (("S-1",), {}),
    "add_record": ((None,), {}),
    "delete_record": (("R-1",), {}),
    "save_config": ((RatingConfig(),), {}),
    "file_appeal": (("S-1", _TERM), {"reason": "成绩算错了"}),
    "resolve_appeal": (("A-1",), {"state": "resolved"}),
    # 写路径的第一跳：在这儿返一对 id/路径，路由会把文件存下来，
    # 然后 `stage_import` 抛出去——盘上就留下一份**没人管的、
    # 带姓名学号的表格**。宁可在读文件之前就断掉。
    "allocate_import": (("成绩.xlsx",), {}),
    "stage_import": (("I-1",), {"filename": "成绩.xlsx", "kind": "scores"}),
    "reparse_import": (("I-1",), {"column_map": {}}),
    "resolve_rows": (("I-1", []), {}),
    "confirm_import": (("I-1",), {}),
    "discard_import": (("I-1",), {}),
}

#: 状态与生命周期。这三类既不算「读接口」也不算「写接口」，
#: 但它们**也必须站队**，不然上面那条"恰好等于"的断言会因为漏掉它们而假红。
_STATUS: dict[str, tuple[tuple, dict]] = {
    "capabilities": ((), {}),
    "is_available": ((), {}),
    "start": ((), {}),
    "stop": ((), {}),
}


def _protocol_methods() -> set[str]:
    """协议上的公开方法名。

    ⚠️ 用 `dir()` 而不是 `typing` 的内部属性（`__protocol_attrs__` 之类）：
    那些是私有的，盒子上的 Python 3.10 与开发机的 3.12 未必同名。
    """
    return {n for n in dir(RatingService) if not n.startswith("_")}


def test_every_protocol_method_is_classified() -> None:
    """★★★ 协议上的每一个方法都必须站队，**一个都不许漏**。

    这是本文件里**唯一**能抓住下面这种改动的测试：有人加了接口，
    在 `UnavailableRatingService` 上补了个 `return None` ——
    签名对得上、类型检查过、`isinstance` 也过，然后在降级时
    把一个不存在的学生报成 404。

    `name` 不在 `dir()` 里（它是注解不是方法），所以不用排除。
    """
    classified = set(_QUIET) | set(_RAISING) | set(_STATUS)
    assert classified == _protocol_methods(), (
        f"没站队的方法：{sorted(_protocol_methods() - classified)}；"
        f"多出来的（协议上已经没有）：{sorted(classified - _protocol_methods())}"
    )
    # 三张表之间不许有重叠——一个方法只能有一种处置
    assert not set(_QUIET) & set(_RAISING)
    assert not set(_QUIET) & set(_STATUS)
    assert not set(_RAISING) & set(_STATUS)


@pytest.mark.parametrize("name", sorted(_QUIET))
def test_quiet_methods_return_empty_instead_of_raising(name: str) -> None:
    """读接口**安静地返回空**——页面要能正常渲染，不是弹一个红框。

    「后端不可用」这件事 `/api/rating/status` 已经如实说过了；列表再抛一次，
    老师看到的是一整屏红色报错，而不是「不可用 + 原因」+ 一个空表格。
    """
    args, kwargs = _QUIET[name]
    assert getattr(UnavailableRatingService(), name)(*args, **kwargs) == []


@pytest.mark.parametrize("name", sorted(_RAISING))
def test_raising_methods_raise_with_the_reason(name: str) -> None:
    """写/查接口**显式报错**，且错误里带原因。

    静默成功会让老师以为"点了保存、其实没写"——一个「回了 200、一个字节
    没落库」的界面是最坏的一种谎。
    """
    args, kwargs = _RAISING[name]
    service = UnavailableRatingService("数据目录不可写")
    with pytest.raises(NotImplementedError, match="数据目录不可写"):
        getattr(service, name)(*args, **kwargs)


def test_status_methods_answer_without_a_backend() -> None:
    """状态与生命周期**必须能调**——`/status` 和 `lifespan` 每次都会调它们。

    抛出去就等于整个应用起不来，而它们本来不需要任何后端。
    """
    service = UnavailableRatingService()
    assert service.is_available() is False
    # ★ 空集，**不是**照列一份：前端靠 `capabilities()` 决定藏哪些按钮，
    #   照列的话老师会看到一排点下去就报 503 的入口。
    assert service.capabilities() == set()
    assert service.start() is None
    assert service.stop() is None


def test_capabilities_is_empty_on_the_unavailable_impl_but_full_here(
    _isolated_data_dir,
) -> None:
    """★ 「只钉一边都是假绿」：两边一起钉，才说明这个字段**真的在区分**状态。

    只断言降级侧为空的话，一个永远返回 `set()` 的实现也能通过。
    """
    assert UnavailableRatingService().capabilities() == set()
    assert get_rating_service().capabilities() != set()


# ── 单例 ──────────────────────────────────────────────────────────

def test_set_rating_service_overrides_the_singleton() -> None:
    """测试注入假实现靠它。`get_*` 必须拿到**同一个**对象。"""
    fake = UnavailableRatingService("这是注入的")
    set_rating_service(fake)
    assert get_rating_service() is fake


def test_singleton_is_stable_across_calls(_isolated_data_dir) -> None:
    """没有注入时反复调也只有一个实例——每次都新建会反复建目录、跑迁移。"""
    assert get_rating_service() is get_rating_service()


def test_setting_none_rebuilds(monkeypatch) -> None:
    """传 `None` 清掉单例，下次重新构造（测试的 `_clean_singleton` 就靠它）。

    ★ 用假 `edge.rating` 验，**不要**真构造：这条要的是"重新走了一遍
    `_build()`"，而真构造会在开发机 `data/` 上跑一次迁移。
    """
    module = types.ModuleType("edge.rating")
    made: list[str] = []

    class Fake:
        def __init__(self) -> None:
            made.append("built")

    module.RatingStudio = Fake             # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "edge.rating", module)

    first = get_rating_service()
    assert get_rating_service() is first
    assert len(made) == 1, "单例没生效，反复构造"

    set_rating_service(None)
    assert get_rating_service() is not first
    assert len(made) == 2
