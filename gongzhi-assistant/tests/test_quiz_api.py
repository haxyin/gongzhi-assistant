"""`/api/quiz/*` 路由层。

假服务是关键：不注入的话这些测试全得在盒子上跑，等于不测。

## 这个文件里最值钱的几条

1. ★ **路由顺序**：`/api/quiz/*` 必须命中 JSON，而不是被 SPA 兜底回一份
   `index.html`。顺序错了以后的报错是「JSON 解析失败」，
   跟「注册晚了一行」看起来毫无关系。
2. ★★ **答案绝不出现在任何响应里**。走完整条 HTTP 路径再验一次——
   契约层用类型堵死了（`StudentQuestion` 没有那个字段），
   但类型堵不住"路由拼了个别的对象"。
3. ★ **`is_correct: null` 与 `false` 是两件事**。混了的话，
   未归属的作答在统计里**变成了答错**，班里凭空多一个答错的人。
4. ★ **降级服务的读写划分**：列表安静返空（页面要能渲染），
   写/「问某一个」显式 503——`submit` 静默成功是最坏的一种。
5. ★ **领域异常翻成哪个状态码**：403 / 404 / 409 混成一种，
   机器人就不知道该引导老师还是引导学生。
6. **PIPL：学生原文答案不进任何响应文本**，尤其不许经
   `str(ValidationError)` 漏出去（它带着 `input_value`）。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from contracts.classroom import (
    ActiveQuiz,
    AnswerOutcome,
    BindingRole,
    BindingState,
    FeishuBinding,
    QuizQuestion,
    StudentQuestion,
)
from contracts.kb import utcnow
from interfaces.quiz_service import set_quiz_service
from web.backend.app import app


def _binding(open_id: str = "ou_S", *, state=BindingState.PENDING) -> FeishuBinding:
    return FeishuBinding(
        open_id=open_id, role=BindingRole.STUDENT, subject_id="2023001",
        subject_name="张三", state=state, bound_at=utcnow(),
    )


def _active() -> ActiveQuiz:
    question = QuizQuestion(
        question_id="Q-1", stem="快速排序的平均复杂度是？", kind="single_choice",
        options=["O(n)", "O(n log n)", "O(n²)"], answer_key="B",
    )
    return ActiveQuiz(
        quiz_id="z-1", class_name="计算机2301", course_id="c-1",
        question=StudentQuestion.from_quiz_question(question),
        launched_by="ou_T", started_at=utcnow(),
    )


class FakeQuiz:
    """够用的假课堂问答服务。**不碰库、不碰模型、不写盘。**"""

    name = "fake"
    capabilities = lambda self: {"quiz", "ask", "answer", "stats", "bind"}  # noqa: E731

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.reason = "假服务：后端没就绪"
        self.calls: list[tuple[str, tuple, dict]] = []
        #: 让某个方法抛指定异常。键是方法名，值是**异常实例**
        #: （实例而不是类型：`NotATeacher` 之类可能带上下文）。
        self.raise_on: dict[str, Exception] = {}
        self.bindings = [_binding()]
        self.quiz = _active()

    def is_available(self) -> bool:
        return self.available

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def _record(self, name: str, args: tuple = (), kwargs: dict | None = None):
        self.calls.append((name, args, kwargs or {}))
        if name in self.raise_on:
            raise self.raise_on[name]

    # 读
    def list_bindings(self, *, role=None, state=None):
        # ★★ **假服务在这里当契约执行者**，不是记录器。
        #
        # 它钉的是一次真 bug：路由把查询参数 `"student"` 当**字符串**
        # 传下来，而 store 要的是枚举，做 `role.value` 时抛 AttributeError，
        # 再被 `_quiet` 吞掉变成 `[]` —— 于是「有 2 个学生等着确认」
        # 显示成「**没有等着确认的学生**」。
        #
        # 第一版的假服务**忽略**这两个参数（照原样收下就返回全部），
        # 所以这个 bug 穿过了整整 22 条 API 测试。**忽略了参数的假服务，
        # 等于没测那条参数。**
        assert role is None or isinstance(role, BindingRole), (
            "路由把 role 当字符串传下来了：%r（类型 %s）—— "
            "store 会做 `role.value` 然后被 _quiet 吞掉" % (role, type(role).__name__)
        )
        assert state is None or isinstance(state, BindingState), (
            "路由把 state 当字符串传下来了：%r" % (state,)
        )
        self._record("list_bindings", kwargs={"role": role, "state": state})
        return list(self.bindings)

    def list_sessions(self, *, class_name=None):
        self._record("list_sessions", kwargs={"class_name": class_name})
        return [self.quiz]

    # 写 / 问某一个
    def ask(self, **kwargs):
        self._record("ask", kwargs=kwargs)
        return self.quiz

    def close_quiz(self, session_id):
        self._record("close_quiz", (session_id,))
        return True

    def confirm_student(self, **kwargs):
        self._record("confirm_student", kwargs=kwargs)
        return 2

    def delete_binding(self, open_id):
        self._record("delete_binding", (open_id,))
        return True

    def bind_student(self, **kwargs):
        self._record("bind_student", kwargs=kwargs)
        return _binding(kwargs.get("open_id", "ou_S"))

    def current_question(self, open_id):
        self._record("current_question", (open_id,))
        return self.quiz

    def submit(self, **kwargs):
        self._record("submit", kwargs=kwargs)
        return AnswerOutcome(accepted=True, is_correct=False,
                             normalized="C", reason="答错了。")

    def stats(self, session_id):
        self._record("stats", (session_id,))
        from contracts.classroom import LiveDashboard

        return LiveDashboard(quiz_id=session_id, generated_at=utcnow(),
                             total_students=33, responded_students=20)


@pytest.fixture()
def quiz() -> FakeQuiz:
    fake = FakeQuiz()
    set_quiz_service(fake)
    yield fake
    set_quiz_service(None)


@pytest.fixture()
def client(quiz) -> TestClient:
    # ⚠️ **不用** `with TestClient(app)`：那会跑 `lifespan`，
    #    在没有注入其它假服务的这个文件里，它会把**真的** worker 拉起来。
    return TestClient(app)


# --------------------------------------------------------------------------
# ★ 路由顺序：这一条是整个文件里最值钱的
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "/api/quiz/status",
    "/api/quiz/sessions",
    "/api/quiz/bindings",
    "/api/quiz/current?open_id=ou_S",
    "/api/quiz/sessions/z-1/stats",
])
def test_quiz_routes_are_registered_before_the_spa_catch_all(client, path) -> None:
    """★ `/api/quiz/*` 必须回 JSON，不能被 SPA 兜底吞成 `index.html`。

    `app.py` 末尾那条 `@app.get("/{full_path:path}")` 会对**任何**未匹配路径
    返回 index.html，状态码 200。注册晚了的话这里会拿到一个 200 的 HTML，
    而前端的报错是「JSON 解析失败」，跟「注册晚了一行」**毫无关系**。
    """
    resp = client.get(path)
    assert resp.status_code != 404 or "text/html" not in resp.headers.get(
        "content-type", "")
    ct = resp.headers.get("content-type", "")
    assert "text/html" not in ct, (
        "拿到了一份 index.html —— 说明 /api/quiz 注册在 SPA 兜底之后了"
    )
    if resp.status_code == 200:
        resp.json()   # 必须是合法 JSON


# --------------------------------------------------------------------------
# 状态：永远 200
# --------------------------------------------------------------------------


def test_status_is_200_even_when_unavailable(client, quiz) -> None:
    """★ 不可用也返回 **200**（`available: false`）。

    我们要回答的是「能不能干活」，不是一个错误。前端据此渲染
    「不可用 + 原因」，而不是让整页塌掉剩一个报错框。
    """
    quiz.available = False
    resp = client.get("/api/quiz/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert body["reason"], "降级时必须带上原因，否则排查的人只能上盒子猜"


@pytest.mark.parametrize("query", [
    "?role=student&state=pending",
    "?role=teacher",
    "?state=confirmed",
    "?role=student&state=revoked",
])
def test_binding_filters_are_converted_to_enums(client, quiz, query) -> None:
    """★★ 查询参数**必须在路由层转成枚举**再往下传。

    ★ 这条钉的是一次真 bug（端到端跑的时候抓到的）：
    路由把 `role="student"` 当**字符串**传给 store，store 做 `role.value`
    抛 `AttributeError`，再被 `_quiet` 吞掉变成 `[]`
    —— 于是老师看到的是「**没有等着确认的学生**」，而实际上有人等着。

    **它把"你有活要干"说成了"没事"。** 静默失败里最坏的一种。

    （断言在 `FakeQuiz.list_bindings` 里 —— 假服务在这里当**契约执行者**。
     第一版的假服务忽略这两个参数，所以这个 bug 穿过了 22 条测试。）
    """
    resp = client.get("/api/quiz/bindings" + query)
    assert resp.status_code == 200
    assert "bindings" in resp.json()


@pytest.mark.parametrize("query", ["?role=老师", "?state=不知道"])
def test_a_bogus_filter_is_400_not_silently_empty(client, query) -> None:
    """★ 不认识的值翻 **400**，不是安静返空。

    "没有匹配"和"你写错了"是两件事——后者静默的话，
    调用方会一直以为自己过滤对了，只是恰好没有数据。
    """
    resp = client.get("/api/quiz/bindings" + query)
    assert resp.status_code == 400
    assert resp.json()["detail"]["hint"]


def test_status_reports_capabilities_and_counts(client) -> None:
    body = client.get("/api/quiz/status").json()
    assert body["available"] is True
    assert set(body["capabilities"]) == {"quiz", "ask", "answer", "stats", "bind"}
    assert body["stats"]["bindings"] == 1
    assert body["stats"]["sessions"] == 1


# --------------------------------------------------------------------------
# ★★ 答案绝不出现在任何响应里
# --------------------------------------------------------------------------


def test_the_active_quiz_response_never_contains_the_answer(client) -> None:
    """★★ 走完**整条 HTTP 路径**再验一次：响应里没有答案。

    契约层已经用类型堵死了（`StudentQuestion` 没有 `answer_key` 字段），
    但类型堵不住"路由拼了个别的对象"、或者"有人为了方便把完整题目
    dump 出去了"。这里查的是**真正发出去的字节**。
    """
    for path in ("/api/quiz/current?open_id=ou_S", "/api/quiz/sessions"):
        text = client.get(path).text
        assert "answer_key" not in text, path
        assert '"B"' not in text, "%s 的响应里出现了标准答案的取值" % path


def test_asking_also_does_not_echo_the_answer(client) -> None:
    """出题接口的响应同样不含答案（它回的是 `ActiveQuiz`）。

    ★ 刻意如此：把答案回给老师的那条路**另开**，免得某天这条响应
    被复用到学生身上。多一条路比多一个风险便宜。
    """
    resp = client.post("/api/quiz/sessions", json={
        "teacher_open_id": "ou_T", "class_name": "计算机2301",
        "stem": "快速排序的平均复杂度是？", "kind": "single_choice",
        "options": ["O(n)", "O(n log n)", "O(n²)"], "answer_key": "B",
    })
    assert resp.status_code == 200
    assert "answer_key" not in resp.text


# --------------------------------------------------------------------------
# ★ 三态：null 与 false 是两件事
# --------------------------------------------------------------------------


def test_null_is_correct_means_unjudged_not_wrong(client, quiz) -> None:
    """★ `is_correct: null`（没判）与 `false`（判了，答错）必须分得开。

    混了的后果：未归属的作答在统计里**变成了答错**，
    于是班里凭空多出一个答错的人，而没人知道他是谁。
    """
    quiz.submit = lambda **kw: AnswerOutcome(   # type: ignore[method-assign]
        accepted=True, is_correct=None, reason="我没看懂你的答案。")
    resp = client.post("/api/quiz/answers", json={
        "open_id": "ou_S", "raw_answer": "那个排得快的", "message_id": "om_1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["is_correct"] is None
    assert body["is_correct"] is not False, "「没判」不是「答错」"


def test_a_wrong_answer_is_false_not_null(client) -> None:
    body = client.post("/api/quiz/answers", json={
        "open_id": "ou_S", "raw_answer": "C", "message_id": "om_1"}).json()
    assert body["is_correct"] is False


# --------------------------------------------------------------------------
# ★ 领域异常 → 状态码
# --------------------------------------------------------------------------


def test_a_non_teacher_gets_403(client, quiz) -> None:
    """★ 出题人不是已确认的老师 → **403**（不是 400、也不是 500）。

    403 与 404 的区别对机器人很重要：403 要引导"去绑定老师身份"，
    404 要引导"先出题"。混成一种，机器人只能回一句模棱两可的话。
    """
    from edge.quiz import NotATeacher

    quiz.raise_on["ask"] = NotATeacher("这个账号还不能出题。")
    resp = client.post("/api/quiz/sessions", json={
        "teacher_open_id": "ou_x", "class_name": "计算机2301",
        "stem": "x", "kind": "single_choice", "options": ["a", "b"],
        "answer_key": "A"})
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"]


def test_asking_an_unknown_class_gets_400_with_the_real_classes(client, quiz) -> None:
    """★★ 给名册里没有的班出题 → **400**，而且报错里带上现有班级名。

    ★ 400 而不是 404：这不是"资源不存在"，是**参数写错了**。
    老师看到「名册里没有「计算机2301」这个班。现在有：计算机科学与技术2301班」
    就能改一个字；只看到「请求无效」他只能猜。
    """
    from edge.quiz import UnknownClass

    quiz.raise_on["ask"] = UnknownClass(
        "名册里没有「计算机2301」这个班。现在有：计算机科学与技术2301班")
    resp = client.post("/api/quiz/sessions", json={
        "teacher_open_id": "ou_T", "class_name": "计算机2301",
        "stem": "x", "kind": "single_choice", "options": ["a", "b"],
        "answer_key": "A"})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "计算机科学与技术2301班" in detail["error"], "报错里要带上真实的班级名"
    assert detail["hint"]


def test_an_unknown_student_id_gets_404(client, quiz) -> None:
    from edge.quiz import StudentNotFound

    quiz.raise_on["bind_student"] = StudentNotFound("名册里没有这个学号。")
    resp = client.post("/api/quiz/bindings", json={
        "open_id": "ou_S", "subject_id": "9999999"})
    assert resp.status_code == 404


def test_no_active_quiz_gets_404_with_a_distinct_hint(client, quiz) -> None:
    """★ 「没出题」和「没绑定」都是 404，但 **hint 必须不同**。

    学生看到的下一步完全不同：一个让他等老师，一个让他报学号。
    """
    from edge.quiz import NoActiveQuiz

    quiz.raise_on["current_question"] = NoActiveQuiz("现在没有题目。")
    not_quiz = client.get("/api/quiz/current?open_id=ou_S")
    assert not_quiz.status_code == 404
    assert "老师" in not_quiz.json()["detail"]["hint"]

    from edge.quiz import NotBound

    quiz.raise_on["current_question"] = NotBound("还没认出来你是谁。")
    not_bound = client.get("/api/quiz/current?open_id=ou_S")
    assert not_bound.status_code == 404
    assert "学号" in not_bound.json()["detail"]["hint"]


def test_answering_twice_gets_409_not_400(client, quiz) -> None:
    """★ 重答是**状态冲突**（409），不是参数写错了（400）。

    机器人靠这个区分「你答过了」和「你的请求有问题」——
    后者会让学生以为是自己哪里操作错了。
    """
    from edge.quiz import AlreadyAnswered

    quiz.raise_on["submit"] = AlreadyAnswered("这道题你已经答过了。")
    resp = client.post("/api/quiz/answers", json={
        "open_id": "ou_S", "raw_answer": "B", "message_id": "om_9"})
    assert resp.status_code == 409


def test_redelivery_is_not_an_error(client, quiz) -> None:
    """★ 同一个 `message_id` 重推 → **200**，不是 409。

    飞书事件是「至少一次」，重推是**正常现象**。把它当冲突报错的话，
    机器人会给学生回一句"你已经答过了"，而学生什么都没做错。
    """
    body = {"open_id": "ou_S", "raw_answer": "B", "message_id": "om_same"}
    first = client.post("/api/quiz/answers", json=body)
    second = client.post("/api/quiz/answers", json=body)
    assert first.status_code == second.status_code == 200


# --------------------------------------------------------------------------
# ★ 降级：读写划分
# --------------------------------------------------------------------------


@pytest.fixture()
def degraded_client() -> TestClient:
    """★ 降级路径用**真的降级实现**，不是 `FakeQuiz(available=False)`。

    假服务是个**记录器**，它不理会 `available` —— 用 `available=False` 去测
    降级，测到的是"假服务照常返回数据"，跟真正的降级行为**毫无关系**。
    （写这几条时真的踩了：`list_bindings` 照样回了一条绑定。）
    """
    from interfaces.quiz_service import UnavailableQuizService

    set_quiz_service(UnavailableQuizService("测试用的原因"))
    try:
        yield TestClient(app)
    finally:
        set_quiz_service(None)


def test_reads_stay_200_when_degraded(degraded_client) -> None:
    """读 / 列表安静返空 —— 页面能渲染，"暂无数据"是诚实的。"""
    resp = degraded_client.get("/api/quiz/bindings")
    assert resp.status_code == 200
    assert resp.json() == {"bindings": []}
    assert degraded_client.get("/api/quiz/sessions").json() == {"sessions": []}


def test_status_still_200_when_degraded(degraded_client) -> None:
    """★ 状态接口**永远 200**，哪怕后端完全没起来。"""
    body = degraded_client.get("/api/quiz/status").json()
    assert body["available"] is False
    assert body["capabilities"] == [], "不可用时不许报能力（否则前端渲染出死按钮）"


def test_submit_is_503_when_degraded(degraded_client) -> None:
    """★★ `submit` 在降级时**必须 503**，绝不能静默返回成功。

    吞掉的后果最坏：**学生以为答上了，老师那边什么也没有，
    而两边都不会发现**。
    """
    resp = degraded_client.post("/api/quiz/answers", json={
        "open_id": "ou_S", "raw_answer": "B", "message_id": "om_1"})
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"]


def test_stats_is_503_when_degraded(degraded_client) -> None:
    """★ 统计也不能返回一个"0 人参与"的看板。

    老师看到"全班都没答"会去催学生——而实际上是服务没起来。
    **等学生 vs 修服务，处置完全相反。**
    """
    resp = degraded_client.get("/api/quiz/sessions/z-1/stats")
    assert resp.status_code == 503


# --------------------------------------------------------------------------
# PIPL
# --------------------------------------------------------------------------


def test_the_students_raw_answer_never_leaks_through_validation_errors(client) -> None:
    """★★ 学生原文答案**不许经校验错误漏出去**。

    pydantic v2 的报错里带着 `input_value`，而这里的入参就是**学生说的话**。
    走 `str(exc)` 的话它会经这条 HTTP 响应回到浏览器，也会进 `journalctl`。
    （仓里已有同一条纪律：`_fail` 的 hint 与异常串里不许出现姓名/学号。）

    这里发一个**缺字段**的请求，看响应里有没有那段文本。
    """
    secret = "我叫张三，学号2023001，我选B"
    # `message_id` 缺失 ⟹ 触发校验错误，而 `raw_answer` 是合法字段会被带进 input
    resp = client.post("/api/quiz/answers", json={
        "open_id": "ou_S", "raw_answer": secret})
    assert resp.status_code == 422
    assert secret not in resp.text, "学生的原文答案经校验错误漏出去了"
    assert "2023001" not in resp.text


def test_binding_response_has_no_secrets(client) -> None:
    """绑定响应里只有 `open_id` 与学号——那是老师自己班的名册数据，不是泄漏。

    但**不该有** `app_secret` / `token` 这类东西（它们是飞书侧的凭证，
    存在盒子配置里，任何时候都不该经我们的 HTTP 出去）。
    """
    text = client.get("/api/quiz/bindings").text
    for forbidden in ("app_secret", "appSecret", "tenant_access_token", "authToken"):
        assert forbidden not in text
    json.loads(text)     # 顺带确认是合法 JSON
