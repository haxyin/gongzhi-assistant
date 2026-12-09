"""`edge/store.py` 的教案部分：v1→v2 迁移、两版留痕、任务队列。

同 `test_kb_store.py`：**纯 sqlite3，不需要 numpy、不碰模型**。

这里盯的都是"错了不报错"的事：
- 迁移漏了 → 盒子上老库升上来，课程全没了，而**本机新库测不出来**
- `_bump()` 被顺手带进来 → 老师每改一次教案就重建一次 205MB 矩阵
- 两版留痕搞混 → 「人工修改率」这个验收指标永久失真
- 任务顺序 / 守卫写错 → 第 5 周看不到第 4 周讲了什么，"16 周不重复"当场失效

跑法：.venv/Scripts/python.exe -m pytest tests/test_lesson_store.py -q
"""

from __future__ import annotations

import sqlite3

import pytest

from contracts import (
    AssessmentItem,
    CoursePlan,
    CourseRef,
    CoverageState,
    LearningOutcome,
    LessonPlan,
    LessonRecord,
    CloudCallError,
    QACitation,
    Term,
    VerbLevel,
)
from contracts.common import JobState
from edge.audit import (
    GAP_ASSESSMENT_ORPHAN,
    GAP_OUTCOME_NOT_ASSESSED,
    GAP_OUTCOME_NOT_MEASURABLE,
    audit_alignment,
)
from edge.store import (
    LESSON_PAYLOAD_VERSION,
    SCHEMA_VERSION,
    PlanEditConflict,
    Store,
)


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


# ★★ **v1 的 DDL 是冻结在这里的字面量，不许 import `_SCHEMA_V1`。**
#
#  import 的话，迁移测试会变成**空洞的通过**：哪天有人往 `_SCHEMA_V1` 里
#  加了 `lessons` 表，夹具就会跟着一起加，于是"迁移建出了 lessons 表"
#  这条断言**永远成立**——哪怕 `_SCHEMA_V2` 里根本没有这张表。
#  冻结字面量的意思是：它代表**盒子上那个已经在跑的库**，不该随代码漂移。
#
#  下面 `test_frozen_v1_fixture_is_really_v1` 是它的守卫。
_FROZEN_V1_DDL = """
CREATE TABLE IF NOT EXISTS courses (
    course_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    code        TEXT,
    term_year   INTEGER NOT NULL DEFAULT 0,
    term_half   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id      TEXT PRIMARY KEY,
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    kind        TEXT NOT NULL,
    filename    TEXT NOT NULL,
    uri         TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT NOT NULL,
    state       TEXT NOT NULL,
    progress    REAL NOT NULL DEFAULT 0,
    error       TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0,
    mime        TEXT,
    note        TEXT,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_state  ON documents(state, uploaded_at);
CREATE INDEX IF NOT EXISTS idx_documents_course ON documents(course_id);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id  TEXT PRIMARY KEY,
    doc_id    TEXT NOT NULL REFERENCES documents(doc_id),
    course_id TEXT NOT NULL,
    ordinal   INTEGER NOT NULL,
    text      TEXT NOT NULL,
    locator   TEXT NOT NULL,
    page      INTEGER,
    char_len  INTEGER NOT NULL DEFAULT 0,
    chapter   TEXT,
    term      TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_course ON chunks(course_id, doc_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_chunks_doc    ON chunks(doc_id, ordinal);

CREATE TABLE IF NOT EXISTS embeddings (
    chunk_id TEXT PRIMARY KEY REFERENCES chunks(chunk_id),
    dim      INTEGER NOT NULL,
    vec      BLOB NOT NULL
);
"""

_V2_TABLES = ("course_plans", "lessons", "lesson_jobs")

# ★★ **v2 的 DDL 同样是冻结字面量**，理由见上面那段。
#
#  它 = v1 的库 + `_SCHEMA_V2` 的三张表（逐字抄自当时的 `_SCHEMA_V2`）。
#  它代表**盒子上现在正在跑的那个库**：v1 表 + 三张教案表，而
#  `lessons` 上**没有** `source_topic`。v3 就是把这一列加上去。
#
#  ⚠️ 抄的时候**不要**顺手把 `source_topic` 带上——那就是这条纪律要防的：
#     带上之后「v3 迁移加出了这一列」就永远成立，而 `_SCHEMA_V3` 里
#     就算什么都没写也没人会发现。守卫在 `test_frozen_v2_fixture_is_really_v2`。
_FROZEN_V2_DDL = _FROZEN_V1_DDL + """
CREATE TABLE IF NOT EXISTS course_plans (
    plan_id         TEXT PRIMARY KEY,
    course_id       TEXT NOT NULL,
    total_weeks     INTEGER NOT NULL DEFAULT 16,
    payload_version INTEGER NOT NULL,
    generated_json  TEXT NOT NULL,
    edited_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_course_plans_course ON course_plans(course_id, created_at);

CREATE TABLE IF NOT EXISTS lessons (
    lesson_id       TEXT PRIMARY KEY,
    course_id       TEXT NOT NULL,
    plan_id         TEXT,
    week            INTEGER NOT NULL,
    payload_version INTEGER NOT NULL,
    generated_json  TEXT NOT NULL,
    edited_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (course_id, week)
);
CREATE INDEX IF NOT EXISTS idx_lessons_course ON lessons(course_id, week);

CREATE TABLE IF NOT EXISTS lesson_jobs (
    job_id      TEXT PRIMARY KEY,
    course_id   TEXT NOT NULL,
    plan_id     TEXT,
    week        INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    redaction_json TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lesson_jobs_state ON lesson_jobs(state, week);

CREATE UNIQUE INDEX IF NOT EXISTS uq_lesson_jobs_inflight
    ON lesson_jobs(course_id, week, kind)
    WHERE state IN ('pending', 'running');
"""

# v3 加的那一列。守卫测试用它做"夹具里不许有"的断言。
_V3_COLUMN = "source_topic"


def _make_v2_db(data_dir, *, course_name: str = "编译原理") -> str:
    """造一个**真正的 v2 库**：冻结 DDL + `user_version=2` + 一行老教案。

    ★ 那一行老教案是这次迁移**唯一的风险点**：v3 是 `ALTER TABLE`，
    而 `ADD COLUMN` 在 SQLite 上不重写表——所以"老教案还在、且
    `source_topic` 是 NULL"必须被真的验一遍，不能靠推理。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "kb.sqlite3"
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.executescript(_FROZEN_V2_DDL)
        conn.execute("PRAGMA user_version = 2")
        conn.execute(
            "INSERT INTO courses (course_id, name, code, term_year, term_half,"
            " created_at) VALUES (?,?,?,?,?,?)",
            ("C-1", course_name, "CS101", 2026, 1, "2026-09-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO course_plans (plan_id, course_id, total_weeks,"
            " payload_version, generated_json, edited_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,NULL,?,?)",
            ("C-1:plan", "C-1", 16, LESSON_PAYLOAD_VERSION,
             _course_plan("C-1").model_dump_json(),
             "2026-09-03T00:00:00+00:00", "2026-09-03T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO lessons (lesson_id, course_id, plan_id, week,"
            " payload_version, generated_json, edited_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,NULL,?,?)",
            ("C-1:W1", "C-1", "C-1:plan", 1, LESSON_PAYLOAD_VERSION,
             _plan("C-1", 1, ["记号", "正规式"]).model_dump_json(),
             "2026-09-04T00:00:00+00:00", "2026-09-04T00:00:00+00:00"),
        )
    finally:
        conn.close()
    return "C-1"


def _make_v1_db(data_dir, *, course_name: str = "编译原理") -> str:
    """造一个**真正的 v1 库**：冻结 DDL + `user_version=1` + 一行老数据。

    老数据是必须的——只验"表建出来了"证明不了迁移**没把老数据弄丢**，
    而丢数据恰恰是唯一不可挽回的失败。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "kb.sqlite3"
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.executescript(_FROZEN_V1_DDL)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO courses (course_id, name, code, term_year, term_half,"
            " created_at) VALUES (?,?,?,?,?,?)",
            ("C-1", course_name, "CS101", 2026, 1, "2026-09-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO documents (doc_id, course_id, kind, filename, uri,"
            " size_bytes, uploaded_at, state, progress, chunk_count, attempts,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("D-1", "C-1", "textbook", "编译原理.pdf", "files/D-1.pdf",
             1234, "2026-09-02T00:00:00+00:00", "ready", 1.0, 7, 1,
             "2026-09-02T00:00:00+00:00"),
        )
    finally:
        conn.close()
    return "C-1"


def _cite(n: int = 1) -> QACitation:
    return QACitation(
        source_doc_id=f"D-{n}", source_title=f"编译原理课件{n}",
        locator=f"第 {n} 页", snippet="词法分析把字符流转换成记号流。",
    )


def _plan(cid: str, week: int = 1, points: list[str] | None = None, **over) -> LessonPlan:
    """★ 身份必须用**真实的** `course_id`——`upsert_course` 生成的是 uuid，
    写死 "C-1" 的话 `save_lesson` 会存到真实 id 上，而测试里的原始 SQL
    按 "C-1" 去改**一行都改不到**，于是"坏行"根本没坏，测试空洞地通过。"""
    base = dict(
        lesson_id=f"{cid}:W{week}", course_id=cid, week=week,
        title=f"第 {week} 周",
        knowledge_points=points if points is not None else ["记号", "正规式"],
        citations=[_cite()],
    )
    base.update(over)
    return LessonPlan(**base)


def _course_plan(cid: str, name: str = "编译原理") -> CoursePlan:
    return CoursePlan(
        plan_id=f"{cid}:plan",
        course=CourseRef(course_id=cid, name=name, term=Term(year=2026, half=1)),
        schedule={1: "引论", 2: "词法分析"},
    )


def _course(store: Store, name: str = "编译原理") -> str:
    return store.upsert_course(name).course_id


# ── 夹具自身的守卫 ────────────────────────────────────────────────

def test_frozen_v1_fixture_is_really_v1() -> None:
    """★ 夹具必须**真的**是 v1——否则迁移测试会空洞地通过。

    若哪天有人把 `lessons` 之类的 v2 表抄进这份字面量，
    下面的"迁移建出了 lessons 表"就永远成立，
    而 `_SCHEMA_V2` 里就算把 `lessons` 删掉也没人会发现。
    """
    lowered = _FROZEN_V1_DDL.lower()
    for table in _V2_TABLES:
        assert f"create table if not exists {table}" not in lowered, (
            f"夹具里混进了 v2 的表 `{table}`——迁移测试会变成空洞的通过"
        )
    # 反过来也要成立：v1 的表一张都不能少
    for table in ("courses", "documents", "chunks", "embeddings"):
        assert f"create table if not exists {table}" in lowered


def test_frozen_v2_fixture_is_really_v2() -> None:
    """★ v2 夹具必须**真的**是 v2——即：还没有 `source_topic`。

    这正是 v3 要加的那一列。夹具里混进它的话，
    `test_v2_database_migrates_to_v3` 里那句"迁移加出了 source_topic"
    就**永远成立**，而 `_SCHEMA_V3` 里就算什么都不写也没人会发现。
    """
    lowered = _FROZEN_V2_DDL.lower()
    assert _V3_COLUMN not in lowered, (
        f"v2 夹具里混进了 v3 的列 `{_V3_COLUMN}`——迁移测试会变成空洞的通过"
    )
    # 反面也要成立：v2 的三张表一张都不能少
    for table in _V2_TABLES:
        assert f"create table if not exists {table}" in lowered


# ── 迁移 ──────────────────────────────────────────────────────────

def test_v1_database_migrates_to_the_current_version(tmp_path) -> None:
    """★★ v1 库一路升到当前版本：版本号推进、新表建出、**老数据一条不少**。

    ⚠️ 名字里不写具体版本号：`SCHEMA_VERSION` 每加一版这个名字就过期一次，
    而过期的名字会让人以为它测的是某一条特定的迁移路径。
    逐版本的路径由 `test_v2_database_migrates_to_v3` 那种测试盯。
    """
    _make_v1_db(tmp_path)
    store = Store(tmp_path)
    try:
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        for table in _V2_TABLES:
            assert store._table_exists(table), f"迁移没建出 `{table}`"
        assert _columns(store, "lessons") >= {_V3_COLUMN}

        # ★ 老数据必须还在。丢数据是唯一不可挽回的失败——
        #   盒子上跑着的是老师的真资料，迁移把它清空就是事故。
        courses = store.list_courses()
        assert [c.course_id for c in courses] == ["C-1"]
        assert courses[0].name == "编译原理"
        docs = store.list_documents("C-1")
        assert [d.doc.doc_id for d in docs] == ["D-1"]
        assert docs[0].chunk_count == 7
    finally:
        store.close()


def test_v2_database_migrates_to_v3(tmp_path) -> None:
    """★★ v2 → v3：加上 `lessons.source_topic`，**老教案一条不少**。

    这是全项目第一处 `ALTER TABLE`，也是这一版里**唯一不可挽回**的一步：
    盒子上有 23 份真教案（老师的云端调用换来的）。`ADD COLUMN` 在 SQLite 上
    是元数据操作、不重写表——所以老行必须原样可读，且新列是 `NULL`
    （NULL 的语义是"**不知道**这一周是按哪个主题生成的"，不是"没主题"）。
    """
    _make_v2_db(tmp_path)
    store = Store(tmp_path)
    try:
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert _V3_COLUMN in _columns(store, "lessons")

        # ★ 老教案必须还能读出来，而且内容是**原来那一份**
        records = store.lesson_records("C-1")
        assert [r.week for r in records] == [1]
        assert records[0].generated.knowledge_points == ["记号", "正规式"]
        assert records[0].source_topic is None, (
            "老行的 source_topic 必须是 NULL（= 不知道），"
            "填任何值都会被当成'知道这一周是按什么主题生成的'"
        )

        # 规划也要还在
        plan = store.get_course_plan("C-1")
        assert plan is not None and plan.schedule == {1: "引论", 2: "词法分析"}
    finally:
        store.close()


def test_migration_is_rerunnable(tmp_path) -> None:
    """迁移要能反复跑（进程重启、`_ensure_initialized` 重入都不会炸）。

    ⚠️ v3 是 `ALTER TABLE`，而 SQLite **没有** `ADD COLUMN IF NOT EXISTS`——
    所以"重跑"这件事在这一版上**不再是免费的**：靠的是
    `_SCHEMA_V3` 里的 `BEGIN;`/`COMMIT;` + `user_version` 只在成功后推进。
    这里从 v2 起跑，把这条路径真的走三遍。
    """
    for maker in (_make_v1_db, _make_v2_db):
        # ★ 每种起点各给一个干净目录：同一个目录跑两遍的话第二遍
        #   拿到的是**已经迁过的库**，`user_version` 早就到顶了，
        #   那条路径一次都没被真的走过。
        d = tmp_path / maker.__name__
        maker(d)
        for _ in range(3):
            store = Store(d)
            try:
                assert store.conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0] == SCHEMA_VERSION
                assert store.list_courses()[0].name == "编译原理"
            finally:
                store.close()


def test_v3_script_is_transactional() -> None:
    """★ `_SCHEMA_V3` 必须把 `BEGIN;`/`COMMIT;` 写在**脚本字符串内部**。

    这是 `_migrate()` docstring 点名的做法，也是 v3 唯一的幂等来源：

    - `executescript()` 会在执行前**隐式 COMMIT** 掉外层事务，所以
      在 Python 那边 `with conn:` 包一下是**没有用**的
    - `ALTER TABLE ... ADD COLUMN` 没有 `IF NOT EXISTS`，裸跑一次之后
      再跑就会 `duplicate column name` 而**卡在启动失败**——
      而库里其实已经有那一列了，是最难查的一种

    所以这条测试钉的是"语句被事务包住了"，不是"语句写得对"。
    """
    from edge.store import _SCHEMA_V3

    head = _SCHEMA_V3.strip().split(";")[0].strip().upper()
    assert head == "BEGIN", f"v3 脚本没有以 BEGIN 开头，而是 {head!r}"
    assert "COMMIT" in _SCHEMA_V3.upper(), "v3 脚本没有 COMMIT——事务会一直挂着"
    assert _V3_COLUMN in _SCHEMA_V3, "v3 脚本里没有那一列？"
    # 事务必须**包住** ALTER：BEGIN 在前、COMMIT 在后
    body = _SCHEMA_V3.upper()
    assert body.index("BEGIN") < body.index("ALTER TABLE") < body.index("COMMIT")


def _columns(store: Store, table: str) -> set[str]:
    """表上现有的列名。用来验迁移到底加没加出那一列。"""
    rows = store.conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r[1] for r in rows}


def test_v2_only_contains_idempotent_statements() -> None:
    """★ v2 脚本**只许**有 `CREATE ... IF NOT EXISTS` 与 `CREATE INDEX`。

    `_migrate()` 的 docstring 写明「重跑幂等」这个保证**只在这种语句下成立**。
    将来要加 `ALTER TABLE`（SQLite 没有 `ADD COLUMN IF NOT EXISTS`）时，
    必须把 `BEGIN;`/`COMMIT;` 写进脚本**字符串内部**——否则
    `executescript()` 的隐式提交会让这里静默变成非幂等，
    而症状是"升级过一次的库第二次启动就报错"。
    """
    from edge.store import _SCHEMA_V2

    # ★ 先剥掉 `--` 注释行再判——注释是**说明**，不是语句。
    #   不剥的话，一段解释性注释会让这条测试永远红，然后被人删掉。
    code = "\n".join(
        line for line in _SCHEMA_V2.splitlines()
        if not line.strip().startswith("--")
    )
    statements = [s.strip() for s in code.split(";") if s.strip()]
    assert statements, "v2 脚本是空的？"
    for stmt in statements:
        head = " ".join(stmt.split()).upper()
        assert head.startswith("CREATE TABLE IF NOT EXISTS") or \
               head.startswith("CREATE INDEX IF NOT EXISTS") or \
               head.startswith("CREATE UNIQUE INDEX IF NOT EXISTS"), (
            f"v2 里有非幂等语句：{head[:70]}…——见 _migrate() 的警告"
        )


# ── 版本号：教案写入**绝不能** bump ───────────────────────────────

def test_lesson_writes_do_not_bump_version(store: Store) -> None:
    """★★ 教案的每一次改动都**不许**让索引缓存失效。

    `version` 是**向量索引缓存**的失效依据。教案的增删改完全不影响那份
    205MB 的矩阵——老师改一次教案就重建一次，是不可接受的代价。

    这条是 `test_claim_and_reconcile_do_not_bump_version` 的直接类比。
    """
    cid = _course(store)
    before = store.version

    store.save_course_plan(cid, _course_plan(cid))
    store.save_lesson(cid, 1, _plan(cid, 1))
    store.edit_lesson(cid, 1, _plan(cid, 1, title="老师改过的"))
    store.enqueue_lesson_jobs(cid, [2, 3])
    job = store.claim_next_lesson_job()
    store.finish_lesson_job(job.job_id, _plan(cid, 2))
    store.fail_lesson_job("不存在的 job", "随便什么错")
    store.reconcile_lesson_jobs()
    store.delete_lesson(cid, 1)

    assert store.version == before


def test_delete_lesson_does_not_bump_version(store: Store) -> None:
    """★ 单独钉一条 `delete_lesson`。

    风险是**反的**：写这个方法时最像的模板是 `delete_document`，
    而那里 `_bump()` 是**必须的**（不 bump 检索会一直吐出已删的块）。
    照抄过来就把 `_bump()` 一起拖进来了——症状是"改教案偶尔卡一下"，
    没有任何报错。
    """
    cid = _course(store)
    store.save_lesson(cid, 1, _plan(cid, 1))
    before = store.version
    assert store.delete_lesson(cid, 1) is True
    assert store.version == before


# ── 删整门课规划 ──────────────────────────────────────────────────

def test_delete_course_plan_takes_lessons_and_jobs_with_it(store: Store) -> None:
    """★ 删规划 = 这门课的授课计划工作**全部作废**，三张表一起清。

    ⚠️ 教案**必须**跟着走。`outcome_id` 是按位置分配的，规划一重生成就重排；
    旧教案留着的话，折算出的 `covered_outcome_ids` 会指向新规划里
    不存在的编号，然后被渲染进逐周提示词的「已覆盖，禁止重复」清单——
    **不报错**，只是每周都在给模型喂一段假信息。
    """
    cid = _course(store)
    store.save_course_plan(cid, _course_plan(cid))
    store.save_lesson(cid, 1, _plan(cid, 1))
    store.save_lesson(cid, 2, _plan(cid, 2))
    store.enqueue_lesson_jobs(cid, [3, 4])

    deleted, gone_lessons, gone_jobs = store.delete_course_plan(cid)

    assert (deleted, gone_lessons, gone_jobs) == (True, 2, 2)
    assert store.get_course_plan(cid) is None
    assert store.get_lesson_record(cid, 1) is None
    assert store.get_lesson_record(cid, 2) is None
    # ⚠️ 任务记录也要走：留着的话老师刚清空一门课，
    #    周次表上却还挂着一排属于**已经不存在的教案**的状态标签。
    assert store.list_lesson_jobs(cid) == []


def test_delete_course_plan_reports_zero_when_there_was_no_plan(
    store: Store,
) -> None:
    """**没有规划时返回 `(False, ...)`**，而不是抛异常、也不是谎报删掉了。

    路由层靠这个 `False` 回 404。要是这里 `return True` 无脑写死，
    「删一个不存在的规划」会回 200 + 「已删除」，而屏幕上什么都没变。
    """
    cid = _course(store)
    assert store.delete_course_plan(cid) == (False, 0, 0)


def test_delete_course_plan_does_not_touch_another_course(store: Store) -> None:
    """★ 三句 `DELETE` 都必须带 `WHERE course_id = ?`。

    漏掉一句就是把**全校的**教案删了——而 `write()` 事务会老老实实提交它，
    没有任何地方报错。两条课程同时存在是常态，不是边界情况。
    """
    cid = _course(store)
    other = _course(store, "数据结构")
    store.save_course_plan(cid, _course_plan(cid))
    store.save_course_plan(other, _course_plan(other, "数据结构"))
    store.save_lesson(other, 1, _plan(other, 1))
    store.enqueue_lesson_jobs(other, [2])

    assert store.delete_course_plan(cid) == (True, 0, 0)

    assert store.get_course_plan(other) is not None
    assert store.get_lesson_record(other, 1) is not None
    assert len(store.list_lesson_jobs(other)) == 1


def test_delete_course_plan_does_not_bump_version(store: Store) -> None:
    """★ 同 `delete_lesson`：**绝不能有 `_bump()`**。

    风险同样是**反的**——写这段时最像的模板是 `delete_document`，
    而那里 `_bump()` 是必须的（不 bump 检索会一直吐出已删的块）。
    照抄过来就白等一次 205MB 的矩阵重建，而且症状只是「偶尔卡一下」。
    """
    cid = _course(store)
    store.save_course_plan(cid, _course_plan(cid))
    store.save_lesson(cid, 1, _plan(cid, 1))
    before = store.version

    store.delete_course_plan(cid)

    assert store.version == before


# ── 教案：两版留痕 ────────────────────────────────────────────────

def test_save_and_get_lesson_roundtrip(store: Store) -> None:
    cid = _course(store)
    plan = _plan(cid, 3, ["语义分析"])
    store.save_lesson(cid, 3, plan)

    record = store.get_lesson_record(cid, 3)
    assert isinstance(record, LessonRecord)
    assert record.week == 3
    assert record.edited is None            # 老师还没看过
    assert record.effective.knowledge_points == ["语义分析"]
    assert record.generated.citations[0].source_doc_id == "D-1"


def test_lesson_id_is_deterministic_and_regenerating_updates_in_place(
    store: Store,
) -> None:
    """★ 重生成同一周是**幂等**的：id 不变、不产生第二条行。

    随机 id 的话，重生成一次就多一条孤儿，而且 `UNIQUE(course_id, week)`
    会直接报错——老师会看到"生成失败"，其实只是他点了第二次。
    """
    cid = _course(store)
    store.save_lesson(cid, 3, _plan(cid, 3, ["旧知识点"]))
    store.save_lesson(cid, 3, _plan(cid, 3, ["新知识点"]))

    records = store.lesson_records(cid)
    assert len(records) == 1
    assert records[0].generated.knowledge_points == ["新知识点"]


def test_regenerating_clears_the_old_edit(store: Store) -> None:
    """★ 重生成会把 `edited_json` 清掉——**这是故意的**。

    新生成的内容和上一版完全不同，旧的编辑挂在上面只会把修改率算错。
    清成 NULL 的正确含义回到"老师还没看过**这一版**"。
    """
    cid = _course(store)
    store.save_lesson(cid, 1, _plan(cid, 1, ["A"]))
    store.edit_lesson(cid, 1, _plan(cid, 1, ["A", "老师加的"]))
    assert store.get_lesson_record(cid, 1).edited is not None

    store.save_lesson(cid, 1, _plan(cid, 1, ["B"]))
    record = store.get_lesson_record(cid, 1)
    assert record.edited is None, "重生成后旧编辑必须清掉"
    assert record.generated.knowledge_points == ["B"]


# ── `source_topic`：判断"这一周过没过期"的唯一依据 ────────────────

def test_save_lesson_records_the_topic_it_was_generated_from(store: Store) -> None:
    """生成时把"当时的主题"记下来——事后判过期靠它，**不靠猜**。"""
    cid = _course(store)
    store.save_lesson(cid, 3, _plan(cid, 3), source_topic="词法分析")
    assert store.get_lesson_record(cid, 3).source_topic == "词法分析"


def test_lesson_without_a_recorded_topic_reads_back_as_none(store: Store) -> None:
    """★ `None` = **不知道**（v3 之前生成的老教案），不等于"没有主题"。

    这条必须成立：盒子上有 23 份 v3 之前生成的真教案，把它们的
    `source_topic` 读成 `""` 或某个默认值，都会让前端**以为知道**。
    """
    cid = _course(store)
    store.save_lesson(cid, 3, _plan(cid, 3))
    assert store.get_lesson_record(cid, 3).source_topic is None


def test_edit_lesson_does_not_touch_source_topic(store: Store) -> None:
    """★★ 老师改**内容**不改主题，`edited_json` 那条 `UPDATE` 不许带上它。

    带上就只剩两种写法，两种都错：`source_topic = ?` 传 `None` 会把记录抹掉
    （症状："改过内容的周突然全都判不出过没过期"），
    传教案里的值又无从取值。所以是**不写这一列**。
    """
    cid = _course(store)
    store.save_lesson(cid, 2, _plan(cid, 2), source_topic="引论")
    assert store.edit_lesson(cid, 2, _plan(cid, 2, ["老师改的知识点"])) is True

    record = store.get_lesson_record(cid, 2)
    assert record.edited is not None, "编辑本身要生效，不然这条测试是空的"
    assert record.source_topic == "引论", "编辑把生成时的主题记录抹了"


def test_regenerating_replaces_the_source_topic(store: Store) -> None:
    """重生成之后，主题记录跟着变成**这一次**用的主题。"""
    cid = _course(store)
    store.save_lesson(cid, 2, _plan(cid, 2), source_topic="引论")
    store.save_lesson(cid, 2, _plan(cid, 2), source_topic="词法分析")
    assert store.get_lesson_record(cid, 2).source_topic == "词法分析"


def test_regenerating_without_a_topic_clears_the_old_one(store: Store) -> None:
    """★ 参数缺省时必须**写进 `NULL`**，不能保留旧值。

    保留的话，那一周会继续按一个早就没用的主题去判过期——
    而且**判得头头是道**，因为比较的是两个都有值的字符串。
    用 `ON CONFLICT ... source_topic=excluded.source_topic`（而不是
    `COALESCE(excluded.source_topic, lessons.source_topic)`）就是为了这个。
    """
    cid = _course(store)
    store.save_lesson(cid, 2, _plan(cid, 2), source_topic="引论")
    store.save_lesson(cid, 2, _plan(cid, 2))
    assert store.get_lesson_record(cid, 2).source_topic is None


def test_finish_lesson_job_writes_the_source_topic(store: Store) -> None:
    """走**任务**这条路也要落到同一列上——worker 手上就有主题，不该丢。"""
    cid = _course(store)
    (job_id,) = store.enqueue_lesson_jobs(cid, [4])
    assert store.claim_next_lesson_job() is not None
    store.finish_lesson_job(job_id, _plan(cid, 4), source_topic="语法分析")
    assert store.get_lesson_record(cid, 4).source_topic == "语法分析"


def test_edit_lesson_keeps_the_generated_version(store: Store) -> None:
    """★★ 编辑**只写 `edited_json`**，`generated_json` 一个字节都不许动。

    「教案人工修改率」是**生成的和改后的比出来的**。把生成版覆盖掉，
    这个 PRD 验收指标就**永久失真**——而且再也回不来了。
    """
    cid = _course(store)
    store.save_lesson(cid, 2, _plan(cid, 2, ["原始知识点"]))
    with store.read() as conn:
        raw_before = conn.execute(
            "SELECT generated_json FROM lessons WHERE lesson_id = ?",
            (store.lesson_id_for(cid, 2),)
        ).fetchone()["generated_json"]

    assert store.edit_lesson(cid, 2, _plan(cid, 2, ["老师改的知识点"])) is True

    with store.read() as conn:
        raw_after = conn.execute(
            "SELECT generated_json FROM lessons WHERE lesson_id = ?",
            (store.lesson_id_for(cid, 2),)
        ).fetchone()["generated_json"]
    assert raw_after == raw_before, "generated_json 被改动了——修改率指标就此失真"

    record = store.get_lesson_record(cid, 2)
    assert record.generated.knowledge_points == ["原始知识点"]
    assert record.edited.knowledge_points == ["老师改的知识点"]
    # ★ 生效版本取编辑版：老师删掉一个重点后，第 3 周不该再回避它
    assert record.effective.knowledge_points == ["老师改的知识点"]


def test_edit_missing_lesson_returns_false(store: Store) -> None:
    """没生成过就编辑 → 返回 `False`，不**默默插一行**。

    默默插入的话，`generated_json` 就没有来源，只能拿编辑版顶替——
    于是"这两版一样"（=一次通过）和"压根没生成过"混成一件事。
    """
    cid = _course(store)
    assert store.edit_lesson(cid, 9, _plan(cid, 9)) is False
    assert store.get_lesson_record(cid, 9) is None


def test_effective_lessons_and_delete(store: Store) -> None:
    cid = _course(store)
    for w in (1, 2, 3):
        store.save_lesson(cid, w, _plan(cid, w))
    assert [p.week for p in store.effective_lessons(cid)] == [1, 2, 3]

    assert store.delete_lesson(cid, 2) is True
    assert [p.week for p in store.effective_lessons(cid)] == [1, 3]
    assert store.delete_lesson(cid, 2) is False      # 再删一次是幂等的


def test_lesson_records_are_ordered_by_week(store: Store) -> None:
    cid = _course(store)
    for w in (5, 1, 3):
        store.save_lesson(cid, w, _plan(cid, w))
    assert [r.week for r in store.lesson_records(cid)] == [1, 3, 5]


def test_lesson_records_are_scoped_to_one_course(store: Store) -> None:
    a = _course(store, "编译原理")
    b = _course(store, "数据结构")
    store.save_lesson(a, 1, _plan(a, 1))
    store.save_lesson(b, 1, _plan(b, 1))
    assert len(store.lesson_records(a)) == 1
    assert len(store.lesson_records(b)) == 1


# ── 坏行：报出来，但不弄崩接口 ────────────────────────────────────

def _corrupt(store: Store, lesson_id: str, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    with store.write() as conn:
        conn.execute(
            f"UPDATE lessons SET {sets} WHERE lesson_id = ?",
            (*fields.values(), lesson_id),
        )


def test_broken_row_is_skipped_and_counted_not_raised(store: Store) -> None:
    """★★ 一行坏数据不该让**整个周次表**打不开。

    纪律同 `_state_of`：认不出来就退回某个值 / 跳过。
    但 `LessonPlan` **没有安全的兜底值**——伪造一个 `week=1` 的教案比少一条更糟，
    所以这里跳过 + **报出来**，让老师至少知道"第 2 周不见了"。
    """
    cid = _course(store)
    store.save_lesson(cid, 1, _plan(cid, 1))
    store.save_lesson(cid, 2, _plan(cid, 2))
    _corrupt(store, store.lesson_id_for(cid, 2), generated_json="{ 这不是 JSON")

    assert [r.week for r in store.lesson_records(cid)] == [1]     # 没抛异常
    problems = dict(store.unreadable_lesson_rows())
    assert store.lesson_id_for(cid, 2) in problems
    assert "解析失败" in problems[store.lesson_id_for(cid, 2)]


def test_older_payload_version_is_isolated_with_a_clear_reason(store: Store) -> None:
    """★ 老载荷版本要和"JSON 坏了"**分开报**。

    两者的处置完全不同：老版本也许补个默认值就能用（可救），
    JSON 坏了救不了。报成同一句话，排查就没有起点。
    """
    cid = _course(store)
    store.save_lesson(cid, 1, _plan(cid, 1))
    _corrupt(store, store.lesson_id_for(cid, 1), payload_version=LESSON_PAYLOAD_VERSION + 1)

    assert store.lesson_records(cid) == []
    why = dict(store.unreadable_lesson_rows())[store.lesson_id_for(cid, 1)]
    assert "载荷版本" in why and "降级" in why


def test_broken_edited_falls_back_to_generated(store: Store) -> None:
    """★ 老师的编辑坏了，**生成版仍然要能用**。

    把整行丢掉等于"老师的心血和模型产出一起没了"，
    而其中至少有一样是好的。
    """
    cid = _course(store)
    store.save_lesson(cid, 1, _plan(cid, 1, ["原始"]))
    store.edit_lesson(cid, 1, _plan(cid, 1, ["改过的"]))
    _corrupt(store, store.lesson_id_for(cid, 1), edited_json="{ 坏掉的 JSON")

    record = store.get_lesson_record(cid, 1)
    assert record is not None, "编辑版坏了不该把整条记录丢掉"
    assert record.edited is None
    assert record.generated.knowledge_points == ["原始"]
    assert record.effective.knowledge_points == ["原始"]      # 退回生成版


# ── 课程规划 ──────────────────────────────────────────────────────

def test_save_and_get_course_plan(store: Store) -> None:
    cid = _course(store)
    store.save_course_plan(cid, _course_plan(cid), total_weeks=16)

    plan = store.get_course_plan(cid)
    assert plan is not None
    assert plan.plan_id == store.plan_id_for(cid)
    assert plan.schedule[2] == "词法分析"
    # `total_weeks` 不在 `CoursePlan` 上（它是分页/循环的输入），从行里读
    assert store.get_course_plan_row(cid)["total_weeks"] == 16


def test_get_missing_course_plan_is_none(store: Store) -> None:
    assert store.get_course_plan(_course(store)) is None


def test_saving_course_plan_twice_replaces_it(store: Store) -> None:
    """一门课只有一份当前规划——第二次生成是**替换**，不是新增。"""
    cid = _course(store)
    store.save_course_plan(cid, _course_plan(cid), total_weeks=16)
    store.save_course_plan(cid, _course_plan(cid), total_weeks=8)
    assert store.get_course_plan_row(cid)["total_weeks"] == 8


# ── 老师改教学日历 ────────────────────────────────────────────────
#
# 这一节盯的都是**改了不报错但后果很重**的事：
# - 改小的周数没连教案一起删 → 越界知识点继续进「已覆盖，禁止重复」清单
# - `schedule` 写成整体替换 → 一个"改一周"的请求把其余 15 周抹掉
# - 顺手 `_bump()` → 老师改一次日历就重建一次 205MB 向量矩阵

def _plan_with_schedule(cid: str) -> CoursePlan:
    return _course_plan(cid).model_copy(update={
        "schedule": {1: "引论", 2: "词法分析", 3: "语法分析"},
    })


def _raw_plan(store: Store, cid: str) -> dict:
    """课程规划那一行的两个载荷列，**原样**取出来比。"""
    with store.read() as conn:
        row = conn.execute(
            "SELECT generated_json, edited_json, total_weeks FROM course_plans"
            " WHERE plan_id = ?", (store.plan_id_for(cid),)
        ).fetchone()
    return dict(row)


def test_update_course_plan_without_a_plan_returns_none(store: Store) -> None:
    """没有规划 → `None`（路由据此回 404），**不顺手建一份**。"""
    assert store.update_course_plan(_course(store), total_weeks=12) is None


def test_course_schedule_is_empty_without_a_plan(store: Store) -> None:
    assert store.course_schedule(_course(store)) == {}


def test_update_course_plan_merges_the_schedule_partially(store: Store) -> None:
    """★★ `schedule` 是**局部合并**，不是整体替换。

    整体替换的话，一个只带第 2 周的请求会把第 1、3 周的主题全部抹掉——
    而调用方以为自己在"改一周"。这种破坏**不报错**，老师下次看到周次表
    才发现好几周的主题没了。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)

    assert store.update_course_plan(cid, schedule={2: "词法分析器"}) is not None

    schedule = store.course_schedule(cid)
    assert schedule[1] == "引论", "只改了第 2 周，第 1 周不该被动"
    assert schedule[2] == "词法分析器"
    assert schedule[3] == "语法分析"


def test_update_course_plan_writes_edited_json_and_leaves_generated_json(
    store: Store,
) -> None:
    """★★ 老师的那一版进 `edited_json`，模型原来排的**一个字节都不动**。

    直接改 `generated_json` 的话，老师改错了**没有退路**——
    而"对照原始规划"正是这份两版留痕存在的理由。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
    before = _raw_plan(store, cid)
    assert before["edited_json"] is None, "前提：先生成的规划还没有编辑版"

    store.update_course_plan(cid, schedule={2: "词法分析器"}, total_weeks=12)

    after = _raw_plan(store, cid)
    assert after["generated_json"] == before["generated_json"], (
        "generated_json 被改动了——老师失去了对照原始规划的能力"
    )
    assert after["edited_json"] is not None
    assert after["total_weeks"] == 12


def test_update_course_plan_does_not_bump_version(store: Store) -> None:
    """★ **绝不能有 `_bump()`**（同 `delete_lesson` / `delete_course_plan`）。

    `version` 是向量索引缓存（205MB 矩阵）的失效依据，教案侧的增删改
    **完全不影响**它。顺手带进来就是"老师改一次教学日历重建一次矩阵"。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
    before = store.version
    store.update_course_plan(cid, schedule={1: "绪论"})
    assert store.version == before, "改教学日历把向量索引缓存踢掉了"


def test_update_course_plan_payload_carries_no_folded_lessons(store: Store) -> None:
    """★ 落库的规划里 `lessons` / `coverage` 必须是**空的**。

    它们由服务层在读取时折出来；把折算结果写回库里就是请回"第二个真相来源"
    （见 `contracts/lesson.py` 的 `CoverageState`）。传进来的 `plan`
    带不带都要清掉，所以造一个**带满**的进去。
    """
    cid = _course(store)
    fat = _plan_with_schedule(cid).model_copy(update={
        "lessons": [_plan(cid, 1)],
        "coverage": CoverageState(course_id=cid, covered_points={"记号"}),
    })
    store.save_course_plan(cid, fat, total_weeks=16)

    store.update_course_plan(cid, schedule={1: "绪论"})

    plan = store.get_course_plan(cid)
    assert plan.lessons == [], "折算结果被写回库了——第二真相来源"
    assert plan.coverage is None
    assert plan.schedule[1] == "绪论", "清空折算结果时别把日历一起清了"


def test_shrinking_weeks_refuses_before_deleting_anything(store: Store) -> None:
    """★★ 改小周数、越界有教案、没带 `drop_lessons` → **抛异常且一行都不删**。

    这是"先问再删"里的**问**。函数名说的是"拒绝"，但真正要钉的是
    **拒绝的那一刻库里还是原样**——先删后问的话，异常回滚不掉已经
    `COMMIT` 的部分，老师看到的是"报错了，但第 13–16 周已经没了"。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
    store.save_lesson(cid, 12, _plan(cid, 12))
    store.save_lesson(cid, 13, _plan(cid, 13))
    store.save_lesson(cid, 14, _plan(cid, 14))
    before = _raw_plan(store, cid)

    with pytest.raises(PlanEditConflict) as caught:
        store.update_course_plan(cid, total_weeks=12)

    assert caught.value.weeks == [13, 14], "异常里必须点名是哪几周"
    assert [r.week for r in store.lesson_records(cid)] == [12, 13, 14], "删了"
    assert _raw_plan(store, cid) == before, "被拒绝的请求不该改到任何一列"


def test_shrinking_weeks_with_drop_lessons_takes_them_and_their_jobs(
    store: Store,
) -> None:
    """★★ 带了 `drop_lessons` → 越界教案**和它们的任务**一起走。

    任务不删的话，一条已经在排队的「第 14 周」跑完会写进一个
    **已经不存在的周**——而且写入是成功的，没有任何报错。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
    store.save_lesson(cid, 12, _plan(cid, 12))
    store.save_lesson(cid, 13, _plan(cid, 13))
    store.save_lesson(cid, 14, _plan(cid, 14))
    store.enqueue_lesson_jobs(cid, [13, 14])

    result = store.update_course_plan(cid, total_weeks=12, drop_lessons=True)

    assert result == (12, 2, 2, [13, 14])
    assert [r.week for r in store.lesson_records(cid)] == [12], "边界内的也删了？"
    assert [j.week for j in store.list_lesson_jobs(cid)] == [], "任务没跟着走"
    assert store.get_course_plan_row(cid)["total_weeks"] == 12


def test_shrinking_weeks_keeps_the_boundary_week(store: Store) -> None:
    """★ 边界是**严格大于**：改成 12 周，第 12 周必须留下。

    `>=` 会静默多删一周，而且"12 周"和"12 周有教案"两件事在页面上
    看起来都正常——直到老师发现第 12 周空了。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
    store.save_lesson(cid, 12, _plan(cid, 12))

    assert store.update_course_plan(cid, total_weeks=12) == (12, 0, 0, [])
    assert [r.week for r in store.lesson_records(cid)] == [12]


def test_shrinking_weeks_does_not_touch_another_course(store: Store) -> None:
    """★★ 别的课的第 15 周**不是"越界"**——`WHERE` 少了 `course_id` 就会。

    这是这一节里最贵的一种错：A 老师改自己的课，把 B 老师后半学期的
    教案删了，而两边**都不报错**。
    """
    a = _course(store, "编译原理")
    b = _course(store, "数据结构")
    for cid in (a, b):
        store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=16)
        store.save_lesson(cid, 15, _plan(cid, 15))

    assert store.update_course_plan(a, total_weeks=12, drop_lessons=True) == (
        12, 1, 0, [15],
    )
    assert [r.week for r in store.lesson_records(b)] == [15], "动了别的课"
    assert store.get_course_plan_row(b)["total_weeks"] == 16, "动了别的课的周数"


def test_a_topic_only_edit_is_not_refused_by_a_pre_existing_overflow(
    store: Store,
) -> None:
    """★★ 调用方**没要求改小周数**时，越界教案不该挡住他改一个主题。

    ⚠️ 这条是 2026-10-03 在盒子上撞出来的：「验证课程」是 `total_weeks=1`
    而教案在第 1、3、4 周（历史遗留，闸门还没有的年代留下的）。
    原先的判据是「有没有越界教案」，于是**任何一次改主题的请求都会撞上
    这个闸门**——老师想改个错别字，回给他的是一句「第 3、4 周的教案会
    掉到课表外面」，而他从头到尾没有动过周数。

    那条路是**死的**：唯一的出口是 `drop_lessons=true`（同意删掉教案），
    而页面上的确认框只在老师**自己**把周数改小时才弹，从页面上走不到。

    所以判据必须是「**明确要求改小**」（`total_weeks is not None and 更小`），
    不是「碰巧存在越界教案」。没要求改小 → 一行都不删、也不问。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=1)
    for w in (1, 3, 4):
        store.save_lesson(cid, w, _plan(cid, w))

    # 只改主题：不抛，也不删任何东西
    assert store.update_course_plan(cid, schedule={1: "引论（改过）"}) == (
        1, 0, 0, [],
    )
    assert [r.week for r in store.lesson_records(cid)] == [1, 3, 4], (
        "调用方没要求改小，却把越界教案删了"
    )
    assert store.course_schedule(cid)[1] == "引论（改过）", "主题没改上"


def test_passing_the_same_total_weeks_is_not_a_shrink(store: Store) -> None:
    """★ 判据是**严格更小**（`<`），不是「不大于」（`<=`）。

    边界非得钉在这里不可：两种写法只差一个等号，而 `<=` 会让
    「把当前周数原样再说一遍」变成一个删除动作——正好是盒上
    「验证课程」那种局面（周数 1、教案有越界的），老师一保存就中招。

    ★ 这个用例的形状是**照着盒上那份真实数据**摆的：
    周数 **2**，教案在第 **4** 周（越界），然后原样传 `total_weeks=2`。
    `<=` 会拒绝，`<` 必须放行。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=2)
    store.save_lesson(cid, 4, _plan(cid, 4))

    # 与当前相同：不算改小 → 不问、不删
    assert store.update_course_plan(cid, total_weeks=2) == (2, 0, 0, [])
    assert [r.week for r in store.lesson_records(cid)] == [4], "原样传一次就删了"

    # 完全不传周数：同样不问、不删
    assert store.update_course_plan(cid, schedule={1: "改过的主题"}) == (2, 0, 0, [])
    assert [r.week for r in store.lesson_records(cid)] == [4]

    # 严格更小才问（这里是**问**；问的那一刻一行都没删）
    store.save_lesson(cid, 5, _plan(cid, 5))
    with pytest.raises(PlanEditConflict) as caught:
        store.update_course_plan(cid, total_weeks=1)
    assert caught.value.weeks == [4, 5]
    assert [r.week for r in store.lesson_records(cid)] == [4, 5]


def test_growing_weeks_only_moves_the_total(store: Store) -> None:
    """改大：不需要删任何东西，`total_weeks` 推进、日历留着。

    新增的周**没有主题**，这是老师必须自己填的（入队闸门在接口层）。
    这里只管存储层不替它编一个主题——编的话就是"名不副实的一周"。
    """
    cid = _course(store)
    store.save_course_plan(cid, _plan_with_schedule(cid), total_weeks=12)

    assert store.update_course_plan(cid, total_weeks=16) == (16, 0, 0, [])
    assert store.get_course_plan_row(cid)["total_weeks"] == 16
    assert sorted(store.course_schedule(cid)) == [1, 2, 3], "周数变大了，主题不该被编出来"


def test_shrinking_weeks_also_drops_the_topics_outside_the_new_calendar(
    store: Store,
) -> None:
    """★★ 改小周数时，掉到新课表外面的**主题也要删掉**。

    留着的话库里就是「`schedule` 排到第 16 周、`total_weeks` 说 12 周」
    这种状态，而且**哪儿都不报错**：面板上的「教学周」会显示 16，
    任何 `for w in plan.schedule` 都会多跑 4 周。
    这就是"第二个真相来源"，正是 `edited_json` 这套设计一路在防的东西。

    ⚠️ 代价是"改小再改大"之后那几周得重新填主题——但那个代价**看得见**
    （周次表上那几行是空的、生成按钮禁用并给了提示），
    而上面那种不一致是看不见的。
    """
    cid = _course(store)
    fat = _course_plan(cid).model_copy(
        update={"schedule": {w: f"第 {w} 周的主题" for w in range(1, 15)}}
    )
    store.save_course_plan(cid, fat, total_weeks=16)

    assert store.update_course_plan(cid, total_weeks=12, drop_lessons=True) == (
        12, 0, 0, [],
    )

    assert sorted(store.course_schedule(cid)) == list(range(1, 13)), (
        "12 周的课，日历上还挂着 13、14 周的主题"
    )
    assert store.course_schedule(cid)[12] == "第 12 周的主题", "边界周被删了"


def test_growing_back_does_not_resurrect_the_trimmed_topics(store: Store) -> None:
    """★ 改小再改大 → 那几周是**空的**，不是"旧主题又回来了"。

    钉住这条是因为"回来"看起来更友好，但它是**猜**：老师改小时已经
    明确同意过那几周不要了，再把旧主题悄悄填回去，等于
    「他删过一次的东西自己长回来」——而周次表上看不出这是旧主题还是新主题。
    """
    cid = _course(store)
    fat = _course_plan(cid).model_copy(
        update={"schedule": {w: f"第 {w} 周的主题" for w in range(1, 15)}}
    )
    store.save_course_plan(cid, fat, total_weeks=16)
    store.update_course_plan(cid, total_weeks=12, drop_lessons=True)

    store.update_course_plan(cid, total_weeks=16)

    assert sorted(store.course_schedule(cid)) == list(range(1, 13)), (
        "改大之后第 13、14 周的主题自己长回来了"
    )


# ── 任务队列 ──────────────────────────────────────────────────────

def test_enqueue_returns_job_ids_and_dedupes_inflight(store: Store) -> None:
    """★ 重复入队是**无害的**——老师连点两次「生成整门课」不该炸。"""
    cid = _course(store)
    first = store.enqueue_lesson_jobs(cid, [1, 2, 3])
    assert len(first) == 3
    assert store.count_pending_lesson_jobs(cid) == 3

    again = store.enqueue_lesson_jobs(cid, [1, 2, 3])
    assert again == [], "已在排队的周必须被忽略，不是报错、也不是重复入队"
    assert store.count_pending_lesson_jobs(cid) == 3


def test_enqueue_empty_list_is_a_noop(store: Store) -> None:
    cid = _course(store)
    assert store.enqueue_lesson_jobs(cid, []) == []
    assert store.count_pending_lesson_jobs(cid) == 0


def test_claimed_week_can_be_reenqueued_after_it_finishes(store: Store) -> None:
    """跑完之后可以重新排队——这是「重生成第 3 周」的路径。

    部分唯一索引的条件是 `state IN ('pending','running')`，
    所以成功/失败的行不挡路。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1])
    job = store.claim_next_lesson_job()
    store.finish_lesson_job(job.job_id, _plan(cid, 1))

    assert len(store.enqueue_lesson_jobs(cid, [1])) == 1


def test_claim_uses_rowid_not_created_at(tmp_path) -> None:
    """★★ 顺序必须靠 `rowid`，**不能靠 `created_at`**。

    批量入队时 N 行共用同一个 `_iso(utcnow())`，`ORDER BY created_at`
    在 SQLite 下对并列项**没有顺序保证**。

    构造手法：入队两门课，然后把**先入队**那行的 `created_at` 改成更晚。
    若排序用了 `created_at`，出来的顺序会反过来。
    """
    store = Store(tmp_path)
    try:
        a, b = _course(store, "编译原理"), _course(store, "数据结构")
        store.enqueue_lesson_jobs(a, [1])
        store.enqueue_lesson_jobs(b, [1])
        with store.write() as conn:
            conn.execute(
                "UPDATE lesson_jobs SET created_at = ? WHERE course_id = ?",
                ("2099-01-01T00:00:00+00:00", a),
            )
        first = store.claim_next_lesson_job()
        assert first is not None and first.course_id == a, (
            "认领顺序跟着 created_at 走了——批量入队里这是个真 bug"
        )
    finally:
        store.close()


def test_sibling_week_guard_blocks_later_weeks(store: Store) -> None:
    """★★ 同课程里，**更早的周没跑完就不许开工**。

    第 5 周的提示词必须在第 4 周教案**提交之后**才能拼——否则第 5 周
    看不到第 4 周讲了什么，「16 周不重复」当场失效，而且不报错。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1, 2, 3])

    first = store.claim_next_lesson_job()
    assert first.week == 1
    assert store.claim_next_lesson_job() is None, "第 1 周还在跑，2/3 周不该被认领"

    store.finish_lesson_job(first.job_id, _plan(cid, 1))
    assert store.claim_next_lesson_job().week == 2


def test_guard_is_scoped_per_course(store: Store) -> None:
    """★ 守卫只挡**同一门课**。

    别门课没跑完不该让这门课干等着——两门互不相干的课之间没有
    "看不到上一周"的问题。
    """
    a, b = _course(store, "编译原理"), _course(store, "数据结构")
    store.enqueue_lesson_jobs(a, [5])
    store.enqueue_lesson_jobs(b, [1])
    claimed = {store.claim_next_lesson_job().course_id,
               store.claim_next_lesson_job().course_id}
    assert claimed == {a, b}


def test_failed_week_does_not_block_later_weeks(store: Store) -> None:
    """★ 第 4 周**永久失败**后第 5 周必须能开工。

    这是对的：一个坏周不该卡死后面 12 周。但缺口要**报出来**
    （`missing_weeks`，在服务层测），不是悄悄跳过。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [4, 5])
    job4 = store.claim_next_lesson_job()
    assert job4.week == 4
    store.fail_lesson_job(job4.job_id, "模型反复返回兜底话术")

    job5 = store.claim_next_lesson_job()
    assert job5 is not None and job5.week == 5
    assert store.get_lesson_job(job4.job_id).state is JobState.FAILED


def test_attempts_increment_at_claim_time(store: Store) -> None:
    """★ `attempts` 在**认领时** +1，不是失败时。

    进程被 SIGKILL 时失败分支根本没机会跑——`attempts` 永远是 0 就成了死循环，
    一个必然失败的任务会把 worker 永久占住（同 `documents.attempts` 的纪律）。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1])
    job = store.claim_next_lesson_job()
    assert job.attempts == 1

    store.reconcile_lesson_jobs()                     # 模拟进程被杀后重启
    assert store.claim_next_lesson_job().attempts == 2


def test_reconcile_resets_running_without_touching_attempts(store: Store) -> None:
    """启动对账：卡在 `running` 的退回 `pending`。

    ⚠️ **不许在这里加 `attempts`**：认领时已经加过了，
    再加重启一次就能把 attempts 顶到上限，任务再也跑不起来。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1, 2])
    job = store.claim_next_lesson_job()
    assert store.get_lesson_job(job.job_id).state is JobState.RUNNING
    attempts_before = store.get_lesson_job(job.job_id).attempts

    assert store.reconcile_lesson_jobs() == 1
    after = store.get_lesson_job(job.job_id)
    assert after.state is JobState.PENDING
    assert after.attempts == attempts_before


def test_finish_lesson_job_writes_row_and_state_together(store: Store) -> None:
    """★★ 教案行与任务状态**必须同事务**。

    分开做的话，崩在中间会留下「任务 succeeded、教案行不存在」——
    而第 5 周的守卫只看**任务状态**，于是第 5 周会被放行，
    **在完全看不到第 4 周的情况下**生成。那正是守卫要防的事。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1])
    job = store.claim_next_lesson_job()
    store.finish_lesson_job(job.job_id, _plan(cid, 1, ["记号"]))

    assert store.get_lesson_job(job.job_id).state is JobState.SUCCEEDED
    record = store.get_lesson_record(cid, 1)
    assert record is not None and record.generated.knowledge_points == ["记号"]

    # 两者一致时，第 2 周才被放行
    store.enqueue_lesson_jobs(cid, [2])
    assert store.claim_next_lesson_job().week == 2


def test_finish_lesson_job_unknown_id_raises(store: Store) -> None:
    """任务不存在时**抛 `KeyError`**——不能默默丢一份教案。"""
    with pytest.raises(KeyError):
        store.finish_lesson_job("没有这个 job", _plan("C-9", 1))


def test_finish_records_the_redaction_trail(store: Store) -> None:
    """脱敏留痕要落库：`None`（没走到脱敏）与 `passed=False`（被拦下）**不是一回事**。"""
    from contracts.redaction import LESSON_POLICY, RedactionReport

    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1])
    job = store.claim_next_lesson_job()
    store.finish_lesson_job(
        job.job_id, _plan(cid, 1),
        redaction=RedactionReport(policy=LESSON_POLICY.name, passed=True, hits=[]),
    )
    with store.read() as conn:
        raw = conn.execute(
            "SELECT redaction_json FROM lesson_jobs WHERE job_id = ?", (job.job_id,)
        ).fetchone()["redaction_json"]
    assert raw is not None and "passed" in raw


def test_finish_course_plan_job_writes_plan_and_state(store: Store) -> None:
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1], kind="course_plan")
    job = store.claim_next_lesson_job()
    assert job.kind == "course_plan"
    store.finish_course_plan_job(job.job_id, _course_plan(cid), total_weeks=16)

    assert store.get_lesson_job(job.job_id).state is JobState.SUCCEEDED
    assert store.get_course_plan(cid) is not None


def test_list_lesson_jobs_filters_by_course(store: Store) -> None:
    a, b = _course(store, "编译原理"), _course(store, "数据结构")
    store.enqueue_lesson_jobs(a, [1, 2])
    store.enqueue_lesson_jobs(b, [1])
    assert len(store.list_lesson_jobs()) == 3
    assert [j.week for j in store.list_lesson_jobs(a)] == [1, 2]


def test_unknown_job_state_degrades_to_failed_not_pending(store: Store) -> None:
    """★ 状态串认不出来时退回 `FAILED`，**绝不能退回 `PENDING`**。

    退回 `PENDING` 会让一条状态坏掉的任务被重新认领——
    在一个已经跑过 16 次的批量里，那就是**无限重跑**。
    """
    cid = _course(store)
    store.enqueue_lesson_jobs(cid, [1])
    with store.write() as conn:
        conn.execute("UPDATE lesson_jobs SET state = '来自未来的状态' WHERE course_id = ?",
                     (cid,))
    assert store.list_lesson_jobs(cid)[0].state is JobState.FAILED
    assert store.claim_next_lesson_job() is None, "坏状态的行被当成了待办"


# ── 老师改一条学习目标 ────────────────────────────────────────────
#
# 这一节盯的是**改完之后库里那份审计过期了**这件事：
# 老师把「理解词法分析」改成「能分析词法分析」，页面上那条"这个说法
# 没法直接出题考"要是还挂着，他会以为没生效，然后再点一次。
# 而这一切**不报错**——所以只能靠测试钉。

def _plan_with_outcomes(cid: str, order: tuple[str, ...] = ("O-1", "O-2")) -> CoursePlan:
    """两条目标 + 一条覆盖它们的考核项 + **按它们算好的审计**。

    O-1 故意用 `understand`（不可测量），O-2 用 `analyze`——
    这样审计里**必然**有一条 `outcome_not_measurable` 挂在 O-1 上。

    ⚠️ `alignment` 得在这里自己算：`save_course_plan` **不**算审计
    （那是服务层 `_assemble_plan` 在存之前做的）。不填的话
    `plan.alignment` 是 `None`，下面那条"改完要重算"的测试就变成了
    在比 `None` 和一份新审计——它仍然会红，但红得没有意义。
    """
    by_id = {
        "O-1": LearningOutcome(
            outcome_id="O-1", statement="理解词法分析", verb_level=VerbLevel.UNDERSTAND,
        ),
        "O-2": LearningOutcome(
            outcome_id="O-2", statement="能分析语法错误", verb_level=VerbLevel.ANALYZE,
        ),
    }
    outcomes = [by_id[oid] for oid in order]
    assessments = [AssessmentItem(
        item_id="A-1", kind="exam", description="期末考试", weight=0.6,
        covers_outcome_ids=["O-1", "O-2"], level=VerbLevel.ANALYZE,
    )]
    return _plan_with_schedule(cid).model_copy(update={
        "outcomes": outcomes,
        "assessments": assessments,
        "alignment": audit_alignment(outcomes, assessments),
    })


def _saved_plan(store: Store, cid: str, plan: CoursePlan) -> None:
    store.save_course_plan(cid, plan, total_weeks=16)


def _gap_kinds(alignment) -> list[str]:
    return [g.kind for g in alignment.gaps]


def test_updating_an_outcome_recomputes_the_alignment(store: Store) -> None:
    """★★ 改了目标就必须**当场重算审计**，并把新审计写进库里。

    不重算的话（`update_course_plan` 的 `model_copy` 就是这么带过去的）：
    老师把不可测量的那句改好了、界面上却仍然报「这个说法没法直接出题考」，
    **而库里那条目标已经改了**。他会以为自己没点中保存，然后再点一次。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))
    before = store.get_course_plan(cid).alignment
    assert GAP_OUTCOME_NOT_MEASURABLE in _gap_kinds(before), "前提：改之前这条目标是不可考的"

    result = store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )
    assert result is not None
    updated, alignment = result
    assert updated.statement == "能分析词法错误"
    assert updated.measurable is True
    assert GAP_OUTCOME_NOT_MEASURABLE not in _gap_kinds(alignment), (
        "改完了审计还挂着旧结论——页面会一直劝老师改一句已经改好的话"
    )

    # ★ 返回的那份审计和**库里存的**必须是同一份；不然刷新一下又变回去
    stored = store.get_course_plan(cid)
    assert stored.outcomes[0].statement == "能分析词法错误"
    assert _gap_kinds(stored.alignment) == _gap_kinds(alignment)


def test_updating_an_outcome_derives_measurable_from_the_level(store: Store) -> None:
    """★ `measurable` **由 `verb_level` 推**出来，不采信任何传进来的值。

    跟 `_assemble_plan` 同一把尺子。这里传一个"层级是理解"的改写，
    推出来的必须是 `False`——否则库里会存下一条"层级 understand、
    但 measurable=True"的自相矛盾数据，而审计按层级判、页面按字段显示，
    两边永远对不上。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))

    updated, alignment = store.update_course_plan_outcome(
        cid, "O-2", statement="了解语法分析", verb_level=VerbLevel.UNDERSTAND,
    )
    assert updated.measurable is False
    assert GAP_OUTCOME_NOT_MEASURABLE in _gap_kinds(alignment), (
        "把一条目标改成了不可测量的写法，审计必须当场报出来"
    )


def test_updating_an_outcome_keeps_ids_and_order(store: Store) -> None:
    """★★ `outcome_id` 与其余目标的**顺序**一个都不许动。

    `AssessmentItem.covers_outcome_ids` 和 `CoverageState.covered_outcome_ids`
    都按 id 指着目标。按位置重推一次 id，全部覆盖关系当场失效——
    而且**不报错**：审计只会说"考核项挂在不存在的目标上"，
    那听起来像模型的错，排查从错误的方向开始。

    这里故意把 id 排成 O-2 → O-1：只按位置重编号的实现会当场现形。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid, order=("O-2", "O-1")))

    updated, alignment = store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )
    assert updated.outcome_id == "O-1"
    assert [o.outcome_id for o in store.get_course_plan(cid).outcomes] == ["O-2", "O-1"], (
        "顺序被重排了——按位置编号的实现会把覆盖关系全弄断"
    )
    assert not [g for g in alignment.gaps if g.kind == "assessment_orphan"], (
        "改一条目标不该让考核项变成孤儿"
    )


def test_updating_an_outcome_leaves_generated_json_alone(store: Store) -> None:
    """★ 改写进 `edited_json`，**`generated_json` 一个字节都不动**。

    同 `update_course_plan`：模型原来那版是老师对照的底本。覆盖掉它，
    「这条目标原本是怎么写的」就再也查不到了。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))
    before = _raw_plan(store, cid)

    store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )

    after = _raw_plan(store, cid)
    assert after["generated_json"] == before["generated_json"]
    assert after["edited_json"] != before["edited_json"], "改写没落库？"
    assert after["total_weeks"] == before["total_weeks"] == 16, (
        "改目标把周数也写了——那是日历的事"
    )


def test_updating_an_outcome_does_not_bump_version(store: Store) -> None:
    """★ **绝不能有 `_bump()`**：改一条目标的措辞跟向量索引毫无关系。

    顺手带进来的症状是"老师每改一句目标就重建一次 205MB 矩阵"。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))
    before = store.version

    store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )

    assert store.version == before


def test_updating_an_outcome_payload_carries_no_folded_lessons(store: Store) -> None:
    """★ 落库的规划里 `lessons` / `coverage` 必须是空的（第二真相来源）。"""
    cid = _course(store)
    fat = _plan_with_outcomes(cid).model_copy(update={
        "lessons": [_plan(cid, 1)],
        "coverage": CoverageState(course_id=cid, covered_points={"记号"}),
    })
    _saved_plan(store, cid, fat)

    store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )

    plan = store.get_course_plan(cid)
    assert plan.lessons == [] and plan.coverage is None
    assert plan.schedule[1] == "引论", "清折算结果时别把日历一起清了"


def test_updating_an_outcome_does_not_touch_another_course(store: Store) -> None:
    """★ `UPDATE` 必须带 `WHERE plan_id = ?`。

    漏掉就是**全校的**规划一起被改掉，而事务会老老实实提交它。
    两门课同时存在是常态，不是边界情况。
    """
    a, b = _course(store, "编译原理"), _course(store, "数据结构")
    _saved_plan(store, a, _plan_with_outcomes(a))
    _saved_plan(store, b, _plan_with_outcomes(b))

    store.update_course_plan_outcome(
        a, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )

    assert store.get_course_plan(a).outcomes[0].statement == "能分析词法错误"
    assert store.get_course_plan(b).outcomes[0].statement == "理解词法分析"


def test_updating_an_outcome_without_a_plan_returns_none(store: Store) -> None:
    """没有规划 → `None`（路由回 404），**不顺手建一份**。"""
    cid = _course(store)
    assert store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is None
    assert store.get_course_plan(cid) is None


def test_updating_an_unknown_outcome_id_returns_none(store: Store) -> None:
    """页面上挂着一个已经不存在的 `outcome_id` → `None`，**其余目标一条不动**。"""
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))

    assert store.update_course_plan_outcome(
        cid, "O-9", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is None

    plan = store.get_course_plan(cid)
    assert [o.statement for o in plan.outcomes] == ["理解词法分析", "能分析语法错误"]


def test_a_stale_base_statement_is_refused(store: Store) -> None:
    """★ 预览到确认之间计划被别人改过 → 抛 `stale`，**且一行都不写**。

    判据是**库里现在那一句**，不是预览响应里的那一句。不查的话，
    老师 A 确认的是自己三分钟前看到的句子，覆盖掉的是老师 B 刚改的——
    后者**没有任何提示**，下次看到目标变了会以为是模型又跑了一遍。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))
    before = _raw_plan(store, cid)

    with pytest.raises(CloudCallError) as caught:
        store.update_course_plan_outcome(
            cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
            base_statement="能定位词法错误",        # ← 页面上那句，不是库里那句
        )

    assert caught.value.kind == "stale"
    assert _raw_plan(store, cid) == before, "拒绝了却已经写进去了"


def test_a_matching_base_statement_goes_through(store: Store) -> None:
    """`base_statement` 与库里那一句一致时**正常通过**——不然上一条测的就是死代码。"""
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))

    updated, _ = store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
        base_statement="理解词法分析",
    )
    assert updated.statement == "能分析词法错误"


def test_a_missing_base_statement_is_not_a_conflict(store: Store) -> None:
    """不带 `base_statement`（裸调接口）就不查——**不能把它当成"对不上"**。"""
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))
    assert store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    ) is not None


def test_an_edited_outcome_is_what_gets_read_back(store: Store) -> None:
    """★ 生效版本优先：`get_course_plan` 读到的是**改写后**的规划。

    读回生成版的话，老师保存成功、刷新页面又变回旧句子——
    然后他会一直重复改同一句话。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_with_outcomes(cid))

    store.update_course_plan_outcome(
        cid, "O-1", statement="能分析词法错误", verb_level=VerbLevel.ANALYZE,
    )

    assert store.get_course_plan(cid).outcomes[0].statement == "能分析词法错误"
    assert store.course_schedule(cid)[1] == "引论", "改写目标不该动日历"


# ── 老师加 / 删一条学习目标 ──────────────────────────────────────
#
# 这一节盯的是**编号**。`outcome_id` 是考核项引用目标的唯一凭据，而它
# 一点校验都没有（`LearningOutcome.outcome_id` 就是个裸 `str`）。
# 编号出事的两种方式都**不报错**：
#   * 撞号 → 一条考核项同时指着两个目标，查表只查得到后一个；
#   * 复用空洞 → 一个从没讲过的新目标被算成"已覆盖"。

def _outcomes(ids: tuple[str, ...]) -> list[LearningOutcome]:
    """按给定的 id 造几条目标。措辞跟着序号走，出错时一眼能看出是哪一条。"""
    return [
        LearningOutcome(
            outcome_id=oid, statement=f"能分析第 {i} 个问题",
            verb_level=VerbLevel.ANALYZE,
        )
        for i, oid in enumerate(ids, start=1)
    ]


def _plan_of(
    cid: str, ids: tuple[str, ...], *, item_ids: tuple[str, ...] = ("A-1",),
) -> CoursePlan:
    """按给定的目标 id 造一份计划：每条目标覆盖到，考核项覆盖**全部**目标。"""
    outcomes = _outcomes(ids)
    # 权重均分——`save_course_plan` 不会替我们算，而审计也不看它。
    share = round(1.0 / len(item_ids), 4)
    assessments = [
        AssessmentItem(
            item_id=iid, kind="exam", description=f"第 {i} 项考核", weight=share,
            covers_outcome_ids=list(ids), level=VerbLevel.ANALYZE,
        )
        for i, iid in enumerate(item_ids, start=1)
    ]
    return _plan_with_schedule(cid).model_copy(update={
        "outcomes": outcomes,
        "assessments": assessments,
        "alignment": audit_alignment(outcomes, assessments),
    })


def test_adding_an_outcome_never_reuses_a_gap_left_by_a_deleted_one(store: Store) -> None:
    """★★ 新编号取 `max(已有) + 1`，**不是"最小的空号"**。

    这是这一节唯一一条真会**写坏数据**的测试。造一个带空洞的库：
    `O-1..O-5` 删掉中间三条 → 剩 `{O-1, O-5}`。此时

    * `len + 1 = 2` → 挑中 `O-2`——**正是刚删掉的那个号**；
    * `max + 1 = 6` → `O-6`。

    为什么复用空洞比撞号更阴：**已经生成的教案里那份 `outcomes` 拷贝
    还留着 `O-2`**（删计划里的目标不动它们，见 `delete_course_plan_outcome`）。
    老师一旦按这个号加了新目标：

    * `coverage_from_lessons` 折出来"O-2 已覆盖" → 新目标在覆盖条上
      **假装已经被讲过**；
    * 逐周提示词的「已覆盖，禁止重复」清单里会冒出 `O-2` → 模型被告知
      「这条已经讲过了」，于是**这个新目标永远轮不到被讲**。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2", "O-3", "O-4", "O-5")))
    for gone in ("O-2", "O-3", "O-4"):
        assert store.delete_course_plan_outcome(cid, gone) is not None

    result = store.add_course_plan_outcome(
        cid, statement="能推导新性质", verb_level=VerbLevel.APPLY,
    )
    assert result is not None
    new, _ = result
    assert new.outcome_id == "O-6", (
        f"新目标是 {new.outcome_id}——它用了一个**曾经存在过**的编号，"
        "而教案里那份旧的覆盖记录还指着它"
    )
    assert [o.outcome_id for o in store.get_course_plan(cid).outcomes] == [
        "O-1", "O-5", "O-6",
    ]


def test_adding_an_outcome_does_not_collide_or_renumber(store: Store) -> None:
    """加一条之后：老编号一个不动、顺序不动、**没有重号**。

    这里删的是**中间**那条（`O-2`），所以剩下的 `{O-1, O-3}` 已经有个更大的
    `O-3` 在——新号必须比它大。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2", "O-3")))
    store.delete_course_plan_outcome(cid, "O-2")

    result = store.add_course_plan_outcome(
        cid, statement="能设计用例", verb_level=VerbLevel.CREATE,
    )
    assert result is not None
    ids = [o.outcome_id for o in store.get_course_plan(cid).outcomes]
    assert ids == ["O-1", "O-3", "O-4"]
    assert len(set(ids)) == len(ids), "库里出现了同号的目标"


def test_adding_an_outcome_does_not_reuse_the_number_a_lesson_still_remembers(
    store: Store,
) -> None:
    """★★ 删掉**最后**一条目标之后再加，新号也不能是刚删掉的那个。

    这条是 `max(计划里现存的 id) + 1` **挡不住**的：`{O-1, O-2}` 删掉 `O-2`
    之后只剩 `{O-1}`，`max + 1 = 2`——正好是那个刚被删掉的号。

    为什么必须避开：已经生成的那几周教案里，那份 `outcomes` 拷贝**还留着
    `O-2`**（删计划里的目标不动它们，它们记的是"当时讲过什么"）。
    `coverage_from_lessons` 把这个号折进 `covered_outcome_ids`，于是：

    * 覆盖条上，一个从没讲过的新目标**看起来已经讲过了**；
    * 逐周提示词的「已覆盖，禁止重复」清单里冒出一条 `O-2` → 模型不再安排它。

    **不报错，只是这个新目标永远轮不到被讲。**
    所以下界要从教案折出来（`add_course_plan_outcome` 里那一次
    `effective_lessons`），编号**只增不减**。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2")))
    # 第 1 周教案是**按当时那份计划**生成的：它记着 O-2
    store.save_lesson(cid, 1, _plan(cid, 1, outcomes=_outcomes(("O-1", "O-2"))))
    assert store.delete_course_plan_outcome(cid, "O-2") is not None

    result = store.add_course_plan_outcome(
        cid, statement="能评估方案", verb_level=VerbLevel.EVALUATE,
    )
    assert result is not None
    new, _ = result
    assert new.outcome_id == "O-3", (
        f"新目标是 {new.outcome_id}——这个号第 1 周的教案里还记着，"
        "新目标会被算成'已经讲过'，于是永远排不进任何一周"
    )


def test_the_history_floor_survives_deleting_every_outcome(store: Store) -> None:
    """全删光再加：编号仍然接着历史的往下走，不回到 O-1。

    全删是极端情形，但它是同一条规则的边界——`max(空集) = 0` 会让新目标
    从 `O-1` 重新开始，而教案里 `O-1..O-3` 全都记着。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2", "O-3")))
    store.save_lesson(cid, 1, _plan(cid, 1, outcomes=_outcomes(("O-1", "O-2", "O-3"))))
    for gone in ("O-1", "O-2", "O-3"):
        assert store.delete_course_plan_outcome(cid, gone) is not None

    result = store.add_course_plan_outcome(
        cid, statement="能分析新问题", verb_level=VerbLevel.ANALYZE,
    )
    assert result is not None
    new, _ = result
    assert new.outcome_id == "O-4"


def test_adding_an_outcome_copes_with_ids_that_ignore_the_convention(store: Store) -> None:
    """`O-<数字>` 之外的写法（手改过、或以后换了前缀）不参与取 max，但**算占位**。

    不比 max 的话，一个 `手写的目标` 会让取 max 当场炸（`int("手写的目标")`）。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-99", "手写的目标")))

    result = store.add_course_plan_outcome(
        cid, statement="能评估方案", verb_level=VerbLevel.EVALUATE,
    )
    assert result is not None
    new, _ = result
    assert new.outcome_id == "O-100", f"取 max 时把不符合约定的 id 也算进去了：{new.outcome_id}"


def test_adding_an_outcome_derives_measurable_and_allows_a_bad_verb(store: Store) -> None:
    """★ 加一条**不可测量**的目标是**允许的**，`measurable` 由层级推出来。

    和改写那条路**故意不同**：提交改写时动词必须 ≥ `apply`（422），
    因为那条路的契约是"模型被要求写出能考的句子却没做到"。
    而这是老师自己新加的一条，他可能先占个位、回头再改说法——
    拦他的话页面上没有任何地方能让他先加进去。提醒交给橙色标签。

    ⚠️ 这里传 `measurable=True` 一起进来（图层面上不可能，但服务层可能），
    推出来的必须是 `False`——`measurable` 永远由 `verb_level` 说了算。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",)))

    result = store.add_course_plan_outcome(
        cid, statement="了解编译原理", verb_level=VerbLevel.UNDERSTAND,
    )
    assert result is not None
    new, alignment = result
    assert new.measurable is False, "understand 被推成了可测量——那质量门就白设了"
    assert GAP_OUTCOME_NOT_MEASURABLE in _gap_kinds(alignment), (
        "新加的目标不可考，审计却没报——页面上那一行的橙色标签就出不来了"
    )


def test_adding_an_outcome_makes_it_show_up_as_unassessed(store: Store) -> None:
    """★ 加完必须**重算审计**：新目标一定没人考，`outcome_not_assessed` 要出现。

    不重算的话页面上那份审计还是加之前的——老师加了一条没人考的目标，
    而"期末考试能不能考到你教的东西"那个数**不动**。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",)))
    assert store.get_course_plan(cid).alignment.passed is True, "前提：加之前是对齐的"

    result = store.add_course_plan_outcome(
        cid, statement="能推导新性质", verb_level=VerbLevel.APPLY,
    )
    assert result is not None
    _, alignment = result
    assert alignment.passed is False
    assert GAP_OUTCOME_NOT_ASSESSED in _gap_kinds(alignment)
    # ★ 返回的必须和库里存的是**同一份**，不然刷新一下又变回去
    assert _gap_kinds(store.get_course_plan(cid).alignment) == _gap_kinds(alignment)


def test_deleting_an_outcome_keeps_the_other_ids_and_order(store: Store) -> None:
    """删中间一条：其余编号与顺序**一个不动**。

    顺手"重排一下让编号连续"是这类代码最常见的自作聪明——而
    `AssessmentItem.covers_outcome_ids` 是按 id 指着的，重排一次
    全部覆盖关系当场失效，且**不报错**。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2", "O-3")))

    assert store.delete_course_plan_outcome(cid, "O-2") is not None

    stored = store.get_course_plan(cid)
    assert [o.outcome_id for o in stored.outcomes] == ["O-1", "O-3"]
    assert [o.statement for o in stored.outcomes] == ["能分析第 1 个问题", "能分析第 3 个问题"], (
        "重排或重编号了：措辞和编号对不上了"
    )


def test_deleting_an_outcome_leaves_the_assessment_references_alone(store: Store) -> None:
    """★★ 删目标**不清理** `covers_outcome_ids`，并**报出**受影响的考核项。

    为什么不顺手摘掉那个 id（详见 `delete_course_plan_outcome` 的 docstring）：
    页面上根本**没有**编辑 `covers_outcome_ids` 的地方，所以"先清引用再删"
    = 老师永远删不掉这条目标。

    而这个洞不至于没人管：审计本来就把"挂在不存在的目标上"当成一类正式缺口
    （`assessment_orphan`）。**但唯一会报警的面板现在是关着的**，
    所以受影响的考核项必须从返回值里点名出来，让页面能弹确认、能 toast。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2")))

    result = store.delete_course_plan_outcome(cid, "O-2")
    assert result is not None
    alignment, orphaned = result

    stored = store.get_course_plan(cid)
    assert stored.assessments[0].covers_outcome_ids == ["O-1", "O-2"], (
        "引用被偷偷摘掉了——老师没让改考核项，而且这样做会把一条真问题抹平"
    )
    assert orphaned == ["A-1"], "没点名受影响的考核项：页面就永远不知道要提醒什么"
    assert GAP_ASSESSMENT_ORPHAN in _gap_kinds(alignment), (
        "审计没报出'挂在已经不存在的目标上'——这条缺口是唯一的下游兜底"
    )


def test_deleting_an_outcome_only_names_the_assessments_that_point_at_it(store: Store) -> None:
    """点名的判据是"引用了这个 id"，不是"引用了任何目标"。

    ★ 用不着全量点名：老师看到的应该是"这两项考核要重新挂目标"，
    而不是把整张表列一遍。
    """
    cid = _course(store)
    plan = _plan_of(cid, ("O-1", "O-2"), item_ids=("A-1", "A-2"))
    # A-2 只覆盖 O-1（覆盖关系得手动改，`_plan_of` 让每一项都覆盖全部）
    plan = plan.model_copy(update={
        "assessments": [
            plan.assessments[0],
            plan.assessments[1].model_copy(update={"covers_outcome_ids": ["O-1"]}),
        ],
    })
    _saved_plan(store, cid, plan)

    result = store.delete_course_plan_outcome(cid, "O-2")
    assert result is not None
    _, orphaned = result
    assert orphaned == ["A-1"]


def test_deleting_an_outcome_that_is_not_there_returns_none(store: Store) -> None:
    """页面是旧的（这条已经删过了）→ `None` → 路由 404，**不是**静默成功。"""
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",)))
    assert store.delete_course_plan_outcome(cid, "O-9") is None
    assert [o.outcome_id for o in store.get_course_plan(cid).outcomes] == ["O-1"]


def test_adding_and_deleting_an_outcome_without_a_plan_return_none(store: Store) -> None:
    """没生成过规划：两个方法都回 `None`（路由 404），而不是凭空造一份。"""
    cid = _course(store)
    assert store.add_course_plan_outcome(
        cid, statement="能分析问题", verb_level=VerbLevel.ANALYZE,
    ) is None
    assert store.delete_course_plan_outcome(cid, "O-1") is None


# ── 老师改考核项的权重 ────────────────────────────────────────────

def test_updating_weights_only_touches_the_weight(store: Store) -> None:
    """只动 `weight`：方式/说明/覆盖目标/层级一个都不变。

    ★ 用 `model_copy(update={...})` 重建整条考核项时最容易漏字段——
    漏一个就是"改个权重顺手把这条考核覆盖的目标清空了"。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",), item_ids=("A-1", "A-2")))
    before = store.get_course_plan(cid).assessments

    result = store.update_course_plan_weights(cid, {"A-2": 0.25})
    assert result is not None
    items, total, _, unknown = result
    assert unknown == []
    assert [a.weight for a in items] == [0.5, 0.25]
    assert total == 0.75

    after = store.get_course_plan(cid).assessments
    for old, new in zip(before, after):
        assert new.model_dump(exclude={"weight"}) == old.model_dump(exclude={"weight"}), (
            "改权重把别的字段一起动了"
        )


def test_weights_are_not_normalised_and_the_total_is_not_enforced(store: Store) -> None:
    """★ 合计不等于 1 **不报错、也不归一化**——老师填多少就是多少。

    真实的考核方案里权重常常凑不满 100（实验分单列、不在试卷里，
    很常见）。系统凭什么替他改数？页面上提醒一句就够了。

    ⚠️ 这条测试是"权重那两条路由不许加 sum 校验"的锚。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",), item_ids=("A-1", "A-2")))
    store.update_course_plan_weights(cid, {"A-1": 0.6})

    result = store.update_course_plan_weights(cid, {"A-2": 0.3})
    assert result is not None
    items, total, _, _ = result
    assert [a.weight for a in items] == [0.6, 0.3], "被归一化了——那是替老师改数"
    assert total == 0.9
    assert [a.weight for a in store.get_course_plan(cid).assessments] == [0.6, 0.3]


def test_weights_with_an_unknown_item_id_write_nothing_at_all(store: Store) -> None:
    """★★ 有一个不认识的 `item_id` → **整笔拒绝**，一个字节都不写。

    半写半不写最坏：老师看到"保存成功"，而其中一半的值还停在旧数上，
    页面上那一格却已经显示成他填的数了。

    ★ 这条也是权重的**乐观锁**：计划被重生成过的话 `A-1…` 全会重排，
    这一发正好被这里挡住——不需要再引入一份 base 快照。
    """
    cid = _course(store)
    _saved_plan(store, cid, _plan_of(cid, ("O-1",), item_ids=("A-1", "A-2")))
    before = _raw_plan(store, cid)

    result = store.update_course_plan_weights(cid, {"A-1": 0.9, "A-9": 0.1})
    assert result is not None
    items, _, _, unknown = result
    assert unknown == ["A-9"], "没报出不认识的 id"
    assert [a.weight for a in items] == [0.5, 0.5], "返回的应该是**改动前**的样子"

    after = _raw_plan(store, cid)
    assert after["edited_json"] == before["edited_json"], (
        "有野 id 却写了一部分进去——老师会以为保存成功了"
    )


def test_updating_weights_does_not_recompute_the_alignment(store: Store) -> None:
    """★ 改权重**不重算**审计——审计压根不读 `weight`。

    钉住它是因为"顺手也重算一下"看起来无害，实际是把一个**无关**的改动
    变成了审计的另一个写入点：以后审计那边出问题，会多一条排查方向。

    ⚠️ 判据用的是**一份故意算错的审计**（`score=0.123`）。用真审计的话，
    "重算了"和"没重算"得到的**内容一样**，测试就永远绿——空洞地通过。
    """
    cid = _course(store)
    plan = _plan_of(cid, ("O-1",), item_ids=("A-1", "A-2"))
    marker = plan.alignment.model_copy(update={"score": 0.123, "passed": False})
    _saved_plan(store, cid, plan.model_copy(update={"alignment": marker}))

    store.update_course_plan_weights(cid, {"A-1": 0.7})

    stored = store.get_course_plan(cid).alignment
    assert stored.score == 0.123, (
        "权重改动把审计重算了——审计不看权重，这一笔不该出现在那儿"
    )


def test_weights_without_a_plan_return_none(store: Store) -> None:
    cid = _course(store)
    assert store.update_course_plan_weights(cid, {"A-1": 0.5}) is None


def test_the_plan_edit_shell_leaves_generated_json_alone(store: Store) -> None:
    """★ 加/删/改权重三条路：`generated_json` 一个字节不动、`total_weeks` 不动、
    落库的规划里没有折出来的 `lessons`/`coverage`。

    三条共用 `_edit_plan` 那一笔事务，所以一起验——性质属于那个外壳，
    不属于某一个方法。
    """
    cid = _course(store)
    fat = _plan_of(cid, ("O-1", "O-2"), item_ids=("A-1", "A-2")).model_copy(update={
        "lessons": [_plan(cid, 1)],
        "coverage": CoverageState(course_id=cid, covered_points={"记号"}),
    })
    _saved_plan(store, cid, fat)
    before = _raw_plan(store, cid)
    version = store.version

    assert store.add_course_plan_outcome(
        cid, statement="能分析新问题", verb_level=VerbLevel.ANALYZE,
    ) is not None
    assert store.delete_course_plan_outcome(cid, "O-2") is not None
    assert store.update_course_plan_weights(cid, {"A-1": 0.4}) is not None

    after = _raw_plan(store, cid)
    assert after["generated_json"] == before["generated_json"], (
        "模型原来那版是老师对照的底本，被覆盖就再也查不到了"
    )
    assert after["edited_json"] != before["edited_json"], "三次改动一次都没落库？"
    assert after["total_weeks"] == before["total_weeks"] == 16, "改目标/改权重不该动周数"
    assert store.version == version, "教案的增删改和向量索引无关，不该 bump"

    stored = store.get_course_plan(cid)
    assert stored.lessons == [] and stored.coverage is None, (
        "把读取时折出来的 lessons/coverage 写进库里了——第二个真相来源"
    )
    assert stored.schedule[1] == "引论", "清折算结果时别把日历一起清了"


def test_plan_edits_do_not_touch_another_course(store: Store) -> None:
    """同一台机器上别的课一个字节都不动。"""
    cid = _course(store)
    other = _course(store, "C-2")
    _saved_plan(store, cid, _plan_of(cid, ("O-1", "O-2")))
    _saved_plan(store, other, _plan_of(other, ("O-1", "O-2")))
    before = _raw_plan(store, other)

    store.add_course_plan_outcome(cid, statement="能分析新问题", verb_level=VerbLevel.ANALYZE)
    store.delete_course_plan_outcome(cid, "O-2")
    store.update_course_plan_weights(cid, {"A-1": 0.42})

    assert _raw_plan(store, other) == before
