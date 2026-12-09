"""知识库服务接口。

**应用层只能通过 `get_kb_service()` 拿接口，不允许直接 import `edge.*`。**
这样后续换嵌入模型、换检索后端、甚至把知识库搬到另一个进程时，
只改这一个函数的返回值。

严格照搬 `interfaces/qa_service.py` 已立好的模式。

---

## ★ 为什么这里必须靠 `ImportError` 兜底

`edge/*` 依赖 numpy / onnxruntime / tokenizers / Pillow 和 568MB 的模型权重。
**开发机上刻意不装这些**（见 `pyproject.toml` 的 `dev` extra），
测试套件的约定就是在开发机上跑。

所以 `get_kb_service()` 内部 try-import 具体实现，`ImportError` 就退回
`UnavailableKBService`。副作用很好：**任何没有模型栈的机器上，应用照常起**，
只是知识库显示为不可用，而不是整个服务起不来。

这条纪律很容易在后续开发中被无意破坏（有人在 `edge/__init__.py` 顶层
加一句 `import onnxruntime` 就够了），所以 `tests/test_kb_imports.py`
专门盯着它。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

from contracts.homework import QAAnswer
from contracts.kb import (
    DEFAULT_TOP_K,
    Chunk,
    CourseDeleteResult,
    CourseDeletionPreview,
    CourseRecord,
    KBDocument,
    KBStats,
    SearchHit,
)


@runtime_checkable
class KBService(Protocol):
    """知识库服务协议。上传 / 检索 / 答疑都走这里。"""

    name: str

    def capabilities(self) -> set[str]:
        """能力声明，如 {"ingest", "search", "cite", "ask"}。"""

    def is_available(self) -> bool:
        """模型栈与数据目录是否就绪。"""

    # ── 课程 ────────────────────────────────────────────────

    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        """课程列表。上传表单的下拉用它。

        `only_with_documents=True` 只回还有资料在的课——**给上传表单那个下拉用**。
        资料删光之后**课程行不跟着资料删**（教案引用它），不过滤就会留下一门空课。
        ⚠️ 教案页面要的是**全部**课程：一门课没资料了，它的计划和教案还在。
        ★ 上面说的是"删资料不连带动课程行"，**不是课程删不掉**：整门课可以显式
        删掉，见 `delete_course`。所以「课程管理」那块要用**全部**课程那份。"""

    def ensure_course(
        self, name: str, code: str | None = None,
        term_year: int = 0, term_half: int = 1,
    ) -> CourseRecord:
        """按名字建课或取已有的。**不能因为重名报错**——
        老师每传一份资料都要选一次课程，重名报错会让人没法用。"""

    def deletion_preview(self, course_id: str) -> CourseDeletionPreview | None:
        """删课之前给老师看的**事前数字**。没有这门课返回 `None`。

        ⚠️ **这是一个只读的快照，不是闸门。** 真正的拦截在 `delete_course` 里。
        它能告诉老师「会删掉 3 周教案」，但**不能**拿它当"可以删了"的凭据——
        它和老师点确认之间隔着几秒。"""

    def delete_course(self, course_id: str) -> CourseDeleteResult | None:
        """删掉整门课：资料、块、向量、规划、教案、任务记录。

        没有这门课返回 `None`（→ 404）。这门课还有活在飞（资料在入库 /
        教案任务在跑）时抛 `CourseBusy`（→ 409），**此时一个字节都没删**。

        ⚠️ 实现必须把「查在飞」和「级联删除」放进**同一个事务**。分成两步的话，
        两步之间落进来的文档会被入库 worker 写回**永久可搜索的孤儿向量**——
        失败是永久的，不是重试一次能过去的抖动。细节见 `edge/store.py`
        的 `delete_course`。"""

    # ── 上传（两步，为了不把大文件读进内存）─────────────────

    def allocate_upload(self, filename: str) -> tuple[str, Path]:
        """分配 `(doc_id, 暂存路径)`。调用方往暂存路径**边收边写**。

        ⚠️ 不要改成「接收整个文件对象」：systemd 开了 `PrivateTmp=true`，
        `/tmp` 很可能是 tmpfs（内存）。一个 200MB 的上传先落内存再写盘，
        8GB 的盒子会被打爆。
        """

    def commit_upload(
        self, doc_id: str, course_id: str, filename: str, kind: str
    ) -> KBDocument:
        """暂存文件转正并登记，进流水线。"""

    # ── 文档 ────────────────────────────────────────────────

    def count_outstanding(self) -> int:
        """还没处理完的文档数（pending + parsing + embedding）。

        ★ 这是**背压**用的，不是展示用的：一份 200MB 的教材要在单 worker 上
        跑几分钟到几十分钟，接口层必须在收文件**之前**就能问出「排了多少了」。
        靠内存里的队列长度不行——重启后队列空了而库里还排着一堆，
        两边对不上（见 `edge/ingest.py` 的模块 docstring）。
        """

    def list_documents(self, course_id: str | None = None) -> list[KBDocument]:
        """文档列表，含 state / progress。"""

    def get_document(self, doc_id: str) -> KBDocument | None:
        """文档详情。"""

    def preview_chunks(self, doc_id: str, limit: int = 5) -> list[Chunk]:
        """切块预览。老师要能看见「切成了什么样」才敢信检索结果。"""

    def delete_document(self, doc_id: str) -> bool:
        """删文档、它的块与向量，以及落盘的原件。"""

    # ── 检索与答疑 ──────────────────────────────────────────

    def search(
        self, query: str, top_k: int = DEFAULT_TOP_K,
        course_id: str | None = None,
    ) -> list[SearchHit]:
        """检索。返回带分数、页码、标题的命中。"""

    def ask(self, question: str, course_id: str | None = None) -> QAAnswer:
        """就着自己的资料提问，返回**带引用**的答案。

        ⚠️ 实现必须遵守两道闸门（同 `QAService.answer`）：

        - 相似度低于 `MIN_SIMILARITY` → `answered=False` + `refusal_reason`，
          **不允许硬编一个看起来像答案的东西**
        - 正常作答 → `citations` 非空，且每条能指回原文档的具体位置
        """

    def stats(self) -> KBStats:
        """概览数字。"""

    # ── 生命周期 ────────────────────────────────────────────

    def start(self) -> None:
        """启动后台入库 worker。**幂等**，可以重复调。"""

    def stop(self) -> None:
        """停 worker。给 FastAPI 的 lifespan 用。"""


class UnavailableKBService:
    """没有模型栈时的占位实现。

    沿用 `UnavailableQAService` 的模式：**读接口安静地返回空**（首页要能正常渲染），
    **写/查接口显式报错**——调用方本就不该在不可用时上传或提问。

    注意 `is_available()` 是 False，所以正常的前端会先看这个再决定要不要发请求。

    `reason` 是**给老师看的**：不是每一台机器都「没装模型栈」，
    更多时候是数据目录建不出来。只说「不可用」而不说为什么，
    排查的人只能上盒子猜。
    """

    name = "unavailable"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason or "这台机器上没有可用的知识库后端。"

    def capabilities(self) -> set[str]:
        return set()

    def is_available(self) -> bool:
        return False

    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        return []

    def list_documents(self, course_id: str | None = None) -> list[KBDocument]:
        return []

    def count_outstanding(self) -> int:
        # 0 而不是抛异常：不可用时「排了 0 个」是**真的**，
        # 而接口层拿它做背压判定——这里抛出去会让上传接口在
        # 「后端不可用」之外多出一条看起来像排队满了的 503。
        return 0

    def preview_chunks(self, doc_id: str, limit: int = 5) -> list[Chunk]:
        return []

    def search(
        self, query: str, top_k: int = DEFAULT_TOP_K,
        course_id: str | None = None,
    ) -> list[SearchHit]:
        return []

    def stats(self) -> KBStats:
        return KBStats()

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def _unavailable(self) -> None:
        # 带上 `reason`——构造失败的原因（缺依赖 / 数据目录建不出来）
        # 比一句笼统的「尚未就绪」有用得多
        raise NotImplementedError(f"知识库尚未就绪：{self.reason}")

    # 下面这些改状态，不可用时必须显式报错
    def ensure_course(self, name, code=None, term_year=0, term_half=1):
        self._unavailable()

    def allocate_upload(self, filename: str):
        self._unavailable()

    def commit_upload(self, doc_id, course_id, filename, kind):
        self._unavailable()

    def get_document(self, doc_id: str):
        self._unavailable()

    def delete_document(self, doc_id: str) -> bool:
        self._unavailable()

    def deletion_preview(self, course_id: str) -> CourseDeletionPreview | None:
        # ★ **这里也抛，不能返回一个空的那份。** 返回 `CourseDeletionPreview(0, 0…)`
        #   会让确认框显示「这门课没有任何东西」，然后放行一次**注定 503** 的删除；
        #   返回 `None` 更糟——那在路由里就是 404「没有这门课」，
        #   等于告诉老师这门课不存在。
        #   规矩同 `get_document`：不可用时**"问某一门课"这类接口也不许编答案**，
        #   只允许 `list_*`/`stats` 返回空（首页要能渲染）。
        self._unavailable()

    def delete_course(self, course_id: str) -> CourseDeleteResult | None:
        self._unavailable()

    def ask(self, question: str, course_id: str | None = None) -> QAAnswer:
        self._unavailable()


_service: KBService | None = None
_service_lock = threading.Lock()


def _build() -> KBService:
    """构造真实实现。**这里是全项目唯一允许知道 `edge.*` 存在的地方。**

    延迟到第一次调用才构造，不在 import 时构造：构造 `Store` 会建目录、
    建数据库文件，那是 import 的副作用，不该发生在一个「只是被 import 到」
    的模块上。

    ⚠️ **两层兜底，都不能省：**

    - `ImportError` —— `edge/` 整个没部署（和「装了但模型没下」是两回事）
    - 构造抛异常 —— 数据目录建不出来、磁盘满、库文件权限不对

    第二层尤其重要：`KnowledgeBase()` 会建目录和 SQLite 文件。
    如果它抛出去，**整个应用都起不来**——一个知识库的问题让老师的
    概览页也打不开。宁可降级成「不可用 + 原因」，也不能让首页 500。

    但也**不能静默**：`reason` 会一路传到 `/api/status`，
    排查的人不用上盒子猜。
    """
    try:
        from edge.ingest import KnowledgeBase
    except ImportError as exc:
        # 没装 edge 包、或它依赖的某个模块不在。**这是预期内的情况**，不是错误——
        # 开发机上就是没有 onnxruntime / rapidocr。
        #
        # ⚠️ 但把**缺的是哪个模块**写进 reason：不然 `edge/ingest.py` 里
        # 一个拼错的 import 会被当成「没装依赖」，变成一条查不出来的暗病。
        return UnavailableKBService(
            f"知识库后端不可用：导入 edge.ingest 失败"
            f"（缺 {exc.name or '未知模块'}）。"
            '在盒子上装：venv/bin/pip install -e ".[local]"'
        )
    try:
        return KnowledgeBase()
    except Exception as exc:
        return UnavailableKBService(
            f"知识库初始化失败：{exc.__class__.__name__}: {exc}"
        )


def get_kb_service() -> KBService:
    """应用层获取知识库服务的唯一入口。

    构造失败时返回 `UnavailableKBService`，**不抛异常**——
    应用要能起来，只是知识库显示为不可用。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = _build()
    return _service


def set_kb_service(service: KBService | None) -> None:
    """替换服务实例。测试注入假实现、以及将来手工装配时用。

    传 `None` 会把单例清掉，下次 `get_kb_service()` 重新构造。
    """
    global _service
    with _service_lock:
        _service = service
