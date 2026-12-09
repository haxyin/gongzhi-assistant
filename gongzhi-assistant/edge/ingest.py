"""知识库主体 —— 上传 → 解析 → 切块 → 向量化 → 检索 → 带引用回答。

这是 `interfaces/kb_service.py` 里 `_build()` 唯一会 import 的东西，
也是**唯一知道 `edge/*` 全貌的地方**。

## ★ 后台 worker 用「数据库即队列」，没有内存队列

一个 `Queue` 看起来更自然，但它是**同一份信息的第二个真相来源**：
重启之后队列空了而库里还有一堆 `pending`，两边对不上；
进程被 SIGKILL 时正在处理的那份既不在队列里也没被标记，永远没人推进它。

所以 `claim_next_pending()` 就是出队。它是一条带 `UPDATE` 的 `SELECT`，
天然去重、天然 FIFO、天然扛重启。`reconcile_startup()` 在启动时
把卡在 `parsing`/`embedding` 的行退回 `pending`，流水线就接上了。

## ★ `attempts` 是防崩溃循环的唯一手段

一份让解析器段错误的文档会让进程被 systemd 重启 → 重新认领 → 再次段错误。
`claim_next_pending()` 在**取走时**就把 `attempts` +1（不是失败时再加）：
被 SIGKILL 时失败那行代码根本没机会跑，`attempts` 永远是 0 就成了死循环。
到 `MAX_ATTEMPTS` 就判 `failed`，循环打破。

## ★ 内存是这一层的第一约束（8GB，两个模型常驻 1.4GB）

- 嵌入**分批**做，每批算完立刻 `pack()` 成 bytes，**不攒 Python 浮点列表**。
  5000 块 × 1024 维如果以 `list[float]` 存着，光 Python 浮点对象就是 120MB+；
  先转成 4KB 的 BLOB 再攒，同样 5000 块只要 20MB。
- 每批之间检查一次 `_stopping`，长文档也能在几秒内停下来。
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from contracts.homework import QAAnswer
from contracts.kb import (
    DEFAULT_TOP_K,
    INSUFFICIENT_MARK,
    MAX_TOP_K,
    MIN_SIMILARITY,
    Chunk,
    CourseDeleteResult,
    CourseDeletionPreview,
    CourseRecord,
    IngestState,
    KBDocument,
    KBStats,
    SearchHit,
    doc_kind_from_filename,
)
from contracts.redaction import LESSON_POLICY, RedactionPolicy, RedactionReport

from .chunk import chunk_blocks
from .index import VectorIndex, pack
from .llm import LLMError, get_client
from .parse import ParseError, parse_for_ingest
from .redact import Redactor, redact_for_cloud
from .store import Store, default_data_dir

# 解析失败最多重试几次。见模块 docstring 的「崩溃循环」那段。
MAX_ATTEMPTS = 3

# 一批嵌入多少块。★ 不是越大越快：盒子上 4 核 8 线程，批太大只是让
# 单次推理变长、停不下来，峰值内存也上去。8 是延迟与吞吐的折中。
EMBED_BATCH = 8

# worker 空闲时的轮询间隔。有活干时走 Event 立刻唤醒，这个值只在
# 完全没有待办时起作用——所以可以取大一点，省点电。
IDLE_POLL_SECONDS = 5.0
# 正在推理时给停止留的宽限。一次 OCR 要 5.2 秒，别在推理中间硬打断。
STOP_TIMEOUT = 30.0

# 拼给模型的提示词里最多塞几条命中。条数过多只会稀释注意力，
# 而 OpenClaw 那边每次调用固定多花约 14 500 输入 token（见 `edge/llm.py`），
# 我们塞的这几百字相比之下微不足道。
PROMPT_HITS = 4

NO_MATERIAL_REPLY = (
    "这门课程的知识库里还没有可检索的资料。请先在「知识库」页面上传教材或讲义。"
)

# ★ 模型说「资料不足以回答」时用的**标记**。它是拒答判据，不是文案。
#
# 为什么拒答要靠模型而不是靠相似度阈值——2026-09-24 在盒子上量出来的：
# 相关问题的 top-1 余弦是 0.709–0.852，无关问题（天气、教室在哪）是 0.566–0.704，
# **两个分布重叠**，`MIN_SIMILARITY` 取任何值都会两头错。稠密检索的中文相似度
# 本来就有一个约 0.55–0.60 的地板，绝对阈值分不开「相关」与「无关」。
# 而模型读了资料之后说没有，才是真的没有——实测它每次都如实说了「资料中没有提到」。
# 所以：阈值只当**便宜的预筛**（省一次云端调用），拒答的权威判据是这里。
#
# ⚠️ 2026-09-27：常数本体挪到了 `contracts/kb.py`（教案的提示词也要用它），
#    这里从上面 import 进来再用——**名字在 `edge.ingest` 上依然可见**，
#    `from edge.ingest import INSUFFICIENT_MARK` 继续有效，不必改调用方。
#    为什么挪：放 `edge/` 任一侧都会让另一个模块产生无谓依赖
#    （`edge/prompt.py` 不该为了一个字面量去 import 整个 `edge/ingest.py`）。

INSUFFICIENT_REPLY = (
    "资料里没有能回答这个问题的内容。可以换个更贴近材料的问法，"
    "或先在知识库里补上相关资料。"
)

_INSTRUCTIONS = (
    "你是高校教师的备课助手。只能依据下面给出的资料片段回答问题。"
    f"资料里没有的内容，**只回复**「{INSUFFICIENT_MARK}」这五个字，"
    "不要在它前后补充任何内容，更不要用你自己的知识作答。"
    "回答用中文，简洁分段，不要罗列资料原文之外的内容。"
)


def _is_insufficient(answer: str) -> bool:
    """模型是不是说了「资料不足以回答」。

    判据锚定在**开头**，不做全文搜索：答案中间冒出「资料中没有提到」多半是
    「第 3 点资料里没写，但前两点写了」这类局部说明，整条判成拒答会把有用的
    部分一起丢掉。开头才是模型表达「我没法回答」的位置。
    """
    head = answer.lstrip()
    if head.startswith(INSUFFICIENT_MARK):
        return True
    # 兜底：模型偶尔会忽略标记、直接用它自己习惯的措辞。整条**只有**这一句
    # 才算拒答（带了别的正文就不算），免得误伤正常的答案。
    return head.strip().rstrip("。.！!") == "资料中没有提到"


class KnowledgeBase:
    """知识库服务。实现 `interfaces.kb_service.KBService`。

    ★ 三个依赖都可注入，这是**可测性的硬要求**：
    `embedder` / `generator` / `llm` 都换掉之后，整个类能在**没有模型、
    没有网络**的开发机上跑完（见 `tests/test_kb_ask.py`）。
    不注入的话，「两道闸门」的回归测试就必须在盒子上跑，等于不测。
    """

    name = "edge-kb"

    def __init__(
        self,
        store: Store | None = None,
        embedder: Any | None = None,
        generator: Callable[[str], str] | None = None,
        data_dir: Path | str | None = None,
        policy: RedactionPolicy | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir else default_data_dir()
        self._store = store if store is not None else Store(self._data_dir)
        # ★ 一律懒加载：模型加载要 1.5 秒、BGE-M3 会话占 830MB，
        #   在 `__init__` 里建的话，「知识库不可用」的机器上根本起不来
        self._embedder = embedder
        self._generator = generator
        self._index = VectorIndex(self._store)
        self._policy = policy or LESSON_POLICY

        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._start_lock = threading.Lock()
        # 单 worker。**不要改成多线程**：解析走 soffice 且共用一份用户配置
        # （见 `edge/parse.py`），并发会互相锁死；OCR 也已经由推理锁串行化了，
        # 多 worker 只会让每个文档都更慢

    # ── 依赖 ────────────────────────────────────────────────────

    @property
    def store(self) -> Store:
        return self._store

    def _get_embedder(self):
        if self._embedder is None:
            from .embedder import get_embedder

            self._embedder = get_embedder()
        return self._embedder

    def _get_generator(self) -> Callable[[str], str]:
        if self._generator is None:
            client = get_client()
            self._generator = client.generate
        return self._generator

    def capabilities(self) -> set[str]:
        return {"ingest", "search", "cite", "ask", "ocr", "redact", "course_delete"}

    def is_available(self) -> bool:
        """模型栈与数据目录是否就绪。

        **不加载模型**——首页状态卡片会调它。只查文件在不在。
        """
        try:
            return bool(self._get_embedder().is_available())
        except Exception:
            return False

    @property
    def reason(self) -> str:
        """不可用时的**具体**原因；可用时是空串。

        ★ 这个属性不在 `KBService` 协议里——正常的实现不需要解释自己为什么正常。
        但路由层用 `getattr(service, "reason", "")` 取它，因为最可能出问题的那种
        情况（模型权重没下到盒子上）恰恰是**最难猜**的：`Store` 建得出来、
        SQLite 也打得开，只有 `is_available()` 是 False，一句「不可用」
        会让排查的人以为是数据目录的问题。
        """
        if self.is_available():
            return ""
        from .embedder import DEFAULT_MODEL_DIR

        return (
            f"嵌入模型不在 {DEFAULT_MODEL_DIR}。"
            "把 BGE-M3 的 onnx 与 tokenizer.json 放到那里，"
            "或用 GONGZHI_BGE_M3 指定目录。"
            '（装依赖：venv/bin/pip install -e ".[local]"）'
        )

    # ── 课程 ────────────────────────────────────────────────────

    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        return self._store.list_courses(only_with_documents=only_with_documents)

    def ensure_course(
        self, name: str, code: str | None = None,
        term_year: int = 0, term_half: int = 1,
    ) -> CourseRecord:
        """按名字建课或取已有的。**重名不报错**——
        老师每传一份资料都要选一次课程，重名报错会让人没法用。"""
        return self._store.upsert_course(name, code, term_year, term_half)

    # ── 上传 ────────────────────────────────────────────────────

    def allocate_upload(self, filename: str) -> tuple[str, Path]:
        """分配 `(doc_id, 暂存路径)`。调用方往暂存路径边收边写。"""
        doc_id, final = self._store.allocate_path(filename)
        return doc_id, Store.part_path(final)

    def commit_upload(
        self, doc_id: str, course_id: str, filename: str, kind: str
    ) -> KBDocument:
        """暂存文件转正、登记、叫醒 worker。"""
        final = self._store.finalize_upload(doc_id, filename)
        record = self._store.register_document(
            doc_id, course_id, filename,
            kind or doc_kind_from_filename(filename).value,
            final.stat().st_size,
        )
        self._wake.set()
        return record

    # ── 文档 ────────────────────────────────────────────────────

    def list_documents(self, course_id: str | None = None) -> list[KBDocument]:
        return self._store.list_documents(course_id)

    def count_outstanding(self) -> int:
        """还没处理完的文档数。接口层拿它做上传背压（见 `KBService` 协议）。"""
        return self._store.count_outstanding()

    def get_document(self, doc_id: str) -> KBDocument | None:
        return self._store.get_document(doc_id)

    def preview_chunks(self, doc_id: str, limit: int = 5) -> list[Chunk]:
        return self._store.chunks_for(doc_id, limit)

    def delete_document(self, doc_id: str) -> bool:
        """删库里的行、块、向量，以及**落盘的原件**。

        原件必须一起删：留着的话下次 `sweep_orphan_files()` 会把它当孤儿清掉，
        但老师看到的却是「删掉了但磁盘没少」。而且里面可能是学生作业的照片。
        """
        doc = self._store.get_document(doc_id)
        if doc is None:
            return False
        uri = Path(doc.doc.uri)
        if not self._store.delete_document(doc_id):
            return False
        for path in (uri, Store.part_path(uri)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return True

    def deletion_preview(self, course_id: str) -> CourseDeletionPreview | None:
        """纯透传。**只读、只是给确认框看的快照**——闸门在 `delete_course` 里。"""
        return self._store.course_deletion_preview(course_id)

    def delete_course(self, course_id: str) -> CourseDeleteResult | None:
        """纯透传。级联与闸门**全部**在 `Store.delete_course` 一个事务里做完。

        ★ 这里刻意**不加任何检查**（比如"先看看有没有在飞的"）：那会把
        `Store` 里那个事务拆成两半，而这个功能一半的价值就在那道原子性上
        （漏进来的文档会变成永久可搜的孤儿向量）。文件与索引都归 `Store` 管，
        和 `delete_document`/`delete_course_plan` 的分工一样。
        """
        return self._store.delete_course(course_id)

    def stats(self) -> KBStats:
        return self._store.stats().model_copy(
            update={"db_bytes": self._store.db_bytes()}
        )

    # ── 检索 ────────────────────────────────────────────────────

    def search(
        self, query: str, top_k: int = DEFAULT_TOP_K,
        course_id: str | None = None,
        *,
        max_per_doc: int | None = None,
    ) -> list[SearchHit]:
        """纯检索。

        `max_per_doc` 见 `VectorIndex.search`——**同文档最多取几条**。
        默认 `None` 走索引的 2，答疑就该是这个数（同一段话不要来三遍）。
        教案侧会传更大的值：一节课／整门课要的是**够用的上下文**，
        而老师常常整门课只传了一份教材。
        """
        query = (query or "").strip()
        if not query:
            return []
        top_k = max(1, min(int(top_k), MAX_TOP_K))
        vector = self._get_embedder().encode_one(query)
        return self._index.search(
            vector, top_k=top_k, course_id=course_id, max_per_doc=max_per_doc,
        )

    def ask(self, question: str, course_id: str | None = None) -> QAAnswer:
        """就着自己的资料提问，返回**带引用**的答案。

        闸门都在这里，而且都是**先判后做**，不做事后补救：
        1. 相似度不足 → `answered=False` + `refusal_reason`（便宜的预筛）
        1b. 模型读了资料说「资料不足」（`INSUFFICIENT_MARK`）→ 同样拒答，**不带引用**
        2. 脱敏闸门：资料被标为内部/未公开 → 整条拦掉，不上云
        3. 正常作答 → `citations` 非空，每条能指回原文档的具体位置

        1b 与 2 的拒答都是 `answered=False` + `refusal_reason`，这是
        `QAAnswer` 的类型校验器要求的：有答案必须有出处，没答案必须给理由。
        """
        question = (question or "").strip()
        query_id = uuid.uuid4().hex[:12]

        if not question:
            return _refuse(query_id, "问题不能为空。")

        # ── 闸门一：检索相似度 ──────────────────────────────────
        vector = self._get_embedder().encode_one(question)
        top = self._index.top_score(vector, course_id)

        if top is None:
            return _refuse(query_id, NO_MATERIAL_REPLY)
        if top < MIN_SIMILARITY:
            return _refuse(
                query_id,
                f"知识库里没有找到与这个问题相关的内容"
                f"（最高相似度 {top:.2f}，低于 {MIN_SIMILARITY:.2f} 的阈值）。"
                f"请确认相关资料已经上传，或者换个更贴近材料的问法。",
                top_similarity=top,
            )

        hits = self._index.search(vector, top_k=PROMPT_HITS, course_id=course_id)
        if not hits:
            return _refuse(query_id, NO_MATERIAL_REPLY, top_similarity=top)

        # ── 闸门二：脱敏 ────────────────────────────────────────
        # ★ 在**拼好整份提示词之后**才脱敏。早于拼接的话，
        #   后面加进去的片段就绕过了闸门。
        prompt = _build_prompt(question, hits)
        redacted = redact_for_cloud(prompt, self._policy, self._data_dir)
        if not redacted.report.passed:
            return _refuse(
                query_id,
                f"{redacted.report.refusal_reason}"
                f"（资料：《{hits[0].doc_title}》）",
                top_similarity=top,
                redaction=redacted.report,
            )

        # ── 生成 ────────────────────────────────────────────────
        try:
            # ★ 只发 `to_cloud()` 的返回值，不是整个对象——
            #   整个对象里带着 mapping（占位符到原文的映射），发出去就等于没脱敏
            answer = self._get_generator()(redacted.to_cloud())
        except LLMError as exc:
            return _refuse(
                query_id,
                f"生成服务不可用，这次没能作答：{exc}",
                top_similarity=top, redaction=redacted.report,
            )

        # 答案回到盒子之后、给老师看之前**还原占位符**。
        # 没有这一步，老师看到的答案里会带着 `<<TEACHER_NAME_1>>`，
        # 脱敏就变成了单纯的信息丢失。mapping 全程没有离开过本机。
        answer = Redactor.restore(answer, redacted.mapping)

        if not answer.strip():
            return _refuse(query_id, "模型没有产出内容，请重试。",
                           top_similarity=top, redaction=redacted.report)

        # ── 闸门一（续）：模型自己的接地拒答 ────────────────────
        # ★ 这才是真正的判据，相似度阈值只是它前面的便宜预筛。
        #   2026-09-24 实测：相关问题的 top-1 是 0.709–0.852，无关问题是 0.566–0.704，
        #   两个分布**重叠**，`MIN_SIMILARITY` 取任何值都两头错——所以它拦不住
        #   「期末考试在哪个教室」这种问题（实测 0.70，永远高于 0.45）。
        #   而模型读了资料之后是**如实说没有**的（实测每次都答「资料中没有提到」），
        #   它才是能真正分开这两种情况的那一环。
        #
        #   这里必须返回 `_refuse` 而不是「answered=True + 空答案」：
        #   `QAAnswer` 的类型校验器要求 answered=True 必须有 citations，
        #   而这次**不该有引用**——没有答案却挂着 3 条出处，正是这一版要修掉的 bug。
        if _is_insufficient(answer):
            return _refuse(query_id, INSUFFICIENT_REPLY,
                           top_similarity=top, redaction=redacted.report)

        return QAAnswer(
            query_id=query_id,
            answered=True,
            answer=answer,
            citations=[hit.to_citation() for hit in hits],
            top_similarity=top,
            redaction=redacted.report,
        )

    # ── worker 生命周期 ─────────────────────────────────────────

    def start(self) -> None:
        """启动后台 worker。**幂等**，FastAPI 的 lifespan 会调它。"""
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(
                target=self._run_worker, name="kb-ingest", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """停 worker。**等它自己收尾**，不硬杀——
        正在跑的 OCR 是 5.2 秒级的，硬打断会留下半个文件。
        """
        self._stopping.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=STOP_TIMEOUT)
        self._thread = None

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run_worker(self) -> None:
        try:
            # ★ 启动对账：上一次进程被杀时留在 parsing/embedding 的行
            #   没有任何人会推进它，这里把它们退回 pending
            self._store.reconcile_startup()
            self._store.sweep_orphan_files()
        except Exception:
            pass

        while not self._stopping.is_set():
            try:
                doc = self._store.claim_next_pending()
            except Exception:
                doc = None
            if doc is None:
                # 没活了。`wait` 会在 `commit_upload` 叫醒时立刻返回，
                # 所以这里可以安心等久一点
                self._wake.wait(timeout=IDLE_POLL_SECONDS)
                self._wake.clear()
                continue
            self._process(doc)

    # ── 一份文档的完整流水线 ────────────────────────────────────

    def _process(self, record: KBDocument) -> None:
        doc_id = record.doc.doc_id
        path = Path(record.doc.uri)

        # ── 解析 ────────────────────────────────────────────────
        try:
            parsed = parse_for_ingest(path)
        except ParseError as exc:
            self._fail(doc_id, exc, record.attempts)
            return
        except Exception as exc:  # 解析器抛了没预料到的异常
            self._fail(doc_id, exc, record.attempts)
            return

        # 解析备注（走 OCR / 只解析了前 N 页）要落到库里给老师看
        if parsed.note:
            try:
                self._store.update_document_meta(doc_id, note=parsed.note)
            except Exception:
                pass

        if parsed.used_ocr:
            self._store.set_state(doc_id, IngestState.PARSING, progress=0.5)

        # ── 切块 ────────────────────────────────────────────────
        chunks = chunk_blocks(parsed.blocks, doc_id, record.doc.course_id)
        if not chunks:
            self._store.set_state(
                doc_id, IngestState.FAILED,
                error="解析出了文字，但没能切成可检索的块。请把这份文件发给开发者看看。",
            )
            return

        self._store.set_state(doc_id, IngestState.EMBEDDING, progress=0.0)

        # ── 向量化 ──────────────────────────────────────────────
        try:
            vectors = self._embed_chunks(doc_id, chunks)
        except Exception as exc:
            self._fail(doc_id, exc, record.attempts)
            return
        if vectors is None:
            # 被要求停止。**不标失败**——下一轮 `reconcile_startup()`
            # 会把它退回 pending 重做。标失败等于把一份好文档判死。
            return

        try:
            self._store.replace_chunks(doc_id, chunks, vectors)
        except Exception as exc:
            self._fail(doc_id, exc, record.attempts)

    def _embed_chunks(self, doc_id: str, chunks: list[Chunk]) -> list[bytes] | None:
        """分批嵌入，返回**已 pack 的** BLOB 列表。被要求停止时返回 `None`。

        ★ 每批算完立刻 `pack()`，不攒 Python 浮点列表：见模块 docstring
        的内存那段。5000 块如果以 `list[float]` 攒着是 120MB+，pack 之后是 20MB。
        """
        embedder = self._get_embedder()
        vectors: list[bytes] = []
        total = len(chunks)
        for start in range(0, total, EMBED_BATCH):
            if self._stopping.is_set():
                return None
            batch = chunks[start:start + EMBED_BATCH]
            embedded = embedder.encode([c.text for c in batch])
            vectors.extend(pack(v) for v in embedded)
            # 进度按块数报。文档少的时候整数跳变，文档大的时候才有意义——
            # 但老师看的就是大文档的进度条
            self._store.set_state(
                doc_id, IngestState.EMBEDDING, progress=len(vectors) / total
            )
        if len(vectors) != total:
            raise RuntimeError(
                f"嵌入结果数量不对：{total} 块只拿到 {len(vectors)} 个向量"
            )
        return vectors

    def _fail(self, doc_id: str, exc: BaseException, attempts: int) -> None:
        """错误分类：暂时性 → 退回队列重试；永久性 → 判失败。

        ★ 这是本设计里最让人恼火的一个 bug 的所在：**把暂时性错误判成永久失败**，
        老师就得重新上传一份完全健康的文档。反过来判错则造成崩溃循环。
        所以 `ParseError.retryable` 在解析层就被认真地标了出来。
        """
        retryable = getattr(exc, "retryable", False)
        if not isinstance(exc, ParseError):
            # 不是解析层明确分类过的错误（写库失败、磁盘满之类），
            # 一律当成值得重试
            retryable = True

        if retryable and attempts < MAX_ATTEMPTS:
            self._store.set_state(doc_id, IngestState.PENDING, progress=0.0)
            self._wake.set()      # 立刻再试，不必等轮询
            return

        message = str(exc).strip() or exc.__class__.__name__
        if retryable:
            message = f"已重试 {attempts} 次仍未成功：{message}"
        self._store.set_state(doc_id, IngestState.FAILED, error=message[:800])


# --------------------------------------------------------------------------
# 提示词
# --------------------------------------------------------------------------

def _build_prompt(question: str, hits: Sequence[SearchHit]) -> str:
    """把命中的片段拼成提示词。**这是要出盒子的东西**，
    拼完立刻过脱敏闸门（调用方负责）。

    引用编号写进提示词，模型就会在答案里带上 `[1]` `[2]`，
    老师能对着编号回查是哪份资料的哪一页。
    """
    parts = [_INSTRUCTIONS, "", "资料片段："]
    for i, hit in enumerate(hits, start=1):
        parts.append(
            f"[{i}] 《{hit.doc_title}》{hit.chunk.locator}\n{hit.chunk.text}"
        )
    parts += ["", f"问题：{question}", "", "请依据上面的资料回答。"]
    return "\n".join(parts)


def _refuse(
    query_id: str,
    reason: str,
    *,
    top_similarity: float | None = None,
    redaction: RedactionReport | None = None,
) -> QAAnswer:
    """构造一次拒答。**每个拒答都必须给理由**——
    `QAAnswer` 的校验器强制这一点，教育场景里「没答但不说为什么」
    和「答错」一样让老师无从下手。
    """
    return QAAnswer(
        query_id=query_id,
        answered=False,
        refusal_reason=reason,
        top_similarity=top_similarity,
        redaction=redaction,
    )
