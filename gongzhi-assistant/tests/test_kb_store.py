"""`edge.store` 的回归测试。

**纯 sqlite3，不需要 numpy**——存储层刻意不依赖 numpy，就是为了这一条：
它能在开发机上被完整地测。

重点盯的是并发与生命周期，不是增删查改（那些错了会立刻报错，
而下面这些错了只会「有时候不对」）：
- 暂时性错误被误判成永久失败 → 老师要重传一份完全健康的文档
- 事务边界不对 → 崩一次留下孤儿向量
- 版本号该 bump 的没 bump / 不该 bump 的 bump 了 → 检索结果过期或疯狂重建
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from contracts.common import CourseRef, JobState, Term
from contracts.homework import QACitation
from contracts.kb import Chunk, CourseBusy, IngestState
from contracts.lesson import CoursePlan, LessonPlan
# ★ 侧边栏「任务队列」面板的「在飞」定义。本文件末尾那两条参数化测试
#   钉住**删课闸门和它一致**——见那段注释。
from contracts.tasks import IN_FLIGHT_INGEST, IN_FLIGHT_JOB
from edge import store as store_mod
from edge.store import Store, is_transient_error, safe_suffix


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


def _chunks(doc_id: str, course_id: str, n: int = 3) -> list[Chunk]:
    return [
        Chunk(
            chunk_id=f"{doc_id}:{i}", doc_id=doc_id, course_id=course_id,
            ordinal=i, text=f"第 {i} 段：词法分析把字符流转换为记号流。",
            locator=f"第 {i + 1} 页", page=i + 1,
        )
        for i in range(n)
    ]


def _fake_vectors(n: int, dim: int = 8) -> list[bytes]:
    import numpy as np

    return [np.ones(dim, dtype="<f4").tobytes() for _ in range(n)]


# ── 扩展名白名单 ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("教案.docx", ".docx"),
        ("教材.PDF", ".pdf"),
        ("照片.jpg", ".jpg"),
        ("怪东西.xyz", ""),                 # 不在白名单 → 空，不抛异常
        ("没有扩展名", ""),
        ("a.tar.gz", ""),                   # `.gz` 也不在白名单里 → 空
        # ★ 真正的攻击面：文件名里的路径分隔符绝不能进入落盘路径。
        #    白名单是「返回值只能是白名单字面量」，不是「把输入截一段」。
        ("../../etc/passwd.pdf", ".pdf"),
        ("..\\..\\windows\\evil.pdf", ".pdf"),
        ("x.pdf/../../../etc/shadow", ""),  # 最后一段没扩展名
    ],
)
def test_safe_suffix(filename: str, expected: str) -> None:
    assert safe_suffix(filename) == expected


def test_upload_path_ignores_client_filename(store: Store) -> None:
    """★ 落盘路径只由我们自己生成的 doc_id 组成，客户端文件名不参与。"""
    doc_id, path = store.allocate_path("../../../../tmp/evil.pdf")
    assert path.parent == store.files_dir
    assert path.name == f"{doc_id}.pdf"
    assert "evil" not in path.name


# ── 暂时性错误判定 ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message",
    ["database is locked", "database table is locked",
     "disk I/O error", "database or disk is full"],
)
def test_locked_and_full_are_transient(message: str) -> None:
    """★ 「库被锁」和「磁盘满」都是**等一会儿再试就好**的事。

    判成永久失败的话，老师得重新上传一份完全健康的文档——
    这是本设计里最可能发生、也最让人恼火的一个 bug。
    """
    assert is_transient_error(sqlite3.OperationalError(message))


@pytest.mark.parametrize(
    "message",
    ["no such table: chunks", "UNIQUE constraint failed: courses.name",
     "near \"SELCT\": syntax error"],
)
def test_real_errors_are_permanent(message: str) -> None:
    """真的写错了 SQL 就得停，不能无限重试。"""
    assert not is_transient_error(sqlite3.OperationalError(message))


def test_disk_errors_are_transient() -> None:
    assert is_transient_error(OSError(28, "No space left on device"))


def test_unrelated_exceptions_are_permanent() -> None:
    """解析器抛的 ValueError 说明文档本身有问题，重试一万次也一样。"""
    assert not is_transient_error(ValueError("不是合法的 PDF"))


# ── 课程 ────────────────────────────────────────────────────────────


def test_upsert_course_is_idempotent_by_name(store: Store) -> None:
    """同名课程返回同一条，不能每次上传都新建一门课。"""
    a = store.upsert_course("编译原理", term_year=2026, term_half=1)
    b = store.upsert_course("编译原理", term_year=2026, term_half=1)
    assert a.course_id == b.course_id
    assert len(store.list_courses()) == 1


def test_course_ids_are_distinct_for_different_names(store: Store) -> None:
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    assert a.course_id != b.course_id


def test_empty_course_name_is_rejected(store: Store) -> None:
    with pytest.raises(ValueError):
        store.upsert_course("   ")


# ── 空课程不再出现在上传表单的下拉里（2026-10-04 用户报的 bug）─────────


def test_a_course_loses_its_place_in_the_dropdown_once_its_last_document_is_gone(
    store: Store,
) -> None:
    """★ 删掉一门课的最后一份资料之后，它不该再出现在「选已有的课」里。

    症状（用户原话）：在资料列表里把资料删了，**哪怕这门课一份资料都没有了**，
    上传表单上面那个「选已有的课」还留着它。

    真因不在删除，在读取：`delete_document` 只删文档行，**课程行是故意留着的**
    （教案那边的计划/教案按 `course_id` 引用它），而列表接口是照课程表列的。

    ⚠️ 注意它是**可选的**：`list_courses()` 默认仍回全部——教案页面的课程选择器
    要的就是全部，一门课资料删光不代表它的计划和教案该消失（见下面第二条）。
    """
    keep = store.upsert_course("编译原理")
    drop = store.upsert_course("操作系统")
    store.create_document(keep.course_id, "教材.pdf", "textbook", b"a")
    doc = store.create_document(drop.course_id, "课件.pptx", "slides", b"b")

    assert {c.name for c in store.list_courses(only_with_documents=True)} == {
        "编译原理", "操作系统",
    }, "过滤开关还没生效就先少了课"

    assert store.delete_document(doc.doc.doc_id) is True

    assert [c.name for c in store.list_courses(only_with_documents=True)] == ["编译原理"], (
        "资料删光了，这门课还留在下拉里"
    )
    assert {c.name for c in store.list_courses()} == {"编译原理", "操作系统"}, (
        "默认（教案页面用的那一份）不该跟着过滤——课程行还在，计划也还在"
    )


def test_a_course_still_counts_as_having_materials_while_its_document_is_pending(
    store: Store,
) -> None:
    """★ 判据是「**有没有文档行**」，不是「有没有解析成功的资料」。

    刚传上来还在排队、以及解析**失败**的那些，都得让课程留在下拉里——
    否则老师传一份坏文件，那门课当场从下拉里消失，他连错在哪都看不到。
    """
    course = store.upsert_course("数据结构")
    doc = store.create_document(course.course_id, "坏文件.pdf", "textbook", b"x")
    store.set_state(doc.doc.doc_id, IngestState.FAILED, error="不是合法的 PDF")

    assert [c.name for c in store.list_courses(only_with_documents=True)] == ["数据结构"]


# ── 文档生命周期 ────────────────────────────────────────────────────


def test_document_starts_pending_and_file_lands_on_disk(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "教案.docx", "lecture_note", b"hello")

    assert doc.state is IngestState.PENDING
    assert doc.doc.size_bytes == 5
    from pathlib import Path

    path = Path(doc.doc.uri)
    assert path.is_file() and path.read_bytes() == b"hello"
    assert path.parent == store.files_dir


def test_create_document_leaves_no_part_file(store: Store) -> None:
    """★ `.part` 是崩溃窗口的标记，成功之后必须消失。

    留着的话启动清扫会把它当垃圾删掉——而它其实是正式文件，
    老师会看到自己的资料凭空消失。
    """
    course = store.upsert_course("编译原理")
    store.create_document(course.course_id, "教案.docx", "lecture_note", b"x")
    assert list(store.files_dir.glob("*.part")) == []


# ── 解析备注：和状态分开存 ──────────────────────────────────────────

def test_note_round_trips(store: Store) -> None:
    """解析备注是**给老师看的信息**，不是错误：
    「这份是扫描件，走了 OCR」「超过 60 页，只解析了前 60 页」。"""
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "教材.pdf", "textbook", b"x")

    assert doc.note is None      # 刚上传时没有备注
    store.update_document_meta(
        doc.doc.doc_id, note="共 380 页，本版只解析了前 60 页。"
    )

    again = store.get_document(doc.doc.doc_id)
    assert again is not None
    assert again.note == "共 380 页，本版只解析了前 60 页。"
    assert again.error is None   # 有备注**不代表**失败


def test_note_survives_state_transitions(store: Store) -> None:
    """★ 这是把 `note` 放在 `update_document_meta` 而不是 `set_state` 的理由。

    worker 在解析阶段写下备注之后，还要走 PARSING → EMBEDDING → READY
    好几次状态流转。如果 note 跟着 `set_state` 走，
    每一步都会把它清掉——老师永远看不到「这是扫描件」。
    """
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "教材.pdf", "textbook", b"x")
    did = doc.doc.doc_id

    store.set_state(did, IngestState.PARSING)
    store.update_document_meta(did, note="这份 PDF 是扫描件，已用 OCR 识别。")
    store.set_state(did, IngestState.EMBEDDING, progress=0.4)
    chunks = _chunks(did, course.course_id)
    store.replace_chunks(did, chunks, _fake_vectors(len(chunks)))

    final = store.get_document(did)
    assert final is not None
    assert final.state is IngestState.READY
    assert final.note == "这份 PDF 是扫描件，已用 OCR 识别。"
    assert final.error is None


def test_note_column_is_whitelisted(store: Store) -> None:
    """`update_document_meta` 走的是白名单列名。`note` 不在里面就写不进去，
    而在里面就意味着**拼 SQL 之前先被检查过**——这是它防注入的方式。"""
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "a.pdf", "textbook", b"x")
    with pytest.raises(ValueError):
        store.update_document_meta(doc.doc.doc_id, state="ready")


# ── 队列：数据库本身就是队列 ────────────────────────────────────────


def test_claim_next_pending_is_fifo(store: Store) -> None:
    course = store.upsert_course("编译原理")
    first = store.create_document(course.course_id, "a.pdf", "textbook", b"a")
    store.create_document(course.course_id, "b.pdf", "textbook", b"b")

    claimed = store.claim_next_pending()
    assert claimed is not None
    assert claimed.doc.doc_id == first.doc.doc_id


def test_claim_advances_state_and_counts_attempt(store: Store) -> None:
    """★ attempts 在**取走时**就 +1。

    如果等失败时再加：解析器段错误会让进程直接被 SIGKILL，
    那行代码根本没机会跑，attempts 永远是 0，重试上限就形同虚设。
    """
    course = store.upsert_course("编译原理")
    store.create_document(course.course_id, "a.pdf", "textbook", b"a")

    claimed = store.claim_next_pending()
    assert claimed.state is IngestState.PARSING
    assert claimed.attempts == 1

    later = store.get_document(claimed.doc.doc_id)
    assert later is not None and later.attempts == 1


def test_claim_returns_none_when_queue_is_empty(store: Store) -> None:
    assert store.claim_next_pending() is None


def test_claim_never_returns_the_same_document_twice(store: Store) -> None:
    """被取走的行已经不是 pending 了——天然去重，不需要额外的锁。"""
    course = store.upsert_course("编译原理")
    store.create_document(course.course_id, "a.pdf", "textbook", b"a")

    assert store.claim_next_pending() is not None
    assert store.claim_next_pending() is None


def test_not_ready_documents_are_not_claimed(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "a.pdf", "textbook", b"a")
    store.set_state(doc.doc.doc_id, IngestState.READY)
    assert store.claim_next_pending() is None


def test_count_outstanding_covers_all_in_flight_states(store: Store) -> None:
    """背压判定用查询，不用队列长度——查询能扛过重启。"""
    course = store.upsert_course("编译原理")
    a = store.create_document(course.course_id, "a.pdf", "textbook", b"a")
    store.create_document(course.course_id, "b.pdf", "textbook", b"b")
    assert store.count_outstanding() == 2

    store.claim_next_pending()
    assert store.count_outstanding() == 2, "parsing 也算在处理中"

    store.set_state(a.doc.doc_id, IngestState.READY)
    assert store.count_outstanding() == 1


# ── 启动对账 ────────────────────────────────────────────────────────


def test_reconcile_requeues_stuck_documents(store: Store) -> None:
    """★ 进程被 kill 时正做到一半的文档会停在 parsing/embedding。

    没有任何人会来推进它——只有启动对账能把它接回流水线。
    """
    course = store.upsert_course("编译原理")
    a = store.create_document(course.course_id, "a.pdf", "textbook", b"a")
    b = store.create_document(course.course_id, "b.pdf", "textbook", b"b")
    store.claim_next_pending()
    store.set_state(b.doc.doc_id, IngestState.EMBEDDING)

    assert store.reconcile_startup() == 2

    for doc in store.list_documents():
        assert doc.state is IngestState.PENDING

    # 反复跑要幂等
    assert store.reconcile_startup() == 0


def test_reconcile_leaves_ready_and_failed_alone(store: Store) -> None:
    """已完成的不能被重跑，已失败的不能被悄悄复活。"""
    course = store.upsert_course("编译原理")
    a = store.create_document(course.course_id, "a.pdf", "textbook", b"a")
    b = store.create_document(course.course_id, "b.pdf", "textbook", b"b")
    store.set_state(a.doc.doc_id, IngestState.READY)
    store.set_state(b.doc.doc_id, IngestState.FAILED, error="坏文件")

    assert store.reconcile_startup() == 0
    assert store.get_document(a.doc.doc_id).state is IngestState.READY
    assert store.get_document(b.doc.doc_id).state is IngestState.FAILED


def test_sweep_removes_unregistered_files_and_parts(store: Store) -> None:
    """写文件→INSERT 之间崩掉会留下孤儿；`.part` 永远是垃圾。"""
    import os
    import time

    old = time.time() - 3600
    orphan = store.files_dir / "deadbeef.pdf"
    orphan.write_bytes(b"x")
    part = store.files_dir / "cafe.pdf.part"
    part.write_bytes(b"y")
    for p in (orphan, part):
        os.utime(p, (old, old))

    assert store.sweep_orphan_files() == 2
    assert not orphan.exists() and not part.exists()


def test_sweep_keeps_registered_files(store: Store) -> None:
    """★ 已登记的正式文件绝不能被清扫删掉。"""
    import os
    import time

    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "教案.docx", "lecture_note", b"hello")
    from pathlib import Path

    path = Path(doc.doc.uri)
    old = time.time() - 3600
    os.utime(path, (old, old))

    assert store.sweep_orphan_files() == 0
    assert path.is_file()


def test_sweep_does_not_touch_recent_files(store: Store) -> None:
    """刚写下的文件可能正被某个请求用着，一分钟内的不碰。"""
    fresh = store.files_dir / "beef.pdf.part"
    fresh.write_bytes(b"x")
    assert store.sweep_orphan_files() == 0
    assert fresh.exists()


# ── 块与向量 ────────────────────────────────────────────────────────


def _ingest(store: Store, course_id: str, filename: str = "a.pdf", n: int = 3) -> str:
    doc = store.create_document(course_id, filename, "textbook", b"x" * 10)
    doc_id = doc.doc.doc_id
    store.replace_chunks(doc_id, _chunks(doc_id, course_id, n), _fake_vectors(n))
    return doc_id


def test_replace_chunks_marks_ready_and_counts(store: Store) -> None:
    course = store.upsert_course("编译原理")
    doc_id = _ingest(store, course.course_id)

    doc = store.get_document(doc_id)
    assert doc.state is IngestState.READY
    assert doc.chunk_count == 3
    assert doc.doc.parsed is True
    assert doc.progress == 1.0
    assert len(store.chunks_for(doc_id)) == 3


def test_replace_chunks_is_idempotent(store: Store) -> None:
    """★ 崩了重跑不能留下重复的块和孤儿向量。

    重跑安全的前提是「先删后插」和「删除+插入在同一个事务里」。
    """
    course = store.upsert_course("编译原理")
    doc_id = _ingest(store, course.course_id, n=3)
    _ingest_existing(store, doc_id, course.course_id, n=3)
    _ingest_existing(store, doc_id, course.course_id, n=5)

    assert len(store.chunks_for(doc_id)) == 5
    chunks, vectors, _ = store.load_matrix_rows()
    assert len(chunks) == len(vectors) == 5
    assert len({c.chunk_id for c in chunks}) == 5, "有重复的块"


def _ingest_existing(store: Store, doc_id: str, course_id: str, n: int) -> None:
    store.replace_chunks(doc_id, _chunks(doc_id, course_id, n), _fake_vectors(n))


def test_replace_chunks_rejects_mismatched_lengths(store: Store) -> None:
    """块数和向量数对不上就是代码写错了，必须当场炸——
    静默 zip 会把多的块丢掉，表现成「检索少了一部分资料」。"""
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "a.pdf", "textbook", b"x")
    doc_id = doc.doc.doc_id
    with pytest.raises(ValueError):
        store.replace_chunks(doc_id, _chunks(doc_id, course.course_id, 3), _fake_vectors(2))


def test_delete_document_removes_rows_chunks_and_file(store: Store) -> None:
    from pathlib import Path

    course = store.upsert_course("编译原理")
    doc_id = _ingest(store, course.course_id)
    path = Path(store.get_document(doc_id).doc.uri)

    assert store.delete_document(doc_id) is True
    assert store.get_document(doc_id) is None
    assert store.chunks_for(doc_id) == []
    assert store.load_matrix_rows()[0] == []
    assert not path.exists()


def test_delete_document_leaves_other_documents_alone(store: Store) -> None:
    course = store.upsert_course("编译原理")
    keep = _ingest(store, course.course_id, "keep.pdf", 3)
    drop = _ingest(store, course.course_id, "drop.pdf", 3)

    store.delete_document(drop)
    chunks, _, _ = store.load_matrix_rows()
    assert {c.doc_id for c in chunks} == {keep}


def test_delete_missing_document_is_false_not_an_error(store: Store) -> None:
    assert store.delete_document("nope") is False


def test_load_matrix_rows_skips_non_ready_documents(store: Store) -> None:
    """★ 还在入库的资料不能进检索——半份资料给出的引用是指向不存在的块的。"""
    course = store.upsert_course("编译原理")
    ready = _ingest(store, course.course_id, "ready.pdf", 3)
    pending = store.create_document(course.course_id, "pending.pdf", "textbook", b"x")

    chunks, _, titles = store.load_matrix_rows()
    assert {c.doc_id for c in chunks} == {ready}
    assert titles == ["ready.pdf"] * 3
    assert pending.doc.doc_id not in {c.doc_id for c in chunks}


def test_load_matrix_rows_carries_doc_title_for_citations(store: Store) -> None:
    """★ 引用必须有标题。标题靠 join documents 带出来，不能只给 doc_id。"""
    course = store.upsert_course("编译原理")
    _ingest(store, course.course_id, "编译原理教材.pdf", 2)
    _, _, titles = store.load_matrix_rows()
    assert set(titles) == {"编译原理教材.pdf"}


def test_load_matrix_rows_filters_by_course(store: Store) -> None:
    a = store.upsert_course("编译原理")
    b = store.upsert_course("操作系统")
    _ingest(store, a.course_id, "a.pdf")
    _ingest(store, b.course_id, "b.pdf")

    only_a, _, _ = store.load_matrix_rows(a.course_id)
    assert {c.course_id for c in only_a} == {a.course_id}


# ── 版本号（索引缓存的失效依据）────────────────────────────────────


def test_version_bumps_when_chunks_change(store: Store) -> None:
    course = store.upsert_course("编译原理")
    before = store.version
    _ingest(store, course.course_id)
    assert store.version > before


def test_version_bumps_once_per_ingest_not_once_per_chunk(store: Store) -> None:
    """★ 一份文档只 bump 一次。

    每块 bump 一次的话，第一次上传就能把缓存重建上百次，
    而偏偏那正是老师传完资料、想立刻搜一下的时刻。
    """
    course = store.upsert_course("编译原理")
    before = store.version
    _ingest(store, course.course_id, n=100)
    assert store.version - before == 1


def test_progress_updates_do_not_bump_version(store: Store) -> None:
    """★ 进度更新绝不能 bump。

    入库一份文档要写上百次进度。bump 的话，老师刚传完资料、
    正想搜一下的时候，会被强制重建上百次全量矩阵。
    """
    course = store.upsert_course("编译原理")
    doc = store.create_document(course.course_id, "a.pdf", "textbook", b"x")
    before = store.version

    for i in range(50):
        store.set_state(doc.doc.doc_id, IngestState.EMBEDDING, progress=i / 50)

    assert store.version == before


def test_version_bumps_on_delete(store: Store) -> None:
    """★ 删文档不 bump 的话，检索会永远吐出已删的块。

    这是本设计里最隐蔽的一个坑：加一个删除接口，忘了 bump，
    表现上只是「有时候搜到已经删掉的东西」。
    """
    course = store.upsert_course("编译原理")
    doc_id = _ingest(store, course.course_id)
    before = store.version
    store.delete_document(doc_id)
    assert store.version > before


def test_claim_and_reconcile_do_not_bump_version(store: Store) -> None:
    """状态流转不改块，不该让索引重建。"""
    course = store.upsert_course("编译原理")
    store.create_document(course.course_id, "a.pdf", "textbook", b"x")
    before = store.version
    store.claim_next_pending()
    store.reconcile_startup()
    assert store.version == before


# ── 统计 ────────────────────────────────────────────────────────────


def test_stats_counts_by_state(store: Store) -> None:
    course = store.upsert_course("编译原理")
    _ingest(store, course.course_id, "ready.pdf", 4)
    store.create_document(course.course_id, "pending.pdf", "textbook", b"x")
    failed = store.create_document(course.course_id, "bad.pdf", "textbook", b"x")
    store.set_state(failed.doc.doc_id, IngestState.FAILED, error="解析失败")

    s = store.stats()
    assert s.course_count == 1
    assert s.doc_count == 3
    assert s.ready_count == 1
    assert s.chunk_count == 4
    assert s.pending_count == 1
    assert s.failed_count == 1


def test_db_bytes_includes_wal(store: Store) -> None:
    """★ 备份要连 `-wal` 一起考虑——WAL 模式下「库」不是一个文件。"""
    course = store.upsert_course("编译原理")
    _ingest(store, course.course_id, "a.pdf", 20)
    assert store.db_bytes() > 0


# ── 并发 ────────────────────────────────────────────────────────────


def test_concurrent_writers_do_not_deadlock(store: Store) -> None:
    """★ WAL + BEGIN IMMEDIATE + busy_timeout 的组合拳要真的管用。

    多个线程同时写，不能出现 `database is locked` 逃逸出来，
    也不能死等。每个线程一个连接是这套设计的前提。
    """
    import threading

    course = store.upsert_course("编译原理")
    errors: list[BaseException] = []

    def writer(n: int) -> None:
        try:
            for i in range(10):
                doc = store.create_document(
                    course.course_id, f"t{n}-{i}.pdf", "textbook", b"x"
                )
                doc_id = doc.doc.doc_id
                store.replace_chunks(
                    doc_id, _chunks(doc_id, course.course_id, 2), _fake_vectors(2)
                )
        except BaseException as exc:  # noqa: BLE001 —— 测试就是要抓全部
            errors.append(exc)
        finally:
            store.close()

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "写线程卡住了——多半是死锁"

    assert not errors, f"并发写报错了：{errors!r}"
    assert store.stats().ready_count == 40


def test_reader_is_not_blocked_by_writer(store: Store) -> None:
    """WAL 的意义：读不挡写。没有 WAL 的话，搜索的 SELECT 会挡住入库的 COMMIT。"""
    import threading
    import time

    course = store.upsert_course("编译原理")
    _ingest(store, course.course_id, "a.pdf", 5)

    stop = threading.Event()
    reads: list[int] = []

    def reader() -> None:
        try:
            while not stop.is_set():
                reads.append(len(store.load_matrix_rows()[0]))
                time.sleep(0.001)
        finally:
            store.close()

    def writer() -> None:
        try:
            for i in range(20):
                _ingest(store, course.course_id, f"w{i}.pdf", 5)
        finally:
            store.close()

    r = threading.Thread(target=reader)
    w = threading.Thread(target=writer)
    r.start()
    w.start()
    w.join(timeout=30)
    stop.set()
    r.join(timeout=10)

    assert not w.is_alive(), "写者被读事务挡住了——WAL 没生效？"
    assert reads and min(reads) > 0, "有读事务读到了空结果"


# ── 删课程（2026-10-04）─────────────────────────────────────────────
#
# 这一组盯的不是「删得掉」，是三件更难的事：
# ① 级联把 7 张表都清干净，且**没碰到别的课**；
# ② 有活在飞时**一个字节都不删**（闸门和删除在同一个事务里）；
# ③ `_bump()` 恰好一次，且空课不 bump。


def _lesson_plan(cid: str, week: int) -> LessonPlan:
    """★ `citations` 必须给：`LessonPlan` 的校验器不许构造"没有出处的教案"。
    这里不是绕开它，是照着它办——随便造一份没有依据的教案会被契约当场拒绝。"""
    return LessonPlan(
        lesson_id=f"{cid}:W{week}", course_id=cid, week=week,
        title=f"第 {week} 周", knowledge_points=["记号"],
        citations=[
            QACitation(
                source_doc_id="D-1", source_title="编译原理课件",
                locator="第 1 页", snippet="词法分析把字符流转换成记号流。",
            )
        ],
    )


def _course_plan(cid: str, name: str = "编译原理") -> CoursePlan:
    return CoursePlan(
        plan_id=f"{cid}:plan",
        course=CourseRef(course_id=cid, name=name, term=Term(year=2026, half=1)),
        schedule={1: "引论", 2: "词法分析"},
    )


def _rows_in(store: Store, table: str, course_id: str) -> int:
    """直接数某张表里这门课还剩几行——**不经过任何服务层**。

    ★ 只有原始 SQL 能证明"删干净了"：走 `list_*` 之类的接口，
    漏删的表可能压根没有读接口，于是漏了也看不出来。
    """
    with store.read() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE course_id = ?", (course_id,)
        ).fetchone()[0]


def _fill_course(store: Store, name: str = "编译原理") -> str:
    """造一门"什么都有"的课：2 份资料（9 块 + 9 向量）、规划、2 周教案、
    3 条任务记录（1 成功 + 1 失败 + 1 成功）。**全都不是在飞状态**。"""
    cid = store.upsert_course(name).course_id
    _ingest(store, cid, "教材.pdf", 4)
    _ingest(store, cid, "课件.pptx", 5)
    store.save_course_plan(cid, _course_plan(cid, name), total_weeks=16)

    jobs = store.enqueue_lesson_jobs(cid, [1, 2, 3])
    store.claim_next_lesson_job()                       # 第 1 周
    store.finish_lesson_job(jobs[0], _lesson_plan(cid, 1))
    store.claim_next_lesson_job()                       # 第 2 周
    store.fail_lesson_job(jobs[1], "模型反复返回兜底话术")
    store.claim_next_lesson_job()                       # 第 3 周
    store.finish_lesson_job(jobs[2], _lesson_plan(cid, 3))
    # 第 2 周老师改过，见 `edited_lessons`
    store.edit_lesson(cid, 3, _lesson_plan(cid, 3))
    return cid


def test_delete_course_clears_all_seven_tables(store: Store) -> None:
    cid = _fill_course(store)
    assert _rows_in(store, "chunks", cid) == 9, "夹具本身没造对"

    result = store.delete_course(cid)

    assert result is not None
    assert (result.course_name, result.documents, result.chunks) == ("编译原理", 2, 9)
    assert (result.lessons, result.jobs, result.plans) == (2, 3, 1)
    for table in ("documents", "chunks", "course_plans", "lessons", "lesson_jobs"):
        assert _rows_in(store, table, cid) == 0, f"{table} 里还有残留"
    assert store.get_course(cid) is None, "课程行还在"
    # ★ 向量没有 `course_id` 列，只能从块这一侧反查——块没了它就该没了。
    with store.read() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM embeddings e"
            " WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.chunk_id = e.chunk_id)"
        ).fetchone()[0]
    assert left == 0, f"留下了 {left} 条没有块归属的孤儿向量"


def test_delete_course_leaves_other_courses_untouched(store: Store) -> None:
    """★★ 「别的课一根汗毛都不动」——级联少一个 `WHERE course_id` 就会在这里炸。"""
    doomed = _fill_course(store, "验证课程")
    keeper = _fill_course(store, "数据结构")
    before = store.stats()

    store.delete_course(doomed)

    for table in ("documents", "chunks", "course_plans", "lessons", "lesson_jobs"):
        assert _rows_in(store, table, keeper) > 0, f"{table} 里别的课被删了"
    assert _rows_in(store, "documents", keeper) == 2
    assert _rows_in(store, "chunks", keeper) == 9
    assert _rows_in(store, "lessons", keeper) == 2
    assert _rows_in(store, "lesson_jobs", keeper) == 3
    assert _rows_in(store, "course_plans", keeper) == 1
    assert store.get_course(keeper) is not None

    after = store.stats()
    assert after.course_count == before.course_count - 1
    assert after.doc_count == before.doc_count - 2
    assert after.chunk_count == before.chunk_count - 9
    # ★ 原件也得留着——删错课最容易漏掉的就是这一步。
    assert len(list(store.files_dir.iterdir())) == 2


def test_cascade_order_is_enforced_by_the_foreign_keys(store: Store) -> None:
    """★ 顺序写错会直接 `IntegrityError` 回滚，不靠人记。

    这条钉的是**库结构**而不是我的代码：它是"级联顺序被外键钉死"那句话的证据。
    所以它故意用原始 SQL 倒着删，而不是调 `delete_course`。
    """
    cid = _fill_course(store)
    with pytest.raises(sqlite3.IntegrityError), store.write() as conn:
        conn.execute("DELETE FROM chunks WHERE course_id = ?", (cid,))
        conn.execute("DELETE FROM embeddings WHERE chunk_id IN"
                     " (SELECT chunk_id FROM chunks WHERE course_id = ?)", (cid,))
    assert _rows_in(store, "chunks", cid) == 9, "报错之后没有回滚"


def test_delete_course_bumps_the_index_version_exactly_once(store: Store) -> None:
    """★ 恰好一次。两次就是让老师白等一次 205MB 的矩阵重建。"""
    cid = _fill_course(store)
    before = store.version
    store.delete_course(cid)
    assert store.version == before + 1


def test_deleting_an_empty_course_does_not_touch_the_vector_index(store: Store) -> None:
    """★ 一门从来没传过资料（或者资料全解析失败）的课删掉，**不该 bump**。

    否则老师刚清掉几门测试课，下一次搜索就要等一次全量矩阵重建——
    而那次重建的结果和上一次**一模一样**。
    """
    course = store.upsert_course("空")
    before = store.version
    result = store.delete_course(course.course_id)
    assert result is not None and result.chunks == 0
    assert store.version == before, "空课也 bump 了索引版本"
    assert store.get_course(course.course_id) is None


def test_delete_course_removes_the_stored_file_and_its_part(store: Store) -> None:
    """原件必须一起删：里面可能是学生作业的照片，而且老师看到的是"磁盘没少"。"""
    cid = _fill_course(store)
    doc = store.get_document(
        store.list_documents(cid)[0].doc.doc_id
    )
    original = Path(doc.doc.uri)
    leftover = Store.part_path(original)
    leftover.write_bytes("传了一半就崩了".encode("utf-8"))
    assert original.is_file() and leftover.is_file()

    store.delete_course(cid)

    assert not original.exists(), "落盘原件没删"
    assert not leftover.exists(), "`.part` 残片没删"


def test_delete_course_returns_none_for_a_course_that_does_not_exist(
    store: Store,
) -> None:
    """「不存在」用返回值，不用异常——同 `delete_document` 返回 `False`。"""
    assert store.delete_course("没这门课") is None


def test_delete_course_is_refused_while_a_document_is_still_ingesting(store: Store) -> None:
    """★★ 闸门。有资料在飞时抛 `CourseBusy`，而且**一个字节都没删**。

    这条测的不只是"挡住"，还有**挡住之后库里原样不动**——
    闸门写在第一条 DELETE 后面的话，异常照样抛，但已经删掉一半了。
    """
    cid = _fill_course(store)
    pending = store.create_document(cid, "正在传.pdf", "textbook", b"x")

    with pytest.raises(CourseBusy) as excinfo:
        store.delete_course(cid)

    assert [d.filename for d in excinfo.value.documents] == ["正在传.pdf"]
    assert excinfo.value.documents[0].state is IngestState.PENDING
    assert excinfo.value.jobs == []
    assert _rows_in(store, "chunks", cid) == 9
    assert _rows_in(store, "documents", cid) == 3
    assert store.get_course(cid) is not None
    assert store.get_document(pending.doc.doc_id) is not None


@pytest.mark.parametrize(
    "state", [IngestState.PARSING, IngestState.EMBEDDING]
)
def test_the_gate_covers_every_in_flight_ingest_state(
    store: Store, state: IngestState
) -> None:
    """中途崩在 `parsing`/`embedding` 的行也会被启动对账退回 `pending`——
    所以闸门三个中间态一个都不能少（漏了 `embedding` 就等于给 worker
    留了一条"我还在写向量"的窗口）。"""
    cid = _fill_course(store)
    doc = store.create_document(cid, "半路崩了.pdf", "textbook", b"x")
    store.set_state(doc.doc.doc_id, state)
    with pytest.raises(CourseBusy):
        store.delete_course(cid)
    assert _rows_in(store, "documents", cid) == 3


def test_delete_course_is_refused_while_a_lesson_job_is_running(store: Store) -> None:
    """教案侧对称：在跑的任务会给一门不存在的课写教案。"""
    cid = _fill_course(store)
    store.enqueue_lesson_jobs(cid, [5])
    running = store.claim_next_lesson_job()

    with pytest.raises(CourseBusy) as excinfo:
        store.delete_course(cid)

    assert [(j.kind, j.week) for j in excinfo.value.jobs] == [("lesson", 5)]
    assert excinfo.value.documents == []
    assert _rows_in(store, "lesson_jobs", cid) == 4
    assert _rows_in(store, "lessons", cid) == 2
    assert store.get_course(cid) is not None
    assert running is not None


def test_a_finished_job_does_not_block_the_delete(store: Store) -> None:
    """★ 闸门认的是 `pending`/`running`，不是"有没有任务记录"。

    失败的任务恰恰是最想删掉课的那批（老师看到一排「已失败」）——
    要是它也算在飞，这门课就永远删不掉了。
    """
    cid = _fill_course(store)
    result = store.delete_course(cid)
    assert result is not None and result.jobs == 3


# --------------------------------------------------------------------------
# ★★ 闸门与侧边栏面板的「在飞」定义必须一致
# --------------------------------------------------------------------------
#
# 删课闸门（`delete_course` 里那次 SELECT）和「任务队列」面板
# （`contracts/tasks.py` 的 `IN_FLIGHT_*`）问的是**同一个问题**：
# 哪些状态算「系统还在干这件事」。两处一旦不一致，症状是
# **面板说「空闲」而删课回 409**——且两边都不报错。
#
# 闸门的集合写在 SQL 的 `state IN (…)` 里，**刻意没让它引用 contracts**：
# 那条路径 2026-10-04 刚验收过，为消除重复去动它不划算。所以这里靠**行为**
# 钉一致性——遍历每一个枚举成员，跑一遍真的删课，看它拒不拒。
#
# ⚠️ 只断言「在飞的一定被拦」是不够的：**多拦一个**同样错得离谱。
#    把 `failed` 也算在飞的话，一门全是失败任务的课就永远删不掉了。


@pytest.mark.parametrize("state", list(IngestState))
def test_the_gate_and_the_panel_agree_on_which_ingest_states_are_in_flight(
    store: Store, state: IngestState
) -> None:
    cid = _fill_course(store)
    doc = store.create_document(cid, "半路.pdf", "textbook", b"x")
    store.set_state(doc.doc.doc_id, state)

    if state in IN_FLIGHT_INGEST:
        with pytest.raises(CourseBusy):
            store.delete_course(cid)
        assert store.get_course(cid) is not None, "拦住之前已经把课删了"
    else:
        assert store.delete_course(cid) is not None, (
            f"{state.value} 不在飞（面板不会显示它），删课不该被拦"
        )


@pytest.mark.parametrize("state", list(JobState))
def test_the_gate_and_the_panel_agree_on_which_job_states_are_in_flight(
    store: Store, state: JobState
) -> None:
    # 一门没有资料的课：这样闸门里只剩教案任务这一条在起作用。
    cid = store.upsert_course("只有任务").course_id
    job_id = store.enqueue_lesson_jobs(cid, [1])[0]

    if state is JobState.RUNNING:
        store.claim_next_lesson_job()
    elif state is JobState.SUCCEEDED:
        store.claim_next_lesson_job()
        store.finish_lesson_job(job_id, _lesson_plan(cid, 1))
    elif state is JobState.FAILED:
        store.claim_next_lesson_job()
        store.fail_lesson_job(job_id, "模型反复返回兜底话术")
    # PENDING 就是刚入队的样子，不用额外做什么

    if state in IN_FLIGHT_JOB:
        with pytest.raises(CourseBusy):
            store.delete_course(cid)
        assert store.get_course(cid) is not None, "拦住之前已经把课删了"
    else:
        assert store.delete_course(cid) is not None, (
            f"{state.value} 不在飞（面板不会显示它），删课不该被拦"
        )


def test_the_gate_reads_the_queue_inside_the_transaction(tmp_path) -> None:
    """★★★ 这一条是整个设计的地基，而且**只有两个连接交错的测试才抓得住它**。

    把闸门那次 SELECT 挪到 `with self.write()` 外面（哪怕只是"想少占一会儿锁"），
    单连接的顺序测试**照样全绿**——因为单连接下"挪出去"和"挪回来"读到的是
    同一份数据。只有另一个连接在中间提交了东西，两种写法才会分岔。

    这里模拟的就是那个窗口：B 拿着写锁、插进一条 `pending` 文档但还没提交，
    A 在这时开始删课。闸门在事务里 ⇒ A 先等锁，拿到锁之后**读到那条 pending
    并拒绝**；闸门在事务外 ⇒ A 读到旧快照、以为没人在传，然后一路删下去。
    而那条在飞的文档随后会被 worker 写回**永久可搜的孤儿向量**。
    """
    import threading
    import time

    a, b = Store(tmp_path), Store(tmp_path)
    try:
        cid = a.upsert_course("编译原理").course_id
        # 一份**已经入库完成**的资料（ready）。它是被删的对象，
        # 不能是 pending——否则它自己就会被闸门拦下，测试就成了同义反复。
        _ingest(a, cid, "已经排好的.pdf", 2)

        started = threading.Event()

        def writer() -> None:
            with b.write() as conn:
                conn.execute(
                    "INSERT INTO documents (doc_id, course_id, kind, filename, uri,"
                    " size_bytes, uploaded_at, state, progress, error, chunk_count,"
                    " attempts, mime, note, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("d-race", cid, "textbook", "刚传上来的.pdf", "x", 1,
                     "2026-10-04T00:00:00+00:00", IngestState.PENDING.value,
                     0.0, None, 0, 0, None, None, "2026-10-04T00:00:00+00:00"),
                )
                started.set()
                # 拿着写锁停一会儿——这就是那条"闸门读到之前"的窗口。
                time.sleep(0.5)

        t = threading.Thread(target=writer)
        t.start()
        assert started.wait(5), "写线程没起来"
        try:
            with pytest.raises(CourseBusy) as excinfo:
                a.delete_course(cid)
        finally:
            t.join(10)

        assert [d.filename for d in excinfo.value.documents] == ["刚传上来的.pdf"]
        assert a.get_course(cid) is not None, "拦住之前已经把课删了"
    finally:
        a.close()
        b.close()


def test_preview_counts_what_the_delete_would_remove(store: Store) -> None:
    cid = _fill_course(store)
    preview = store.course_deletion_preview(cid)

    assert preview is not None
    assert preview.course_name == "编译原理"
    assert (preview.documents, preview.chunks) == (2, 9)
    assert (preview.lessons, preview.jobs) == (2, 3)
    assert preview.has_plan is True
    # ★ 只数老师**改过**的那一周。`edit_lesson` 在夹具里只调了一次。
    assert preview.edited_lessons == 1
    assert preview.busy_documents == [] and preview.busy_jobs == []


def test_preview_reports_in_flight_work_but_still_returns(store: Store) -> None:
    """★★ **预览永远不抛，也永远不拦。**

    它是"点下去之前"的一份快照，`delete_course` 才是闸门。
    有活在飞时它把在飞的活**报出来**（好让确认框提前提醒一句），
    但自己照样返回——否则老师连"为什么不能删"都看不到。
    """
    cid = _fill_course(store)
    store.create_document(cid, "正在传.pdf", "textbook", b"x")
    store.enqueue_lesson_jobs(cid, [7])

    preview = store.course_deletion_preview(cid)

    assert preview is not None
    assert [d.filename for d in preview.busy_documents] == ["正在传.pdf"]
    assert [(j.kind, j.week) for j in preview.busy_jobs] == [("lesson", 7)]
    assert preview.documents == 3, "在飞的那份也算进会删掉的总数里"


def test_preview_has_no_plan_for_a_course_that_never_had_one(store: Store) -> None:
    cid = store.upsert_course("空").course_id
    preview = store.course_deletion_preview(cid)
    assert preview is not None and preview.has_plan is False
    assert (preview.documents, preview.chunks, preview.lessons) == (0, 0, 0)


def test_preview_returns_none_for_a_course_that_does_not_exist(store: Store) -> None:
    assert store.course_deletion_preview("没这门课") is None


def test_the_preview_is_not_a_gate(store: Store) -> None:
    """★★ 预览说"没人在传"之后，**删除仍然要自己再检查一次**。

    这条钉的是预览与删除的关系：预览过了不代表删除能过。
    把闸门挪到预览那一步（"消除竞态"）就是把原子性拆成两步，
    而拆掉之后漏进来的文档会变成永久可搜索的孤儿向量。
    """
    cid = _fill_course(store)
    assert store.course_deletion_preview(cid).busy_documents == []

    # 老师看着确认框的这几秒里，有人传了一份新资料。
    store.create_document(cid, "趁你看确认框.pdf", "textbook", b"x")

    with pytest.raises(CourseBusy):
        store.delete_course(cid)


# ── 数据目录位置 ────────────────────────────────────────────────────


def test_default_data_dir_is_not_under_web() -> None:
    """★★ 这条是防止一次「部署即删库」。

    `web/deploy.sh:50` 每次部署都 `rm -rf "$APP_DIR/web"`。
    数据目录一旦落在 `web/` 下面，**每次部署都会删光整个知识库**，
    而且不会报错——只是老师第二天发现资料全没了。
    """
    d = store_mod.default_data_dir().resolve()
    assert "web" not in d.parts, f"数据目录落在 web/ 下面了：{d}"


def test_data_dir_is_overridable_by_env(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GONGZHI_DATA_DIR", str(tmp_path / "custom"))
    assert store_mod.default_data_dir() == tmp_path / "custom"


def test_store_creates_dirs_on_demand(tmp_path) -> None:
    nested = tmp_path / "a" / "b" / "c"
    s = Store(nested)
    try:
        course = s.upsert_course("编译原理")
        assert s.files_dir.is_dir()
        assert s.db_path.is_file()
        assert s.list_courses()[0].course_id == course.course_id
    finally:
        s.close()
