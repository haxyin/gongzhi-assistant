"""导入纪律的回归测试。

## 这条纪律是什么

`edge/*` 里的模型依赖（onnxruntime / tokenizers / rapidocr / Pillow）
**只能写在函数体内部**，顶层只放 `typing` / `dataclasses` 这类。

理由是 `interfaces/kb_service.py` 的行为约定：

> 任何没有模型栈的机器上，应用照常起，只是知识库显示为不可用。

## ★ 为什么值得专门写一个文件盯着它

这条纪律**只要一行代码就能破坏**——有人在 `edge/__init__.py` 顶层加一句
`import onnxruntime` 就够了。破坏之后的现象是：

- 症状出现在**别处**：`/api/status` 500、应用起不来
- 报错信息是 `ModuleNotFoundError: No module named 'onnxruntime'`，
  跟「概览页打不开」看起来毫无关系
- 在开发机上**永远不会发生**（开发机也装了 numpy），只在盒子上炸

所以用一个子进程 + 导入拦截器做**行为级**验证，而不是靠人肉 review。

## 两种验证方式，缺一不可

1. **行为级**（子进程 + 拦截器）：真的没有模型依赖也能 import 全部模块、
   拿到服务对象。这比静态检查强得多——静态检查只看得到字面量。
2. **静态级**：`web/` 层不许出现任何 `edge` 导入。这条是**分层**纪律，
   跟依赖装没装没关系，得看源码。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# 这些都是「盒子上才有」的。开发机上刻意不装。
#
# ⚠️ `pptx` / `docx` / `lxml` 是 2026-09-28 加进来的。加之前它们**碰巧**也被拦住
#    ——`python-pptx` 传递依赖 `PIL`，`python-docx` 传递依赖 `lxml`，
#    而 `edge/export.py` 一旦在顶层 `import pptx`，探针会在**导入 pptx 那一句**
#    就抛 `ImportError`，看起来"测到了"。但那是**巧合**：哪天 python-pptx 换掉
#    图像处理后端、不再依赖 Pillow，这条保证就**无声消失**了。
#    显式列进来之后，断言从"碰巧拦住"变成"**必须**拦住"，只会更强——
#    `__import__` 抛的 `ModuleNotFoundError` 是 `ImportError` 的子类，探针行为不变。
MODEL_DEPS = (
    "onnxruntime", "tokenizers", "rapidocr_onnxruntime", "PIL", "cv2",
    "pptx", "docx", "lxml",
)


_PROBE = r'''
import sys, os, json

BLOCKED = %(blocked)r

class Blocker:
    """只拦这几个顶层模块名。**不拦子模块**——拦了会把别的包搞坏。"""
    def find_module(self, name, path=None):
        return self.find_spec(name, path)
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"blocked by test: {name}")
        return None

sys.meta_path.insert(0, Blocker())

# 先自证拦截器真的生效——不然整个探针是空转的
probe = {}
for name in BLOCKED:
    try:
        __import__(name)
        probe[name] = "REACHABLE"
    except ImportError:
        probe[name] = "blocked"

import importlib, pkgutil
import edge

# 1) 每个 edge 子模块都必须能 import
loaded = []
for mod in pkgutil.iter_modules(edge.__path__):
    importlib.import_module("edge." + mod.name)
    loaded.append(mod.name)

# 2) 应用层拿服务的入口必须能用，且不抛异常
from interfaces.kb_service import get_kb_service
service = get_kb_service()

# 3) ★ 评级同理。**它跟知识库在这一步的期望正好相反**：模型栈被拦光之后，
#    知识库**应该**降级，而评级**应该照常是真实现**——评级只用一个 SQLite
#    文件，一个模型都不碰（见 `interfaces/rating_service.py`）。
#    同一个探针里同时问这两个，两边就互为反向守卫：
#    少了任何一边，「把降级写死」或「让评级偷偷依赖模型」都能空洞地通过。
from interfaces.rating_service import get_rating_service
rating = get_rating_service()

# 4) ★ 课堂问答**也站在评级这一边**：客观题判分是纯规则字符串匹配，
#    落库是 SQLite，一个模型都不碰。模型栈被拦光之后它**必须**照常是真实现。
#    （上课铃响了学生就在等着，这个功能不该跟着模型一起死。）
from interfaces.quiz_service import get_quiz_service
quiz = get_quiz_service()

print(json.dumps({
    "probe": probe,
    "loaded": sorted(loaded),
    "service": type(service).__name__,
    "available": bool(service.is_available()),
    "rating_service": type(rating).__name__,
    "rating_available": bool(rating.is_available()),
    "quiz_service": type(quiz).__name__,
    "quiz_available": bool(quiz.is_available()),
    "leaked": sorted(n for n in BLOCKED if n in sys.modules),
}, ensure_ascii=False))
'''


@pytest.fixture()
def probe_result(tmp_path):
    """在子进程里 import 全部 edge 模块，并拦截所有模型依赖。"""
    env = {
        "PYTHONPATH": str(ROOT),
        "GONGZHI_DATA_DIR": str(tmp_path / "data"),
        # 清掉继承来的，避免父进程的 sys.path 影响结果
        "PYTHONIOENCODING": "utf-8",
    }
    script = _PROBE % {"blocked": MODEL_DEPS}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, encoding="utf-8", env=env,
        cwd=str(ROOT), timeout=120,
    )
    if proc.returncode != 0:
        pytest.fail(
            "子进程探针失败——多半是有 edge 模块在**顶层**导入了模型依赖。\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    import json

    return json.loads(proc.stdout)


def test_the_blocker_actually_blocks(probe_result):
    """★ 先证明探针不是空转的。

    拦截器没生效的话，下面几条测试全部会「通过」，
    而它们其实什么都没验证——这比不测更糟。
    """
    blocked = probe_result["probe"]
    assert set(blocked) == set(MODEL_DEPS)
    # 开发机上这几个本来就装不上，所以全部应该是 blocked
    assert all(v == "blocked" for v in blocked.values()), (
        f"拦截器没拦住：{blocked}"
    )


def test_every_edge_module_imports_without_the_model_stack(probe_result):
    """★ 这条纪律的核心：没有 onnxruntime / tokenizers / rapidocr / PIL，
    `edge/` 下每一个模块都必须照样能 import。"""
    # ⚠️ 新增 `edge/*.py` 时**要把模块名加进来**。这个集合是 `>=` 断言，
    #    忘了加不会红——但那个模块从此就没人盯着它的顶层导入了。
    assert set(probe_result["loaded"]) >= {
        "audit", "chunk", "embedder", "export", "index", "ingest", "lesson",
        "llm", "normalize", "ocr", "parse", "prompt", "quiz", "rating",
        "redact", "store", "tabular", "textio",
    }
    assert probe_result["leaked"] == [], (
        f"这些模块在 import 阶段就被拉进来了——说明有顶层导入："
        f"{probe_result['leaked']}"
    )


def test_get_kb_service_never_raises_without_the_model_stack(probe_result):
    """★ `get_kb_service()` 必须**总能返回一个对象**，绝不抛异常。

    它抛出去的后果是 `/api/status` 500——一个知识库的问题让老师的
    概览页也打不开。
    """
    assert probe_result["service"] in {"KnowledgeBase", "UnavailableKBService"}


def test_service_reports_unavailable_instead_of_exploding(probe_result, tmp_path):
    """模型文件不在时 `is_available()` 是 False，而**不是**抛异常。

    前端就靠这个字段决定要不要显示「知识库不可用」。
    """
    assert probe_result["available"] is False


def test_rating_service_is_available_without_the_model_stack(probe_result):
    """★★ 评级**不依赖知识库、也不依赖模型栈**——模型栈被拦光时它照样能用。

    这一条钉的是一件很容易被"顺手"破坏的事：有人在 `edge/rating.py` 顶上
    加一句 `import numpy`（开发机上毫无感觉），盒子上评级就直接降级，
    而症状是**「评级页面全空」而不是报错**。

    也钉它的反面：`_build()` 里加一句「先问知识库」。教案服务有这么一句
    （它复用检索），评级**刻意没有**——加上的话盒子上模型栈一坏，
    评级就跟着死，而它本来完全不受影响。老师期末要看的那个数字，
    不该跟着模型一起没。

    ★ 反向守卫就在**同一个探针**里：上面那条 `available is False` 说的是
    知识库降级了，而这一条说评级没有。两边一起看，才排除了「降级写死」
    和「偷偷依赖模型」这两种各自都能让一边空洞通过的情况。
    """
    assert probe_result["rating_service"] == "RatingStudio", (
        "模型栈被拦之后评级降级了——说明 `edge/rating.py` 或其依赖在顶层"
        "引入了模型相关的东西（`normalize`/`tabular`/`textio` 都必须是纯 stdlib）"
    )
    assert probe_result["rating_available"] is True


def test_quiz_service_is_available_without_the_model_stack(probe_result):
    """★★ 课堂问答**也不依赖模型栈**——模型栈被拦光时它照样能用。

    ★ 为什么这条对课堂问答比对评级更要紧：

    评级是老师**期末**坐下来慢慢弄的事，降级了还能等；
    而课堂问答是**上课铃响着的时候**用的——学生就坐在那儿等着答题。
    为了让简答题将来能判分，有人在 `edge/quiz.py` 顶上写一句
    `import numpy`，盒子上没事，而真到课堂上它降级了，
    **症状是「作答页面全空」而不是报错**。

    ★ 反向守卫：上面那条 `available is False` 说知识库降级了，
    这两条说评级和课堂问答没有。三个一起看，才排除了「降级写死」
    和「偷偷依赖模型」这两种各自都能让一边空洞通过的情况。
    """
    assert probe_result["quiz_service"] == "QuizStudio", (
        "模型栈被拦之后课堂问答降级了——说明 `edge/quiz.py` 或其依赖在顶层"
        "引入了模型相关的东西（判分必须是纯规则字符串匹配）"
    )
    assert probe_result["quiz_available"] is True


def test_unavailable_service_carries_a_reason(tmp_path):
    """降级时**必须带上原因**。

    只说「不可用」而不说为什么，排查的人只能上盒子猜。
    """
    from interfaces.kb_service import UnavailableKBService

    service = UnavailableKBService("数据目录不可写")
    assert "数据目录不可写" in service.reason

    # 读接口照常返回空——原因只出现在**报错**和状态接口上，
    # 不然首页会因为一句备注渲染不出来
    assert service.list_courses() == []

    with pytest.raises(NotImplementedError, match="数据目录不可写"):
        service.ask("问题")


def test_unavailable_service_reads_are_quiet():
    """读接口**安静地返回空**——首页要能正常渲染。"""
    from interfaces.kb_service import UnavailableKBService

    service = UnavailableKBService()
    assert service.list_courses() == []
    assert service.list_documents() == []
    assert service.search("词法") == []
    assert service.stats().chunk_count == 0
    assert service.is_available() is False
    assert service.capabilities() == set()


def test_unavailable_service_writes_raise():
    """写/查接口**显式报错**——调用方本就不该在不可用时上传或提问。"""
    from contracts.kb import CourseRecord  # noqa: F401  只为说明返回类型
    from interfaces.kb_service import UnavailableKBService

    service = UnavailableKBService()
    for call in (
        lambda: service.ensure_course("编译原理"),
        lambda: service.allocate_upload("a.pdf"),
        lambda: service.commit_upload("d", "c", "a.pdf", "textbook"),
        lambda: service.get_document("d"),
        lambda: service.delete_document("d"),
        # ★ `deletion_preview` 是个**读**接口，但它照样要抛：
        #   返回空的那一份会让确认框显示「这门课没有任何东西」，
        #   然后放行一次注定 503 的删除。规矩同 `get_document`——
        #   「问某一门课」的接口不许在没有后端时编答案（`list_*`/`stats` 才可以）。
        lambda: service.deletion_preview("c"),
        lambda: service.delete_course("c"),
        lambda: service.ask("问题"),
    ):
        with pytest.raises(NotImplementedError):
            call()


# --------------------------------------------------------------------------
# 分层：web 层不许知道 edge 的存在
# --------------------------------------------------------------------------

_TOP_LEVEL_EDGE_IMPORT = re.compile(r"^(?:from|import)\s+edge\b", re.MULTILINE)


def test_web_layer_never_imports_edge():
    """★ 应用层只能经 `interfaces.get_kb_service()` 拿服务。

    直接 import `edge.*` 会把「模型在不在」这个判断漏到路由层，
    以后换检索后端就得改路由——那正是接口层要挡住的事。
    """
    backend = ROOT / "web" / "backend"
    if not backend.is_dir():          # pragma: no cover - 目录一定在
        pytest.skip("没有 web/backend 目录")
    offenders = [
        f"{path.relative_to(ROOT)}: {path.read_text(encoding='utf-8')}"
        for path in sorted(backend.rglob("*.py"))
        if _TOP_LEVEL_EDGE_IMPORT.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "web/ 层直接 import 了 edge：\n" + "\n".join(offenders)
    )


def test_interfaces_import_edge_only_inside_functions():
    """`interfaces/*.py` 里允许 `from edge... import ...`，
    但**必须在函数体内**——顶层导入会让「没有模型栈的机器上应用照常起」
    这条约定直接失效（import 时就炸了，根本轮不到 `ImportError` 兜底）。
    """
    offenders = [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "interfaces").glob("*.py"))
        if _TOP_LEVEL_EDGE_IMPORT.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "interfaces/ 顶层 import 了 edge：\n" + "\n".join(offenders)
    )


# --------------------------------------------------------------------------
# 3.10 兼容：盒子的 Python 比开发机老
# --------------------------------------------------------------------------

#: `(模块, 只在新版才有的名字, 从哪一版起)`
#:
#: ★ 只有**导入行**才算证据。`edge/llm.py:87` 有个叫 `override` 的局部变量，
#:   那不是 `typing.override`——所以下面只认 `from X import …` 这一种写法，
#:   不去满文件找名字。
_TOO_NEW_FOR_THE_BOX: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("enum", ("StrEnum",), "3.11"),
    ("datetime", ("UTC",), "3.11"),
    ("tomllib", ("load", "loads"), "3.11"),
    ("typing", ("Self", "override"), "3.11/3.12"),
    ("asyncio", ("TaskGroup", "timeout"), "3.11"),
    ("itertools", ("batched",), "3.12"),
)


def _runtime_packages() -> tuple[str, ...]:
    """`gongzhi-web` 启动时会 import 的四个包。

    ★ 判据和 `tools/hotfix-web.sh` 那张推送表**同一句**：
      「凡是重启才生效的 Python 源码都算」。`tests/` 不在里面——盒子不跑测试。
    """
    return ("contracts", "edge", "interfaces", "web/backend")


def test_nothing_imports_names_the_box_python_does_not_have():
    """★★ 盒子是 **Python 3.10**，开发机是 3.12——这类错**本地测不出来**。

    2026-10-07 真的踩了：`contracts/tasks.py` 顶层写了 `from enum import StrEnum`
    （`StrEnum` 是 3.11+ 才有）。本机 775 条测试全绿、`tsc` 干净、
    `npm run build` 成功、部署脚本逐字节核对 37 个文件全 ✓——然后在盒子上
    `ImportError`，**重启 5 次后自杀**，页面整个打不开。

    那一次不是「少推了文件」（推送表已经在治那个），而是**推上去的代码对这台
    机器不成立**——所以哈希核对、`/api/health` 探针、`systemctl is-active`
    全都拦不住它（`is-active` 当场还回了 `active`，因为它读的是重启前的状态）。
    唯一抓得住的是在服务真跑起来之前，先看一眼源码里有没有 3.11 的名字。

    正确的写法在 `contracts/_compat.py`：按版本透传，`StrEnum` 从那里导。
    """
    offenders: list[str] = []
    for package in _runtime_packages():
        for path in sorted((ROOT / package).rglob("*.py")):
            if path.name == "_compat.py":
                # 唯一允许碰标准库那层垫片的地方——它自己就是干这个的
                continue
            src = path.read_text(encoding="utf-8")
            for module, names, since in _TOO_NEW_FOR_THE_BOX:
                for match in re.finditer(
                    rf"^[ \t]*from[ \t]+{module}[ \t]+import[ \t]+([^\n]*)",
                    src,
                    re.MULTILINE,
                ):
                    imported = set(re.findall(r"\w+", match.group(1)))
                    for name in names:
                        if name in imported:
                            line = src.count("\n", 0, match.start()) + 1
                            offenders.append(
                                f"{path.relative_to(ROOT)}:{line}  "
                                f"import 了 {module}.{name}（{since} 起才有）"
                            )
    assert not offenders, (
        "盒子是 Python 3.10，这些名字它没有：\n"
        + "\n".join(offenders)
        + "\n（`StrEnum` 请从 `contracts/_compat.py` 导；"
        "`datetime.UTC` 在 3.10 上写 `datetime.timezone.utc`）"
    )
