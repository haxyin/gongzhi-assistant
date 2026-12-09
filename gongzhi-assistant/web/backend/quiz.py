"""课中私聊作答 API —— 出题 / 作答 / 绑定 / 统计。

形状照 `rating.py`：`_fail` 带 `hint`、`_service_or_503` 显式降级、
只经 `get_quiz_service()` 拿服务（**不许 import `edge.*`**，
`tests/test_kb_imports.py` 有静态检查盯着）。

## ★ 路由必须注册在 SPA 兜底路由之前

同 `kb.py` / `lesson.py` / `rating.py`：`app.py` 末尾那条
`@app.get("/{full_path:path}")` 会把任何漏网的路径回成 `index.html`，
而前端报的错是「JSON 解析失败」——**离真正的原因十万八千里**。
`tests/test_quiz_api.py` 有一条专门盯着它。

## ★ why `/api/quiz`

与 `status.py` 里那条 `id="classroom"` 对齐时要**改那一处**（把 `suspended`
翻成 `ready`），但路由名用 `quiz`：与 `contracts/classroom.py` 里
`QuizQuestion` / `QuizSession` 的前缀一致，短，且不与前端已有的
`/api/lesson` 混淆。

## ★★ 身份从哪来 —— `open_id` 是**参数**，不是从会话推的

私聊形态下，"谁在说话"由**机器人**从飞书的入站元数据里读出来
（实测：技能脚本拿不到，模型看得到，见 `实施计划-M2a-私聊作答MVP.md` §1.2），
再作为参数传进来。

⟹ 这个接口**自己不做身份认证**——它信任调用方传来的 `open_id`。
**这是刻意的**：鉴权的边界在"谁能调这个接口"（盒子本机 / 工作台登录），
不在这个参数上。所有涉及身份的动作（出题、确认绑定）都**再查一次库**，
所以传一个假的 `open_id` 只会得到"你不是老师"/"你还没绑定"。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError

from interfaces.quiz_service import get_quiz_service

router = APIRouter(prefix="/api/quiz", tags=["quiz"])

#: 一次出题最多几个选项。★ 与 `edge/quiz.py` 的 `_LETTERS`（A–H）对齐——
#: 选项比字母多的话，学生数都数不清是第几个。
MAX_OPTIONS = 8
MAX_STEM_CHARS = 500


def _fail(status: int, error: str, hint: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "hint": hint})


def _field_problems(exc: ValidationError) -> str:
    """pydantic 校验错误 → **只有字段名**的一句话。

    ★★ 绝不 `str(exc)`：pydantic v2 的报错里带着 `input_value`，
    而这里的入参可能含**学生的原文答案**（PIPL：那是学生说的话）。
    `loc` 与 `msg` 都不含输入值（输入值单独放在 `input` 键里，**刻意不取**）。
    """
    parts: list[str] = []
    for err in exc.errors()[:5]:
        where = ".".join(str(p) for p in err.get("loc", ())) or "(整体)"
        parts.append(f"{where}：{err.get('msg', '格式不对')}")
    if len(exc.errors()) > 5:
        parts.append(f"还有 {len(exc.errors()) - 5} 处")
    return "；".join(parts)


def _service_or_503():
    """拿服务，不可用就 503 + **具体原因**。

    ★ 这一层不依赖知识库、不依赖模型栈（见 `interfaces/quiz_service.py`），
    所以 `reason` 一般是「数据目录建不出来」或「没装 `edge`」这类部署问题——
    **正因为它罕见，才更要把原话说出来**。
    """
    service = get_quiz_service()
    try:
        available = service.is_available()
    except Exception as exc:  # 探测本身出意外也是"不可用"的一种，不能 500
        raise _fail(
            503,
            f"课堂问答状态探测失败：{exc.__class__.__name__}: {exc}",
            "看 `systemctl status gongzhi-web` 与 `journalctl -u gongzhi-web`。",
        ) from exc
    if not available:
        reason = getattr(service, "reason", "") or "这台机器上的课堂问答后端没有就绪。"
        raise _fail(
            503,
            reason,
            "课堂问答只依赖本地数据库（判分是纯规则，不需要模型），"
            "所以这一条多半是数据目录不可写、或 `edge/` 没部署。",
        )
    return service


def _quiet(fn, default):
    """调一个不该让接口倒下的读接口。失败就给默认值。"""
    try:
        return fn()
    except Exception:
        return default


def _binding_role(value: str | None):
    """查询参数 → `BindingRole`。**不认识的值翻 400，不静默返空。**

    ★★ 这里踩过一次真坑：查询参数天然是**字符串**，而 store 要的是枚举，
    直接传下去会在 `role.value` 上抛 `AttributeError`，
    再被 `_quiet` 吞掉变成 `[]` —— 于是「有 2 个学生等着确认」
    显示成「**没有等着确认的学生**」。

    **老师会以为没人需要确认，而实际上有人等着。** 静默失败里最坏的一种：
    它把"有活要干"说成"没事"。

    ⟹ 边界上的字符串→领域类型转换**必须在这里做完**，而且失败要出声。
    """
    from contracts.classroom import BindingRole

    if value is None:
        return None
    try:
        return BindingRole(value)
    except ValueError as exc:
        raise _fail(
            400, f"role 只能是 teacher 或 student（收到 {value!r}）。",
            "不带这个参数就是不筛。",
        ) from exc


def _binding_state(value: str | None):
    """同上 —— `state` 也是查询参数，同样不能直接当枚举用。"""
    from contracts.classroom import BindingState

    if value is None:
        return None
    try:
        return BindingState(value)
    except ValueError as exc:
        raise _fail(
            400, f"state 只能是 pending / confirmed / revoked（收到 {value!r}）。",
            "不带这个参数就是不筛。",
        ) from exc


def _json(model) -> Any:
    """契约模型 → JSON。一律走 `model_dump(mode="json")`，**不手工拼字典**。

    手工拼的迟早和契约漂移，而漂移的症状是前端少了一个字段、
    **页面上静悄悄地空白**。
    """
    return model.model_dump(mode="json") if model is not None else None


# ── 请求体（**放路由层，不进 contracts**：这是"这一个接口的入参形状"）──


class AskBody(BaseModel):
    teacher_open_id: str
    class_name: str
    stem: str = Field(max_length=MAX_STEM_CHARS)
    kind: str
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS)
    answer_key: str | None = None
    explanation: str | None = None
    course_id: str | None = None


class AnswerBody(BaseModel):
    open_id: str
    raw_answer: str
    message_id: str
    """飞书消息 id。★ **幂等键** —— 事件是「至少一次」，同一条会重推。"""


class BindBody(BaseModel):
    open_id: str
    subject_id: str
    display_name: str | None = None


class ConfirmBody(BaseModel):
    teacher_open_id: str
    subject_id: str | None = None


# ── 状态 ────────────────────────────────────────────────────────


@router.get("/status")
def quiz_status() -> dict[str, Any]:
    """能力与就绪状态。**课堂问答页面每次进来先调这个。**

    ★ 后端不可用也返回 **200**（`available: false`），同 `/api/kb/status`：
    我们要回答的是「能不能干活」，不是一个错误。

    ⚠️ 这里**不做**任何写操作、也不构造 `Store()`——读的都是现成的列表接口，
    每一个都 `_quiet` 兜着。概览上的探针必须**永远是纯读的**
    （`status.py` 上一版因为多做了一件事卡了 10 秒，那条教训就在那边）。
    """
    service = get_quiz_service()
    try:
        available = bool(service.is_available())
    except Exception:
        available = False

    return {
        "available": available,
        "capabilities": sorted(_quiet(service.capabilities, set())),
        "max_options": MAX_OPTIONS,
        "max_stem_chars": MAX_STEM_CHARS,
        "stats": {
            "bindings": len(_quiet(lambda: service.list_bindings(), []) or []),
            "pending_bindings": len(
                _quiet(lambda: service.list_bindings(state="pending"), []) or []
            ),
            "sessions": len(_quiet(lambda: service.list_sessions(), []) or []),
        },
        **({} if available else {"reason": getattr(service, "reason", "") or ""}),
    }


# ── 老师侧 ──────────────────────────────────────────────────────


@router.post("/sessions")
def ask_question(body: AskBody) -> dict[str, Any]:
    """出一道题。★ **会顶掉这个班上一道活跃题。**

    ⚠️ 不是已确认的老师 → 403。这是 M2 的那道门槛：
    没有它，"谁私聊机器人谁就能给全班出题"。
    """
    from edge.quiz import NotATeacher, UnknownClass

    service = _service_or_503()
    try:
        active = service.ask(
            teacher_open_id=body.teacher_open_id, class_name=body.class_name,
            stem=body.stem, kind=body.kind, options=body.options,
            answer_key=body.answer_key, explanation=body.explanation,
            course_id=body.course_id,
        )
    except NotATeacher as exc:
        raise _fail(403, str(exc), "老师身份需要在助教里绑定并由管理员确认。") from exc
    except UnknownClass as exc:
        # ★ 400 而不是 404：这不是"资源不存在"，是**参数写错了**。
        #   提示里带上现有班级名——老师照着改一个字就行。
        raise _fail(400, str(exc), "把班级名写对，或者先在名册里导入这个班。") from exc
    except ValidationError as exc:
        raise _fail(400, _field_problems(exc), "检查题目的字段。") from exc
    except ValueError as exc:
        raise _fail(400, str(exc), "看一眼题型、选项和标准答案。") from exc

    # ⚠️ 返回的是 `ActiveQuiz`，它的 `question` 是 `StudentQuestion`（**不含答案**）。
    #    老师要看答案得另外确认——这里刻意不放开，免得某天这条响应被复用给学生。
    return _json(active)


@router.post("/sessions/{session_id}/close")
def close_quiz(session_id: str) -> dict[str, Any]:
    service = _service_or_503()
    if not service.close_quiz(session_id):
        raise _fail(404, "没有这次出题，或者它已经关闭了。", "看历史出题列表。")
    return {"closed": True, "session_id": session_id}


@router.get("/sessions")
def list_sessions(class_name: str | None = Query(default=None)) -> dict[str, Any]:
    """历史出题。降级时安静返空（页面能渲染，"暂无数据"是诚实的）。"""
    service = get_quiz_service()
    rows = _quiet(lambda: service.list_sessions(class_name=class_name), [])
    return {"sessions": [_json(r) for r in rows or []]}


@router.get("/sessions/{session_id}/stats")
def quiz_stats(session_id: str) -> dict[str, Any]:
    """老师看的统计。

    ★★ **分母是名册人数**，不是答题人数——用答题人数当分母的话，
    正确率永远是「答对 / 答了的人」，**缺勤的人在分母里凭空消失**。
    """
    from edge.quiz import NoActiveQuiz

    service = _service_or_503()
    try:
        dashboard = service.stats(session_id)
    except NoActiveQuiz as exc:
        raise _fail(404, str(exc), "看历史出题列表。") from exc
    return _json(dashboard)


@router.get("/sessions/{session_id}/answers")
def quiz_answers(session_id: str) -> dict[str, Any]:
    """**逐人明细** —— 谁答的、答的什么、判成什么。

    ★★ **只有工作台调这一条，飞书那条链不许调。**

    这里有**姓名 + 他对错的答案**。飞书那条链的终点是**厂商云 LLM**
    （见 `interfaces/quiz_service.py` 里 `answers` 的注释），
    个体学生数据一发过去就收不回来了。

    ⟹ 所以老师能在飞书里问到的只有**聚合数字**；
        "张三答的是 A 还是 B" 只能在这个页面上看。
        这不是 UI 取舍，是那条红线的落点。

    ⚠️ `is_correct` **三态**：`null` 是「没判」，不是答错。
    """
    service = get_quiz_service()
    rows = _quiet(lambda: service.answers(session_id), [])
    return {"answers": [_json(r) for r in rows or []]}


@router.post("/bindings/{open_id}/confirm")
def confirm_binding(open_id: str, body: ConfirmBody) -> dict[str, Any]:
    """老师确认一条学生绑定，**并回填 + 补判**他之前的作答。

    ★ `subject_id` 可选：老师可以**改正**学生报错的学号——
    这正是"待确认"存在的意义，不是走个过场。
    """
    from edge.quiz import NotATeacher, NotBound

    service = _service_or_503()
    try:
        filled = service.confirm_student(
            teacher_open_id=body.teacher_open_id, open_id=open_id,
            subject_id=body.subject_id,
        )
    except NotATeacher as exc:
        raise _fail(403, str(exc), "老师身份需要先绑定并由管理员确认。") from exc
    except NotBound as exc:
        raise _fail(404, str(exc), "看待确认列表。") from exc
    return {"confirmed": True, "open_id": open_id, "backfilled": filled}


@router.get("/bindings")
def list_bindings(
    role: str | None = Query(default=None),
    state: str | None = Query(default=None),
) -> dict[str, Any]:
    """绑定列表。老师看"谁还没确认"就靠它。降级时安静返空。

    ⚠️ **`role` / `state` 必须先转成枚举**（见 `_binding_role` 的注释：
    不转的话会被 `_quiet` 吞成"没有等着确认的学生"）。
    不认识的值翻 400 —— 静默返空会把"你有活要干"说成"没事"。
    """
    service = get_quiz_service()
    # ★★ 转换必须在 `_quiet` **外面**做。
    #
    # 写进 lambda 里的话，`_binding_role` 抛的 `HTTPException` 会被
    # `_quiet` 的 `except Exception` **吞掉**，于是 `?role=老师` 变成 200 + 空列表——
    # **和上面那个 bug 一模一样的形状，只是换了触发条件。**
    #
    # 教训：`_quiet` 只该包**服务调用本身**，不该包任何会主动抛错的代码。
    role_enum = _binding_role(role)
    state_enum = _binding_state(state)
    rows = _quiet(lambda: service.list_bindings(role=role_enum, state=state_enum), [])
    return {"bindings": [_json(r) for r in rows or []]}


@router.delete("/bindings/{open_id}")
def delete_binding(open_id: str) -> dict[str, Any]:
    """解除绑定。

    ⚠️ **已有的作答不动** —— 解除绑定不等于"那些作答没发生过"，
    删掉它们等于篡改历史，而老师可能已经据此打过分了。
    """
    service = _service_or_503()
    if not service.delete_binding(open_id):
        raise _fail(404, "没有这条绑定。", "看绑定列表。")
    return {"deleted": True, "open_id": open_id}


# ── 学生侧（主链路）──────────────────────────────────────────────


@router.post("/bindings")
def bind_student(body: BindBody) -> dict[str, Any]:
    """学生报学号 → 落一条**待确认**的绑定。

    ★ 学号必须先在名册里。找不到就 404 —— 学号错了的话后面每一步都会错
    （班级错、题错、分数记错人），**而最糟的是它不报错**。
    """
    from edge.quiz import StudentNotFound

    service = _service_or_503()
    try:
        binding = service.bind_student(
            open_id=body.open_id, subject_id=body.subject_id,
            display_name=body.display_name,
        )
    except StudentNotFound as exc:
        raise _fail(404, str(exc), "确认学号后再发一次。") from exc
    return _json(binding)


@router.get("/bindings/{open_id}")
def get_binding(open_id: str) -> dict[str, Any]:
    """查一条绑定（机器人用来判断"这个学生绑定了没、确认了没"）。"""
    service = _service_or_503()
    binding = _quiet(lambda: service.list_bindings(), [])
    for row in binding or []:
        if row.open_id == open_id:
            return _json(row)
    raise _fail(404, "没有这条绑定。", "让这个学生把学号发一次。")


@router.get("/current")
def current_question(open_id: str = Query()) -> dict[str, Any]:
    """这个学生现在该答哪道题。

    ★ 返回的是 `ActiveQuiz`，`question` 是 `StudentQuestion`——**不含答案**。
    这是契约层用类型堵死的（见 `contracts/classroom.py` 那段注释），
    这里只是把它原样送出去。

    ⚠️ 三种"没有题"的原因**必须分开**，因为学生看到的下一步完全不同：
      - 没绑定 → 让他报学号（404 + 「把你的学号发给我」）
      - 没出题 → 让他等（404 + 「现在没有题目」）
    """
    from edge.quiz import NoActiveQuiz, NotBound

    service = _service_or_503()
    try:
        active = service.current_question(open_id)
    except NotBound as exc:
        raise _fail(404, str(exc), "把学号发给机器人。") from exc
    except NoActiveQuiz as exc:
        raise _fail(404, str(exc), "等老师出题。") from exc
    return _json(active)


@router.post("/answers")
def submit_answer(body: AnswerBody) -> dict[str, Any]:
    """学生作答 —— **整条链路的主入口**。

    ★ 三种结果都是 **200**，靠 `is_correct` 区分：

    | `is_correct` | 意思 |
    |---|---|
    | `true` / `false` | 判了 |
    | `null` | **没判**（归不了 / 身份没确认）——**与"答错"是两回事** |

    ⚠️ **重推（同一个 `message_id`）也返回 200**，飞书事件是「至少一次」，
    重推是正常现象，不该报错。
    """
    from edge.quiz import AlreadyAnswered, NoActiveQuiz, NotBound

    service = _service_or_503()
    try:
        outcome = service.submit(
            open_id=body.open_id, raw_answer=body.raw_answer,
            message_id=body.message_id,
        )
    except NotBound as exc:
        raise _fail(404, str(exc), "把学号发给机器人。") from exc
    except NoActiveQuiz as exc:
        raise _fail(404, str(exc), "等老师出题。") from exc
    except AlreadyAnswered as exc:
        # 409 而不是 400：这是**状态冲突**（已经答过），不是参数写错了。
        raise _fail(409, str(exc), "这一题已经答过了，首次为准。") from exc
    return _json(outcome)
