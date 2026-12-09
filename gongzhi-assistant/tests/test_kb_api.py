"""`web/backend/kb.py` 的接口回归测试。

## 这一层测什么，不测什么

**不测**检索质量、不测门控——那些在 `tests/test_kb_ask.py` 里，用真 `KnowledgeBase`
+ 假 embedder 测。这里测的是**接口层自己的职责**：

1. **路由顺序**：`/api/kb/*` 必须命中 JSON，而不是被 SPA 兜底回一份 `index.html`。
   ★ 这是本文件里最值钱的一条——顺序错了以后的报错是「JSON 解析失败」，
   跟「路由注册晚了一行」看起来毫无关系。
2. **上传真的落到了盘上**，而且失败时**暂存文件被删掉**（不然它就是一份
   谁也不会来收的垃圾，还会让磁盘占用对不上）。
3. **背压**：排队满了要在收文件**之前**就 503。
4. **降级**：后端不可用是 503 + 原因，不是 500，也不是「一份资料都没有」的空列表。

假服务是关键：不注入的话这些测试全得在盒子上跑，等于不测。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from contracts.common import SourceDoc
from contracts.homework import QAAnswer, QACitation
from contracts.kb import (
    BusyDocument,
    BusyJob,
    Chunk,
    CourseBusy,
    CourseDeleteResult,
    CourseDeletionPreview,
    CourseRecord,
    IngestState,
    KBDocument,
    KBStats,
    SearchHit,
)
from contracts.lesson import COURSE_PLAN_KIND
from interfaces.kb_service import UnavailableKBService, set_kb_service
from web.backend.app import app
from web.backend.kb import MAX_OUTSTANDING

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# 假服务
# --------------------------------------------------------------------------


class FakeKB:
    """够用的假知识库。**不碰模型、不碰 SQLite**，但真的往磁盘写文件。"""

    name = "fake"

    def __init__(self, tmp_path: Path, *, available: bool = True) -> None:
        self.dir = tmp_path / "files"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.available = available
        self.outstanding = 0
        # 记下每次交互，测试断言「文件真的写了」「失败了有清理」
        self.parts: dict[str, Path] = {}
        self.committed: list[tuple[str, int]] = []
        self.deleted: list[str] = []
        self.fail_commit = False
        self.raise_on_available = False
        self.asked: list[tuple[str, str | None]] = []
        self.searched: list[tuple[str, int, str | None]] = []
        self.course_filters: list[bool] = []
        self.started = 0
        self.stopped = 0
        self._n = 0
        # ── 删课程 ──
        self.previewed: list[str] = []
        self.deleted_courses: list[str] = []
        # "busy" 那门课：一份在入库的资料（向量化中）+ 两个在跑的任务
        # （第 7 周 + 整份课程教学计划）。文案测试要能读出这三样。
        self._busy_docs = [
            BusyDocument(doc_id="d1", filename="期末试卷.pdf",
                         state=IngestState.EMBEDDING),
        ]
        self._busy_jobs = [
            BusyJob(kind="lesson", week=7),
            BusyJob(kind=COURSE_PLAN_KIND, week=16),
        ]

    # ── 能力 ──
    def capabilities(self) -> set[str]:
        return {"ingest", "search", "cite", "ask", "course_delete"}

    def is_available(self) -> bool:
        if self.raise_on_available:
            raise OSError("假装探测坏了")
        return self.available

    # ── 课程 ──
    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        # ★ 记下这个开关：路由**必须原样转给服务层**，自己不掺和过滤。
        #   ⚠️ 签名少一个参数的话，路由里那句 `except Exception` 会把它吞掉，
        #   表现成「下拉框莫名其妙空了」——所以这里必须**收得下这个参数**。
        self.course_filters.append(only_with_documents)
        return [CourseRecord(course_id="c1", name="编译原理", term_year=2026,
                             term_half=1, created_at=NOW)]

    def ensure_course(self, name: str, code=None, term_year=0, term_half=1):
        return CourseRecord(course_id=f"c-{name}", name=name, code=code,
                            term_year=term_year or 2026, term_half=term_half,
                            created_at=NOW)

    # ── 上传 ──
    def allocate_upload(self, filename: str) -> tuple[str, Path]:
        self._n += 1
        doc_id = f"doc{self._n}"
        part = self.dir / f"{doc_id}.part"
        self.parts[doc_id] = part
        return doc_id, part

    def commit_upload(self, doc_id, course_id, filename, kind):
        if self.fail_commit:
            raise RuntimeError("假装登记失败")
        part = self.parts[doc_id]
        assert part.exists(), "接口层没把文件写到 allocate_upload 给的路径上"
        self.committed.append((doc_id, part.stat().st_size))
        return self._document(doc_id, filename, course_id)

    # ── 文档 ──
    def _document(self, doc_id: str, filename: str, course_id: str = "c1") -> KBDocument:
        return KBDocument(
            doc=SourceDoc(doc_id=doc_id, course_id=course_id, kind="textbook",
                          filename=filename, uri=str(self.dir / filename),
                          size_bytes=9, uploaded_at=NOW),
            state=IngestState.PENDING, progress=0.0, note=None, chunk_count=0,
        )

    def list_documents(self, course_id=None):
        return [self._document("doc1", "教材.pdf", course_id or "c1")]

    def count_outstanding(self) -> int:
        return self.outstanding

    def get_document(self, doc_id: str):
        return None if doc_id == "missing" else self._document(doc_id, "教材.pdf")

    def preview_chunks(self, doc_id: str, limit: int = 5) -> list[Chunk]:
        chunks = [
            Chunk(chunk_id=f"{doc_id}:{i}", doc_id=doc_id, course_id="c1",
                  ordinal=i, text=f"第 {i} 块", locator=f"第 {i + 1} 页", page=i + 1)
            for i in range(limit)
        ]
        return chunks

    def delete_document(self, doc_id: str) -> bool:
        if doc_id == "missing":
            return False
        self.deleted.append(doc_id)
        return True

    # ── 删课程 ──
    def deletion_preview(self, course_id: str):
        self.previewed.append(course_id)
        if course_id == "missing":
            return None
        return CourseDeletionPreview(
            course_id=course_id, course_name="编译原理",
            documents=2, chunks=9, lessons=2, edited_lessons=1, jobs=3,
            has_plan=True,
            busy_documents=(self._busy_docs if course_id == "busy" else []),
            busy_jobs=(self._busy_jobs if course_id == "busy" else []),
        )

    def delete_course(self, course_id: str):
        # ★ 被拒（409）和不存在（404）都**不记进 `deleted_courses`**——
        #   那两条测试断言的就是"什么都没删"。
        if course_id == "busy":
            raise CourseBusy(course_id, self._busy_docs, self._busy_jobs)
        if course_id == "missing":
            return None
        self.deleted_courses.append(course_id)
        return CourseDeleteResult(
            course_id=course_id, course_name="编译原理",
            documents=2, chunks=9, lessons=2, jobs=3, plans=1,
        )

    # ── 检索 ──
    def search(self, query, top_k=5, course_id=None):
        self.searched.append((query, top_k, course_id))
        return [
            SearchHit(
                chunk=Chunk(chunk_id="doc1:0", doc_id="doc1", course_id="c1",
                            ordinal=0, text="词法分析把字符流转换为记号流。",
                            locator="第 12 页", page=12),
                score=0.82, doc_title="教材.pdf",
            )
        ]

    def ask(self, question: str, course_id: str | None = None) -> QAAnswer:
        self.asked.append((question, course_id))
        if "没有" in question:
            return QAAnswer(query_id="q1", answered=False,
                            refusal_reason="资料中没有可依据的内容（最高 0.31，低于 0.45）",
                            top_similarity=0.31)
        return QAAnswer(
            query_id="q1", answered=True, answer="词法分析是第一阶段。[1]",
            citations=[QACitation(source_doc_id="doc1", source_title="教材.pdf",
                                  locator="第 12 页", snippet="词法分析……")],
            top_similarity=0.82,
        )

    def stats(self) -> KBStats:
        return KBStats(course_count=1, doc_count=2, chunk_count=3, ready_count=1)

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1


@pytest.fixture()
def kb(tmp_path: Path):
    service = FakeKB(tmp_path)
    set_kb_service(service)
    yield service
    # ★ 一定要清掉单例：`get_kb_service()` 是模块级全局，
    # 漏掉的话下一个测试文件拿到的会是这个假服务。
    set_kb_service(None)


@pytest.fixture()
def client(kb) -> TestClient:
    return TestClient(app)


def upload(client: TestClient, *files: tuple[str, bytes], course: str = "编译原理"):
    return client.post(
        "/api/kb/documents",
        data={"course_name": course},
        files=[("files", (name, blob, "application/octet-stream"))
               for name, blob in files],
    )


# --------------------------------------------------------------------------
# ★ 路由顺序：这一条是整个文件里最值钱的
# --------------------------------------------------------------------------


def test_kb_routes_are_registered_before_the_spa_catch_all(client: TestClient) -> None:
    """★ `/api/kb/*` 必须回 JSON，不能被 SPA 兜底吞成 `index.html`。

    `web/frontend/dist/` 存在时（开发机上就有），`app.py` 末尾那条
    `@app.get("/{full_path:path}")` 会对**任何**未匹配路径返回 index.html，
    状态码 200。也就是说路由注册晚了的话，这个测试会拿到一个 200 的
    HTML——前端的报错是「JSON 解析失败」，跟「注册晚了一行」毫无关系。
    """
    resp = client.get("/api/kb/status")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json"), (
        "拿到了 HTML——kb router 注册到 SPA 兜底路由后面了"
    )
    assert "available" in resp.json()


def test_lifespan_starts_and_stops_the_ingest_worker(tmp_path) -> None:
    """★ 应用启停必须带上后台 worker，否则上传的资料永远停在 `pending`。

    这个 bug 的可怕之处在于**接口全都正常**：202 + doc_id 有、文件真的
    落到了盘上、日志里一条错误都没有，只是文档永远不变成 `ready`。
    所以必须有一条测试盯着 lifespan 真的调了 `start()`。

    注意 `TestClient(app)` 只有在 `with` 里才会跑 lifespan——
    别处的测试用不带 `with` 的 client，正是为了不起后台线程。
    """
    service = FakeKB(tmp_path)
    set_kb_service(service)
    try:
        with TestClient(app):
            assert service.started == 1, "lifespan 没有启动入库 worker"
        assert service.stopped == 1, "退出时没有停 worker"
    finally:
        set_kb_service(None)


def test_a_start_failure_does_not_take_the_app_down(tmp_path) -> None:
    """知识库起不来也不能让应用起不来——否则概览页一起打不开。"""
    class Exploding(FakeKB):
        def start(self) -> None:
            raise RuntimeError("假装 worker 起不来")

    set_kb_service(Exploding(tmp_path))
    try:
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
    finally:
        set_kb_service(None)


def test_every_documented_route_exists(client: TestClient) -> None:
    """计划里列的 8 条 + 多出来的 `/status`，一条都不能少。

    ⚠️ 走 `app.openapi()` 而不是遍历 `app.routes`：FastAPI 0.141 的
    `include_router` 不再把子路由拍平进 `app.routes`，而是塞一个
    `_IncludedRouter` 包装对象（它连 `.path` 都是 `None`）。
    遍历 `app.routes` 会**看起来**一条都没注册，而接口其实好好的。
    openapi 的 paths 是公开契约，跨版本稳定。
    """
    paths = set(app.openapi()["paths"])

    assert {
        "/api/kb/status", "/api/kb/stats",
        "/api/kb/courses", "/api/kb/documents", "/api/kb/documents/{doc_id}",
        "/api/kb/search", "/api/kb/ask",
        # 删课程（2026-10-04）
        "/api/kb/courses/{course_id}", "/api/kb/courses/{course_id}/deletion",
    } <= paths


# --------------------------------------------------------------------------
# ★ 上传：文件真的落盘 + 失败要清理
# --------------------------------------------------------------------------


def test_upload_writes_the_file_to_the_part_path(client, kb: FakeKB) -> None:
    """★ 接口层必须往 `allocate_upload` 给的路径**边收边写**。

    整份读进内存再写，在盒子上就是一次 OOM：`PrivateTmp=true` 时
    `/tmp` 是 tmpfs，一份 300MB 的教材会先落 300MB 内存。
    """
    resp = upload(client, ("讲义.pdf", b"x" * 4096))

    assert resp.status_code == 202
    body = resp.json()
    assert body["accepted"] == [
        {"doc_id": "doc1", "filename": "讲义.pdf", "state": "pending", "note": None}
    ]
    assert kb.committed == [("doc1", 4096)], "文件没真的写到盘上"


def test_upload_reports_each_file_separately(client, kb: FakeKB) -> None:
    """五份里坏了一份，不该把另外四份一起退掉。

    用的「坏」是**空文件**（下载被截断的样子），不是空文件名——
    后者会被 FastAPI 在进处理函数之前就 422 掉（没有文件名的 part 会被
    当成普通表单字段解析，报 `Expected UploadFile, received: str`），
    浏览器也构造不出这种请求。
    """
    resp = upload(client, ("a.pdf", b"aaa"), ("空.pdf", b""), ("b.pdf", b"bbb"))

    body = resp.json()
    assert [a["filename"] for a in body["accepted"]] == ["a.pdf", "b.pdf"]
    assert len(body["rejected"]) == 1
    assert body["rejected"][0]["filename"] == "空.pdf"


def test_empty_file_is_rejected_and_not_left_on_disk(client, kb: FakeKB) -> None:
    resp = upload(client, ("空.pdf", b""))

    assert resp.status_code == 400
    assert kb.committed == []
    assert not any(p.exists() for p in kb.parts.values()), "空文件的暂存文件没被删掉"


def test_part_file_is_removed_when_commit_fails(client, kb: FakeKB) -> None:
    """★ 登记失败时必须删掉暂存文件。

    留着的话它就是一份谁也不会来收的垃圾：`sweep_orphan_files()` 要等到
    下次重启才清，在那之前老师看到的磁盘占用和文档列表对不上。
    """
    kb.fail_commit = True
    resp = upload(client, ("讲义.pdf", b"x" * 100))

    assert resp.status_code == 400
    assert not any(p.exists() for p in kb.parts.values()), "失败后暂存文件还躺着"


def test_all_files_rejected_gives_400_with_reasons(client) -> None:
    """全失败时不能回 202——前端会显示「已上传」，而其实一份都没进。"""
    resp = upload(client, ("空.pdf", b""), ("空的2.pdf", b""))

    assert resp.status_code == 400
    assert "空.pdf" in resp.text, "400 里要说明是哪一份、为什么"


def test_upload_needs_a_course(client, kb: FakeKB) -> None:
    """资料必须挂在某门课下，否则检索没法按课过滤。"""
    resp = upload(client, ("讲义.pdf", b"x"), course="   ")

    assert resp.status_code == 400
    assert kb.parts == {}, "课程为空时不该先分配路径"


# --------------------------------------------------------------------------
# ★ 背压
# --------------------------------------------------------------------------


def test_upload_is_refused_before_receiving_when_the_queue_is_full(client, kb):
    """★ 排队满了要在**收文件之前** 503。

    先收完再拒等于白写一遍磁盘——而磁盘正是这条闸门要保护的东西之一。
    """
    kb.outstanding = MAX_OUTSTANDING
    resp = upload(client, ("讲义.pdf", b"x" * 100))

    assert resp.status_code == 503
    assert str(MAX_OUTSTANDING) in resp.text
    assert kb.parts == {}, "被背压拒了却已经分配了暂存路径"


def test_backpressure_lets_a_normal_upload_through(client, kb) -> None:
    """队列没满时不能误伤——闸门开错方向就是「知识库坏了」。"""
    kb.outstanding = MAX_OUTSTANDING - 1
    assert upload(client, ("讲义.pdf", b"x")).status_code == 202


# --------------------------------------------------------------------------
# ★ 降级：503 + 原因，不是 500，也不是空列表
# --------------------------------------------------------------------------


def test_unavailable_backend_returns_503_with_the_reason(tmp_path) -> None:
    """★ 不可用时**必须报错**，不能回空列表。

    回空的话老师看到的是「一份资料都没有」，会去重新上传——
    而他手上的资料完全没问题，坏的是后端。
    """
    set_kb_service(UnavailableKBService("数据目录不可写"))
    try:
        with TestClient(app) as client:
            resp = client.post("/api/kb/ask", json={"question": "什么是词法分析"})
        assert resp.status_code == 503
        assert "数据目录不可写" in resp.text
    finally:
        set_kb_service(None)


def test_unavailable_backend_lists_are_quiet(tmp_path) -> None:
    """列表接口相反：**安静地回空**，页面得能渲染出来。"""
    set_kb_service(UnavailableKBService("没有模型"))
    try:
        with TestClient(app) as client:
            resp = client.get("/api/kb/documents")
            status = client.get("/api/kb/status")
        assert resp.status_code == 200
        assert resp.json()["documents"] == []
        # 状态接口如实说明原因——不能让老师自己去猜
        assert status.status_code == 200
        assert status.json()["available"] is False
        assert "没有模型" in status.json()["reason"]
    finally:
        set_kb_service(None)


def test_a_broken_probe_is_503_not_500(client, kb: FakeKB) -> None:
    """探测本身抛异常也是「不可用」，不能被 FastAPI 兜成 500。

    500 的含义是「我们写错了」，而这里的事实是「这台机器上跑不了」。
    """
    kb.raise_on_available = True
    resp = client.post("/api/kb/ask", json={"question": "你好"})

    assert resp.status_code == 503
    assert "OSError" in resp.text


# --------------------------------------------------------------------------
# 课程 / 文档
# --------------------------------------------------------------------------


def test_courses_are_listed_for_the_dropdown(client) -> None:
    body = client.get("/api/kb/courses").json()

    assert body["available"] is True
    assert body["courses"][0]["name"] == "编译原理"
    # `CourseRef` 那边要的是 Term，日期得是 JSON 可序列化的字符串
    assert isinstance(body["courses"][0]["created_at"], str)


def test_the_dropdown_filter_is_forwarded_and_defaults_to_off(client, kb: FakeKB) -> None:
    """★ `?only_with_documents=true` 只**转给服务层**，路由自己不掺和过滤。

    为什么要专门钉这一条：路由里那句 `except Exception`（不可用时给空列表）
    会把**签名不匹配**也一起吞掉——服务实现少收一个参数，症状不是报错，
    而是上传表单的下拉**莫名其妙全空**。所以两边都要钉：默认不带过滤
    （教案页面用的就是它），带上时原样传下去。

    过滤逻辑本身在 `tests/test_kb_store.py`（真库）。
    """
    client.get("/api/kb/courses")
    client.get("/api/kb/courses?only_with_documents=true")

    assert kb.course_filters == [False, True]


def test_create_course_is_idempotent_by_name(client) -> None:
    """★ 重名不能报错。

    老师每传一份资料都要选一次课程，重名报错会让人没法用
    （见 `KBService.ensure_course`）。
    """
    resp = client.post("/api/kb/courses", json={"name": "编译原理", "term_year": 2026})

    assert resp.status_code == 201
    assert resp.json()["name"] == "编译原理"


def test_create_course_rejects_a_blank_name(client) -> None:
    assert client.post("/api/kb/courses", json={"name": "  "}).status_code == 400


def test_create_course_rejects_an_impossible_term(client) -> None:
    resp = client.post("/api/kb/courses", json={"name": "编译原理", "term_half": 3})

    assert resp.status_code == 400


def test_document_detail_carries_a_chunk_preview(client) -> None:
    """★ 切块预览必须给——老师要看见「切成了什么样」才敢信检索结果。"""
    body = client.get("/api/kb/documents/doc1?preview=3").json()

    assert body["document"]["doc"]["filename"] == "教材.pdf"
    assert len(body["chunks"]) == 3
    assert body["chunks"][0]["locator"]


def test_missing_document_is_404_not_500(client) -> None:
    resp = client.get("/api/kb/documents/missing")

    assert resp.status_code == 404
    assert "detail" in resp.json()


def test_delete_reports_404_for_an_unknown_id(client, kb: FakeKB) -> None:
    assert client.delete("/api/kb/documents/missing").status_code == 404
    assert client.delete("/api/kb/documents/doc1").json()["deleted"] is True
    assert kb.deleted == ["doc1"]


# --------------------------------------------------------------------------
# 删课程（2026-10-04）
# --------------------------------------------------------------------------


def test_the_delete_route_reports_every_count(client, kb: FakeKB) -> None:
    """★ 计数全报回去。

    只说一句「已删除」，老师没法确认删掉的是不是他以为的那些——
    同删计划报 `deleted_lessons`/`deleted_jobs` 的规矩。
    """
    body = client.delete("/api/kb/courses/c1").json()

    assert body["deleted"] is True
    assert body["course_name"] == "编译原理"
    assert (body["documents"], body["chunks"]) == (2, 9)
    assert (body["lessons"], body["jobs"], body["plans"]) == (2, 3, 1)
    assert kb.deleted_courses == ["c1"]


def test_delete_404s_for_a_course_that_is_not_there(client, kb: FakeKB) -> None:
    """「不存在」是 404，不是 409 也不是 200。"""
    resp = client.delete("/api/kb/courses/missing")

    assert resp.status_code == 404
    assert "detail" in resp.json()
    assert kb.deleted_courses == [], "404 那条路上不该发生任何删除"


def test_a_course_with_work_in_flight_is_refused_with_409(client, kb: FakeKB) -> None:
    """★ 有活在飞 → 409，而且**文案里点名是哪几份资料、哪几周**。

    「操作失败」这种话老师拿去没有任何用：他要能对上「哦，我刚传的那份还没跑完」。
    所以文案必须带文件名、带状态词（去资料列表里找得到），
    任务那一侧要能分清「第 N 周」和「整份课程教学计划」。
    """
    resp = client.delete("/api/kb/courses/busy")
    detail = resp.json()["detail"]

    assert resp.status_code == 409
    assert "期末试卷.pdf" in detail["error"]
    assert "向量化中" in detail["error"], "没说这份资料卡在哪一步，老师找不到它"
    assert "第 7 周" in detail["error"]
    assert "课程教学计划" in detail["error"], (
        "没认出 `course_plan`——那个任务的 week 里存的是总周数，"
        "不认 kind 会念出「第 16 周」这种不存在的任务"
    )
    assert kb.deleted_courses == [], "409 那条路上不该发生任何删除"


def test_the_409_hint_talks_to_a_teacher_not_an_admin(client) -> None:
    """★ 文案里**不许出现运维命令**。

    教案删计划那条明确把 `systemctl restart` 那句删掉了，理由同样适用：
    老师不是运维，给他一条要 SSH 上盒子的指令等于没说。
    """
    hint = client.delete("/api/kb/courses/busy").json()["detail"]["hint"]

    for word in ("systemctl", "journalctl", "ssh", "sudo", "venv/bin"):
        assert word not in hint, f"提示里混进了运维命令：{word}"


def test_a_refused_delete_is_not_a_200(client) -> None:
    """★ 409 不能被我接成 200。

    这条看似废话，但它钉的是「拒绝是异常不是返回值」那整个决定：
    `CourseBusy` 一旦被当成普通返回值往下走，路由会回 200 + 一份没有内容的
    响应，而老师看到的是「删掉了」——**而库里什么都没变**。
    """
    assert client.delete("/api/kb/courses/busy").status_code not in (200, 204)


def test_the_deletion_preview_reports_what_would_go(client, kb: FakeKB) -> None:
    body = client.get("/api/kb/courses/c1/deletion").json()

    assert body["course_name"] == "编译原理"
    assert (body["documents"], body["chunks"], body["lessons"]) == (2, 9, 2)
    # ★ 改过的周数单独一格：老师最怕失去的是他熬时间改过的那几处
    assert body["edited_lessons"] == 1
    assert body["has_plan"] is True
    assert body["busy_documents"] == [] and body["busy_jobs"] == []
    assert kb.previewed == ["c1"]


def test_the_preview_reports_in_flight_work_instead_of_refusing(client) -> None:
    """★ 预览**永远不拦**，它只是把在飞的活报出来。

    它和老师点下确认之间隔着几秒，所以拿它当闸门等于把 `delete_course`
    的原子性拆成两步；而它要是跟着抛异常，老师连「为什么不能删」都看不到。
    """
    body = client.get("/api/kb/courses/busy/deletion").json()

    assert body["busy_documents"][0]["filename"] == "期末试卷.pdf"
    assert [(j["kind"], j["week"]) for j in body["busy_jobs"]] == [
        ("lesson", 7), ("course_plan", 16),
    ]


def test_the_preview_404s_for_a_course_that_is_not_there(client) -> None:
    assert client.get("/api/kb/courses/missing/deletion").status_code == 404


def test_deleting_a_course_needs_the_backend(client, tmp_path) -> None:
    """后端不可用时是 503 + 原因，**不是 200「已删除」**，也不是 404。

    后端没就绪时「这门课不存在」是假的——老师会去重新上传资料，
    而他手上的资料完全没问题。
    """
    set_kb_service(UnavailableKBService("模型还没下到盒子上"))
    try:
        assert client.delete("/api/kb/courses/c1").status_code == 503
        assert client.get("/api/kb/courses/c1/deletion").status_code == 503
    finally:
        set_kb_service(None)


# --------------------------------------------------------------------------
# 检索与答疑
# --------------------------------------------------------------------------


def test_search_returns_hits_with_locators(client, kb: FakeKB) -> None:
    resp = client.post("/api/kb/search", json={"query": "词法分析", "top_k": 3,
                                               "course_id": "c1"})

    assert resp.status_code == 200
    hits = resp.json()["hits"]
    assert hits[0]["score"] == pytest.approx(0.82)
    assert hits[0]["chunk"]["locator"] == "第 12 页"
    assert hits[0]["doc_title"] == "教材.pdf"
    assert kb.searched == [("词法分析", 3, "c1")]


def test_absurd_top_k_is_422_at_the_edge(client, kb: FakeKB) -> None:
    """★ `top_k` 是客户端传的，接口层先拦一道。

    `KnowledgeBase.search` 里还有一次夹取——两层都要：前者给前端一个明确的错，
    后者防的是绕过 HTTP 的调用方（那个夹取在 `test_kb_ask.py` 里测）。
    """
    resp = client.post("/api/kb/search", json={"query": "词法", "top_k": 10 ** 6})

    assert resp.status_code == 422
    assert kb.searched == [], "非法 top_k 不该传到检索层"


def test_ask_returns_a_cited_answer(client) -> None:
    body = client.post("/api/kb/ask", json={"question": "什么是词法分析"}).json()

    assert body["answered"] is True
    assert body["citations"][0]["locator"] == "第 12 页"


def test_refusal_is_200_not_an_error(client) -> None:
    """★ 拒答是**正常业务结果**，不是异常。

    把它当错误处理，前端就会把「这道题资料里没有」显示成系统故障——
    而那正是两道闸门在正常工作。
    """
    resp = client.post("/api/kb/ask", json={"question": "资料里没有的东西"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["answered"] is False
    assert body["refusal_reason"]
    assert body["top_similarity"] == pytest.approx(0.31)
    assert body["citations"] == []


def test_ask_does_not_leak_the_redaction_mapping(client, kb: FakeKB) -> None:
    """★ 回给前端的 JSON 里不能带 `<<占位符>>` → 原文的映射表。

    映射表是**本地**的，只在盒子上存在；跟着响应发出去就等于
    把脱敏过程倒着走了一遍（见 `edge/redact.py`）。
    """
    body = client.post("/api/kb/ask", json={"question": "什么是词法分析"}).json()

    assert "mapping" not in body
    dumped = str(body)
    assert "<<TEACHER_NAME_" not in dumped


def test_stats_exposes_the_queue_depth(client, kb: FakeKB) -> None:
    kb.outstanding = 4
    body = client.get("/api/kb/stats").json()

    assert body["chunk_count"] == 3
    assert body["outstanding"] == 4
    assert body["max_outstanding"] == MAX_OUTSTANDING


def test_stats_do_not_500_when_the_queue_query_breaks(client, kb: FakeKB) -> None:
    """读统计失败不该让整页打不开——老师只是看不到「共 42 块」这个数字。"""
    def boom() -> int:
        raise OSError("假装数据库锁了")

    kb.count_outstanding = boom  # type: ignore[method-assign]
    resp = client.get("/api/kb/stats")

    assert resp.status_code == 200
    assert resp.json()["outstanding"] == 0


# --------------------------------------------------------------------------
# /api/box —— 找盒子的指纹
# --------------------------------------------------------------------------
#
# 这个接口不面向老师，它面向的是 `tools/find-box.ps1`：老师换网之后 IP 变了、
# 而按名字找（mDNS / LLMNR）被路由器拦掉时，那个脚本就是靠逐个地址问
# 「你是不是工智助手」来把盒子找出来的。
#
# ★ 这里钉的是**两条静默失效路径**——两条都不会报错，只会让脚本悄悄改用兜底：
#
#   1. 路由顺序。`/api/box` 一旦注册到 SPA 兜底路由**之后**，它会回一份
#      `index.html` 且状态码 200。`Invoke-RestMethod` 拿到一个字符串、
#      不抛异常，脚本只能靠 `/api/kb/status` 兜底认出来——**能跑，但认不出型号**。
#      （2026-09-27 就是这么踩的：盒子上还是旧代码，脚本报「端口是开的，但不是工智助手」。）
#   2. 指纹串。`app` 的值是和 `find-box.ps1` 里的 `$APP_ID` **成对写死的**。
#      改了这边不改那边，脚本从此认不出盒子，而且没有任何提示。


def test_box_identity_is_json_not_the_spa_fallback(client) -> None:
    """★ `/api/box` 必须是 JSON。被 SPA 兜底吞掉的话它会回 HTML 且**状态码 200**，
    所以这里光看 `status_code` 不够，必须验内容类型和字段。"""
    resp = client.get("/api/box")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["app"] == "gongzhi-assistant"


def test_box_identity_carries_what_the_finder_prints(client) -> None:
    body = client.get("/api/box").json()

    # 这三个字段是 `Report()` 里直接打印给老师看的，缺一个就是一片空白。
    for field in ("name", "hostname", "version"):
        assert body.get(field), f"{field} 是空的，脚本会打出一行空值"


def test_box_identity_does_not_leak_device_identity(client) -> None:
    """这个接口**没有鉴权**，局域网里谁都能问。

    序列号是设备标识，网卡地址同理——
    没必要在局域网上广播。`app` 这一个字段足够做指纹了。
    """
    body = client.get("/api/box").json()

    assert set(body) == {"app", "name", "hostname", "version"}
    dumped = str(body).lower()
    assert "ds2000" not in dumped
    for mac in ("0c:cd:b4", "0ccdb4"):
        assert mac not in dumped
