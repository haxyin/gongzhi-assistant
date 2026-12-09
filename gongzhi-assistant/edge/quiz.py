"""课中私聊作答的编排（v5）。

形态见 `实施计划-M2-课堂私聊作答.md` §3.5：**学生主动私聊机器人** →
机器人按 `open_id` 认人 → 给当前活跃题 → 收答案 → 归一 → 判分 → 统计。

## 这一层只做三件事，别的都不做

1. **归一**（学生说的那句话 → 选项字母）
2. **判分**（客观题纯规则，无 LLM、无网络）
3. **编排**（认人 → 给题 → 落库 → 归属）

⚠️ 它**不碰**飞书 API，也**不碰** HTTP —— 那些是 `interfaces/` 与 `web/` 的事。
这样归一与判分可以**完全离线地测**，而它们恰恰是最容易出错、也最值得测的部分。

## ★ 两条贯穿全篇的纪律

**① 归不了就问回去，绝不猜。**
学生说「选 A」和「A」是一回事；说「那个排得快的」不是。
把后者硬塞成某个选项，等于**替学生答错**，而学生会以为自己答对了。

**② 不知道是谁，就不判分。**
未归属的作答（绑定还没被老师确认）**留着但不计入统计**。
"""
from __future__ import annotations

import re
import unicodedata

from contracts.classroom import (
    ActiveQuiz,
    AnswerNotUnderstood,
    AnswerOutcome,
    BindingRole,
    BindingState,
    FeishuBinding,
    LiveDashboard,
    NoActiveQuiz,
    NotBound,
    QuizAnswer,
    QuizAnswerView,
    QuizQuestion,
    StudentParticipation,
)
from contracts.kb import utcnow
from edge.store import Store, default_data_dir

# --------------------------------------------------------------------------
# 归一
# --------------------------------------------------------------------------

#: 判断题的「对」/「错」说法。**只收明确的**，模棱两可的一律归不了。
_TRUE_WORDS = frozenset({
    "对", "对的", "正确", "是", "√", "v", "true", "t", "yes", "y", "ture",
})
#: ★ 否定词里**必须显式列出含肯定字的那些**：「不对」「不正确」「错的」。
#:   它们**自身含有**「对」/「正确」中的一个子串，只按"包含"去匹配会
#:   被自己的否定语气骗过去 —— 实测踩到过：「不正确」被归成了 `T`，
#:   于是**学生答对却被判错**。
_FALSE_WORDS = frozenset({
    "错", "错的", "错误", "不对", "不正确", "不是", "否", "×", "x",
    "false", "f", "no", "n",
})

#: 选项字母。★ 用 `A`–`H`：一页课件 8 个选项够用了，
#: 再多的话学生自己也数不清是第几个。
_LETTERS = "ABCDEFGH"

#: 从一句话里抽出**选项字母**。
#: 收这些形状：`A` / `a` / `Ａ`（全角）/ `选A` / `答案是 A` / `我选 A`
#: ⚠️ **不收**「第一个」「A 和 C」这类需要解释的 —— 见模块 docstring 的纪律①。
_PICK_RE = re.compile(
    r"(?:^|[^A-Za-z])(?:选|选择|答案|答|我选|应该是)?\s*([A-Ha-h])\s*(?:$|[^A-Za-z])"
)

#: 中文序数 → 第几个选项。★ 只在**学生明确说了"第几个"**时才用。
_ORDINAL_RE = re.compile(r"第\s*([一二三四五六七八1-8])\s*(?:个|项|条)?")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8}


def _clean(text: str) -> str:
    """归一化文本：去零宽字符、NFKC（全角→半角）、压空白、小写。

    ★ NFKC 是关键：学生用中文输入法打出来的 `Ａ` 是全角，`Ａ != A`。
    仓里 `edge/normalize.py` 的学号归一也是同一条理由。
    """
    if not text:
        return ""
    out = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    out = unicodedata.normalize("NFKC", out)
    return re.sub(r"\s+", " ", out).strip().lower()


def _pick_letter(text: str) -> str | None:
    """从一句话里抽出一个选项字母。抽不到返回 None。"""
    m = _PICK_RE.search(text)
    return m.group(1).upper() if m else None


def _pick_letters(text: str) -> str | None:
    """多选题：抽出**全部**选项字母，去重排序。

    收 `AB` / `A,B` / `A、B` / `A B`；也收上面那些前缀写法。
    """
    found = {c.upper() for c in re.findall(r"[A-Ha-h]", text) if c.upper() in _LETTERS}
    if not found:
        return None
    return "".join(sorted(found))


def _pick_ordinal(text: str) -> str | None:
    """「第一个」→ `A`。**只取一个**，多选题别用它。"""
    letters = _pick_ordinals(text)
    return letters[0] if len(letters) == 1 else None


def _pick_ordinals(text: str) -> str:
    """抽出**全部**「第几个」并排序，如 `第一个和第三个` → `"AC"`。

    ★ 这里是 `findall` 不是 `search`，而且是被冒烟测逼出来的：
    第一版只取第一个，于是学生答「第一个和第三个」被记成 `A` ——
    **答对了却判错**，而且学生完全不知道为什么。
    """
    letters: set[str] = set()
    for m in _ORDINAL_RE.finditer(text):
        raw = m.group(1)
        idx = _CN_NUM.get(raw) or (int(raw) if raw.isdigit() else None)
        if idx is not None and 1 <= idx <= len(_LETTERS):
            letters.add(_LETTERS[idx - 1])
    return "".join(sorted(letters))


def _true_false_signal(text: str) -> str | None:
    """判断句里的「对」还是「错」。自相矛盾或看不出来时返回 None。

    ★★ 必须**先把"错"的说法挖掉再看"对"**，否则「不对」「错的」这类词
    会被自己的否定词骗过去 —— 它们**本身含有**「对」/「错」中的一个字。

    实测踩到过：「不对」既命中 `_FALSE_WORDS`（"不对"）又命中
    `_TRUE_WORDS`（"对"），两个都真 ⟹ 归不了 ⟹ 学生答了等于没答。
    """
    residue = text
    has_false = False
    # 长的先替换：「不对」要在「对」之前被挖掉（虽然「对」不在 _FALSE_WORDS，
    # 但「不正确」这类词里同样含着肯定词）。
    for word in sorted(_FALSE_WORDS, key=len, reverse=True):
        if word in residue:
            has_false = True
            residue = residue.replace(word, " ")
    has_true = any(w in residue for w in _TRUE_WORDS)

    if has_true and not has_false:
        return "T"
    if has_false and not has_true:
        return "F"
    return None          # 两个都有（"对，不对"）或都没有 → 问回去


def normalize_answer(raw: str, question: QuizQuestion) -> str | None:
    """把学生的一句话归一成**规范答案**。归不了返回 `None`。

    ★★ **返回 None 是这套设计里最重要的一个返回值。** 调用方见到它
    **必须问回去**，不许拿原文当答案、更不许猜一个。

    - `single_choice` → 一个字母，如 `"B"`
    - `multi_choice` → 排序后的字母串，如 `"AC"`
    - `true_false` → `"T"` / `"F"`
    - `short_answer` → 原文（**这一版不做主观题**，见 §「明确不做」）
    """
    text = _clean(raw)
    if not text:
        return None

    if question.kind == "true_false":
        signal = _true_false_signal(text)
        if signal is not None:
            return signal
        # 再退一步：只说了字母 A/B（有些题把选项写成「A.正确 B.错误」）
        letter = _pick_letter(text)
        if letter in ("A", "B") and len(question.options) >= 2:
            return letter
        return None

    if question.kind == "multi_choice":
        letters = _pick_letters(text)
        if letters:
            return letters
        # ★ 用**复数**版本：学生可能说「第一个和第三个」。
        #   只取第一个的后果是他答对了却被判错，而他不知道为什么。
        return _pick_ordinals(text) or None

    if question.kind == "single_choice":
        # ★★ 单选里出现**两个及以上**字母（"B 和 C"）→ 问回去。
        #    取第一个是**替学生做决定**：他明明说了两个，我们挑一个，
        #    然后判他"答对"或"答错"—— 两种都可能错，而且他不知道为什么。
        #    （`_pick_letters` 在这里只用来**数个数**，不用它的排序结果。）
        if len(_pick_letters(text) or "") > 1:
            return None
        letter = _pick_letter(text)
        if letter and letter in _LETTERS:
            # 选了一个不存在的选项（只有 3 个却答 D）→ 归不了。
            # ⚠️ 不能"夹"到最后一个选项上 —— 那是把学生的答案改成另一个。
            if len(question.options) and _LETTERS.index(letter) >= len(question.options):
                return None
            return letter
        return _pick_ordinal(text)

    # short_answer：这一版不做主观题，原文返回，由上层拒绝判分
    return text


def judge_answer(question: QuizQuestion, normalized: str | None) -> bool | None:
    """客观题判分。**纯规则，无 LLM、无网络。**

    返回 `None` = **判不了**（归不了 / 没标准答案 / 主观题）。
    ⚠️ `None` 与 `False`（答错）必须分得开 —— 混了就是**凭空多一个答错的人**。
    """
    if normalized is None:
        return None
    if question.kind == "short_answer":
        return None          # 主观题不在这条链路上（AI 判分不得直接入库）
    if question.answer_key is None:
        return None          # 没标准答案，判不了

    key = normalize_answer(question.answer_key, question)
    if key is None:
        return None          # 标准答案本身归不了，那是出题的问题，不是学生的问题
    return key == normalized


# --------------------------------------------------------------------------
# 领域异常（这一层特有的）
# --------------------------------------------------------------------------


class QuizError(Exception):
    """本模块所有领域错误的基类。"""


class NotATeacher(QuizError):
    """这个 `open_id` 不是**已确认的**老师，不许出题。

    ★ 这是 M2 的那道门槛。没有它，"谁私聊机器人谁就能给全班出题"。
    """


class StudentNotFound(QuizError):
    """学生报的学号在名册里找不到。

    ★ **必须挡在这里，不能让流程往下走**：学号找不到就确定不了班级，
    给不出正确的题；而且他会一直"答"一道不属于他的题。
    """


class UnknownClass(QuizError):
    """这个班在名册里一个人都没有。

    ★★ 必须挡在这里。给一个**不存在的班**出题，后果是：
    那道题永远不会有任何人能答（学生按自己的班级找题，找不到这个班），
    而老师会一直等——**而且整条链不报任何错**。

    实测踩到过：老师在飞书里给「计算机2301」出题，而名册里那个班
    叫「计算机科学与技术2301班」。那道题挂了一整天，没人答，
    老师以为"学生不配合"。
    """


class AlreadyAnswered(QuizError):
    """这个学生这道题已经答过了（首次为准）。"""


# --------------------------------------------------------------------------
# 编排
# --------------------------------------------------------------------------


class QuizStudio:
    """私聊作答的编排。实现 `interfaces.quiz_service.QuizService`。

    ★ 形状照 `RatingStudio`：`store` 可注入，这样整条链路能在
    **没有模型、没有网络**的开发机上跑完（这一层本来就不碰模型栈，
    注入是为了**可测**，不是为了绕开依赖）。
    """

    name = "edge-quiz"

    def __init__(
        self, store: Store | None = None, data_dir: "Path | str | None" = None
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.store = store if store is not None else Store(self._data_dir)

    # ── 服务接口（`app.py` 的 lifespan 会一视同仁地调这几个）──────

    def capabilities(self) -> set[str]:
        """能力声明。**每条对应一组前端门控 UI**——
        不可用时返回空集，按钮就不出现，而不是点了才报 503。
        """
        return {"quiz", "ask", "answer", "stats", "bind"}

    def is_available(self) -> bool:
        """★ **不加载任何模型** —— 这一层只用一个 SQLite 文件。"""
        try:
            with self.store.read() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def start(self) -> None:
        """空实现。**刻意留着的**：`app.py` 的 lifespan 一视同仁地
        `start()`/`stop()`，不实现就会在启动时抛 `AttributeError`。
        """
        return None

    def stop(self) -> None:
        return None

    # ── 老师侧 ────────────────────────────────────────────────────

    def require_teacher(self, open_id: str) -> None:
        """不是已确认的老师就抛。**出题前必须过这一关。**

        ⚠️ 用**已确认**的老师集合，不是"表里有这条记录"——
        学生自报的、还没确认的那条也在表里。
        """
        if open_id not in self.store.teacher_open_ids():
            raise NotATeacher(
                "这个账号还不能出题。老师身份需要在助教里绑定并确认。"
            )

    def ask(
        self, *, teacher_open_id: str, class_name: str, stem: str,
        kind: str, options: list[str], answer_key: str | None,
        explanation: str | None = None, course_id: str | None = None,
    ) -> ActiveQuiz:
        """出一道题，**并顶掉这个班上一道活跃题**。

        ★ 「顶掉」是**一个事务里的两步**（见 `Store.create_quiz_session`），
        所以两位老师同时出题不会双双成功。
        """
        self.require_teacher(teacher_open_id)

        # ★★ 班级必须**在名册里有人**。给一个空班出题的话，那道题
        #    永远不会有任何人能答（学生按自己的班级找题），
        #    而老师会一直等——**整条链不报任何错**。
        existing = self.store.list_classes()
        if class_name not in existing:
            raise UnknownClass(
                "名册里没有「%s」这个班。现在有：%s" % (
                    class_name, "、".join(existing) or "（一个班都没有，先导入名册）")
            )

        question = QuizQuestion(
            question_id=_new_id("q"),
            stem=stem, kind=kind, options=list(options),
            answer_key=answer_key,
        )
        # ★ 出题时就把标准答案归一化过一遍：归不了说明**题目本身有问题**
        #   （比如答案写了「第二个」而选项只有两个），现在发现比上课时发现好。
        if kind != "short_answer" and normalize_answer(answer_key or "", question) is None:
            raise AnswerNotUnderstood(
                "这道题的标准答案认不出来（%r）。客观题的答案应当是选项字母。" % answer_key
            )

        self.store.save_question(question)
        session_id = _new_id("z")
        self.store.create_quiz_session(
            session_id=session_id, class_name=class_name,
            question_id=question.question_id, created_by=teacher_open_id,
            course_id=course_id,
        )
        active = self.store.get_active_quiz(class_name)
        assert active is not None, "刚写完就该读得到"
        return active

    def close_quiz(self, session_id: str) -> bool:
        return self.store.close_quiz(session_id)

    def list_bindings(
        self, *, role: BindingRole | None = None, state: BindingState | None = None
    ) -> list[FeishuBinding]:
        """绑定列表。★ 老师看"谁还没确认"就靠它。"""
        return self.store.list_bindings(role=role, state=state)

    def delete_binding(self, open_id: str) -> bool:
        """解除绑定。⚠️ **已有的作答不动**（见 `Store.delete_binding`）。"""
        return self.store.delete_binding(open_id)

    def list_sessions(self, *, class_name: str | None = None) -> list[ActiveQuiz]:
        """历史出题。"""
        return self.store.list_quiz_sessions(class_name=class_name)

    def confirm_student(
        self, *, teacher_open_id: str, open_id: str, subject_id: str | None = None
    ) -> int:
        """老师确认一条学生绑定，**并把之前未归属的作答回填 + 补判**。

        返回补判了几条。

        ★ 回填之后要**补判**：那些作答在未归属时故意没判对错，
        现在知道是谁了，就该判了 —— 不补的话它们会永远挂在"未判"，
        而学生答对了却拿不到分，**谁都不知道为什么**。
        """
        self.require_teacher(teacher_open_id)
        if not self.store.confirm_binding(open_id, by=teacher_open_id,
                                          subject_id=subject_id):
            raise NotBound("没有这条待确认的绑定。")

        binding = self.store.get_binding(open_id)
        assert binding is not None
        pending = self.store.unattributed_answers(open_id)
        self.store.adopt_answers(open_id, binding.subject_id)
        for answer in pending:
            question = self.store.get_question(answer.question_id)
            if question is None:
                continue
            normalized = normalize_answer(answer.raw_answer, question)
            correct = judge_answer(question, normalized)
            if correct is not None:
                self.store.set_answer_correct(answer.answer_id, correct)
        return len(pending)

    # ── 学生侧（主链路）──────────────────────────────────────────

    def bind_student(
        self, *, open_id: str, subject_id: str, display_name: str | None = None
    ) -> FeishuBinding:
        """学生报学号，落一条**待确认**的绑定。

        ★ **学号必须先在名册里。** 找不到就抛 —— 学号错了的话，
        后面每一步都会错（班级错、题错、分数记错人），
        而**最糟的是它不报错**。
        """
        student = self.store.get_student(subject_id)
        if student is None:
            raise StudentNotFound("名册里没有这个学号，请核对后再说一次。")
        self.store.upsert_binding(FeishuBinding(
            open_id=open_id, role=BindingRole.STUDENT, subject_id=subject_id,
            subject_name=display_name, bound_at=utcnow(),
        ))
        binding = self.store.get_binding(open_id)
        assert binding is not None
        return binding

    def current_question(self, open_id: str) -> ActiveQuiz:
        """这个学生现在该答哪道题。

        需要先绑定：**题是按班出的，而班级来自名册里的学生记录**。
        没绑定就不知道该给哪个班的题。
        """
        binding = self.store.get_binding(open_id)
        if binding is None or binding.role is not BindingRole.STUDENT:
            raise NotBound("还没认出来你是谁。把你的学号发给我。")
        student = self.store.get_student(binding.subject_id)
        if student is None:
            raise NotBound("你绑的学号已经不在名册里了，请联系老师。")
        if not student.class_name:
            raise NotBound("你的名册记录里没有班级，请联系老师。")
        active = self.store.get_active_quiz(student.class_name)
        if active is None:
            raise NoActiveQuiz("现在没有题目。等老师出题。")
        return active

    def submit(
        self, *, open_id: str, raw_answer: str, message_id: str
    ) -> AnswerOutcome:
        """学生作答 —— **整条链路的主入口**。

        顺序很讲究：

        1. **幂等先查**（按 `message_id`）。飞书事件是「至少一次」，
           重推会带着同一个 `message_id` 再来一遍。**先查再写**，
           不然重推会撞唯一索引抛异常，而那是**正常现象**、不该报错。
        2. 认人 → 拿题
        3. 归一（归不了 → 问回去，**落库但不判**）
        4. 判断是否已答过
        5. 落库 + 判分
        """
        # ① 幂等
        existing = self.store.get_answer_by_message(message_id)
        if existing is not None:
            return AnswerOutcome(
                accepted=True, is_correct=existing.is_correct,
                normalized=existing.normalized, reason="这条已经收过了。",
            )

        active = self.current_question(open_id)
        question = self.store.get_question(active.question.question_id)
        if question is None:
            raise NoActiveQuiz("题目读不出来了，请老师重新出题。")

        binding = self.store.get_binding(open_id)
        assert binding is not None
        # ★ 只有**已确认**的绑定才给 student_id —— 未确认的作答要留在
        #   "未归属"里（留着但不计分）。这是那道"别人替我报学号"的闸门。
        student_id = binding.subject_id if binding.state is BindingState.CONFIRMED else None

        normalized = normalize_answer(raw_answer, question)

        # ② 已答过？（首次为准）
        if self.store.get_answer(active.quiz_id, open_id) is not None:
            raise AlreadyAnswered("这道题你已经答过了。")

        correct = judge_answer(question, normalized) if student_id else None
        self.store.record_answer(QuizAnswer(
            answer_id=_new_id("a"), session_id=active.quiz_id,
            question_id=question.question_id, open_id=open_id,
            student_id=student_id, raw_answer=raw_answer,
            normalized=normalized, is_correct=correct,
            answered_at=utcnow(), message_id=message_id,
        ))

        if normalized is None:
            return AnswerOutcome(
                accepted=True, is_correct=None,
                reason="我没看懂你的答案。请回选项字母，比如 A 或者 AB。",
            )
        if student_id is None:
            return AnswerOutcome(
                accepted=True, is_correct=None, normalized=normalized,
                reason="收到。等老师确认你的身份后，这一题才会计入。",
            )
        return AnswerOutcome(
            accepted=True, is_correct=correct, normalized=normalized,
            reason="答对了。" if correct else "答错了。",
        )

    # ── 统计 ──────────────────────────────────────────────────────

    def answers(self, session_id: str) -> list[QuizAnswerView]:
        """**逐人明细** —— 谁答的、答的什么、判成什么。

        ★ 补上这个是因为工作台**看不到"谁答了什么"**，只有计数。
        而老师真正想看的恰恰是这一层（"张三答的是 A 还是 B"）。

        ⚠️ 含姓名。**只给工作台用**，绝不经飞书那条链
        （那条链回给模型的是聚合数字，见 `QuizAnswerView` 的注释）。
        """
        out: list[QuizAnswerView] = []
        for a in self.store.list_answers(session_id):
            name = None
            if a.student_id:
                student = self.store.get_student(a.student_id)
                name = student.name if student else None
            out.append(QuizAnswerView(
                student_id=a.student_id, student_name=name, open_id=a.open_id,
                raw_answer=a.raw_answer, normalized=a.normalized,
                is_correct=a.is_correct, answered_at=a.answered_at,
            ))
        return out

    def stats(self, session_id: str) -> LiveDashboard:
        """老师看的统计。

        ★★ **分母是名册人数，不是答题人数。**

        用答题人数当分母的话，正确率永远是「答对 / 答了的人」——
        全班一半人没来，只要来的都答对了，看起来还是 100%。
        **缺勤的人在分母里凭空消失。**

        ★ 分子分母都**只算已归属的作答**（`attributed_only`）。
        未确认的绑定答了也不算 —— 那正是"待确认"的意义。
        """
        active = None
        for row in self.store.list_quiz_sessions(limit=1000):
            if row.quiz_id == session_id:
                active = row
                break
        if active is None:
            raise NoActiveQuiz("没有这次出题。")

        answers = self.store.list_answers(session_id, attributed_only=True)
        total = self.store.count_class_students(active.class_name)

        by_student: dict[str, list[QuizAnswer]] = {}
        for a in answers:
            assert a.student_id is not None
            by_student.setdefault(a.student_id, []).append(a)

        participation = []
        for student_id, items in sorted(by_student.items()):
            judged = [a for a in items if a.is_correct is not None]
            right = sum(1 for a in judged if a.is_correct)
            participation.append(StudentParticipation(
                student_id=student_id,
                answered_count=len(items),
                correct_count=right,
                correct_rate=(right / len(judged)) if judged else None,
                avg_response_s=None,   # 没有"下发时刻"可算，见 QuizAnswer 的注释
            ))

        judged_all = [a for a in answers if a.is_correct is not None]
        corrected = sum(1 for a in judged_all if a.is_correct)

        return LiveDashboard(
            quiz_id=session_id,
            generated_at=utcnow(),
            total_students=total,
            responded_students=len(by_student),
            by_student=participation,
            by_knowledge_point=[],      # 一题一个知识点，等有多题再聚合
            weak_knowledge_points=[],
        )


def _new_id(prefix: str) -> str:
    """短 id。★ 用 `uuid4` 的前 12 位——碰撞概率够了，而且日志里读得下去。"""
    import uuid

    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


__all__ = [
    "AlreadyAnswered",
    "NotATeacher",
    "QuizError",
    "QuizStudio",
    "StudentNotFound",
    "UnknownClass",
    "judge_answer",
    "normalize_answer",
]
