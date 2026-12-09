"""私聊作答的编排（`edge/quiz.py`）：归一、判分、全链路。

## 这份测试最想守住的一句话

**归不了就问回去，绝不猜。**

因为"猜"的失败是**静默**的：学生答对了被判错，而他不知道自己哪里错；
老师看到的是一个"答错的人"，也不会去查。

所以下面每条归一测试都用同一个形状：
`归一结果 == 期望` **或者** `归一结果 is None`（问回去）。
**没有第三种可接受的结果** —— 尤其没有"猜一个差不多的"。
"""

from __future__ import annotations

import sqlite3

import pytest

from contracts.classroom import (
    ActiveQuiz,
    BindingRole,
    BindingState,
    FeishuBinding,
    QuizQuestion,
)
from contracts.kb import utcnow
from edge.quiz import (
    AlreadyAnswered,
    NotATeacher,
    QuizStudio,
    StudentNotFound,
    judge_answer,
    normalize_answer,
)
from edge.store import Store


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------

CLASS = "计算机2301"
TEACHER = "ou_teacher"


@pytest.fixture()
def store(tmp_path) -> Store:
    s = Store(tmp_path)
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def studio(store) -> QuizStudio:
    now = utcnow().isoformat()
    with store.write() as conn:
        for sid, name in (("2023001", "张三"), ("2023002", "李四"),
                          ("2023003", "王五")):
            conn.execute(
                "INSERT INTO students (student_id, name, class_name, created_at,"
                " updated_at) VALUES (?,?,?,?,?)", (sid, name, CLASS, now, now))
        # 一个**已确认**的老师（出题门槛靠它）
        conn.execute(
            "INSERT INTO feishu_bindings (open_id, role, subject_id, subject_name,"
            " state, bound_at, confirmed_at, confirmed_by)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (TEACHER, "teacher", "t-1", "尹老师", "confirmed", now, now, "ou_ops"))
    return QuizStudio(store)


def _single(**over) -> QuizQuestion:
    base = dict(question_id="Q-1", stem="快速排序的平均复杂度是？",
                kind="single_choice", options=["O(n)", "O(n log n)", "O(n²)"],
                answer_key="B")
    base.update(over)
    return QuizQuestion(**base)


def _ask(studio: QuizStudio, **over) -> ActiveQuiz:
    base = dict(teacher_open_id=TEACHER, class_name=CLASS,
                stem="快速排序的平均复杂度是？", kind="single_choice",
                options=["O(n)", "O(n log n)", "O(n²)"], answer_key="B")
    base.update(over)
    return studio.ask(**base)


# ==========================================================================
# 归一 —— 这条链路上最容易出错、也最值得测的一段
# ==========================================================================

@pytest.mark.parametrize("raw", [
    "B", "b", "Ｂ",            # 大小写 + 全角（中文输入法打出来就是全角）
    "选B", "选 B", "答案是B", "我选b", "答B",
    "第二个", "第2个", "第 2 个", "第二项",
    "  B  ", "B。",             # 带标点、带空白
])
def test_single_choice_forms_that_must_all_normalize_to_B(raw) -> None:
    """★ 这些都**必须**归成 `B` —— 学生用什么写法不该影响判分。"""
    assert normalize_answer(raw, _single()) == "B"


@pytest.mark.parametrize("raw", [
    "那个排得快的", "O(n log n)", "2", "B 和 C", "不知道", "", "   ",
    "D",        # 没这个选项（只有 3 个）
    "Z",
])
def test_answers_we_must_not_guess(raw) -> None:
    """★★ 这些**必须**返回 `None`（问回去），不许猜一个。

    每一条都是真实会出现的说法，而猜错的代价是
    **学生答对了被判错、且他不知道为什么**。

    ⚠️ 尤其 `"2"`：学生可能是想说"第 2 个"，也可能是想说选项内容是 2。
    分不清就问回去 —— 这不是偷懒，是**不替学生做决定**。
    """
    assert normalize_answer(raw, _single()) is None


def test_a_letter_beyond_the_options_is_rejected() -> None:
    """选了一个不存在的选项 —— 归不了。

    ⚠️ 不能"夹"到最后一个选项上：那等于**把学生的答案改成另一个**。
    """
    q = _single(options=["甲", "乙"])       # 只有两个选项
    assert normalize_answer("C", q) is None
    assert normalize_answer("B", q) == "B"


@pytest.mark.parametrize("raw,expected", [
    ("对", "T"), ("对的", "T"), ("正确", "T"), ("是", "T"), ("√", "T"),
    ("错", "F"), ("错的", "F"), ("错误", "F"), ("不对", "F"),
    ("不正确", "F"), ("不是", "F"), ("×", "F"),
])
def test_true_false_words(raw, expected) -> None:
    q = QuizQuestion(question_id="Q-2", stem="x", kind="true_false",
                     options=["正确", "错误"], answer_key="对")
    assert normalize_answer(raw, q) == expected


@pytest.mark.parametrize("raw", ["对，不对", "不", "也许", "看情况", ""])
def test_ambiguous_true_false_asks_back(raw) -> None:
    """★ 自相矛盾的、说不清的，一律问回去。

    「对，不对」两个信号都在 —— 猜哪个都是**替学生做决定**，
    而学生在气头上说的这句话，本来就该被问一次。
    """
    q = QuizQuestion(question_id="Q-2", stem="x", kind="true_false",
                     options=["正确", "错误"], answer_key="对")
    assert normalize_answer(raw, q) is None


def test_negated_words_are_not_fooled_by_their_own_positive_substring() -> None:
    """★★ 「不对」「不正确」**自身含有**肯定字，不能只按"包含"匹配。

    ★ 这是冒烟测逼出来的真 bug：第一版里「不正确」命中了 `"正确"` ⟹ 归成 `T`，
    于是**学生答对却被判错**。修法是先把否定词挖掉再看肯定词。
    """
    q = QuizQuestion(question_id="Q-2", stem="x", kind="true_false",
                     options=["正确", "错误"], answer_key="对")
    assert normalize_answer("不正确", q) == "F"
    assert normalize_answer("不对", q) == "F"
    assert normalize_answer("不正确的", q) == "F"

    # ⚠️ **已知的边界**：「不正确的是」归不了（返回 None）。
    #    因为挖掉「不正确」之后剩个「是」，而「是」既可能是系动词
    #    也可能是学生在回答"是"。**分不清就问回去** ——
    #    None 这一侧是安全的（不会判错），只是多问一句。
    assert normalize_answer("不正确的是", q) is None


@pytest.mark.parametrize("raw", ["AC", "a c", "A、C", "CA", "选A和C", "A,C", "A C"])
def test_multi_choice_forms(raw) -> None:
    q = QuizQuestion(question_id="Q-3", stem="x", kind="multi_choice",
                     options=["甲", "乙", "丙"], answer_key="AC")
    assert normalize_answer(raw, q) == "AC"


def test_multi_choice_collects_all_ordinals() -> None:
    """★★ 「第一个和第三个」→ `AC`，**不是** `A`。

    ★ 也是冒烟测逼出来的：第一版只 `search` 第一个序数，
    学生答 AC 被记成 A ⟹ **答对判错**。

    多选场景下"只取第一个"是最坏的一种错：它看起来像个合理答案。
    """
    q = QuizQuestion(question_id="Q-3", stem="x", kind="multi_choice",
                     options=["甲", "乙", "丙"], answer_key="AC")
    assert normalize_answer("第一个和第三个", q) == "AC"
    assert normalize_answer("第二和第三个", q) == "BC"
    assert normalize_answer("第三个", q) == "C"


def test_multi_choice_order_does_not_matter() -> None:
    """`CA` 和 `AC` 是同一个答案 —— 排序后比。"""
    q = QuizQuestion(question_id="Q-3", stem="x", kind="multi_choice",
                     options=["甲", "乙", "丙"], answer_key="AC")
    assert normalize_answer("CA", q) == normalize_answer("AC", q) == "AC"


def test_judging_is_tristate() -> None:
    """★★ `None`（判不了）与 `False`（答错）必须分得开。

    混了的后果：**班里凭空多出一个答错的人**，而且没人知道他是谁。
    这和 `edit_stats` 的「分母为 0 给 None」、评级的「零样本不是 0 分」
    是同一条纪律。
    """
    q = _single()
    assert judge_answer(q, "B") is True
    assert judge_answer(q, "A") is False
    assert judge_answer(q, None) is None          # 归不了
    assert judge_answer(_single(answer_key=None), "B") is None   # 没标准答案
    assert judge_answer(_single(kind="short_answer", answer_key="随便"), "随便") is None


# ==========================================================================
# 出题
# ==========================================================================

def test_only_a_confirmed_teacher_can_ask(studio) -> None:
    """★ 不是已确认的老师，出不了题。

    没有这道门槛，"谁私聊机器人谁就能给全班出题"。
    """
    with pytest.raises(NotATeacher):
        _ask(studio, teacher_open_id="ou_stranger")


def test_a_pending_teacher_still_cannot_ask(store, studio) -> None:
    """★★ 光"表里有这条记录"不算老师 —— 必须是**已确认**的。

    学生自报的那条也在同一张表里；按"表里有"判断的话，
    任何报过一次学号的人都能给全班出题。
    """
    store.upsert_binding(FeishuBinding(
        open_id="ou_wannabe", role=BindingRole.TEACHER, subject_id="t-9",
        bound_at=utcnow()))
    assert store.get_binding("ou_wannabe").state is BindingState.PENDING
    with pytest.raises(NotATeacher):
        _ask(studio, teacher_open_id="ou_wannabe")


def test_asking_a_second_question_supersedes_the_first(studio) -> None:
    """★ 用户拍板的「新题顶掉旧题」。"""
    one = _ask(studio)
    two = _ask(studio, stem="第二题")
    assert studio.store.get_active_quiz(CLASS).quiz_id == two.quiz_id
    assert one.quiz_id != two.quiz_id
    # 旧题还在库里（历史不能删）
    assert len(studio.store.list_quiz_sessions(class_name=CLASS)) == 2


def test_a_question_whose_own_answer_is_unreadable_is_rejected(studio) -> None:
    """★ 出题时就把标准答案归一化一遍 —— **现在发现比上课时发现好**。

    标准答案写成一句人话（而不是选项字母）是很容易犯的错，
    而它的症状是**全班都判错**，老师要到看统计时才发现 ——
    那时候已经没法补救了（学生答都答完了）。

    ⚠️ 注意「第二个」**不算**归不了：选项够多时它是合法的（→ `B`）。
    这里用的是真正读不出来的那种。
    """
    with pytest.raises(Exception) as ei:
        _ask(studio, answer_key="选那个对的吧", options=["甲", "乙"])
    assert "标准答案" in str(ei.value)


def test_asking_a_class_with_no_students_is_refused(studio) -> None:
    """★★ 给一个**名册里没有的班**出题必须被拒绝。

    ★ 这条钉的是一次真实踩坑：老师在飞书里给「计算机2301」出题，
    而名册里那个班叫「计算机科学与技术2301班」。**那道题挂了一整天，
    没有一个人能答**（学生按自己的班级找题，找不到这个班），
    而老师会一直等——**整条链不报任何错**。

    静默失败里最坏的一种：它把"你这道题永远不会有人答"说成了"出题成功"。

    ★ 报错里**要带上现有的班级名**——老师照着改一个字就行，
    而不是去猜"到底是哪个名字错了"。
    """
    from edge.quiz import UnknownClass

    # ⚠️ 用**真不存在**的名字。fixture 里的班级就叫 `CLASS`（"计算机2301"），
    #    拿它来测会变成"真班被误伤"，测的方向正好相反。
    with pytest.raises(UnknownClass) as ei:
        _ask(studio, class_name="计算机科学与技术2301班")
    message = str(ei.value)
    assert "没有" in message and CLASS in message, (
        "报错要带上现有班级名，老师才知道该改成什么：%s" % message
    )


def test_asking_a_real_class_still_works(studio) -> None:
    """反向守卫：真班不许被这条校验误伤。"""
    assert _ask(studio).class_name == CLASS


def test_a_class_with_students_but_no_name_is_not_offerable(studio, store) -> None:
    """名册里 `class_name` 为空的学生**不算一个班**（不该出现在可出题列表里）。"""
    with store.write() as conn:
        conn.execute(
            "INSERT INTO students (student_id, name, class_name, created_at,"
            " updated_at) VALUES (?,?,?,?,?)",
            ("9999999", "无班学生", None, "2026-01-01", "2026-01-01"))
    assert None not in store.list_classes()
    assert "" not in store.list_classes()


def test_the_active_quiz_never_carries_the_answer(studio) -> None:
    """学生拿到的那道题里，**没有答案**（走完整条编排路径再验一次）。"""
    active = _ask(studio)
    assert "answer_key" not in active.question.model_dump()
    assert '"B"' not in active.model_dump_json()


# ==========================================================================
# 学生侧全链路
# ==========================================================================

def test_binding_requires_a_student_id_in_the_roster(studio) -> None:
    """★ 学号必须先在名册里 —— 错了的话**后面每一步都会错**。

    班级错 ⟹ 题错 ⟹ 分数记到别人头上。而且**最糟的是它不报错**。
    """
    with pytest.raises(StudentNotFound):
        studio.bind_student(open_id="ou_A", subject_id="9999999")


def test_unconfirmed_student_may_answer_but_is_not_scored(studio, store) -> None:
    """★★ 绑定还没被老师确认：**能答、留着、但不计分**。

    - 能答：不然老师没确认之前全班都卡住，第一节课根本没法用
    - 不计分：这是那道「别人替我报学号」的闸门 —— 分数不能凭一句话就归属
    """
    active = _ask(studio)
    studio.bind_student(open_id="ou_A", subject_id="2023001", display_name="张三")

    out = studio.submit(open_id="ou_A", raw_answer="B", message_id="om_1")
    assert out.accepted is True
    assert out.is_correct is None, "未确认就不该判分"
    assert "确认" in (out.reason or "")

    answer = store.get_answer(active.quiz_id, "ou_A")
    assert answer.normalized == "B"        # 归一了（留着给人看）
    assert answer.is_correct is None       # 但没判
    assert answer.is_attributed is False


def test_confirming_backfills_and_rejudges(studio, store) -> None:
    """★★ 老师确认后，**回填 + 补判**。

    ★ 少了"补判"这一步的后果是**学生答对了却永远拿不到分**：
    作答挂着"未判"，而统计只看已判的 —— 谁都不知道为什么。

    （这条是 `confirm_student` 里那句"回填之后要补判"的守卫。）
    """
    active = _ask(studio)
    studio.bind_student(open_id="ou_A", subject_id="2023001")
    studio.submit(open_id="ou_A", raw_answer="B", message_id="om_1")
    assert store.get_answer(active.quiz_id, "ou_A").is_correct is None

    n = studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_A")
    assert n == 1, "应当回填 1 条"

    answer = store.get_answer(active.quiz_id, "ou_A")
    assert answer.is_attributed is True
    assert answer.is_correct is True, "回填之后必须补判，否则答对了也没分"


def test_a_confirmed_student_is_scored_immediately(studio) -> None:
    _ask(studio)
    studio.bind_student(open_id="ou_B", subject_id="2023002")
    studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_B")
    out = studio.submit(open_id="ou_B", raw_answer="选 C", message_id="om_2")
    assert out.normalized == "C"
    assert out.is_correct is False


def test_redelivery_is_idempotent(studio, store) -> None:
    """★ 飞书事件是「至少一次」，同一条会重推。

    重推**不该报错**（那是正常现象），也不该落成两条 ——
    落两条的话，参与人数和正确率**从此都是错的**。
    """
    active = _ask(studio)
    studio.bind_student(open_id="ou_B", subject_id="2023002")
    studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_B")

    first = studio.submit(open_id="ou_B", raw_answer="B", message_id="om_x")
    again = studio.submit(open_id="ou_B", raw_answer="B", message_id="om_x")
    assert again.is_correct == first.is_correct
    assert len(store.list_answers(active.quiz_id)) == 1, "重推落成了两条"


def test_answering_twice_is_rejected(studio) -> None:
    """首次为准（用户 2026-10-12 未拍板重答规则，按推荐默认）。"""
    _ask(studio)
    studio.bind_student(open_id="ou_B", subject_id="2023002")
    studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_B")
    studio.submit(open_id="ou_B", raw_answer="B", message_id="om_1")
    with pytest.raises(AlreadyAnswered):
        studio.submit(open_id="ou_B", raw_answer="A", message_id="om_2")


def test_an_unreadable_answer_is_recorded_but_not_judged(studio, store) -> None:
    """★ 归不了：**落库**（留痕，老师能看到学生说了什么）**但不判**。

    不落库的话，老师永远不知道学生答了什么，也就没法发现
    "这个人每次都说不清楚"这类问题。
    """
    active = _ask(studio)
    studio.bind_student(open_id="ou_B", subject_id="2023002")
    studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_B")

    out = studio.submit(open_id="ou_B", raw_answer="那个排得快的", message_id="om_1")
    assert out.is_correct is None
    assert "没看懂" in (out.reason or "")

    answer = store.get_answer(active.quiz_id, "ou_B")
    assert answer.raw_answer == "那个排得快的"
    assert answer.normalized is None
    assert answer.is_correct is None


def test_submitting_without_a_binding_is_refused(studio) -> None:
    """没绑定就答题 → 明确告诉他要先报学号（不是 500）。"""
    _ask(studio)
    with pytest.raises(Exception) as ei:
        studio.submit(open_id="ou_stranger", raw_answer="B", message_id="om_1")
    assert "学号" in str(ei.value)


def test_submitting_with_no_active_quiz_is_refused(studio) -> None:
    """没出题时答 → 「现在没有题目」。

    这两条都是**正常状态**，不是错误 —— 机器人要能区分，
    不然学生看到的是一个吓人的报错。
    """
    from edge.quiz import NoActiveQuiz
    studio.bind_student(open_id="ou_B", subject_id="2023002")
    with pytest.raises(NoActiveQuiz):
        studio.submit(open_id="ou_B", raw_answer="B", message_id="om_1")


# ==========================================================================
# 统计
# ==========================================================================

def test_the_denominator_is_the_roster_not_the_respondents(studio, store) -> None:
    """★★ 正确率的分母是**名册人数**。

    用答题人数当分母的话，正确率永远是「答对 / 答了的人」——
    全班三分之一没来，只要来的都答对了，看起来还是 100%。
    **缺勤的人在分母里凭空消失。**
    """
    active = _ask(studio)
    for open_id, sid in (("ou_A", "2023001"), ("ou_B", "2023002")):
        studio.bind_student(open_id=open_id, subject_id=sid)
        studio.confirm_student(teacher_open_id=TEACHER, open_id=open_id)
    studio.submit(open_id="ou_A", raw_answer="B", message_id="om_1")   # 对
    studio.submit(open_id="ou_B", raw_answer="A", message_id="om_2")   # 错

    stats = studio.stats(active.quiz_id)
    assert stats.total_students == 3, "名册 3 人（王五没来）"
    assert stats.responded_students == 2


def test_unattributed_answers_do_not_show_up_in_stats(studio) -> None:
    """★ 未确认的作答**不进统计** —— 那正是"待确认"的意义。"""
    active = _ask(studio)
    studio.bind_student(open_id="ou_A", subject_id="2023001")
    studio.submit(open_id="ou_A", raw_answer="B", message_id="om_1")

    stats = studio.stats(active.quiz_id)
    assert stats.responded_students == 0, "没确认的不能算参与"
    assert stats.by_student == []


def test_stats_separate_no_answer_from_a_wrong_answer(studio) -> None:
    """★ 归不了的作答在统计里**不算答错**。

    算成答错的话，老师会以为"这个知识点学生没掌握"，
    而实际上**只是学生没说清楚** —— 两件事的处置完全不同。
    """
    active = _ask(studio)
    studio.bind_student(open_id="ou_A", subject_id="2023001")
    studio.confirm_student(teacher_open_id=TEACHER, open_id="ou_A")
    studio.submit(open_id="ou_A", raw_answer="那个排得快的", message_id="om_1")

    stats = studio.stats(active.quiz_id)
    assert stats.responded_students == 1, "他确实参与了"
    row = stats.by_student[0]
    assert row.answered_count == 1
    assert row.correct_count == 0
    assert row.correct_rate is None, "一条都没判出来，正确率应当是 None 不是 0"
