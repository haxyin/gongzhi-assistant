"""`web/backend/tasks.py` 的接口回归测试。

## 这一层测什么

不测 UI，测**服务端到底报了什么**。重点是三件在别处极易说错的事：

1. **解析阶段那个 `progress` 是哨兵不是进度**（`0.5`），照单全收会把一份
   走 OCR 的扫描件的进度条**钉死在 50%**——而卡住的进度条比没有进度条更糟。
   面板里它必须是 `None`。
2. **`course_plan` 的 `week` 列存的是总周数**，填进 `week` 就会渲染出一个
   根本不存在的「第 16 周」。它必须走 `total_weeks`。
3. **后端不可用时回空 + 200，不是 503**——面板是只读状态部件，
   返空最多让老师没看见一个任务，不会放行任何写操作。

另有一条路线测试（`/api/tasks` 必须命中 JSON 而不是被 SPA 兜底吞成
`index.html`），它和 `test_kb_api.py` 里那条同样值钱：顺序错了以后的报错是
「JSON 解析失败」，跟「路由注册晚了一行」看起来毫无关系。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from contracts.common import JobState, SourceDoc
from contracts.kb import CourseRecord, IngestState, KBDocument
from contracts.lesson import COURSE_PLAN_KIND, LESSON_KIND, LessonJob
from interfaces.kb_service import UnavailableKBService, set_kb_service
from interfaces.lesson_service import UnavailableLessonService, set_lesson_service
from web.backend.app import app

NOW = datetime(2026, 10, 7, 9, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# 假服务 —— 不碰模型、不碰 SQLite、不起线程
# --------------------------------------------------------------------------


class FakeKB:
    name = "fake"

    def __init__(self, *, available: bool = True, docs=(), courses=()) -> None:
        self.available = available
        self.docs = list(docs)
        self.courses = list(courses)

    def is_available(self) -> bool:
        return self.available

    def list_courses(self, *, only_with_documents: bool = False) -> list[CourseRecord]:
        return self.courses

    def list_documents(self, course_id: str | None = None) -> list[KBDocument]:
        return [d for d in self.docs if course_id is None or d.doc.course_id == course_id]


class FakeLesson:
    name = "fake"

    def __init__(self, *, available: bool = True, jobs=()) -> None:
        self.available = available
        self.jobs = list(jobs)

    def is_available(self) -> bool:
        return self.available

    def list_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        return [j for j in self.jobs if course_id is None or j.course_id == course_id]


def _doc(
    doc_id: str,
    state: IngestState,
    *,
    course_id: str = "c1",
    filename: str = "讲义.pdf",
    progress: float = 0.0,
    minutes: int = 0,
) -> KBDocument:
    return KBDocument(
        doc=SourceDoc(
            doc_id=doc_id, course_id=course_id, kind="textbook",
            filename=filename, uri=f"/tmp/{doc_id}",
            size_bytes=1, uploaded_at=NOW + timedelta(minutes=minutes),
        ),
        state=state, progress=progress,
    )


def _job(
    job_id: str,
    week: int,
    *,
    course_id: str = "c1",
    kind: str = LESSON_KIND,
    state: JobState = JobState.PENDING,
    minutes: int = 0,
) -> LessonJob:
    return LessonJob(
        job_id=job_id, course_id=course_id, week=week, kind=kind, state=state,
        created_at=NOW + timedelta(minutes=minutes),
    )


@pytest.fixture(autouse=True)
def _clean_singletons():
    """★ 两个服务都是模块级单例，漏清的话下个测试文件会拿到这里的假服务。"""
    yield
    set_kb_service(None)
    set_lesson_service(None)


def _client(kb=None, lesson=None) -> TestClient:
    set_kb_service(kb if kb is not None else FakeKB())
    set_lesson_service(lesson if lesson is not None else FakeLesson())
    return TestClient(app)


# --------------------------------------------------------------------------
# ★ 路由顺序
# --------------------------------------------------------------------------


def test_tasks_route_is_json_not_the_spa_fallback() -> None:
    """`/api/tasks` 必须在 SPA 兜底路由之前注册，否则回的是 `index.html`。"""
    resp = _client().get("/api/tasks")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert set(resp.json()) == {
        "ingest", "lesson", "total", "kb_available", "lesson_available",
    }


# --------------------------------------------------------------------------
# 空
# --------------------------------------------------------------------------


def test_nothing_running_is_an_empty_queue() -> None:
    """没有任务时 `total` 为 0——前端**唯一**的显隐判据就是它。"""
    body = _client().get("/api/tasks").json()
    assert body["total"] == 0
    assert body["ingest"] == []
    assert body["lesson"] == []
    # 两个后端都是可用的，只是没活干——这不等于「不可用」
    assert body["kb_available"] is True and body["lesson_available"] is True


def test_finished_and_failed_are_not_in_the_panel() -> None:
    """面板只回答「现在在跑什么」。已经完成/失败的由页面各自说明。"""
    kb = FakeKB(docs=[
        _doc("d-ready", IngestState.READY, progress=1.0),
        _doc("d-failed", IngestState.FAILED),
    ])
    lesson = FakeLesson(jobs=[
        _job("j-ok", 3, state=JobState.SUCCEEDED),
        _job("j-bad", 4, state=JobState.FAILED),
    ])
    body = _client(kb, lesson).get("/api/tasks").json()
    assert body["total"] == 0


# --------------------------------------------------------------------------
# ★ progress 是哨兵，不是进度
# --------------------------------------------------------------------------


def test_parsing_reports_no_progress_but_embedding_does() -> None:
    """★ 解析开始时那个 `0.5` 是**哨兵**（`edge/ingest.py` 置的），
    不是「解析了一半」。只有向量化阶段的每批更新才是真百分比。

    照单全收的话，一份走 OCR 的扫描件（一页 5.2 秒、几百页十几分钟）
    会让进度条**一动不动地钉在 50%**。
    """
    kb = FakeKB(docs=[
        _doc("d-parsing", IngestState.PARSING, filename="扫描件.pdf", progress=0.5),
        _doc("d-embed", IngestState.EMBEDDING, filename="讲义.pdf", progress=0.42),
    ])
    items = {t["task_id"]: t for t in _client(kb).get("/api/tasks").json()["ingest"]}

    assert items["d-parsing"]["progress"] is None, (
        "解析阶段是哨兵不是进度——画出来会把进度条钉死在 50%"
    )
    assert items["d-parsing"]["state_cn"] == "解析中"
    assert items["d-embed"]["progress"] == 0.42
    assert items["d-embed"]["state_cn"] == "向量化中"


def test_the_ingest_lane_is_ordered_by_upload_time() -> None:
    """和 worker 认领的顺序一致（`ORDER BY uploaded_at ASC`）——
    面板排的先后就是真的先后。"""
    kb = FakeKB(docs=[
        _doc("d-late", IngestState.PENDING, minutes=5),
        _doc("d-early", IngestState.PENDING, minutes=1),
    ])
    ids = [t["task_id"] for t in _client(kb).get("/api/tasks").json()["ingest"]]
    assert ids == ["d-early", "d-late"]


# --------------------------------------------------------------------------
# ★ course_plan 的 week 陷阱
# --------------------------------------------------------------------------


def test_a_plan_job_never_reports_a_week() -> None:
    """★ `course_plan` 那个任务的 `week` 列存的是**总周数**（这里是 16），
    不是「第 16 周」。它必须走 `total_weeks`，`week` 恒为 `None`。
    """
    lesson = FakeLesson(jobs=[
        _job("j-plan", 16, kind=COURSE_PLAN_KIND, state=JobState.RUNNING),
    ])
    item = _client(lesson=lesson).get("/api/tasks").json()["lesson"][0]

    assert item["week"] is None, (
        "course_plan 的 week 存的是总周数——填进去就是「第 16 周」这种不存在的任务"
    )
    assert item["total_weeks"] == 16
    assert item["label"] == "课程教学计划", "标签由服务端拼好，前端原样渲染"
    assert item["kind"] == COURSE_PLAN_KIND


def test_a_weekly_job_reports_its_week_and_no_total() -> None:
    lesson = FakeLesson(jobs=[_job("j-w3", 3)])
    item = _client(lesson=lesson).get("/api/tasks").json()["lesson"][0]
    assert item["week"] == 3
    assert item["total_weeks"] is None
    assert item["label"] == "第 3 周"


def test_the_lesson_lane_puts_the_running_one_first_then_by_week() -> None:
    """「一门课里依次一周接一周」靠排序在视觉上成立。"""
    lesson = FakeLesson(jobs=[
        _job("j-w5", 5, minutes=1),
        _job("j-w2", 2, minutes=2),
        _job("j-running", 9, state=JobState.RUNNING, minutes=3),
    ])
    ids = [t["task_id"] for t in _client(lesson=lesson).get("/api/tasks").json()["lesson"]]
    assert ids == ["j-running", "j-w2", "j-w5"]


# --------------------------------------------------------------------------
# 课程名
# --------------------------------------------------------------------------


def test_course_names_are_joined_and_a_missing_one_falls_back_to_the_id() -> None:
    kb = FakeKB(
        courses=[CourseRecord(course_id="c1", name="编译原理", term_year=2026,
                              term_half=1, created_at=NOW)],
        docs=[
            _doc("d-known", IngestState.PENDING, course_id="c1"),
            # 课程行被删了/查不到：**退回 id，不编一个空名字**
            _doc("d-orphan", IngestState.PENDING, course_id="c-gone"),
        ],
    )
    items = {t["task_id"]: t for t in _client(kb).get("/api/tasks").json()["ingest"]}
    assert items["d-known"]["course_name"] == "编译原理"
    assert items["d-orphan"]["course_name"] == "c-gone"


def test_the_two_lanes_are_independent_and_can_be_busy_at_once() -> None:
    """★ 入库和教案是**两个线程**，会同时跑——所以是两条泳道，不是一条队。"""
    kb = FakeKB(docs=[_doc("d1", IngestState.PENDING)])
    lesson = FakeLesson(jobs=[_job("j1", 1)])
    body = _client(kb, lesson).get("/api/tasks").json()

    assert body["total"] == 2
    assert [t["lane"] for t in body["ingest"]] == ["ingest"]
    assert [t["lane"] for t in body["lesson"]] == ["lesson"]


# --------------------------------------------------------------------------
# 降级：回空 + 200，不抛
# --------------------------------------------------------------------------


def test_unavailable_backends_are_an_empty_200_not_a_503() -> None:
    """面板是**只读状态部件**，不是写操作。

    返空最多让老师没看见一个任务，**不会放行任何写操作**——所以它不属于
    `UnavailableKBService.deletion_preview` 那种「返空 = 放行一次注定 503 的
    删除」的情形（那条纪律在 `interfaces/kb_service.py`）。
    """
    resp = _client(FakeKB(available=False), FakeLesson(available=False)).get("/api/tasks")
    assert resp.status_code == 200, "面板不能因为后端没就绪就整页报错"
    body = resp.json()
    assert body["total"] == 0
    assert body["kb_available"] is False
    assert body["lesson_available"] is False


def test_the_degraded_services_are_quiet_too() -> None:
    set_kb_service(UnavailableKBService("模型还没下到盒子上"))
    set_lesson_service(UnavailableLessonService("教案依赖知识库，而知识库不可用。"))
    resp = TestClient(app).get("/api/tasks")
    assert resp.status_code == 200
    assert resp.json()["total"] == 0


def test_a_broken_probe_does_not_take_the_panel_down() -> None:
    """探测本身抛异常也是「不可用」的一种，不能 500。"""
    class Boom(FakeKB):
        def is_available(self) -> bool:
            raise OSError("假装探测坏了")

        def list_documents(self, course_id=None):
            raise OSError("假装库打不开")

    resp = _client(Boom()).get("/api/tasks")
    assert resp.status_code == 200
    assert resp.json()["kb_available"] is False
