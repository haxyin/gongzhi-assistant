"""`_SCHEMA_V4` 与 `Store` 的学生/评级部分 —— 迁移、往返、以及两条不许破的约束。

跑法：
    .venv/Scripts/python.exe -m pytest tests/test_rating_store.py -q

这个文件里最重要的两条：

- `test_course_id_has_no_foreign_key` —— 这是**一次真实回归**的守卫。
  `import_batches.course_id` 一旦加上外键，`Store.delete_course()` 在删一门
  有评级的课时就会撞约束失败，把知识库的删课流程整个打回原形。
- `test_frozen_v3_fixture_is_really_v3` —— 夹具里混进 v4 的表，
  下面每一条迁移测试都会变成**空洞的通过**。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from contracts.common import Term
from contracts.student import (
    AppealState,
    AwardLevel,
    AwardRecord,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportRow,
    ImportState,
    ImportUnresolved,
    MatchState,
    PositionLevel,
    PositionRecord,
    RatingAppeal,
    RatingConfig,
    RatingWeights,
    RecordSource,
    Resolution,
    StudentProfile,
    VerificationStatus,
    AcademicRecord,
    FREEZING_APPEAL_STATES,
)
from edge.store import (
    RECORD_PAYLOAD_VERSION,
    SCHEMA_VERSION,
    Store,
    _SCHEMA_V4,
)

# ★★ v1/v2 的冻结 DDL **就在隔壁那个文件里**，这里 import 过来而不是再抄一遍。
#    抄一遍 = 多一份要跟着冻的东西，而两份迟早会分叉。
#    `_FROZEN_V2_DDL` 是"盒子上正在跑的那个库"的字面量，见它的注释。
from test_lesson_store import _FROZEN_V2_DDL, _make_v1_db  # noqa: F401

_TERM = Term(year=2026, half=1)
_NOW_ISO = "2026-10-07T12:00:00+00:00"

#: v4 建出来的六张表。
_V4_TABLES = (
    "students", "student_records", "import_batches",
    "import_rows", "rating_appeals", "rating_configs",
)

#: v3 的样子 = v2 + `lessons.source_topic`（v3 那一次 `ALTER TABLE` 的结果）。
#:
#: ★★ 同样是**冻结字面量**：它代表盒子上那个已经在跑的 v3 库。
#:    在这里 import `_SCHEMA_V3` 是**没有意义**的——那是一条 `ALTER TABLE`，
#:    不是一个建表脚本，v3 的库本来就是"v2 的表 + 那一列"。
_FROZEN_V3_DDL = _FROZEN_V2_DDL + """
ALTER TABLE lessons ADD COLUMN source_topic TEXT;
"""


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


def _make_v3_db(data_dir, *, course_name: str = "编译原理"):
    """造一个**真正的 v3 库**：冻结 DDL + `user_version=3` + 一行老数据。

    老数据是必须的——只验"表建出来了"证明不了迁移**没把老数据弄丢**，
    而丢数据是唯一不可挽回的失败。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "kb.sqlite3", isolation_level=None)
    try:
        conn.executescript(_FROZEN_V3_DDL)
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT INTO courses (course_id, name, code, term_year, term_half,"
            " created_at) VALUES (?,?,?,?,?,?)",
            ("C-1", course_name, "CS101", 2026, 1, "2026-09-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO lessons (lesson_id, course_id, plan_id, week,"
            " payload_version, generated_json, edited_json, created_at,"
            " updated_at, source_topic) VALUES (?,?,NULL,?,?,?,NULL,?,?,?)",
            ("C-1:W1", "C-1", 1, 1, "{}", "2026-09-04T00:00:00+00:00",
             "2026-09-04T00:00:00+00:00", "引论"),
        )
    finally:
        conn.close()
    return "C-1"


def _raw(store: Store, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with store.read() as conn:
        return conn.execute(sql, params).fetchall()


# --------------------------------------------------------------------------
# 工厂
# --------------------------------------------------------------------------


def _student(store: Store, student_id: str = "2023001", name: str = "张三") -> None:
    store.upsert_student(
        StudentProfile(student_id=student_id, name=name, class_name="计科2301")
    )


def _academic(record_id: str = "r1", student_id: str = "2023001", score: float = 88.0,
              **over) -> AcademicRecord:
    base = dict(
        record_id=record_id, student_id=student_id, term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=score,
    )
    base.update(over)
    return AcademicRecord(**base)


def _batch(import_id: str = "I1", kind: ImportKind = ImportKind.SCORES, **over) -> ImportBatch:
    base = dict(
        import_id=import_id, kind=kind, filename="成绩.xlsx",
        state=ImportState.REVIEWING, course_id="C-1", term=_TERM,
        created_at=_iso_now(),
    )
    base.update(over)
    return ImportBatch(**base)


def _iso_now():
    from datetime import datetime, timezone
    return datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc)


def _row(row_id: str, number: int, state: MatchState, resolution: Resolution, **over) -> ImportRow:
    base = dict(
        row_id=row_id, import_id="I1", row_number=number,
        match_state=state, resolution=resolution,
    )
    base.update(over)
    return ImportRow(**base)


# --------------------------------------------------------------------------
# ── 夹具自身的守卫 ────────────────────────────────────────────────
# --------------------------------------------------------------------------


def test_frozen_v3_fixture_is_really_v3() -> None:
    """★★ 夹具里**不许出现 v4 的表**——否则下面每一条迁移测试都会空洞地通过。

    "迁移建出了 students 表"这条断言，在夹具本来就带着 students 表的时候
    **永远成立**，而 `_SCHEMA_V4` 里就算把这张表删掉也没人会发现。
    """
    lowered = _FROZEN_V3_DDL.lower()
    for table in _V4_TABLES:
        assert f"create table if not exists {table}" not in lowered, (
            f"v3 夹具里混进了 v4 的表 `{table}`——迁移测试会变成空洞的通过"
        )
    # 反面也要成立：v3 该有的东西一样不少
    for table in ("courses", "documents", "chunks", "embeddings",
                  "course_plans", "lessons", "lesson_jobs"):
        assert f"create table if not exists {table}" in lowered
    assert "source_topic" in lowered, "v3 的标志就是这一列"


def test_v4_only_contains_idempotent_statements() -> None:
    """★★ `_SCHEMA_V4` 里**每一句**都必须是 `CREATE ... IF NOT EXISTS`。

    这是 v4 不需要 v3 那套脚本内事务的**全部依据**：全是幂等的建表语句，
    跑到一半崩了，下次重跑把剩下的补上就行。

    哪天有人往这里加一句 `ALTER TABLE`（SQLite 没有 `ADD COLUMN IF NOT EXISTS`），
    这条会红——那时候他必须同时补上 `BEGIN;`/`COMMIT;`，否则第二次启动会
    撞上 `duplicate column name` 然后**永远卡在启动失败**。
    """
    body = "\n".join(
        line for line in _SCHEMA_V4.splitlines()
        if not line.strip().startswith("--")
    )
    statements = [s.strip() for s in body.split(";") if s.strip()]
    assert statements, "解析出 0 条语句——说明这条测试自己坏了"
    idempotent = (
        "create table if not exists",
        "create index if not exists",
        "create unique index if not exists",
    )
    for statement in statements:
        head = statement.lower()
        assert head.startswith(idempotent), (
            f"`_SCHEMA_V4` 里出现了一句非幂等语句：{statement[:80]}"
        )


# --------------------------------------------------------------------------
# ── 迁移 ──────────────────────────────────────────────────────────
# --------------------------------------------------------------------------


def test_v3_database_migrates_to_v4(tmp_path) -> None:
    """★★ v3 → v4：建出六张新表，**课程与教案一条不少**。

    这是这一版唯一不可挽回的一步：盒子上跑着老师的真资料。
    v4 全是 `CREATE ... IF NOT EXISTS`，所以它对老表是**只读**的——
    但"只读"这件事必须被真的验一遍，不能靠推理。
    """
    _make_v3_db(tmp_path)
    store = Store(tmp_path)
    try:
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        for table in _V4_TABLES:
            assert store._table_exists(table), f"迁移没建出 `{table}`"

        # ★ 老数据必须还在
        courses = store.list_courses()
        assert [c.course_id for c in courses] == ["C-1"]
        assert courses[0].name == "编译原理"
        lesson = _raw(store, "SELECT source_topic FROM lessons WHERE lesson_id='C-1:W1'")
        assert lesson[0]["source_topic"] == "引论"
        # 新表是空的——迁移不该凭空造数据
        assert store.list_students() == []
        assert store.list_import_batches() == []
        assert store.list_appeals() == []
        assert store.list_rating_configs() == []
    finally:
        store.close()


@pytest.mark.parametrize("maker", [_make_v1_db, _make_v3_db])
def test_migration_is_rerunnable(tmp_path, maker) -> None:
    """迁移要能反复跑（进程重启、`_ensure_initialized` 重入都不会炸）。

    ★ v4 全是 `CREATE ... IF NOT EXISTS`，所以"重跑幂等"是**免费**的——
    但免费的东西更需要一条测试盯着，因为它是白拿的、容易被后加的一句
    `ALTER TABLE` 悄悄破坏掉。
    """
    d = tmp_path / maker.__name__
    maker(d)
    for _ in range(3):
        store = Store(d)
        try:
            assert store.conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0] == SCHEMA_VERSION
            assert store.list_courses()[0].name == "编译原理"
            for table in _V4_TABLES:
                assert store._table_exists(table)
        finally:
            store.close()


# --------------------------------------------------------------------------
# ── 两类约束：一条必须有，一条必须没有 ────────────────────────────
# --------------------------------------------------------------------------


def test_course_id_has_no_foreign_key(store: Store) -> None:
    """★★★ `import_batches.course_id` **不许有外键**。这是**一次真实回归**的守卫。

    加上去会怎样：`Store.delete_course()` 删一门有评级记录的课时撞上约束失败
    ——而删课是知识库里老师天天用的路径。这个库开着
    `PRAGMA foreign_keys=ON`，所以外键是真的会拦人的，不是装饰。

    同表的 `student_id` 引用都写了外键，**唯独 course_id 不写**，
    这个不对称是刻意的：课程是可以被删的实体，学生不是。
    `course_plans.course_id` / `lessons.course_id` 也都是裸列。
    """
    with store.read() as conn:
        fks = conn.execute("PRAGMA foreign_key_list(import_batches)").fetchall()
    for fk in fks:
        assert fk["from"] != "course_id", (
            "`import_batches.course_id` 被加上了外键——"
            "那会让 `delete_course()` 在删有评级的课时失败"
        )
        assert fk["table"] != "courses", (
            "`import_batches` 上出现了指向 `courses` 的外键——同上"
        )

    # `student_records.import_id` 也不带外键：加了它，删掉一个未确认批次
    # 会被已经落成的记录挡住。
    with store.read() as conn:
        record_fks = conn.execute("PRAGMA foreign_key_list(student_records)").fetchall()
    assert not any(fk["from"] == "import_id" for fk in record_fks)


def test_student_id_does_have_the_foreign_key(store: Store) -> None:
    """★ 反面也要钉（**只钉一边都是假绿**）。

    如果整个方法把外键全删了，上面那条测试照样通过——而它会掩盖一个
    真的问题：一条指向不存在学生的记录会在评级时被静默算进去。
    """
    with store.read() as conn:
        fks = conn.execute("PRAGMA foreign_key_list(student_records)").fetchall()
    assert any(
        fk["from"] == "student_id" and fk["table"] == "students" for fk in fks
    ), "`student_records.student_id` 少了指向 `students` 的外键"

    # 而且它真的会拦：给不存在的学生插一条记录
    with pytest.raises(sqlite3.IntegrityError):
        store.add_student_record(_academic(student_id="查无此人"))


def test_only_one_rating_config_can_be_active(store: Store) -> None:
    """★ 部分唯一索引。没有它，两次并发「保存配置」会留下两个 active，
    之后算出来的评级用的是哪一版就说不清了。"""
    with pytest.raises(sqlite3.IntegrityError):
        with store.write() as conn:
            conn.execute(
                "INSERT INTO rating_configs (version, payload, created_at, is_active)"
                " VALUES ('a','{}',?,1)", (_NOW_ISO,)
            )
            conn.execute(
                "INSERT INTO rating_configs (version, payload, created_at, is_active)"
                " VALUES ('b','{}',?,1)", (_NOW_ISO,)
            )


# --------------------------------------------------------------------------
# ── 四维记录的往返 ────────────────────────────────────────────────
# --------------------------------------------------------------------------


def test_four_kinds_round_trip(store: Store) -> None:
    _student(store)
    records = [
        _academic("r1", score=88.5),
        PositionRecord(record_id="r2", student_id="2023001", term=_TERM,
                       source=RecordSource.COUNSELOR,
                       verification=VerificationStatus.VERIFIED,
                       title="班长", level=PositionLevel.MEMBER),
        AwardRecord(record_id="r3", student_id="2023001", term=_TERM,
                    source=RecordSource.CERTIFICATE,
                    verification=VerificationStatus.VERIFIED,
                    award_name="校三好学生", level=AwardLevel.SCHOOL),
    ]
    for record in records:
        store.add_student_record(record)

    got = store.records_for("2023001")
    # 同一学期内按 kind 字母序，四条维度各自独立
    assert [k for k, _ in got] == ["academic", "award", "position"]
    by_kind = dict(got)
    assert by_kind["academic"].score_100 == 88.5
    assert by_kind["academic"].course_id == "C-1"
    assert by_kind["position"].level is PositionLevel.MEMBER
    assert by_kind["award"].level is AwardLevel.SCHOOL
    assert all(r.verification is VerificationStatus.VERIFIED for _, r in got)


def test_payload_holds_only_the_dimension_specific_fields(store: Store) -> None:
    """★ `payload` 是**增量**，不是整个模型的副本。

    基类字段（`student_id` / `term` / `source` …）同时存在列和 JSON 里的话，
    就有两个真相来源——改了列忘了 JSON 就开始漂，而漂的方向取决于
    你从哪条路径读它。
    """
    _student(store)
    store.add_student_record(_academic("r1", score=77.0))

    raw = _raw(store, "SELECT payload FROM student_records WHERE record_id='r1'")[0]
    payload = json.loads(raw["payload"])
    assert set(payload) == {"course_id", "score_100", "gpa", "final_grade_ref"}
    for base_key in ("record_id", "student_id", "term", "source", "verification"):
        assert base_key not in payload, f"`{base_key}` 同时活在列和 JSON 里了"


def test_term_is_split_into_two_columns(store: Store) -> None:
    """学期拆成两列，是为了 `WHERE term_year=? AND term_half=?` 走得动索引。"""
    _student(store)
    store.add_student_record(_academic("r1"))
    raw = _raw(store, "SELECT term_year, term_half FROM student_records")[0]
    assert (raw["term_year"], raw["term_half"]) == (2026, 1)

    assert store.count_records("2023001", term=_TERM) == 1
    assert store.count_records("2023001", term=Term(year=2025, half=2)) == 0


def test_records_by_term_counts_without_n_queries(store: Store) -> None:
    """评级列表要批量取——一个班 40 个学生不能查 40 次。"""
    _student(store, "2023001")
    _student(store, "2023002")
    store.add_student_record(_academic("r1", "2023001"))
    store.add_student_record(_academic("r2", "2023001", score=90.0))
    store.add_student_record(_academic("r3", "2023002", score=70.0))

    counts = store.records_by_term()
    assert counts[("2023001", 2026, 1)] == 2
    assert counts[("2023002", 2026, 1)] == 1


def test_a_broken_row_is_reported_not_silently_dropped(store: Store) -> None:
    """★★ 坏行**必须报出来**。

    静默跳过的症状是「我明明录了三条，只剩两条」而没有任何地方说明为什么。
    这里造一条校验不过的记录（分数 999 超出 0–100），
    它必须出现在 `unreadable_record_rows()` 里。
    """
    _student(store)
    store.add_student_record(_academic("good", score=80.0))
    with store.write() as conn:
        conn.execute(
            "INSERT INTO student_records (record_id, student_id, kind, term_year,"
            " term_half, source, verification, payload, payload_version,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("bad", "2023001", "academic", 2026, 1, "teacher", "verified",
             json.dumps({"course_id": "C-1", "score_100": 999.0}),
             RECORD_PAYLOAD_VERSION, _NOW_ISO, _NOW_ISO),
        )

    assert [r.record_id for _, r in store.records_for("2023001")] == ["good"]
    problems = store.unreadable_record_rows()
    assert [rid for rid, _ in problems] == ["bad"]
    assert "校验错误" in problems[0][1]


def test_an_unknown_kind_is_reported(store: Store) -> None:
    """库被更新的版本写过又降级回来时会看到这个。**不能抛异常**——
    那会让整个学生详情接口 500，老师连别的记录都看不到。"""
    _student(store)
    with store.write() as conn:
        conn.execute(
            "INSERT INTO student_records (record_id, student_id, kind, term_year,"
            " term_half, source, verification, payload, payload_version,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("x", "2023001", "volunteering", 2026, 1, "teacher", "verified",
             "{}", RECORD_PAYLOAD_VERSION, _NOW_ISO, _NOW_ISO),
        )
    assert store.records_for("2023001") == []
    assert "认不出的记录类型" in store.unreadable_record_rows()[0][1]


def test_a_record_without_a_known_type_cannot_be_written(store: Store) -> None:
    """`kind` 从模型类型推出来——所以「kind 和 payload 对不上」这种状态
    **在库里根本表示不出来**。"""
    _student(store)
    with pytest.raises(TypeError):
        store.add_student_record(StudentProfile(student_id="2023001", name="张三"))


# --------------------------------------------------------------------------
# ── 删除的两道闸门 ────────────────────────────────────────────────
# --------------------------------------------------------------------------


def test_deleting_a_student_with_records_is_refused(store: Store) -> None:
    _student(store)
    store.add_student_record(_academic("r1"))
    deleted, records, appeals = store.delete_student("2023001")
    assert deleted is False
    assert (records, appeals) == (1, 0)
    assert store.get_student("2023001") is not None
    # 边缘：真的没有记录时删得掉
    store.delete_student_record("r1")
    assert store.delete_student("2023001")[0] is True


def test_deleting_a_record_is_refused_while_an_appeal_is_open(store: Store) -> None:
    """★★ 未裁决的申诉期间**不许动记录**。

    申诉存着一份冻结快照，而删记录会让「现在的评级」与快照分叉。
    分叉可以容忍（那正是快照的意义），但**在申诉还没裁决的时候**动证据，
    等于让裁决没有依据可查。
    """
    _student(store)
    store.add_student_record(_academic("r1"))
    store.save_appeal(RatingAppeal(
        appeal_id="AP1", student_id="2023001", term=_TERM,
        rating_config_version="prd-v1.0-default", filed_at=_iso_now(),
        reason="成绩录错了",
    ))

    deleted, blocked = store.delete_student_record("r1")
    assert (deleted, blocked) == (False, "open_appeal")
    assert store.count_records("2023001") == 1

    # 裁决之后就能删了
    store.resolve_appeal("AP1", state=AppealState.UPHELD,
                         resolved_by="王老师", resolution_note="维持原评级")
    assert store.delete_student_record("r1") == (True, None)
    assert store.count_records("2023001") == 0


def test_deleting_a_confirmed_batch_is_refused(store: Store) -> None:
    """已确认的批次不许丢：记录已经落成，删掉批次只会让那批记录变成
    无主的，追溯不到来源（而 `final_grade_ref` 里写的就是这个批次）。"""
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    assert store.delete_import_batch("I1") is True     # 确认前可以丢

    store.create_import_batch(_batch("I2"), stored_path="imports/I2.xlsx")
    store.update_import_batch("I2", state=ImportState.CONFIRMED.value)
    assert store.delete_import_batch("I2") is False
    assert store.get_import_batch("I2") is not None


# --------------------------------------------------------------------------
# ── 导入：确认之前一行都不写 ──────────────────────────────────────
# --------------------------------------------------------------------------


def _staged_scores(store: Store, rows: list[ImportRow]) -> None:
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    store.replace_import_rows("I1", rows)


def test_confirm_refuses_while_rows_are_pending_and_writes_nothing(store: Store) -> None:
    """★★ 「绝不静默接受」的执行点：还有没处置的行 → 409，**一个字节都不写**。

    而且抛出去的是 `ImportUnresolved(counts)`——里面带着四类计数，
    路由据此回一句「还有 N 行待你决定」。只说「确认失败」的话，
    老师面对一张 5000 行的表根本不知道从哪找。
    """
    _student(store)
    _staged_scores(store, [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT,
             norm_student_id="2023001", matched_student_id="2023001", score=88.0),
        _row("b", 3, MatchState.NAME_MISMATCH, Resolution.PENDING,
             raw_student_id="2023002", raw_name="李四",
             norm_student_id="2023002", matched_student_id="2023002", score=70.0),
    ])

    with pytest.raises(ImportUnresolved) as caught:
        store.confirm_import("I1", confirmed_by="王老师")
    assert caught.value.counts.pending == 1
    assert caught.value.counts.name_mismatch == 1

    assert store.count_records("2023001") == 0, "未决时一行都不许写"
    assert store.get_import_batch("I1").state is ImportState.REVIEWING


def test_confirm_writes_everything_as_verified(store: Store) -> None:
    """★★★ 「老师导完一个班、评级还是 0」的修复点。

    `_RecordBase.verification` 默认是 `UNVERIFIED`，而 `verified_only`
    打开时未核验记录**不计分**。老师点「确认本批」就是教师确认最终成绩，
    所以整批一次置成 VERIFIED。

    可观测性用 `counted(verified_only=True)` 来验：确认**前**它数不到东西
    （记录根本不存在），确认**后**数得到。
    """
    _student(store)
    _staged_scores(store, [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT,
             norm_student_id="2023001", matched_student_id="2023001", score=88.0),
    ])
    assert store.count_records("2023001") == 0

    counts = store.confirm_import("I1", confirmed_by="王老师")
    assert counts.pending == 0

    records = [r for _, r in store.records_for("2023001")]
    assert len(records) == 1
    assert records[0].verification is VerificationStatus.VERIFIED
    assert records[0].counted(verified_only=True) is True
    assert records[0].verified_by == "王老师"
    assert records[0].final_grade_ref == "import:I1:2"
    assert records[0].source is RecordSource.TEACHER

    batch = store.get_import_batch("I1")
    assert batch.state is ImportState.CONFIRMED
    assert batch.confirmed_by == "王老师"
    assert batch.confirmed_at is not None

    # 记录回填了来源行，追溯得到
    assert _raw(store, "SELECT record_id FROM import_rows WHERE row_id='a'")[0][
        "record_id"] == records[0].record_id


def test_unresolved_rows_never_reach_the_truth_table(store: Store) -> None:
    """★★ 姓名不符的行**绝不进 `student_records`**。

    这才是「静默接受」真正会发生的地方：`verified_only` 默认是 **False**，
    未解析的同名行一旦落库就会在**默认配置下被计入**。
    所以它们只能待在 `import_rows` 里等老师裁决。
    """
    _student(store, "2023002", "李四")
    _staged_scores(store, [
        # 学号命中，但名字对不上（李四 vs 李泗）
        _row("a", 2, MatchState.NAME_MISMATCH, Resolution.PENDING,
             raw_student_id="2023002", raw_name="李泗",
             norm_student_id="2023002", matched_student_id="2023002",
             normalized=1, score=70.0),
        # 学号不在名册里
        _row("b", 3, MatchState.UNMATCHED, Resolution.PENDING,
             raw_student_id="2023999", raw_name="王五",
             norm_student_id="2023999", score=60.0),
    ])
    with pytest.raises(ImportUnresolved):
        store.confirm_import("I1")

    assert store.count_records("2023002") == 0
    assert not store.get_student("2023999"), "名册外的行不许建学生"
    rows = store.import_rows("I1")
    assert all(r.record_id is None for r in rows)


def test_a_name_mismatch_resolved_as_accept_uses_the_roster_name(store: Store) -> None:
    """老师处置成「以学号为准」时才落库——而且落的是**名册上那个人**。"""
    _student(store, "2023002", "李四")
    _staged_scores(store, [
        _row("a", 2, MatchState.NAME_MISMATCH, Resolution.PENDING,
             raw_student_id="2023002", raw_name="李泗",
             norm_student_id="2023002", matched_student_id="2023002", score=70.0),
    ])
    store.set_import_row_resolution("I1", "a", Resolution.ACCEPT)

    store.confirm_import("I1", confirmed_by="王老师")
    records = [r for _, r in store.records_for("2023002")]
    assert len(records) == 1
    assert records[0].student_id == "2023002"
    assert store.get_student("2023002").name == "李四", "名册没被文件里的错字覆盖"


def test_an_unmatched_row_resolved_as_create_makes_a_student(store: Store) -> None:
    """名册外的行处置成「新增」时才建学生——**归一化后的学号入库**，
    否则下一次导入同一个学号会再次「名册外」，老师得永远手工点下去。"""
    _staged_scores(store, [
        _row("a", 2, MatchState.UNMATCHED, Resolution.PENDING,
             raw_student_id="2023999.0", raw_name="王五",
             norm_student_id="2023999", normalized=1, score=60.0),
    ])
    assert not store.get_student("2023999")
    store.set_import_row_resolution("I1", "a", Resolution.CREATE)

    store.confirm_import("I1", confirmed_by="王老师")
    assert store.get_student("2023999").name == "王五"
    assert store.count_records("2023999") == 1
    assert store.import_rows("I1")[0].record_id is not None


def test_ignored_rows_produce_nothing(store: Store) -> None:
    _student(store)
    _staged_scores(store, [
        _row("a", 2, MatchState.DUPLICATE, Resolution.IGNORE,
             norm_student_id="2023001", matched_student_id="2023001", score=99.0),
    ])
    counts = store.confirm_import("I1")
    assert counts.pending == 0
    assert store.count_records("2023001") == 0


def test_a_roster_batch_creates_students_and_no_records(store: Store) -> None:
    """名册批次**不产生记录**——它要么建了学生，要么本来就是对的。"""
    store.create_import_batch(
        _batch("I2", kind=ImportKind.ROSTER, course_id=None, term=None),
        stored_path="imports/I2.csv",
    )
    store.replace_import_rows("I2", [
        ImportRow(row_id="a", import_id="I2", row_number=2,
                  raw_student_id="2023001", raw_name="张三",
                  norm_student_id="2023001", norm_name="张三",
                  match_state=MatchState.UNMATCHED, resolution=Resolution.CREATE),
    ])
    store.confirm_import("I2", confirmed_by="王老师")

    assert store.get_student("2023001").name == "张三"
    assert store.count_records("2023001") == 0


def test_confirming_twice_is_idempotent(store: Store) -> None:
    """再点一次「确认」不该重复落库，也不该报错。"""
    _student(store)
    _staged_scores(store, [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT,
             norm_student_id="2023001", matched_student_id="2023001", score=88.0),
    ])
    store.confirm_import("I1", confirmed_by="王老师")
    store.confirm_import("I1", confirmed_by="王老师")
    assert store.count_records("2023001") == 1


def test_a_scores_batch_without_a_term_is_a_hard_error(store: Store) -> None:
    """没有学期就不知道算哪一学期——那会静默算错一整个学期。
    服务层拦住它；漏到这里说明是真 bug，宁可 500。"""
    _student(store)
    store.create_import_batch(
        _batch(term=None), stored_path="imports/I1.xlsx"
    )
    store.replace_import_rows("I1", [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT,
             norm_student_id="2023001", matched_student_id="2023001", score=88.0),
    ])
    with pytest.raises(ValueError, match="学期"):
        store.confirm_import("I1")


def test_replace_import_rows_is_a_whole_batch_swap(store: Store) -> None:
    """改列映射要重解析，重解析就是整批换掉。在旧行上做差分会留下
    「上一版解析出来的行」——它们从来没被复核过，却会被确认时的行数算进去。"""
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    store.replace_import_rows("I1", [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT),
        _row("b", 3, MatchState.MATCHED, Resolution.ACCEPT),
    ])
    assert store.get_import_batch("I1").total_rows == 2

    store.replace_import_rows("I1", [
        _row("c", 2, MatchState.MATCHED, Resolution.ACCEPT),
    ])
    assert [r.row_id for r in store.import_rows("I1")] == ["c"]
    assert store.get_import_batch("I1").total_rows == 1


def test_the_normalization_trace_is_kept(store: Store) -> None:
    """★ raw 与 norm 都要存，`normalized` 是个布尔列。

    不留痕的话，老师看见「张三」被匹配到了别人的学号时，
    分不清**是我们改了什么东西**还是**文件里本来就写错了**。
    """
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    store.replace_import_rows("I1", [
        _row("a", 2, MatchState.UNMATCHED, Resolution.PENDING,
             raw_student_id="２０２３００１.0", raw_name="张 三",
             norm_student_id="2023001", norm_name="张三",
             normalized=True, score=80.0),
    ])
    row = store.import_rows("I1")[0]
    assert row.raw_student_id == "２０２３００１.0"
    assert row.norm_student_id == "2023001"
    assert row.raw_name == "张 三"
    assert row.norm_name == "张三"
    assert row.normalized is True
    assert row.score == 80.0


def test_stored_path_is_relative_to_the_data_dir(store: Store, tmp_path) -> None:
    """★ 存相对路径不存绝对路径：数据目录是可以整个搬走的（换盒子、
    换挂载点），存绝对路径的话搬完每一条批次都指向一个不存在的地方。"""
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    raw = _raw(store, "SELECT stored_path FROM import_batches")[0]
    assert raw["stored_path"] == "imports/I1.xlsx"
    assert not raw["stored_path"].startswith("/")
    assert str(tmp_path) not in raw["stored_path"]


def test_import_path_refuses_to_use_the_uploaded_filename(store: Store) -> None:
    """★ 客户端给的文件名永远不直接进路径。留扩展名，只用批次 id 命盘。"""
    path = store.import_path("I1", "../../../etc/passwd.xlsx")
    assert path.parent == store.imports_dir
    assert path.name == "I1.xlsx"

    # 白名单之外的扩展名直接丢掉，于是路径里不可能出现奇怪的东西
    assert store.import_path("I1", "成绩.exe").name == "I1"
    assert store.import_path("I1", "成绩").name == "I1"


def test_the_batch_carries_its_term_and_kind_back(store: Store) -> None:
    store.create_import_batch(
        _batch(term=Term(year=2025, half=2), course_id="C-9"),
        stored_path="imports/I1.xlsx",
    )
    batch = store.get_import_batch("I1")
    assert batch.term == Term(year=2025, half=2)
    assert batch.kind is ImportKind.SCORES
    assert batch.course_id == "C-9"
    assert batch.default_source is RecordSource.TEACHER

    # 名册批次没有学期也不该炸
    store.create_import_batch(
        _batch("I2", kind=ImportKind.ROSTER, term=None),
        stored_path="imports/I2.csv",
    )
    assert store.get_import_batch("I2").term is None


def test_update_import_batch_refuses_unknown_fields(store: Store) -> None:
    """★ 允许改的字段写死——`**fields` 直接拼进 SQL 是一条注入的路，
    哪怕今天所有调用方都是自己写的。"""
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    with pytest.raises(ValueError, match="没有可改的字段"):
        store.update_import_batch("I1", **{"state = 'x', note": "y"})

    assert store.update_import_batch("I1", note="改了备注") is True
    assert store.get_import_batch("I1").note == "改了备注"


# --------------------------------------------------------------------------
# ── 申诉 ──────────────────────────────────────────────────────────
# --------------------------------------------------------------------------


def _appeal(store: Store, appeal_id: str = "AP1", **over) -> RatingAppeal:
    base = dict(
        appeal_id=appeal_id, student_id="2023001", term=_TERM,
        filed_by="王老师", rating_config_version="prd-v1.0-default",
        filed_at=_iso_now(), reason="活动记录漏计 2 次",
        disputed_dimensions=["校园活动"],
    )
    base.update(over)
    appeal = RatingAppeal(**base)
    store.save_appeal(appeal)
    return appeal


def test_the_frozen_snapshot_survives_a_record_change(store: Store) -> None:
    """★★ 申诉的快照是**冻结**的：之后核验了新记录、评级变了，
    学生提出异议时看到的那个数字仍然找得回来。

    这正是快照与「读时重算」的分工：快照回答「那时候是多少」，
    重算回答「现在是多少」，两者**都在**才叫可回溯。
    """
    from contracts.student import compute_rating

    _student(store)
    store.add_student_record(_academic("r1", score=80.0))
    before = compute_rating(
        student_id="2023001", term=_TERM, computed_at=_iso_now(),
        config=RatingConfig(), academic=[r for _, r in store.records_for("2023001")],
    )
    _appeal(store, disputed_rating=before)

    # 老师又核验了一条记录 → 现在的评级变了
    store.add_student_record(_academic("r2", score=100.0))
    now_rating = compute_rating(
        student_id="2023001", term=_TERM, computed_at=_iso_now(),
        config=RatingConfig(), academic=[r for _, r in store.records_for("2023001")],
    )
    assert now_rating.total != before.total

    snapshot = store.get_appeal("AP1").disputed_rating
    assert snapshot.total == before.total
    assert snapshot.total != now_rating.total


def test_freezing_appeals_excludes_settled_ones(store: Store) -> None:
    """★★ 冻结判据只此一处（`FREEZING_APPEAL_STATES`）。

    这个 SQL 里写死字面量的话，新加一个状态时两边会分叉，
    而分叉的症状是**一份正在被申诉的结果被当成有效数据报了出去**。
    """
    _student(store)
    _appeal(store, "AP1")
    assert store.freezing_appeals(_TERM) == {("2023001", 2026, 1): "AP1"}

    store.resolve_appeal("AP1", state=AppealState.UPHELD,
                         resolved_by="王老师", resolution_note="维持")
    assert store.freezing_appeals(_TERM) == {}

    # 而且 SQL 里列的那些状态和契约里那张表**逐字一致**
    from edge.store import _freezing_states_sql
    rendered = _freezing_states_sql()
    for state in FREEZING_APPEAL_STATES:
        assert f"'{state.value}'" in rendered, (
            f"`_freezing_states_sql()` 漏了 `{state.value}`——"
            "那会让正在申诉的评级被当成有效数据报出去"
        )


def test_resolving_cannot_put_an_appeal_back_into_a_freezing_state(store: Store) -> None:
    _student(store)
    _appeal(store)
    with pytest.raises(ValueError, match="冻结状态"):
        store.resolve_appeal("AP1", state=AppealState.OPEN,
                             resolved_by="王老师", resolution_note="")


def test_a_broken_snapshot_does_not_hide_the_appeal(store: Store) -> None:
    """★ 快照坏掉**不该让整条申诉消失**：申诉本身（谁、什么时候、为什么）
    才是法律意义上要紧的东西。"""
    _student(store)
    _appeal(store)
    with store.write() as conn:
        conn.execute(
            "UPDATE rating_appeals SET disputed_rating = ? WHERE appeal_id = 'AP1'",
            ("{坏掉的 json",),
        )
    appeal = store.get_appeal("AP1")
    assert appeal is not None
    assert appeal.disputed_rating is None
    assert appeal.reason == "活动记录漏计 2 次"


def test_appeals_can_be_filtered(store: Store) -> None:
    _student(store)
    _appeal(store, "AP1")
    _appeal(store, "AP2")
    store.resolve_appeal("AP2", state=AppealState.REJECTED,
                         resolved_by="王老师", resolution_note="不成立")

    assert len(store.list_appeals()) == 2
    assert [a.appeal_id for a in store.list_appeals(state=AppealState.OPEN)] == ["AP1"]
    assert {a.appeal_id for a in store.list_appeals(student_id="2023001")} == {
        "AP1", "AP2"
    }
    assert store.list_appeals(term=Term(year=2025, half=1)) == []
    # 学期过滤不串台
    assert {a.appeal_id for a in store.list_appeals(term=_TERM)} == {"AP1", "AP2"}


# --------------------------------------------------------------------------
# ── 评级配置：版本化且不可变 ──────────────────────────────────────
# --------------------------------------------------------------------------


def _config(**over) -> RatingConfig:
    base = dict(version="prd-v1.0-default")
    base.update(over)
    return RatingConfig(**base)


def test_no_config_in_the_database_returns_none(store: Store) -> None:
    """★ 没有配置就返回 `None`——调用方用契约里的默认值。

    在这里造一个 `RatingConfig()` 返回，等于把「默认值」和
    「老师配置过的那一版」混成同一个东西，事后说不清用的是哪个。
    """
    assert store.active_rating_config() is None
    assert store.list_rating_configs() == []


def test_saving_a_config_adds_a_version_and_moves_active(store: Store) -> None:
    """★ 保存配置 = **新增一版**，旧的一行一个字节不动。

    这是「配置改版之后历史评级仍可回溯」的全部答案：重算要得到与当初
    一致的结果，光记下 `config_version` 不够，**那一版本身必须还在**。

    ⚠️ 第一次保存落在 `#2` 而不是 `prd-v1.0-default`：表还空着的时候，
    已经先把**当时生效的默认配置**补成了第一版。理由见
    `test_the_first_save_must_not_steal_the_default_version`。
    """
    first = store.save_rating_config(_config(), created_by="王老师", note="初始")
    assert first.version == "prd-v1.0-default#2", "不许占用默认配置的版本号"
    assert first.is_active is True

    changed = _config(verified_only=True)
    second = store.save_rating_config(changed, created_by="王老师", note="改成只算已核验")
    assert second.version == "prd-v1.0-default#3", "版本号必须往上走，不许覆盖"

    by_version = {v.version: v for v in store.list_rating_configs()}
    assert set(by_version) == {
        "prd-v1.0-default", "prd-v1.0-default#2", "prd-v1.0-default#3",
    }
    assert by_version["prd-v1.0-default#2"].is_active is False
    assert by_version["prd-v1.0-default#3"].is_active is True
    # ★ active 只能有一个（部分唯一索引），这里从数据这一侧再确认一次
    assert sum(v.is_active for v in store.list_rating_configs()) == 1

    # ★ 当前生效的是新那版
    assert store.active_rating_config().verified_only is True

    # ★★ 第一次保存的那版**逐字段原样还在**，包括它当时的 verified_only=False
    old = store.get_rating_config_version("prd-v1.0-default#2")
    assert old.verified_only is False
    assert old.weights == RatingConfig().weights


def test_the_first_save_must_not_steal_the_default_version(store: Store) -> None:
    """★★ 全新设备上第一次保存配置，不许顶着默认配置的版本号写进去。

    洞长这样：`active_rating_config()` 是 `None` 时，`config_version()`
    退回 `RatingConfig().version`（`prd-v1.0-default`）—— 于是**还没保存过
    配置**的那些日子里算出的评级、代录的申诉，记的都是这个版本号。
    第一次保存若顶着同一个名字落库，那些历史记录之后就会解析到
    **这份新配置**上：老师打开一条申诉，「学生提出异议那一刻是这么算的」
    显示的却是他后来才调的那套权重。

    `导入一个班 → 看评级 → 代录申诉 → 过几天回来调权重`，在全新设备上
    就是这个顺序，而全新设备**正是表空着**的那个状态。
    所以第一次保存之前，先把默认那份补成一版。
    """
    assert store.active_rating_config() is None, "这个夹具本该是一台全新设备"
    assert store.list_rating_configs() == []

    changed = _config(weights=RatingWeights(
        academic=0.4, position=0.3, activity=0.2, award=0.1))
    saved = store.save_rating_config(changed)

    assert saved.version != RatingConfig().version, (
        "第一次保存占了默认配置的版本号——此前算出的评级与申诉都会解析到它"
    )
    # ★ 而那个版本号仍然解析得到**当时真正生效的那一份**
    was = store.get_rating_config_version(RatingConfig().version)
    assert was is not None, "默认配置那一版没补上，历史版本号解析不到任何东西"
    assert was.weights == RatingConfig().weights
    assert was.weights != changed.weights, "补记的那版得是默认的，不是刚保存的"


def test_the_old_version_payload_is_byte_identical(store: Store) -> None:
    """★★ 强一档的断言：旧行的 `payload` **字节不变**。

    只比字段的话，一次「重新序列化」就能悄悄改掉键的顺序或默认值的写法，
    而那些差异在将来某次 `model_validate` 上会变成不一样的结果。
    """
    store.save_rating_config(_config())
    before = _raw(store, "SELECT payload FROM rating_configs"
                         " WHERE version='prd-v1.0-default#2'")[0]["payload"]

    store.save_rating_config(_config(verified_only=True))
    store.save_rating_config(_config(activity_cap=60.0))
    after = _raw(store, "SELECT payload FROM rating_configs"
                        " WHERE version='prd-v1.0-default#2'")[0]["payload"]

    assert after == before


def test_saving_the_same_config_twice_still_makes_two_versions(store: Store) -> None:
    """「保存两次、一字不改」也要留下两版——不许把第一版悄悄换掉。

    三行而不是两行：除了这两次保存，开头还有补记的默认那一版。
    """
    store.save_rating_config(_config())
    second = store.save_rating_config(_config())
    assert second.version == "prd-v1.0-default#3"
    assert len(store.list_rating_configs()) == 3


def test_an_unknown_version_returns_none(store: Store) -> None:
    store.save_rating_config(_config())
    assert store.get_rating_config_version("从来没有过") is None


# --------------------------------------------------------------------------
# ── 名册查询 ──────────────────────────────────────────────────────
# --------------------------------------------------------------------------


def test_students_filter_and_search(store: Store) -> None:
    _student(store, "2023001", "张三")
    _student(store, "2023002", "李四")
    store.upsert_student(StudentProfile(student_id="2022001", name="王五",
                                        class_name="计科2201"))

    assert [s.student_id for s in store.list_students()] == [
        "2022001", "2023001", "2023002"
    ]
    assert [s.student_id for s in store.list_students(class_name="计科2301")] == [
        "2023001", "2023002"
    ]
    assert [s.student_id for s in store.list_students(query="李")] == ["2023002"]
    assert [s.student_id for s in store.list_students(query="20220")] == ["2022001"]
    assert store.list_classes() == ["计科2201", "计科2301"]


def test_like_wildcards_in_the_search_box_are_escaped(store: Store) -> None:
    """★ 不转义的话老师搜「张_」会命中「张三」——搜索框里的小意外，
    但会让「为什么搜出来是他」说不清。"""
    _student(store, "2023001", "张三")
    _student(store, "2023002", "张_")
    assert [s.name for s in store.list_students(query="张_")] == ["张_"]
    assert [s.name for s in store.list_students(query="%")] == []


def test_upsert_keeps_created_at(store: Store) -> None:
    """改个班级不该把「这个学生什么时候进的名册」抹掉。"""
    _student(store)
    store.upsert_student(StudentProfile(student_id="2023001", name="张三",
                                        class_name="计科2302"))
    raw = _raw(store, "SELECT created_at, updated_at, class_name FROM students")[0]
    assert raw["class_name"] == "计科2302"
    assert raw["created_at"] <= raw["updated_at"]


def test_import_counts_matches_what_the_rows_say(store: Store) -> None:
    """`confirm_import` 里的 `counts` 与行本身必须对得上——
    它是 409 提示里那个数字，报错数字就没人再信这个提示了。"""
    store.create_import_batch(_batch(), stored_path="imports/I1.xlsx")
    rows = [
        _row("a", 2, MatchState.MATCHED, Resolution.ACCEPT),
        _row("b", 3, MatchState.MATCHED, Resolution.ACCEPT),
        _row("c", 4, MatchState.NAME_MISMATCH, Resolution.PENDING),
        _row("d", 5, MatchState.UNMATCHED, Resolution.PENDING),
        _row("e", 6, MatchState.DUPLICATE, Resolution.IGNORE),
    ]
    store.replace_import_rows("I1", rows)
    assert ImportCounts.from_rows(store.import_rows("I1")) == ImportCounts.from_rows(rows)


# --------------------------------------------------------------------------
# ★★ 冷启动的迁移竞态：同一个库上坐着好几个 `Store` 实例
# --------------------------------------------------------------------------


def test_two_stores_migrating_the_same_fresh_db_do_not_race(tmp_path) -> None:
    """★★ 同一路径上的两个 `Store` 同时冷启动，**谁都不许抛异常**。

    ## 这条测试的来历

    Web 进程里同一个库文件上坐着**三个** `Store`：kb / lesson / rating，
    外加知识库那个后台 worker 线程。每个实例有**自己的** `_initialized`
    标志，所以「我已经建过表了」在实例之间不共享——库还是空的时候两个
    线程会同时跑 `_migrate()`：先到的把 `lessons` 建好，后到的
    `ALTER TABLE ... ADD COLUMN source_topic` 就撞上
    `duplicate column name: source_topic`（实测有时先撞上 `database is locked`
    ——两个都是同一个竞态，看谁先摸到那把文件锁）。

    症状极有欺骗性：**只在全新库的第一次启动出现**，随手重试一次就好了
    （那时 `user_version` 已经是 4，`_migrate()` 直接早退），所以看起来像
    「偶尔有个请求 500」而不是一个必然的竞态。

    它此前一直潜伏着（kb + lesson + worker 就够触发），测试里从没撞上
    是因为**测试注入的都是假服务**，`lifespan` 根本不构造真的 `Store`；
    直到评级这个第三位参与者进来，才在 `TestClient` 下稳定复现。

    ⚠️ 现在靠 `edge/store.py::_migration_lock()` 串行化（按**库文件路径**取锁）。
      ★ 但光有锁还不够——这条测试还要能抓住「有人把锁去掉」：
        去掉锁之后几个线程会同时读到 `user_version=0`，必然有一个炸。
        所以这里**必须真的是多个线程同时起跑**，写成"先后各跑一次"是测不出来的。

    ★★ `Barrier` 是这条测试的关键，不是装饰。只 `start()` 的话线程是**先后**
    被调度起来的，而 `_migrate()` 只要几毫秒——实测把锁去掉之后它**照样能过**，
    是一个只会骗人的假守卫。加了栅栏，所有线程在同一个瞬间冲进
    `_ensure_initialized()`，竞态才是必然的。
    """
    import threading

    db_dir = tmp_path / "shared"
    stores = [Store(db_dir) for _ in range(4)]
    errors: list[BaseException] = []
    start = threading.Barrier(len(stores))

    def touch(s: Store) -> None:
        try:
            # ⚠️ 栅栏在 `try` **外面**等在语义上更对，但放在里面才能让
            #    "等不齐"这种情况也被收进 `errors` 而不是抛到线程外去。
            start.wait()
            # 用 `read()` 而不是直接摸 `conn`：走的是**真实调用路径**
            # （接口层第一件事就是 `is_available()` → `read()`）。
            with s.read() as conn:
                conn.execute("SELECT 1").fetchone()
        except BaseException as exc:  # noqa: BLE001 - 收集起来给断言看
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=touch, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"迁移竞态：{[f'{type(e).__name__}: {e}' for e in errors]}"
    # ★ 库真的建好了，不是"谁都没建、大家安静地失败"
    with stores[0].read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
