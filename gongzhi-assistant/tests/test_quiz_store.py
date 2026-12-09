"""v5（飞书私聊作答）的存储层：迁移、约束、幂等。

## 这份测试真正在守什么

**不是"表建出来了"** —— 那证明不了任何事。守的是两件会**静默出错**的事：

1. **迁移把老数据弄丢了**（唯一不可挽回的失败）
2. **「一个班同时只有一道活跃题」这条约束其实是应用层的**
   —— 那样两位老师同时出题会双双成功，而学生答哪道题看运气

第 2 条尤其值得单独一个测试：约束写在 DDL 里、和约束**真的会拦**，
是两回事。**只有后者算数。**
"""

from __future__ import annotations

import sqlite3

import pytest

from contracts.classroom import (
    BindingRole,
    BindingState,
    FeishuBinding,
    QuizAnswer,
    QuizQuestion,
)
from contracts.kb import utcnow
from edge.store import SCHEMA_VERSION, Store, _SCHEMA_V4

# ★ v1/v2/v3 的冻结 DDL 在隔壁两个文件里，import 过来而不是再抄一遍
#   （抄一遍 = 多一份要跟着冻的东西，两份迟早分叉）。
from test_lesson_store import _FROZEN_V2_DDL, _make_v1_db  # noqa: F401
from test_rating_store import _FROZEN_V3_DDL, _make_v3_db  # noqa: F401

_NOW = "2026-10-13T12:00:00+00:00"

#: v4 的样子 = v3 + `_SCHEMA_V4` 那六张表。
#:
#: ⚠️ 这里 import `_SCHEMA_V4` 而不是抄一份字面量，是因为 v4 **已经定型**
#:    （v5 出现之后它不会再变）。风险在于"有人往 `_SCHEMA_V4` 里加表"——
#:    那会让下面的夹具混进 v5 的表，迁移测试就**空洞通过**了。
#:    堵这条的是 `test_frozen_v4_fixture_is_really_v4`。
_FROZEN_V4_DDL = _FROZEN_V3_DDL + _SCHEMA_V4

#: v5 新增的四张表。
_V5_TABLES = ("feishu_bindings", "quiz_questions", "quiz_sessions", "quiz_responses")


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


def _make_v4_db(data_dir, *, course_name: str = "编译原理"):
    """造一个**真正的 v4 库**：冻结 DDL + `user_version=4` + 几行老数据。

    老数据是必须的：只验"新表建出来了"证明不了迁移**没把老数据弄丢**，
    而丢数据是唯一不可挽回的失败。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "kb.sqlite3", isolation_level=None)
    try:
        conn.executescript(_FROZEN_V4_DDL)
        conn.execute("PRAGMA user_version = 4")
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
        # ★ v4 才有的数据：一个学生、一条记录、一个导入批次。
        #   迁移之后这三行必须**一条不少**。
        conn.execute(
            "INSERT INTO students (student_id, name, class_name, created_at,"
            " updated_at) VALUES (?,?,?,?,?)",
            ("2023001", "张三", "计算机2301", _NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO student_records (record_id, student_id, kind, term_year,"
            " term_half, source, verification, payload, payload_version,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("R-1", "2023001", "academic", 2026, 1, "teacher", "verified",
             '{"final_grade": 88}', 1, _NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO import_batches (import_id, kind, filename, stored_path,"
            " state, default_source, total_rows, created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("I-1", "roster", "1-名册.csv", "imports/1-名册.csv",
             "confirmed", "teacher", 32, _NOW),
        )
    finally:
        conn.close()
    return "C-1"


def _raw(store: Store, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with store.read() as conn:
        return list(conn.execute(sql, params))


def _table_names(store: Store) -> set[str]:
    return {r[0] for r in _raw(store, "SELECT name FROM sqlite_master WHERE type='table'")}


def _index_names(store: Store) -> set[str]:
    return {r[0] for r in _raw(store, "SELECT name FROM sqlite_master WHERE type='index'")}


# --------------------------------------------------------------------------
# 反空洞：夹具必须真的是 v4
# --------------------------------------------------------------------------


def test_frozen_v4_fixture_is_really_v4(tmp_path) -> None:
    """★ 夹具里**不许出现 v5 的表**。

    否则"从 v4 迁移到 v5"这条测试会在一个**已经有 v5 表**的库上跑，
    于是新表不是迁移建出来的，是夹具自带的 —— 迁移整个坏掉它也绿。

    这是这个仓里"只钉一边就是假绿"那条纪律的又一个实例。
    """
    _make_v4_db(tmp_path)
    conn = sqlite3.connect(tmp_path / "kb.sqlite3")
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        leaked = [t for t in _V5_TABLES if t in names]
        assert not leaked, "v4 夹具里混进了 v5 的表：%s" % leaked
        # 反过来也要成立：v4 自己的表得在
        for t in ("students", "student_records", "import_batches"):
            assert t in names
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    finally:
        conn.close()


# --------------------------------------------------------------------------
# 迁移
# --------------------------------------------------------------------------


@pytest.mark.parametrize("maker", [_make_v1_db, _make_v3_db, _make_v4_db])
def test_migration_reaches_v5_from_every_older_version(tmp_path, maker) -> None:
    """v1 / v3 / v4 三个起点各迁一遍，都要到 v5。"""
    maker(tmp_path)
    s = Store(tmp_path)
    try:
        assert _raw(s, "PRAGMA user_version")[0][0] == SCHEMA_VERSION
        assert SCHEMA_VERSION == 5
        missing = [t for t in _V5_TABLES if t not in _table_names(s)]
        assert not missing, "迁移后缺表：%s" % missing
    finally:
        s.close()


def test_migration_preserves_v4_data(tmp_path) -> None:
    """★ 迁移**不许把 v4 的数据弄丢**。

    只验"表建出来了"是没用的：丢数据才是不可挽回的那种失败。
    """
    _make_v4_db(tmp_path)
    s = Store(tmp_path)
    try:
        assert _raw(s, "SELECT name FROM students WHERE student_id='2023001'")[0][0] == "张三"
        assert _raw(s, "SELECT kind FROM student_records WHERE record_id='R-1'")[0][0] == "academic"
        assert _raw(s, "SELECT state FROM import_batches WHERE import_id='I-1'")[0][0] == "confirmed"
        assert _raw(s, "SELECT name FROM courses WHERE course_id='C-1'")[0][0] == "编译原理"
        assert _raw(s, "SELECT source_topic FROM lessons WHERE lesson_id='C-1:W1'")[0][0] == "引论"
    finally:
        s.close()


@pytest.mark.parametrize("maker", [_make_v1_db, _make_v3_db, _make_v4_db])
def test_migration_is_rerunnable(tmp_path, maker) -> None:
    """重复迁移不许炸 —— 所有语句都是 `CREATE ... IF NOT EXISTS`。"""
    maker(tmp_path)
    for _ in range(3):
        s = Store(tmp_path)
        try:
            assert _raw(s, "PRAGMA user_version")[0][0] == SCHEMA_VERSION
        finally:
            s.close()


def test_v5_only_contains_idempotent_statements() -> None:
    """★ v5 里**只许有 `CREATE ... IF NOT EXISTS`**。

    上面那句"重跑幂等"只在这种语句下成立（见 `_migrate` 的注释）。
    v3 是唯一破例的版本，它把事务写进了脚本字符串内部——
    v5 不需要那个，这条测试钉住"别不小心走回那条路"。
    """
    from edge.store import _SCHEMA_V5

    statements = []
    for raw_line in _SCHEMA_V5.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--"):
            continue
        statements.append(line)
    joined = " ".join(statements).upper()
    # 不该出现 ALTER / DROP / DELETE / UPDATE / INSERT
    for forbidden in ("ALTER TABLE", "DROP ", "DELETE ", "INSERT ", "UPDATE "):
        assert forbidden not in joined, "v5 里出现了非幂等语句：%s" % forbidden
    # 每条 CREATE 都得带 IF NOT EXISTS
    for stmt in _SCHEMA_V5.split(";"):
        s = stmt.strip()
        if s.upper().startswith("CREATE"):
            assert "IF NOT EXISTS" in s.upper(), "缺 IF NOT EXISTS：%s" % s[:70]


# --------------------------------------------------------------------------
# ★★「一个班同时只有一道活跃题」—— 必须是**库**在拦
# --------------------------------------------------------------------------


def _new_quiz(store: Store, session_id: str, class_name: str, *, closed: bool = False):
    with store.write() as conn:
        conn.execute(
            "INSERT INTO quiz_sessions (session_id, class_name, question_id,"
            " created_by, created_at, closed_at) VALUES (?,?,?,?,?,?)",
            (session_id, class_name, "Q-1", "ou_teacher", _NOW,
             _NOW if closed else None),
        )


def test_second_active_quiz_in_the_same_class_is_rejected(store) -> None:
    """★★ 同班第二道**活跃**题必须被数据库拒绝。

    ★ 为什么非要数据库拦：应用层"先查有没有活跃题，再写"是 **TOCTOU**——
    两位老师同时出题，两个请求都查到"没有活跃题"，然后都写进去。
    结果是两道题同时活跃，**而学生答哪道看运气**，老师还以为只有一道。

    只有约束落在库里，并发才真的被挡住。
    """
    _new_quiz(store, "Z-1", "计算机2301")
    with pytest.raises(sqlite3.IntegrityError):
        _new_quiz(store, "Z-2", "计算机2301")


def test_a_different_class_is_unaffected(store) -> None:
    """约束是**按班**的，别的班照常出题。"""
    _new_quiz(store, "Z-1", "计算机2301")
    _new_quiz(store, "Z-2", "计算机2302")   # 不该抛
    assert len(_raw(store, "SELECT 1 FROM quiz_sessions")) == 2


def test_closing_frees_the_class_for_a_new_quiz(store) -> None:
    """★ 关掉旧的就能出新的 —— 这就是「新题顶掉旧题」的落地。

    ⚠️ 顶掉是**两步**（先 close 再 insert），所以调用方必须在**一个事务**里做，
    否则中间那个瞬间两个请求会撞约束。服务层要保证这一点（见 `edge/quiz.py`）。
    """
    _new_quiz(store, "Z-1", "计算机2301")
    with store.write() as conn:
        conn.execute("UPDATE quiz_sessions SET closed_at=? WHERE session_id='Z-1'", (_NOW,))
    _new_quiz(store, "Z-2", "计算机2301")
    total = _raw(store, "SELECT closed_at IS NOT NULL AS done FROM quiz_sessions ORDER BY session_id")
    assert [r[0] for r in total] == [1, 0], "旧的该关、新的该开"


def test_many_closed_quizzes_are_allowed(store) -> None:
    """部分唯一索引只约束 `closed_at IS NULL` 的那些，历史随便留。"""
    for i in range(5):
        _new_quiz(store, "Z-%d" % i, "计算机2301", closed=True)
    assert len(_raw(store, "SELECT 1 FROM quiz_sessions")) == 5


# --------------------------------------------------------------------------
# 幂等与「一个学生一道题一条作答」
# --------------------------------------------------------------------------


def _answer(store: Store, response_id: str, message_id: str, *,
            session_id: str = "Z-1", open_id: str = "ou_stu", student_id=None):
    with store.write() as conn:
        conn.execute(
            "INSERT INTO quiz_responses (response_id, session_id, question_id,"
            " student_id, open_id, raw_answer, answered_at, feishu_message_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (response_id, session_id, "Q-1", student_id, open_id, "A", _NOW, message_id),
        )


def test_same_message_id_is_only_stored_once(store) -> None:
    """★ 幂等：飞书事件是「至少一次」，同一条消息会被重推。

    重推落成两条的后果：这个学生被记了两次作答，
    统计里的参与人数和正确率**从此都是错的**，而且没人看得出来。

    官方明确说幂等要用 `message_id`、**不要用 `event_id`**。

    ⚠️⚠️ **这里故意用两个不同的 `open_id`。**

    第一版用的是同一个 `open_id`，看着更贴近真实（重推就是同一个人），
    但那样 `uq_quiz_response_once`（同会话同人只能答一次）**也会**拦住第二条，
    于是这条测试**删掉幂等索引照样绿**——它测的是另一个约束。

    这是**突变测试抓出来的**：拿掉 `uq_quiz_response_msg` 时它曾经全绿。
    换成不同的人，就只剩 `message_id` 一条路能拦，才真的在测幂等。
    """
    _answer(store, "R-1", "om_1", open_id="ou_A")
    with pytest.raises(sqlite3.IntegrityError):
        _answer(store, "R-2", "om_1", open_id="ou_B")


def test_a_student_cannot_answer_the_same_session_twice(store) -> None:
    """★ 首次为准：一个学生对一道题**只有一条作答**。

    这条是**推荐默认**（用户 2026-10-12 只定了「一次一道活跃题」，
    重答规则留给产品）。要改成允许重答 = 删掉 `uq_quiz_response_once`，
    但要同时想清楚「哪一条算数」，否则统计里会多出重复作答。
    """
    _answer(store, "R-1", "om_1")
    with pytest.raises(sqlite3.IntegrityError):
        _answer(store, "R-2", "om_2")


def test_the_same_student_may_answer_a_different_session(store) -> None:
    """换一道题就该能再答 —— 约束是 (session, open_id)，不是 open_id。"""
    _answer(store, "R-1", "om_1", session_id="Z-1")
    _answer(store, "R-2", "om_2", session_id="Z-2")
    assert len(_raw(store, "SELECT 1 FROM quiz_responses")) == 2


def test_unbound_answer_is_storable_without_a_student_id(store) -> None:
    """★ 未绑定的作答**存得下**（`student_id` 为空），而且 `is_correct` 也是空。

    这是刻意的：学生可能在绑定前就答了。这份作答要留着（不然他答了等于没答），
    但**不判对错、不计入统计** —— 不知道是谁，就别给他判分。
    """
    _answer(store, "R-1", "om_1", student_id=None)
    row = _raw(store, "SELECT student_id, is_correct FROM quiz_responses")[0]
    assert row[0] is None
    assert row[1] is None, "未归属的作答不许被判定"


# --------------------------------------------------------------------------
# 与删课流程的相容性
# --------------------------------------------------------------------------


def test_quiz_sessions_course_id_has_no_foreign_key(store) -> None:
    """★ `quiz_sessions.course_id` **不带外键**。

    和 `import_batches.course_id` 同一个理由（那次是一次真实回归）：
    加了外键，`Store.delete_course()` 删一门有过课堂记录的课会撞约束失败，
    把知识库的删课流程整个打回原形 —— 而那是老师天天用的路径。

    `import_batches` / `lessons` / `course_plans` 也都是裸列，照抄它们。
    """
    fks = _raw(store, "PRAGMA foreign_key_list(quiz_sessions)")
    targets = {r[2] for r in fks}
    assert "courses" not in targets, "quiz_sessions.course_id 不该有指向 courses 的外键"


def test_quiz_response_open_id_is_required_and_indexed(store) -> None:
    """`open_id` 必填，且查询路径有索引（未绑定作答要靠它捞回来）。"""
    with pytest.raises(sqlite3.IntegrityError):
        _answer(store, "R-1", "om_1", open_id=None)  # type: ignore[arg-type]
    idx = {r[1] for r in _raw(store, "PRAGMA index_list(quiz_responses)")}
    assert "idx_quiz_responses_student" in idx


# --------------------------------------------------------------------------
# CRUD：绑定
# --------------------------------------------------------------------------


def _bind(store: Store, open_id: str, *, role=BindingRole.STUDENT,
          subject_id="2023001", name="张三"):
    store.upsert_binding(FeishuBinding(
        open_id=open_id, role=role, subject_id=subject_id,
        subject_name=name, bound_at=utcnow(),
    ))


def test_a_fresh_binding_is_pending_not_confirmed(store) -> None:
    """★ 学生自报的学号一律先 `pending`。

    照评级模块那条纪律：「建议挂到谁」从不自动采纳。
    直接当已确认用，等于**任何一个人一句话就能领走别人的分数**。
    """
    _bind(store, "ou_A")
    b = store.get_binding("ou_A")
    assert b.state is BindingState.PENDING
    assert b.confirmed_at is None


def test_re_binding_does_not_reset_a_confirmed_state(store) -> None:
    """★★ 学生**再报一次**学号，不许把老师已确认的绑定打回 `pending`。

    ★ 这个 bug 的形状值得记住：**它不报错，只是权限悄悄没了。**
    老师确认过之后，学生下次随便说句话（触发一次 upsert）就回到待确认，
    而老师不会收到任何提示，只会发现"我明明确认过啊"。

    所以 `upsert_binding` 的 ON CONFLICT 里**故意不写 `state`**。
    """
    _bind(store, "ou_A")
    store.confirm_binding("ou_A", by="ou_teacher")
    assert store.get_binding("ou_A").state is BindingState.CONFIRMED

    _bind(store, "ou_A", subject_id="2023001", name="张三（改了昵称）")
    b = store.get_binding("ou_A")
    assert b.state is BindingState.CONFIRMED, "重新绑定把确认状态打回去了"
    assert b.confirmed_by == "ou_teacher"
    # 但显示名该跟着更新
    assert b.subject_name == "张三（改了昵称）"


def test_confirming_can_correct_the_student_id(store) -> None:
    """★ 老师可以在确认时**改正**学生报错的学号 —— 这正是"待确认"的意义。

    不能改正的话，`pending` 就只是个走形式的过场：
    学生报错了，老师唯一的选择是"确认一个错的"。
    """
    _bind(store, "ou_A", subject_id="2023009")          # 学生报错了
    store.confirm_binding("ou_A", by="ou_teacher", subject_id="2023001")
    assert store.get_binding("ou_A").subject_id == "2023001"


def test_only_confirmed_teachers_count(store) -> None:
    """★ 出题门槛用的是**已确认的老师**集合。

    没确认的（学生自报的、或者假扮老师的）不在里面 ——
    没有这道门槛，"谁私聊机器人谁就能给全班出题"。
    """
    _bind(store, "ou_T", role=BindingRole.TEACHER, subject_id="t-1", name="尹老师")
    assert store.teacher_open_ids() == set(), "没确认就不该算老师"
    store.confirm_binding("ou_T", by="ou_ops")
    assert store.teacher_open_ids() == {"ou_T"}


def test_a_student_binding_never_shows_up_as_a_teacher(store) -> None:
    _bind(store, "ou_S", role=BindingRole.STUDENT)
    store.confirm_binding("ou_S", by="ou_teacher")
    assert store.teacher_open_ids() == set()


# --------------------------------------------------------------------------
# CRUD：出题与活跃题
# --------------------------------------------------------------------------


def _quiz(store: Store, session_id="Z-1", class_name="计算机2301", *,
          question_id="Q-1", by="ou_teacher"):
    return store.create_quiz_session(
        session_id=session_id, class_name=class_name, question_id=question_id,
        created_by=by,
    )


def _seed_question(store: Store, question_id="Q-1", *, answer_key="B"):
    store.save_question(QuizQuestion(
        question_id=question_id, stem="快速排序的平均复杂度是？",
        kind="single_choice", options=["O(n)", "O(n log n)", "O(n²)"],
        answer_key=answer_key, kp_id="kp-1",
    ))


def test_active_quiz_never_carries_the_answer(store) -> None:
    """★★ 走完**整条存储路径**之后，学生那份里依然没有答案。

    契约层已经用类型堵死了（`StudentQuestion` 没有那个字段），
    但类型堵不住"有人把它塞进 `stem` 里"或者"store 拼错了对象"。
    这里从**真实的数据流**上再验一次。
    """
    _seed_question(store, answer_key="B")
    _quiz(store)
    active = store.get_active_quiz("计算机2301")
    dumped = active.model_dump()
    assert "answer_key" not in dumped["question"]
    assert "answer_key" not in dumped
    # 也不能出现在序列化后的字节里
    assert '"B"' not in active.model_dump_json()


def test_creating_a_quiz_supersedes_the_previous_one(store) -> None:
    """★ 出第二题时旧题被关掉 —— 用户拍板的「新题顶掉旧题」。"""
    _seed_question(store)
    assert _quiz(store, "Z-1") is None, "第一题没有旧题可顶"
    superseded = _quiz(store, "Z-2")
    assert superseded == "Z-1"
    assert store.get_active_quiz("计算机2301").quiz_id == "Z-2"
    # 旧题还在（历史不能删），只是关了
    assert len(_raw(store, "SELECT 1 FROM quiz_sessions")) == 2


def test_supersede_is_scoped_to_the_class(store) -> None:
    """顶掉只影响**同一个班**。别的班在上别的课，不该被殃及。"""
    _seed_question(store)
    _quiz(store, "Z-1", "计算机2301")
    assert _quiz(store, "Z-2", "计算机2302") is None, "别班的题不该被顶"
    assert store.get_active_quiz("计算机2301").quiz_id == "Z-1"
    assert store.get_active_quiz("计算机2302").quiz_id == "Z-2"


def test_no_active_quiz_returns_none(store) -> None:
    """没出题时返回 None（不是抛异常）—— 这是**正常状态**，
    学生私聊时机器人要回一句"现在没有题目"，而不是 500。"""
    assert store.get_active_quiz("计算机2301") is None


def test_closing_frees_the_class(store) -> None:
    _seed_question(store)
    _quiz(store, "Z-1")
    assert store.close_quiz("Z-1") is True
    assert store.get_active_quiz("计算机2301") is None
    assert store.close_quiz("Z-1") is False, "重复关闭应当返回 False"


# --------------------------------------------------------------------------
# CRUD：作答归属
# --------------------------------------------------------------------------


def _record(store: Store, answer_id, message_id, *, open_id="ou_S",
            session_id="Z-1", student_id=None, correct=None):
    store.record_answer(QuizAnswer(
        answer_id=answer_id, session_id=session_id, question_id="Q-1",
        open_id=open_id, student_id=student_id, raw_answer="B", normalized="B",
        is_correct=correct, answered_at=utcnow(), message_id=message_id,
    ))


def test_answers_before_binding_are_kept_but_not_counted(store) -> None:
    """★ 绑定之前答的，**留着但不计分**。

    - 留着：不然他答了等于没答
    - 不计分：不知道是谁，就别给他判分 —— 判了就要计入统计，
      而那是"某个学生被记了一次他自己都不知道的作答"
    """
    _seed_question(store)
    _quiz(store)
    _record(store, "R-1", "om_1")           # 还没绑定

    assert len(store.list_answers("Z-1")) == 1
    assert store.list_answers("Z-1", attributed_only=True) == [], "未归属的不许进统计"
    assert store.get_answer("Z-1", "ou_S").is_attributed is False


def test_adopt_backfills_after_confirmation(store) -> None:
    """★ 绑定确认后，之前那些作答被归到学生名下。"""
    _seed_question(store)
    _quiz(store)
    _record(store, "R-1", "om_1")

    assert store.unattributed_answers("ou_S")[0].answer_id == "R-1"
    assert store.adopt_answers("ou_S", "2023001") == 1
    assert store.unattributed_answers("ou_S") == []

    a = store.get_answer("Z-1", "ou_S")
    assert a.student_id == "2023001"
    assert a.is_attributed is True
    assert len(store.list_answers("Z-1", attributed_only=True)) == 1


def test_adopt_does_not_judge(store) -> None:
    """★ 回填**只负责归属**，不越界判对错。

    判分要拿题目的正确答案，那是**服务层**的事（它才知道答案）。
    store 在这里偷偷判一下的后果是：判分逻辑散在两处，
    改了一处漏一处 —— 而症状是"同一个学生，两条路径给出不同的对错"。
    """
    _seed_question(store)
    _quiz(store)
    _record(store, "R-1", "om_1")
    store.adopt_answers("ou_S", "2023001")
    assert store.get_answer("Z-1", "ou_S").is_correct is None, "store 不该判分"


def test_setting_correct_is_separate_and_tristate(store) -> None:
    """补判走 `set_answer_correct`，且**未判 ≠ 答错**。"""
    _seed_question(store)
    _quiz(store)
    _record(store, "R-1", "om_1", student_id="2023001")
    assert store.get_answer("Z-1", "ou_S").is_correct is None
    store.set_answer_correct("R-1", False)
    assert store.get_answer("Z-1", "ou_S").is_correct is False


def test_class_size_comes_from_the_roster(store) -> None:
    """★ 统计的分母来自**名册**，不是"答题人数"。

    用答题人数当分母的话，正确率永远是「答对 / 答了的人」，
    **缺勤的人在分母里凭空消失** —— 全班都答对时看起来 100% 漂亮，
    而实际上有三分之一的人没参与。
    """
    _seed_question(store)
    _quiz(store)
    with store.write() as conn:
        for sid in ("2023001", "2023002", "2023003"):
            conn.execute(
                "INSERT INTO students (student_id, name, class_name, created_at,"
                " updated_at) VALUES (?,?,?,?,?)",
                (sid, "学生" + sid[-1], "计算机2301", _NOW, _NOW),
            )
    assert store.count_class_students("计算机2301") == 3
    assert store.count_class_students("别的班") == 0


def test_list_sessions_exposes_closed_at(store) -> None:
    """★ `list_sessions` 要带上 `closed_at` —— 工作台靠它区分
    「还开着的题」和「历史题」。

    少了它，页面分不出「另一道还开着」和「那是上节课的」，
    而两者对老师的意义完全不同（一个是要留意的并发，一个是历史）。
    """
    _seed_question(store)
    _quiz(store, "Z-1")
    assert store.list_quiz_sessions()[0].closed_at is None, "开着的该是 None"

    store.close_quiz("Z-1")
    assert store.list_quiz_sessions()[0].closed_at is not None, "关掉之后要有时间"


def test_get_active_quiz_never_reports_a_closed_one(store) -> None:
    """反向守卫：`get_active_quiz` 找的是**开着的那道**，它的 `closed_at` 该是 None。"""
    _seed_question(store)
    _quiz(store, "Z-1")
    active = store.get_active_quiz("计算机2301")
    assert active is not None and active.closed_at is None
