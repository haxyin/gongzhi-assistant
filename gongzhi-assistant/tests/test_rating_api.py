"""`web/backend/rating.py` 的接口回归测试。

## 这一层测什么，不测什么

**不测**四维加权算得对不对、导入的双匹配判得对不对、事务原不原子——
那些在 `test_student_contracts.py` / `test_rating_store.py` /
`test_student_import.py` 里，用真 `RatingStudio` 测。这里测的是**接口层
自己的职责**：

1. ★ **路由顺序**：`/api/rating/*` 必须命中 JSON，而不是被 SPA 兜底回一份
   `index.html`。顺序错了以后的报错是「JSON 解析失败」，跟「注册晚了一行」
   看起来毫无关系。
2. ★ **零样本是 200 + `rating: null`，不是 0 分**。这是本模块最值钱的一条：
   0 分 + D 等是要影响评优的，而它凭空出现在页面上、看不出是假的。
3. ★ **降级服务的读写划分**：列表安静返空（页面要能渲染），
   「问某一个」显式 503——返 `None` 到路由里就是 404「没这个人」。
4. ★ **领域异常翻成哪个状态码**，六种混成一种老师就不知道该干什么。
5. ★★ **PIPL：姓名与学号不进任何响应文本**，尤其不许经
   `str(ValidationError)` / `str(KeyError)` 漏出去（它们带着 `input_value`
   和 key，而这里的入参就是姓名与学号）。
6. **上传的三道门都在收文件之前**（扩展名 / `kind` / 成绩必须有学期），
   以及失败时**盘上不留原件**。

假服务是关键：不注入的话这些测试全得在盒子上跑，等于不测。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from contracts.common import Term
from contracts.student import (
    AppealState,
    CompositeRating,
    ConfigVersion,
    DimensionScore,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportMappingError,
    ImportRow,
    ImportRowError,
    ImportState,
    ImportUnresolved,
    MatchState,
    RatingAppeal,
    RatingConfig,
    RatingDisputed,
    Resolution,
    RowDecision,
    StudentHasRecords,
    StudentProfile,
    StudentRating,
)
from interfaces.rating_service import UnavailableRatingService, set_rating_service
from web.backend.app import app
from web.backend.rating import _field_problems

NOW = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
TERM = Term(year=2026, half=1)


def _profile(student_id: str = "2023001", name: str = "张三") -> StudentProfile:
    return StudentProfile(
        student_id=student_id, name=name, class_name="计科2301",
    )


def _breakdown(total: float = 88.5) -> list[DimensionScore]:
    """四维分解。`breakdown` 至少要有一项（契约里 `min_length=1`）。

    ★ 权重与贡献**自己乘出来**，不手写数字：手写的迟早和 `total` 对不上，
    而这份数据是要在界面上当依据给人看的。
    """
    parts = [("学科成绩", 0.5), ("职务", 0.2), ("活动", 0.15), ("奖励", 0.15)]
    return [
        DimensionScore(
            dimension=name, raw_score=total, weight=weight,
            contribution=round(total * weight, 4), included_records=[],
        )
        for name, weight in parts
    ]


def _composite(**over) -> CompositeRating:
    base: dict[str, Any] = dict(
        student_id="2023001", term=TERM, computed_at=NOW,
        config_version="prd-v1.0-default", total=88.5, grade="B",
        breakdown=_breakdown(), verified_only=False, calibration_notes=[],
    )
    base.update(over)
    return CompositeRating(**base)


def _student_rating(*, rating: CompositeRating | None, **over) -> StudentRating:
    """★ `rating=None` 就是零样本。整个文件里最常用的一个构造。

    ⚠️ `counted_count` 跟着 `rating` 走：契约里有一条校验器挡着
    「有记录被计入却给 `None`」——那会把**有样本**显示成**没数据**，
    是同一个错误的镜像。所以这里不写死 1，而是按 `rating` 推。
    """
    base: dict[str, Any] = dict(
        student_id="2023001", name="张三", class_name="计科2301", term=TERM,
        record_count=1, counted_count=0 if rating is None else 1, rating=rating,
        reason=None if rating is not None else "本学期还没有任何记录——暂无评级。",
    )
    base.update(over)
    return StudentRating(**base)


def _batch(**over) -> ImportBatch:
    base: dict[str, Any] = dict(
        import_id="i1", kind=ImportKind.SCORES, filename="成绩.csv",
        state=ImportState.REVIEWING, total_rows=3, created_at=NOW,
        detected_columns=["学号", "姓名", "成绩"],
        column_map={"student_id": "学号", "name": "姓名", "score": "成绩"},
    )
    base.update(over)
    return ImportBatch(**base)


def _row(**over) -> ImportRow:
    base: dict[str, Any] = dict(
        row_id="r1", import_id="i1", row_number=2, raw_student_id="2023001",
        raw_name="张三", match_state=MatchState.MATCHED,
        resolution=Resolution.PENDING,
    )
    base.update(over)
    return ImportRow(**base)


def _counts(**over) -> ImportCounts:
    base: dict[str, Any] = dict(
        matched=1, name_mismatch=0, unmatched=0, duplicate=0, pending=0, total=1,
    )
    base.update(over)
    return ImportCounts(**base)


def _appeal(**over) -> RatingAppeal:
    base: dict[str, Any] = dict(
        appeal_id="a1", student_id="2023001", term=TERM,
        rating_config_version="prd-v1.0-default", filed_at=NOW,
        reason="期末成绩录入有误", state=AppealState.OPEN,
        disputed_rating=_composite(),
    )
    base.update(over)
    return RatingAppeal(**base)


class FakeRating:
    """够用的假评级服务。**不碰库、不碰模型、不写盘**（除了上传那三条）。"""

    name = "fake"

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.reason = "假服务：后端没就绪"
        self.students = [_profile()]
        self.calls: list[tuple[str, tuple, dict]] = []
        #: 让某个方法抛指定异常。键是方法名，值是**异常实例**
        #: （实例而不是类型：`ImportUnresolved` 需要带上计数）。
        self.raise_on: dict[str, Exception] = {}
        self.saved_configs: list[dict[str, Any]] = []
        self.records: list[Any] = []
        self.decisions: list[Any] = []
        #: 上传时 `allocate_import` 返回的路径落在哪。测试用 `tmp_path`
        #: 指过去，好在**同一个目录里**断言"失败时盘上没留下原件"。
        self.upload_dir: Path | None = None
        self.appeals = [_appeal()]
        #: `compute_one` 返回什么。**默认零样本**（`rating=None`）——
        #: 让「没有记录不是 0 分」成为这个文件的默认前提，而不是特例。
        self.rating = _student_rating(rating=None)

    # ── 记一笔调用，然后可能抛 ──
    def _call(self, name: str, *args, **kw):
        self.calls.append((name, args, kw))
        exc = self.raise_on.get(name)
        if exc is not None:
            raise exc

    def calls_to(self, name: str) -> list[tuple[str, tuple, dict]]:
        return [c for c in self.calls if c[0] == name]

    # ── 能力 ──
    def capabilities(self) -> set[str]:
        return {"roster", "records", "rating", "explain", "appeal", "config", "import"}

    def is_available(self) -> bool:
        return self.available

    def start(self) -> None:
        self._call("start")

    def stop(self) -> None:
        self._call("stop")

    # ── 配置 ──
    def get_config(self) -> RatingConfig:
        self._call("get_config")
        return RatingConfig()

    def config_version(self) -> str:
        self._call("config_version")
        return "prd-v1.0-default"

    def save_config(self, config, *, created_by=None, note=None):
        self._call("save_config", config, created_by=created_by, note=note)
        self.saved_configs.append({"config": config, "note": note})
        return ConfigVersion(
            version="prd-v1.0-default#2", created_at=NOW, note=note, is_active=True,
        )

    def config_versions(self) -> list[ConfigVersion]:
        self._call("config_versions")
        return [ConfigVersion(version="prd-v1.0-default", created_at=NOW, is_active=True)]

    def get_config_version(self, version: str) -> RatingConfig | None:
        self._call("get_config_version", version)
        return RatingConfig() if version == "prd-v1.0-default" else None

    # ── 名册 ──
    def list_students(self, *, class_name=None, query=None) -> list[StudentProfile]:
        self._call("list_students", class_name=class_name, query=query)
        return list(self.students)

    def list_classes(self) -> list[str]:
        self._call("list_classes")
        return ["计科2301"]

    def get_student(self, student_id: str) -> StudentProfile | None:
        self._call("get_student", student_id)
        return next((s for s in self.students if s.student_id == student_id), None)

    def upsert_student(self, profile: StudentProfile) -> StudentProfile:
        self._call("upsert_student", profile)
        self.students = [
            s for s in self.students if s.student_id != profile.student_id
        ] + [profile]
        return profile

    def delete_student(self, student_id: str) -> None:
        self._call("delete_student", student_id)

    # ── 记录 ──
    def records_for(self, student_id: str, *, term=None, kind=None):
        self._call("records_for", student_id, term=term, kind=kind)
        return [(k, m) for k, m in self._records() if kind in (None, k)]

    def _records(self):
        from contracts.student import (
            AcademicRecord, ActivityRecord, AwardRecord, PositionRecord,
        )
        return [
            ("academic", AcademicRecord(
                record_id="r-ac", student_id="2023001", term=TERM,
                source="teacher", course_id="c1", score_100=88.5)),
            ("position", PositionRecord(
                record_id="r-po", student_id="2023001", term=TERM,
                source="teacher", title="学习委员", level="member")),
            ("activity", ActivityRecord(
                record_id="r-ac2", student_id="2023001", term=TERM,
                source="teacher", activity_name="志愿服务", activity_type="志愿",
                hours=6.0)),
            ("award", AwardRecord(
                record_id="r-aw", student_id="2023001", term=TERM,
                source="teacher", award_name="三好学生", level="school")),
        ]

    def build_record(self, kind: str, **fields):
        self._call("build_record", kind, **fields)
        from contracts.student import RECORD_MODELS
        # ★ `record_id` 由**服务层**分配（真实现也是这么做的），路由不许自己编
        #   一个——两份 id 生成逻辑迟早会分叉。
        fields.setdefault("record_id", f"rec-{len(self.records)}")
        return RECORD_MODELS[kind](**fields)

    def add_record(self, record):
        self._call("add_record", record)
        self.records.append(record)
        return record

    def delete_record(self, record_id: str) -> None:
        self._call("delete_record", record_id)

    def unreadable_rows(self) -> list[tuple[str, str]]:
        self._call("unreadable_rows")
        return []

    # ── 评级 ──
    def compute(self, student, term, *, config=None, frozen=None):
        self._call("compute", student, term, config=config, frozen=frozen)
        return self.rating

    def compute_all(self, term: Term, *, class_name=None) -> list[StudentRating]:
        self._call("compute_all", term, class_name=class_name)
        return [self.rating]

    def compute_one(self, student_id: str, term: Term) -> StudentRating:
        self._call("compute_one", student_id, term)
        if student_id not in {s.student_id for s in self.students}:
            raise KeyError(student_id)
        return self.rating

    def explain(self, student_id: str, term: Term) -> list[str]:
        self._call("explain", student_id, term)
        return [
            "学科成绩：88.5 分 × 50% = 44.25 分",
            "总计：44.25 分（B 等）",
        ]

    # ── 申诉 ──
    def file_appeal(self, student_id, term, *, reason, filed_by=None,
                    disputed_dimensions=None):
        self._call("file_appeal", student_id, term, reason=reason,
                   filed_by=filed_by, disputed_dimensions=disputed_dimensions)
        return _appeal(reason=reason, filed_by=filed_by)

    def list_appeals(self, *, state=None, student_id=None, term=None):
        self._call("list_appeals", state=state, student_id=student_id, term=term)
        return list(self.appeals)

    def get_appeal(self, appeal_id: str) -> RatingAppeal | None:
        self._call("get_appeal", appeal_id)
        return next((a for a in self.appeals if a.appeal_id == appeal_id), None)

    def resolve_appeal(self, appeal_id, *, state, resolved_by=None,
                       resolution_note=None):
        self._call("resolve_appeal", appeal_id, state=state,
                   resolved_by=resolved_by, resolution_note=resolution_note)
        self.appeals = [
            a.model_copy(update={"state": state}) if a.appeal_id == appeal_id else a
            for a in self.appeals
        ]

    # ── 导入 ──
    def allocate_import(self, filename: str) -> tuple[str, Path]:
        self._call("allocate_import", filename)
        where = self.upload_dir
        assert where is not None, "测试要先设 `FakeRating.upload_dir = tmp_path`"
        suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        return "i1", where / f"i1{suffix}"

    def stage_import(self, import_id, *, filename, kind, course_id=None, term=None,
                     created_by=None, column_map=None):
        self._call("stage_import", import_id, filename=filename, kind=kind,
                   course_id=course_id, term=term, created_by=created_by,
                   column_map=column_map)
        return _batch(kind=kind, filename=filename, course_id=course_id, term=term)

    def reparse_import(self, import_id, *, column_map):
        self._call("reparse_import", import_id, column_map=column_map)
        return _batch(column_map=column_map)

    def list_imports(self) -> list[ImportBatch]:
        self._call("list_imports")
        return [_batch()]

    def get_import(self, import_id: str) -> ImportBatch | None:
        self._call("get_import", import_id)
        return _batch() if import_id == "i1" else None

    def import_rows(self, import_id: str) -> list[ImportRow]:
        self._call("import_rows", import_id)
        return [_row()]

    def import_counts(self, import_id: str) -> ImportCounts:
        self._call("import_counts", import_id)
        return _counts()

    def resolve_rows(self, import_id, decisions) -> ImportCounts:
        self._call("resolve_rows", import_id, decisions)
        self.decisions.extend(decisions)
        return _counts(pending=0)

    def confirm_import(self, import_id, *, confirmed_by=None) -> ImportCounts:
        self._call("confirm_import", import_id, confirmed_by=confirmed_by)
        return _counts()

    def discard_import(self, import_id: str) -> None:
        self._call("discard_import", import_id)


@pytest.fixture()
def rating():
    service = FakeRating()
    set_rating_service(service)
    yield service
    # ★ 一定清掉单例：`get_rating_service()` 是模块级全局。
    set_rating_service(None)


@pytest.fixture()
def client(rating) -> TestClient:
    # ⚠️ **不用** `with TestClient(app)`：那会跑 `lifespan`，而在没有注入
    #    知识库/教案假服务的这个文件里，它会把**真的** KB worker 线程拉起来。
    return TestClient(app)


# --------------------------------------------------------------------------
# ★ 路由顺序：这一条是整个文件里最值钱的
# --------------------------------------------------------------------------


def test_rating_routes_are_registered_before_the_spa_catch_all(client) -> None:
    """★ `/api/rating/*` 必须回 JSON，不能被 SPA 兜底吞成 `index.html`。

    `app.py` 末尾那条 `@app.get("/{full_path:path}")` 会对**任何**未匹配路径
    返回 index.html，状态码 200。注册晚了的话这里会拿到一个 200 的 HTML，
    而前端的报错是「JSON 解析失败」，跟「注册晚了一行」毫无关系。

    （写这个文件的时候这条测试真的抓到过一次：一条 `/api/ratings` 的
    手误请求拿到了 index.html，看起来像后端返回了 200。）
    """
    for path in (
        "/api/rating/status",
        "/api/rating/config",
        "/api/rating/config/versions",
        "/api/rating/students",
        "/api/rating/students/2023001",
        "/api/rating/ratings?year=2026&half=1",
        "/api/rating/appeals",
        "/api/rating/imports",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.headers["content-type"].startswith("application/json"), path
        assert not resp.text.lstrip().startswith("<"), path


def test_every_documented_route_exists(client, rating, tmp_path) -> None:
    """路由清单对一遍——`405` 说明路径在但方法不对，`404` 才是漏注册。

    ⚠️ 用 `/api/rating/imports/does-not-exist` 这种会回 404 的路径**区分不了**
    「路由没注册」和「路由在了但对象不存在」，所以只查方法是否被接受。

    ⚠️ 所以**每个对象都必须真的存在**——假服务里 `i1`/`a1`/`2023001` 都在。
    """
    rating.upload_dir = tmp_path
    csv = "学号,姓名,成绩\n2023001,张三,88.5\n".encode()
    cases: list[tuple[str, str, dict | None]] = [
        ("GET", "/api/rating/status", None),
        ("GET", "/api/rating/config", None),
        ("PUT", "/api/rating/config", {"json": {"weights": {
            "academic": 0.5, "position": 0.2, "activity": 0.15, "award": 0.15}}}),
        ("GET", "/api/rating/config/versions", None),
        ("GET", "/api/rating/config/versions/prd-v1.0-default", None),
        ("GET", "/api/rating/students", None),
        ("POST", "/api/rating/students", {"json": {
            "student_id": "2023009", "name": "王五"}}),
        ("GET", "/api/rating/students/2023001", None),
        ("DELETE", "/api/rating/students/2023001", None),
        ("POST", "/api/rating/students/2023001/records", {"json": {
            "kind": "position", "term": {"year": 2026, "half": 1},
            "fields": {"title": "班长", "level": "member"}}}),
        ("DELETE", "/api/rating/records/r1", None),
        ("GET", "/api/rating/ratings?year=2026&half=1", None),
        ("GET", "/api/rating/ratings/2023001?year=2026&half=1", None),
        ("GET", "/api/rating/appeals", None),
        ("POST", "/api/rating/appeals", {"json": {
            "student_id": "2023001", "term": {"year": 2026, "half": 1},
            "reason": "成绩有误"}}),
        ("GET", "/api/rating/appeals/a1", None),
        ("POST", "/api/rating/appeals/a1/resolve", {"json": {"state": "upheld"}}),
        ("GET", "/api/rating/imports", None),
        ("GET", "/api/rating/imports/i1", None),
        ("PUT", "/api/rating/imports/i1/mapping", {"json": {
            "column_map": {"student_id": "学号", "name": "姓名", "score": "成绩"}}}),
        ("POST", "/api/rating/imports/i1/rows", {"json": {"decisions": [
            {"row_id": "r1", "resolution": "accept"}]}}),
        ("POST", "/api/rating/imports/i1/confirm", None),
        ("DELETE", "/api/rating/imports/i1", None),
    ]
    for method, path, kw in cases:
        resp = client.request(method, path, **(kw or {}))
        assert resp.status_code != 405, f"{method} {path} 没注册"

    resp = client.post(
        "/api/rating/imports",
        data={"kind": "scores", "year": 2026, "half": 1},
        files={"file": ("成绩.csv", csv, "text/csv")},
    )
    assert resp.status_code == 201, resp.text


# --------------------------------------------------------------------------
# ★★ 零样本：`rating is None`，不是 0 分
# --------------------------------------------------------------------------


def test_a_student_without_records_gets_null_not_zero(client) -> None:
    """★★ 零样本必须是 `200` + `"rating": null`。

    这是整个模块最值钱的一条断言。`compute_rating` 对没有记录的学生返回
    `total=0.0, grade=D`——把「没数据」显示成「考了 0 分」，而 D 等是要
    影响评优的。所以路由这一层必须把「无样本」表达成 `null`，
    前端才有机会渲染成「暂无记录——无法评级」。
    """
    resp = client.get("/api/rating/ratings?year=2026&half=1")
    assert resp.status_code == 200
    body = resp.json()
    item = body["ratings"][0]
    assert item["rating"] is None
    assert "0" != str(item["rating"])
    assert item["reason"], "零样本必须带上给老师看的原因，不能只给一个 null"

    one = client.get("/api/rating/ratings/2023001?year=2026&half=1").json()
    assert one["rating"]["rating"] is None
    assert one["rating"]["record_count"] == 1


def test_zero_sample_never_serializes_as_a_zero_score(client, rating) -> None:
    """★ 反向守卫：**真有一个 0 分的评级**时，`rating` 必须是个对象。

    少了这一条，「零样本 → None」可以靠「永远回 None」空洞地满足——
    那等于把整个评级功能关掉还全绿。
    """
    rating.rating = _student_rating(rating=_composite(total=0.0, grade="D"))
    item = client.get("/api/rating/ratings?year=2026&half=1").json()["ratings"][0]
    assert item["rating"] is not None
    assert item["rating"]["total"] == 0.0
    assert item["reason"] is None


# --------------------------------------------------------------------------
# ★ 解释一律来自服务端
# --------------------------------------------------------------------------


def test_explanation_comes_from_the_service_verbatim(client, rating) -> None:
    """★ `explanation` 原样透传服务端的 `explain()`。

    这是「可解释」那条法律义务的落点。前端要是自己拿 `raw × weight` 重算，
    两处就会分叉——而这段文字是要给老师（和申诉的学生）当依据看的。
    路由这一层的责任就是**一个字都不改地传过去**。
    """
    body = client.get("/api/rating/ratings/2023001?year=2026&half=1").json()
    assert body["explanation"] == rating.explain("2023001", TERM)
    assert body["explanation"] == [
        "学科成绩：88.5 分 × 50% = 44.25 分",
        "总计：44.25 分（B 等）",
    ]


def test_get_student_carries_all_four_dimensions_at_once(client) -> None:
    """详情一次把四个维度都给全——抽屉里就是四张表，不分四次请求。

    分四次的话老师会看到页面里一块块地长出来，而每一次都可能失败。
    """
    body = client.get("/api/rating/students/2023001").json()
    assert set(body["records"]) == {"academic", "position", "activity", "award"}
    assert body["record_fields"]["position"] == ["title", "level", "organization"]
    # ⚠️ 没给学期时 `rating` 是 None，**不是 0 分**，也**不是**「这个人不存在」
    #    （人就在上面那个 `student` 里）。前端据此显示「选个学期看评级」。
    assert body["rating"] is None
    assert body["student"]["student_id"] == "2023001"


def test_get_student_with_a_term_includes_the_rating(client) -> None:
    body = client.get("/api/rating/students/2023001?year=2026&half=1").json()
    assert body["rating"]["student_id"] == "2023001"


# --------------------------------------------------------------------------
# ★ 申诉：冻结是算出来的，不是写出来的
# --------------------------------------------------------------------------


def test_filing_an_appeal_does_not_write_any_freeze_flag(client, rating) -> None:
    """★★ 发申诉**不写任何冻结标志**——冻结是 `compute()` 算出来的。

    写一个标志位的话，「申诉已裁决」和「还冻着」就成了两份必须同步的状态，
    而它们迟早会不同步。这里钉的是**接口层没有这个动作**：
    `file_appeal` 只带学号/学期/理由，`compute_all` 也不带 `frozen`。

    （服务层内部查没查冻结表是它的事，测试在 `test_rating_store.py` 里。）
    """
    resp = client.post("/api/rating/appeals", json={
        "student_id": "2023001", "term": {"year": 2026, "half": 1},
        "reason": "期末成绩录入有误", "filed_by": "李老师",
        "disputed_dimensions": ["成绩"],
    })
    assert resp.status_code == 201

    name, args, kw = rating.calls_to("file_appeal")[0]
    assert args == ("2023001", TERM)
    assert set(kw) == {"reason", "filed_by", "disputed_dimensions"}
    assert "frozen" not in kw and "state" not in kw

    # 再读一次列表：路由**不传** `frozen`，让服务层自己去查有没有冻结。
    client.get("/api/rating/ratings?year=2026&half=1")
    _, _, kw = rating.calls_to("compute_all")[-1]
    assert "frozen" not in kw, "冻结状态由服务层查，路由不许自己塞一个进去"


def test_appeal_detail_shows_the_snapshot_and_the_current_rating_apart(
    client, rating,
) -> None:
    """★★ 冻结快照与当前评级**并排**给出，绝不混成一个数。

    快照回答「学生提出异议的那一刻是多少」（不可变，PIPL 要求可回溯）；
    当前值是「现在重算出来是多少」（申诉期间老师核验一条记录就会变）。
    只显示其中一个，老师都会误判。快照按**申诉自己记的版本号**取配置——
    这就是配置必须版本化且不可变的用处。
    """
    rating.rating = _student_rating(rating=_composite(total=91.0, grade="A"))
    body = client.get("/api/rating/appeals/a1").json()
    assert body["appeal"]["disputed_rating"]["total"] == 88.5
    assert body["current"]["rating"]["total"] == 91.0
    assert body["disputed_config"] is not None
    assert body["explanation"], "裁决的人要看得出这个分是怎么来的"
    # 快照那一版的版本号就是申诉自己记的那个
    assert (
        body["appeal"]["rating_config_version"]
        == body["disputed_config"]["version"]
    )


def test_resolving_an_appeal_returns_the_resolved_row(client, rating) -> None:
    resp = client.post("/api/rating/appeals/a1/resolve", json={
        "state": "adjusted", "resolved_by": "李老师",
        "resolution_note": "已核验第三条记录",
    })
    assert resp.status_code == 200
    assert resp.json()["appeal"]["state"] == "adjusted"
    _, _, kw = rating.calls_to("resolve_appeal")[0]
    assert kw["state"] is AppealState.ADJUSTED
    assert kw["resolution_note"] == "已核验第三条记录"


def test_a_missing_appeal_is_404_with_json(client) -> None:
    resp = client.get("/api/rating/appeals/nope")
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("application/json")
    assert "没有这条申诉" in resp.json()["detail"]["error"]


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------


def test_saving_the_config_returns_the_new_version_and_fresh_notes(
    client, rating,
) -> None:
    """★ 存配置 = **新增一版**；返回里带上新版本号与全新的标定说明。

    老师改完权重最该看到的就是「这么配的话每个维度最多贡献多少分」，
    当场给他，省一次刷新。
    """
    body = client.put("/api/rating/config", json={
        "weights": {"academic": 0.6, "position": 0.2, "activity": 0.1, "award": 0.1},
        "note": "校方 10 月标定",
    }).json()
    assert body["saved"]["version"] == "prd-v1.0-default#2"
    assert body["calibration_notes"], "标定说明必须由服务端产出"
    saved = rating.saved_configs[-1]
    assert saved["config"].weights.academic == 0.6
    assert saved["note"] == "校方 10 月标定"


def test_the_client_cannot_dictate_the_config_version(client, rating) -> None:
    """★ 客户端塞进来的 `version` **到不了服务层**。

    版本号由存储层分配（`prd-v1.0-default`、`#2`、`#3`…）。让客户端指定
    等于让两次并发保存可能撞同一个版本号，而**旧的那一版必须逐字节不动**
    ——历史申诉指向的就是它。
    """
    client.put("/api/rating/config", json={
        "version": "我说了算",
        "weights": {"academic": 0.5, "position": 0.2, "activity": 0.15, "award": 0.15},
    })
    config = rating.saved_configs[-1]["config"]
    assert config.version != "我说了算"
    assert config.version == "prd-v1.0-default"


def test_partial_score_tables_do_not_wipe_the_other_bands(client, rating) -> None:
    """★ 只改一档赋分时，其余档位**补齐成默认值**，不是整体替换。

    页面上改了「干事」一档、请求里只带这一个键时，整体替换会把其余三档
    悄悄删掉（`position_scores.get(...)` 取不到值就是 0 分），
    而老师什么都没做错。
    """
    client.put("/api/rating/config", json={"position_scores": {"member": 60.0}})
    config = rating.saved_configs[-1]["config"]
    assert config.position_scores["member"] == 60.0
    assert config.position_scores["presidium"] == 100.0
    assert config.position_scores["minister"] == 80.0


def test_a_missing_config_version_is_404(client) -> None:
    resp = client.get("/api/rating/config/versions/v9")
    assert resp.status_code == 404
    assert "没有这一版配置" in resp.json()["detail"]["error"]


# --------------------------------------------------------------------------
# 记录：白名单在路由层先挡一道
# --------------------------------------------------------------------------


def test_a_field_from_another_dimension_is_rejected(client, rating) -> None:
    """★ 「职务」维度不许填 `score_100`。

    路由层这一道的存在理由是：多出来的字段会被 pydantic **静默忽略**，
    老师填的分数就那么没了，而且哪儿都不报错。
    """
    resp = client.post("/api/rating/students/2023001/records", json={
        "kind": "position", "term": {"year": 2026, "half": 1},
        "fields": {"title": "班长", "level": "member", "score_100": 90},
    })
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "score_100" in detail["error"]
    assert "title" in detail["hint"], "要告诉老师这个维度能填什么"
    assert not rating.calls_to("add_record"), "挡下来就不该走到服务层"


def test_an_unknown_record_kind_is_400(client) -> None:
    resp = client.post("/api/rating/students/2023001/records", json={
        "kind": "hobby", "term": {"year": 2026, "half": 1}, "fields": {},
    })
    assert resp.status_code in (400, 422)


# --------------------------------------------------------------------------
# 导入：三道门都在收文件之前
# --------------------------------------------------------------------------


def _upload(client, tmp_path, *, name="成绩.csv", kind="scores", year=2026,
            half=1, body="学号,姓名,成绩\n2023001,张三,88.5\n") -> Any:
    return client.post(
        "/api/rating/imports",
        data={"kind": kind, "year": year, "half": half},
        files={"file": (name, body.encode("utf-8"), "text/csv")},
    )


def test_a_staged_import_returns_the_review_table(client, rating, tmp_path) -> None:
    rating.upload_dir = tmp_path
    resp = _upload(client, tmp_path)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["batch"]["import_id"] == "i1"
    assert body["counts"]["total"] == 1
    assert body["rows"] and body["rows"][0]["row_id"] == "r1"
    assert (tmp_path / "i1.csv").read_bytes() == (
        "学号,姓名,成绩\n2023001,张三,88.5\n".encode("utf-8")
    )


def test_an_xls_file_is_rejected_before_the_body_is_read(
    client, rating, tmp_path,
) -> None:
    """★ 扩展名在**收文件之前**就挡掉。

    先收完 20MB 再回 400，等于白写一遍磁盘——而那台盒子上还跑着别的服务。
    这里同时断言**盘上一个字节都没多**。
    """
    rating.upload_dir = tmp_path
    resp = _upload(client, tmp_path, name="成绩.xls")
    assert resp.status_code == 400
    assert "另存为" in resp.json()["detail"]["hint"]
    assert not list(tmp_path.iterdir())
    assert not rating.calls_to("allocate_import")


def test_a_scores_batch_without_a_term_is_rejected(client, rating, tmp_path) -> None:
    """★ 成绩表**必须**绑定学期——`AcademicRecord.term` 是必填。

    漏了的话重算会把它算进一个空学期，老师会发现分数"不见了"而哪儿都不报错。
    """
    rating.upload_dir = tmp_path
    resp = _upload(client, tmp_path, year=0, half=0)
    assert resp.status_code == 400
    assert "学期" in resp.json()["detail"]["error"]
    assert not list(tmp_path.iterdir())


def test_only_roster_and_scores_can_be_imported(client, rating, tmp_path) -> None:
    """★ 职务/活动/奖励**没有自然键**，重导会重复计分，所以不做导入。"""
    rating.upload_dir = tmp_path
    resp = _upload(client, tmp_path, kind="award")
    assert resp.status_code == 400
    assert "roster" in resp.json()["detail"]["error"]
    assert "逐条录入" in resp.json()["detail"]["hint"], "要告诉老师正确的入口在哪"
    assert not list(tmp_path.iterdir())


def test_a_failed_parse_leaves_no_file_on_disk(client, rating, tmp_path) -> None:
    """★★ 解析失败也要把原件删掉。

    留着的话它是一份**没人认得**的带姓名学号的表格：没有批次指向它，
    界面上也删不掉（老师只看到一条"格式不对"的报错，然后盘上多一个文件）。
    """
    rating.upload_dir = tmp_path
    rating.raise_on["stage_import"] = ImportMappingError(
        missing=["学号"], columns=["姓名"],
    )
    resp = _upload(client, tmp_path)
    assert resp.status_code == 400
    assert not list(tmp_path.iterdir()), "解析失败后原件必须跟着走"


def test_an_oversize_file_is_cut_off_while_copying(client, rating, tmp_path) -> None:
    """★ 超过上限**边拷边断**，不是先写完再 `stat()` 比大小。

    先写完的话，一个 8GB 的文件会先把磁盘写满、再被拒绝。
    """
    from contracts.student import MAX_IMPORT_BYTES
    rating.upload_dir = tmp_path
    resp = client.post(
        "/api/rating/imports",
        data={"kind": "roster"},
        files={"file": ("名册.csv", b"x" * (MAX_IMPORT_BYTES + 1), "text/csv")},
    )
    assert resp.status_code == 400
    assert not list(tmp_path.iterdir())


def test_confirming_with_pending_rows_is_409_and_writes_nothing(
    client, rating, tmp_path,
) -> None:
    """★ 还有没处置的行 → 409 + 计数，**一个字节都不写**。

    路由这一层的责任是把这个域错误**带着计数**翻成 409，并在 hint 里
    说清下一步该干什么——而不是翻成 500「内部错误」。
    """
    rating.raise_on["confirm_import"] = ImportUnresolved(
        _counts(pending=2, total=3),
    )
    resp = client.post("/api/rating/imports/i1/confirm")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "2" in detail["error"], "计数要看得见，老师才知道还剩几行"
    assert "处置" in detail["hint"]


def test_resolving_rows_passes_the_decisions_through(client, rating) -> None:
    resp = client.post("/api/rating/imports/i1/rows", json={"decisions": [
        {"row_id": "r1", "resolution": "accept"},
        {"row_id": "r2", "resolution": "remap", "student_id": "2023002"},
    ]})
    assert resp.status_code == 200
    assert resp.json()["counts"]["pending"] == 0
    sent = rating.decisions
    assert [d.row_id for d in sent] == ["r1", "r2"]
    assert sent[1].student_id == "2023002"
    assert sent[1].resolution is Resolution.REMAP


def test_an_empty_decision_list_is_rejected(client, rating) -> None:
    """★ 空列表 400/422。

    「一次处置 0 行」只可能来自前端把整批塞进同一个请求的 bug，
    放它过去的话按钮会看起来生效了、其实什么都没做。
    """
    resp = client.post("/api/rating/imports/i1/rows", json={"decisions": []})
    assert resp.status_code in (400, 422)
    assert not rating.calls_to("resolve_rows")


def test_an_empty_mapping_is_rejected(client) -> None:
    """★ 空映射不算「清空」，它会重解析出一堆对不上的列。"""
    resp = client.put("/api/rating/imports/i1/mapping", json={"column_map": {}})
    assert resp.status_code in (400, 422)


def test_discarding_an_import_reports_it(client, rating) -> None:
    resp = client.delete("/api/rating/imports/i1")
    assert resp.status_code == 200
    assert resp.json()["discarded"] == "i1"


# --------------------------------------------------------------------------
# ★ 领域异常 → 状态码（六种混成一种，老师就不知道该干什么）
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("exc", "status"), [
    (StudentHasRecords("2023001", 3), 409),
    (RatingDisputed("2023001", "a1"), 409),
    (ImportMappingError(missing=["学号"], columns=["姓名"]), 400),
    (ImportRowError(row_number=12, column="成绩", why="不是数字"), 400),
    (ValueError("四项权重之和必须为 1.0"), 400),
])
def test_domain_exceptions_map_to_distinct_status_codes(
    client, rating, exc, status,
) -> None:
    rating.raise_on["delete_student"] = exc
    resp = client.delete("/api/rating/students/2023001")
    assert resp.status_code == status
    detail = resp.json()["detail"]
    assert detail["error"] and detail["hint"], "错误与 hint 都要有，缺一个老师就卡住"


def test_an_unexpected_exception_is_500_with_the_class_name(client, rating) -> None:
    """★ 认不出的异常仍然是 500——**不许**为了"好看"把它说成 4xx。

    4xx 的意思是「你改一下请求就能过」。一个 `RuntimeError` 不是那个意思，
    把它说成 400 会让老师一直在原地改输入。
    """
    rating.raise_on["delete_student"] = RuntimeError("数据库句柄炸了")
    resp = client.delete("/api/rating/students/2023001")
    assert resp.status_code == 500
    assert "RuntimeError" in resp.json()["detail"]["error"]


# --------------------------------------------------------------------------
# ★★ PIPL：姓名与学号绝不进响应文本
# --------------------------------------------------------------------------


def test_a_missing_key_never_leaks_the_id_it_missed(client, rating) -> None:
    """★★ `KeyError` 的 key **就是学号**，它的 `str()` 是 `"'2023001'"`。

    这条消息会一路回到浏览器、也会进 `journalctl`。所以 404 那一支
    **只给一句「没有这条记录」**，一个字都不带出来。
    """
    rating.students = []  # 名册里没有这个人 → 服务层的 `compute_one` 抛 KeyError
    resp = client.get("/api/rating/ratings/2023001?year=2026&half=1")
    assert resp.status_code == 404
    assert "2023001" not in resp.text


def test_a_validation_error_never_leaks_the_input_value(client, rating) -> None:
    """★★ 绝不用 `str(ValidationError)`——pydantic v2 的报错带着 `input_value`，
    而这里的入参里坐着姓名和学号。

    走 `_field_problems()`：只用 `loc` 与 `msg`，`input` 那个键**刻意不取**。
    """
    class _Rec(BaseModel):
        student_id: str
        score_100: float

    try:
        _Rec(student_id="2023001", score_100="不是数字")
    except ValidationError as exc:
        # ⚠️ 挂在 `build_record` 上，不是 `add_record`：路由是先 build 再 add，
        #    挂在后面那个的话前面就已经抛了，测的就不是这条路径。
        rating.raise_on["build_record"] = exc
    else:  # pragma: no cover - 构造失败说明这个测试本身写错了
        raise AssertionError("这份输入本该校验失败")

    resp = client.post("/api/rating/students/2023001/records", json={
        "kind": "academic", "term": {"year": 2026, "half": 1},
        "fields": {"course_id": "c1", "score_100": 1.0},
    })
    assert resp.status_code == 400
    assert "2023001" not in resp.text
    assert "不是数字" not in resp.text, "`input` 那一项也不许带出来"
    assert "score_100" in resp.json()["detail"]["error"]


def test_field_problems_names_the_field_and_nothing_else() -> None:
    """`_field_problems()` 的直接单测：**只有字段名和说明，没有输入值**。"""
    class _M(BaseModel):
        name: str
        age: int

    with pytest.raises(ValidationError) as caught:
        _M(name="张三", age="不是数字")
    text = _field_problems(caught.value)
    assert "age" in text
    assert "张三" not in text
    assert "不是数字" not in text


# --------------------------------------------------------------------------
# 降级服务：读安静、写/查显式
# --------------------------------------------------------------------------


@pytest.fixture()
def down():
    set_rating_service(UnavailableRatingService("数据目录建不出来：只读文件系统"))
    yield
    set_rating_service(None)


def test_status_is_still_200_when_the_backend_is_down(client, down) -> None:
    """★ 后端不可用也回 **200**（`available: false` + `reason`）。

    我们要回答的是「能不能干活」，不是一个错误。前端据此渲染
    「不可用 + 原因」，而不是让整页塌掉剩一个报错框。
    """
    resp = client.get("/api/rating/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert "只读文件系统" in body["reason"], "原因要说清，只说「不可用」没法排查"
    assert body["capabilities"] == []
    assert body["stats"]["students"] == 0


def test_a_quiet_read_renders_an_empty_page_instead_of_erroring(client, down) -> None:
    """★ 列表接口安静返空——**页面要能渲染出来**。

    「后端不可用」这件事 `/status` 已经如实说过了；列表再抛一次，
    老师看到的是整整一屏红色报错，而不是「不可用 + 原因」+ 一个空表格。
    """
    for path in (
        "/api/rating/students",
        "/api/rating/ratings?year=2026&half=1",
        "/api/rating/appeals",
        "/api/rating/imports",
        "/api/rating/config/versions",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert not resp.text.lstrip().startswith("<"), path


def test_asking_for_one_thing_while_down_is_503_not_404(client, down) -> None:
    """★★ 「问某一个」**不能**安静返空：返 `None` 到路由里就是
    **404「没这个人」**——那是在告诉老师这个人不存在。

    人明明在名册里，只是后端没起来，这不是一个可以含糊过去的差别。
    """
    resp = client.get("/api/rating/students/2023001")
    assert resp.status_code == 503
    assert "只读文件系统" in resp.json()["detail"]["error"]


def test_a_write_while_down_is_503_not_a_silent_success(client, down) -> None:
    """★ 写接口必须显式报错——**绝不能"回一个成功、其实什么都没写"**。"""
    for method, path, kw in [
        ("POST", "/api/rating/students", {"json": {"student_id": "1", "name": "a"}}),
        ("DELETE", "/api/rating/students/2023001", {}),
        ("POST", "/api/rating/appeals/a1/resolve", {"json": {"state": "upheld"}}),
    ]:
        resp = client.request(method, path, **kw)
        assert resp.status_code == 503, f"{method} {path}"


def test_import_counts_while_down_is_503_so_the_button_stays_dead(client, down) -> None:
    """★★ `import_counts` 归「报错」那一侧，不归「返空」。

    一个全 0 的 `ImportCounts` 会让「确认本批」按钮**变成可以点的**——
    老师在不可用的后端上点了确认，得到的是一次成功返回，而什么都没发生。
    """
    resp = client.get("/api/rating/imports/i1")
    assert resp.status_code == 503


def test_the_import_upload_does_not_touch_the_disk_while_down(
    client, down, tmp_path,
) -> None:
    """★★ 后端不可用时**在读文件之前**就断掉。

    否则盘上会留下一份没人管的、带姓名学号的表格（`stage_import` 抛出去，
    而批次根本没建起来，界面上也删不掉）。
    """
    resp = client.post(
        "/api/rating/imports",
        data={"kind": "roster"},
        files={"file": ("名册.csv", b"a,b\n", "text/csv")},
    )
    assert resp.status_code == 503


# --------------------------------------------------------------------------
# 接线
# --------------------------------------------------------------------------


def test_lifespan_gives_the_rating_service_its_hooks(rating) -> None:
    """★ `lifespan` 一视同仁地 `start()`/`stop()` 每个服务。

    评级的实现是**空的**，但钩子必须被调到：将来给 rating 加预热的人
    要是发现钩子从来不跑，只能在 `app.py` 里补一堆 `hasattr`。
    """
    with TestClient(app):
        pass
    assert rating.calls_to("start"), "lifespan 没调 rating.start()"
    assert rating.calls_to("stop"), "lifespan 没调 rating.stop()"


def test_the_class_name_limit_has_only_one_number() -> None:
    """★ 班级名的长度上限**只有一份真相**。

    同一个 `students.class_name` 字段有**两条写入路径**：手工录入
    （`POST /api/rating/students`，由 `StudentBody.class_name` 的
    `max_length` 把关）和名册导入（由 `edge/rating.MAX_CLASS_NAME` 把关）。

    两个数字一旦分叉，症状是**同一种班级名，走这条路能存、走那条路被拒**——
    而两条路看起来都在做同一件事，没人会想到去比对两个常量。
    所以让它们**必须相等**，改一个不改另一个就红。
    """
    from edge.rating import MAX_CLASS_NAME
    from web.backend.rating import StudentBody

    # ★ 按属性读，不按类型判：`MaxLen` 住在 `annotated_types` 里
    #   （pydantic 只是把它挂在字段的 `metadata` 上），
    #   直接 `from pydantic import MaxLen` 是导入不进来的。
    limits = [
        n
        for n in (
            getattr(m, "max_length", None)
            for m in StudentBody.model_fields["class_name"].metadata
        )
        if isinstance(n, int)
    ]
    assert limits == [MAX_CLASS_NAME], (
        f"接口层限 {limits}、导入层限 {MAX_CLASS_NAME}——同一个字段两个上限，"
        "迟早会出现「这条路上存得进、那条路上被拒」的班级名"
    )
