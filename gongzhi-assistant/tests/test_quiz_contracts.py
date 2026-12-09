"""飞书私聊作答的契约守卫（`contracts/classroom.py` 2026-10-12 新增那一段）。

纯契约测试：**不碰 store、不碰网络、不造 fixture**。

## ★ 这份测试里最值钱的一条

`test_student_question_has_no_answer_field_at_all` —— 它守的不是"记得清空答案"，
而是"**答案在类型上根本不存在**"。

因为"记得清空"这种保证会随着一次重构、一条新路径、一个赶时间的下午而失效，
**而且失效时不报错**：只是学生提前看到了答案。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from contracts.classroom import (
    ActiveQuiz,
    AnswerNotUnderstood,
    AnswerOutcome,
    BindingRole,
    BindingState,
    FeishuBinding,
    NoActiveQuiz,
    NotBound,
    QuizAnswer,
    QuizQuestion,
    QuizSession,
    StudentQuestion,
)
from contracts.common import CourseRef, Term

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)


def _question(**over) -> QuizQuestion:
    base = dict(
        question_id="q-1",
        stem="快速排序的平均时间复杂度是？",
        kind="single_choice",
        options=["O(n)", "O(n log n)", "O(n²)"],
        answer_key="B",
        kp_id="kp-1",
        source_doc_id="doc-9",
        time_limit_s=120,
    )
    base.update(over)
    return QuizQuestion(**base)


# ── ★ 答案泄漏是**结构上不可能**的 ────────────────────────────────

def test_student_question_has_no_answer_field_at_all() -> None:
    """学生版**连字段都没有** —— 不是"值为空"，是根本不存在。

    如果哪天有人图省事让它继承 `QuizQuestion`、或者复用同一个模型，
    这条会红。**红得越早越好**：泄漏一旦发生是静默的。
    """
    assert "answer_key" not in StudentQuestion.model_fields
    for leaky in ("answer_key", "answer", "key", "solution"):
        assert leaky not in StudentQuestion.model_fields, (
            "StudentQuestion 出现了疑似答案字段 %r" % leaky
        )


def test_student_question_serializes_without_the_answer() -> None:
    """★ 真正发出去的是**序列化后的字节**，所以这里查的是序列化结果。

    只查字段名不够：有人可能塞进 `options` 或 `stem` 里。
    """
    full = _question(answer_key="B")
    payload = StudentQuestion.from_quiz_question(full).model_dump_json()
    # 题干里本来就含 "O(n log n)"，所以"有没有 B"要挑不可能出现的形式查
    assert '"answer_key"' not in payload
    assert '"B"' not in payload, "序列化里出现了标准答案的取值"


#: `QuizQuestion` 里**不该给学生**的字段，逐个说明理由。
#: ★ 新给 `QuizQuestion` 加字段时，这条会逼你做一次决定：它安全吗？
_TEACHER_ONLY = {
    "answer_key",      # 就是答案本身
    "kp_id",           # 知识点归属，学生不需要；且会把内部编号带出去
    "source_doc_id",   # 知识库内部 doc_id，不该出盒
}


def test_student_question_covers_every_safe_field_of_the_full_question() -> None:
    """学生版的字段 == 完整题目去掉「不外发字段」的那一份。

    ★ 钉的是**漂移**：将来给 `QuizQuestion` 加了 `image_url` 这类展示字段，
    忘了同步到 `StudentQuestion`，学生那边就**少看到一块**——
    不报错，只是题目缺内容，老师也不知道为什么学生答非所问。

    这条红了有两个正确反应：同步字段，**或者**把它加进 `_TEACHER_ONLY` 并说明理由。
    """
    safe = set(QuizQuestion.model_fields) - _TEACHER_ONLY
    assert set(StudentQuestion.model_fields) == safe, (
        "学生版与完整题目的字段对不上：\n"
        "  只在完整题目里：%s\n  只在学生版里：%s"
        % (sorted(safe - set(StudentQuestion.model_fields)),
           sorted(set(StudentQuestion.model_fields) - safe))
    )


def test_from_quiz_question_copies_values_not_references() -> None:
    """`options` 必须**拷贝**，不能把同一个 list 对象递过去。

    否则老师之后改了题目的选项，学生手上那道的题面跟着变——
    而学生会以为自己记错了。
    """
    full = _question()
    sq = StudentQuestion.from_quiz_question(full)
    assert sq.options == full.options
    assert sq.options is not full.options
    full.options.append("O(n!)")
    assert "O(n!)" not in sq.options


# ── 减速带 ────────────────────────────────────────────────────────

def test_quiz_session_feeds_rating_still_defaults_to_false() -> None:
    """★ 课堂作答默认**不进**评级。

    这是 PRD 6.2 重写时定下的减速带（`contracts/classroom.py` 文件头）。
    私聊形态**不改它**——换了入口不等于换了性质。
    """
    session = QuizSession(
        quiz_id="z-1", session_id="s-1",
        course=CourseRef(course_id="c-1", name="数据结构", term=Term(year=2026, half=1)),
        started_at=NOW,
    )
    assert session.feeds_rating is False


# ── 枚举取值集合（钉死，加值要显式决定）─────────────────────────────

def test_binding_roles_are_exactly_teacher_and_student() -> None:
    assert {r.value for r in BindingRole} == {"teacher", "student"}


def test_binding_states_are_exactly_the_three() -> None:
    assert {s.value for s in BindingState} == {"pending", "confirmed", "revoked"}


def test_bindings_default_to_pending_not_confirmed() -> None:
    """★ 默认必须是 `PENDING`。

    照评级模块那条纪律：**「建议挂到谁」从不自动采纳**。
    学生自报的学号直接当已确认用，等于让任何一个人一句话就能领走别人的分数。
    """
    b = FeishuBinding(open_id="ou_x", role=BindingRole.STUDENT,
                      subject_id="2023001", bound_at=NOW)
    assert b.state is BindingState.PENDING
    assert b.confirmed_at is None
    assert b.confirmed_by is None


# ── 「没判」≠「答错」 ──────────────────────────────────────────────

def test_unjudged_is_not_the_same_as_wrong() -> None:
    """★ `is_correct=None`（没判）与 `False`（判了，答错）必须分得开。

    混成一样的后果：未绑定的作答被当成"答错"计入正确率，
    于是**班里凭空多出一个答错的人**，而没人知道他是谁。

    与 `edit_stats`、评级零样本那两条是同一个纪律：
    **`None` 与 `0`／`False` 不是一回事。**
    """
    undecided = AnswerOutcome(accepted=False, is_correct=None, reason="还没绑定")
    wrong = AnswerOutcome(accepted=True, is_correct=False)

    assert undecided.is_correct is None
    assert wrong.is_correct is False
    assert undecided.is_correct is not wrong.is_correct

    # 默认值也必须是 None：忘了传 ≠ 判了"错"
    assert AnswerOutcome(accepted=True).is_correct is None


def test_answer_outcome_has_no_field_for_the_correct_answer() -> None:
    """判定结果里**不给"正确答案"留位置**。

    留了它迟早会被拼进发给学生的那条消息里——和 `StudentQuestion` 同一个理由。
    """
    for leaky in ("answer_key", "correct_answer", "expected"):
        assert leaky not in AnswerOutcome.model_fields


# ── 未归属的作答 ──────────────────────────────────────────────────

def _answer(**over) -> QuizAnswer:
    base = dict(
        answer_id="a-1", session_id="s-1", question_id="q-1", open_id="ou_s",
        raw_answer="A", answered_at=NOW, message_id="om_1",
    )
    base.update(over)
    return QuizAnswer(**base)


def test_student_id_is_optional_so_an_unbound_answer_is_storable() -> None:
    """★ `student_id` **可空** —— 学生可能在绑定之前就答题了。

    ⚠️ 但**不能**给它一个占位值（比如拿 `open_id` 当学号）：那个占位值
    迟早会被当成真的学号用，而那时它已经混进统计了。

    可空 + `is_attributed` 表达"还没归属"，是唯一诚实的形状。
    """
    assert QuizAnswer.model_fields["student_id"].is_required() is False
    assert _answer().student_id is None
    assert _answer(student_id="2023001").student_id == "2023001"


def test_is_attributed_tracks_the_student_id() -> None:
    """★ `is_attributed` 是「这条能不能进统计」的唯一判据。

    统计层不许自己去写 `student_id is not None` —— 那样哪天判据变了
    （比如要求绑定必须 `CONFIRMED`）就得满仓找。判据只在一个地方。
    """
    assert _answer().is_attributed is False
    assert _answer(student_id="2023001").is_attributed is True


def test_unattributed_answer_cannot_be_judged() -> None:
    """★ 没归属的作答**不许判对错** —— 契约要先把这条路留出来。

    判了就要计入统计，而计入统计意味着某个学生被记了一次
    **他自己都不知道的作答**。真正的拦截在服务层；
    这里钉的是"`is_correct` 必须可空"，否则想不判都表达不出来。
    """
    assert _answer().is_correct is None
    assert QuizAnswer.model_fields["is_correct"].is_required() is False


def test_answer_message_id_is_required() -> None:
    """`message_id` 必填 —— 它是幂等键（飞书事件是「至少一次」）。

    可空的话，重推的消息会找不到去重的依据，同一个学生被记两次作答。
    """
    with pytest.raises(Exception):
        QuizAnswer(answer_id="a-1", session_id="s-1", question_id="q-1",
                   open_id="ou_s", raw_answer="A", answered_at=NOW)  # type: ignore[call-arg]


# ── 活跃题目 ──────────────────────────────────────────────────────

def test_active_quiz_exposes_the_student_facing_question_type() -> None:
    """活跃题里的 `question` 必须是 `StudentQuestion`（不含答案）。

    注释里的约定不算数，**类型算数**。
    """
    field = ActiveQuiz.model_fields["question"]
    assert field.annotation is StudentQuestion

    quiz = ActiveQuiz(
        quiz_id="z-1", class_name="计算机2301",
        question=StudentQuestion.from_quiz_question(_question()),
        launched_by="ou_teacher", started_at=NOW,
    )
    assert "answer_key" not in quiz.model_dump()["question"]


# ── 领域异常 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("exc", [NoActiveQuiz, NotBound, AnswerNotUnderstood])
def test_domain_exceptions_are_catchable_plain_exceptions(exc) -> None:
    """三个都是**普通 Exception**，路由层才能按它翻状态码。

    ⚠️ 不能是 `pydantic.ValidationError` 那种：路由抓不到，会漏成 500。
    """
    assert issubclass(exc, Exception)
    assert not issubclass(exc, BaseExceptionGroup)
    raise_exc = exc("测试")
    assert "测试" in str(raise_exc)
