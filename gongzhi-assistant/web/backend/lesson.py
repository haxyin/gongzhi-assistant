"""教案 API —— 课程教学计划 / 逐周生成 / 编辑 / 导出。

形状照 `kb.py`：`_fail` 带 `hint`、`_service_or_503` 显式降级、
只经 `get_lesson_service()` 拿服务（**不许 import `edge.*`**，
`tests/test_kb_imports.py` 有静态检查盯着）。

## ★ 生成类接口一律 202 + `job_id`，没有一个是同步的

一次云端调用实测 16–52 秒，整门课 16 周是十几分钟。同步接口在浏览器里
**必然**超时，而且超时之后老师不知道该不该重试——重试就是再花一次钱。
所以：入队立刻回 202，前端拿 `job_id` 轮询 `/api/lesson/jobs/{id}`。

## ★ 路由必须注册在 SPA 兜底路由之前

同 `kb.py`：`app.py` 末尾那条 `@app.get("/{full_path:path}")` 会把任何漏网的
路径回成 `index.html`，前端报的错是「JSON 解析失败」。
`tests/test_lesson_api.py` 有一条测试专门盯着它。

## 三个降级层次要分清，别都揉成 500

| 情况 | 状态码 | 谁的问题 |
|---|---|---|
| 教案后端整个没就绪（缺依赖 / 知识库没起） | 503 + `reason` | 部署 |
| 渲染库没装（导出 pptx/docx） | 503 + 装什么 | 部署 |
| 格式名不认识 | 400 | 调用方 |
| 这一周没有教案 | 404 | 老师（还没生成） |
| 生成失败但接口本身没问题 | 200，在 job 的 `error` 里 | 模型 |

最后一条尤其重要：**「资料不足，拒答」是 200**，不是错误。
它是知识库门控（`INSUFFICIENT_MARK`）正常工作的结果，
把它变成 5xx 会让老师以为盒子坏了，然后反复重试——每次都是十几秒的云端调用。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from contracts.common import JobState
from contracts.lesson import (
    LessonPlan,
    CloudCallError,
    PlanEditConflict,
    UnknownAssessmentItems,
    VerbLevel,
    # ★ 任务种类。**只此一份**，`edge/lesson.py` 用的是同一对常量。
    LESSON_KIND,
    COURSE_PLAN_KIND,
    # ★ 报给老师的「在哪」（第 N 周 / 课程教学计划）。认 kind 的判断只此一份，
    #   别在这儿自己写 `if j.kind == …`——`course_plan` 的 `week` 存的是总周数。
    job_where_cn,
    # ★ PRD 6.1 的「人工修改率」。纯函数，定义在 `contracts/lesson.py`
    #   ——放 `edge/` 就得新增一个 Protocol 方法，而下面那个路由手上
    #   本来就有 `records`（见 `list_lessons` 里的注释）。
    edit_stats,
)
from interfaces.lesson_service import get_lesson_service

router = APIRouter(prefix="/api/lesson", tags=["lesson"])

#: 一次最多排多少周。★ 不是性能参数，是**钱**的参数：
#: 一周一次云端调用（约 14 500 输入 token），排错了要整批取消。
#: 一学期 24 周封顶，再多基本是误操作。
MAX_WEEKS_PER_BATCH = 24
MAX_WEEK = 30

# 任务种类的两个字面量住在 `contracts/lesson.py`，从那儿 import。
#
# ★★ 2026-10-04 改动：以前这里是**抄的字面量**（`LESSON_KIND` / `COURSE_PLAN_KIND`），
#   理由是 `web/` 不许顶层 import `edge`（`test_kb_imports.py` 钉着这条纪律
#   ——那样会把 onnxruntime 拖进 Web 进程的导入路径）。那个理由仍然成立，
#   但它只排除 `edge/`，**不排除 `contracts/`**——`contracts/` 正是为两边共用
#   而存在的（同 `PlanEditConflict` 住那儿的理由）。
#   改为共用一份之后，"两边一致"从**测试断言**变成了**同一个对象**，
#   不会再漂移。⚠️ 名字统一成 `COURSE_PLAN_KIND`（原先这里叫 `PLAN_KIND`），
#   `LESSON_KIND` 名字没变。


class PlanBody(BaseModel):
    """生成课程教学计划。"""

    total_weeks: int = Field(default=16, ge=1, le=MAX_WEEK)


class PlanPatchBody(BaseModel):
    """改教学日历：周数和（或）若干周的主题。

    ★ **两个字段都可以不传，而且不传就是"不动"**。`schedule` 到了服务层是
    **局部合并**——只带第 5 周的请求不该把其余几周的主题抹掉。
    整体替换那种做法**不报错**，老师要到下次看周次表才发现好几周的主题没了。

    ⚠️ 主题**不许是空的**（`""` 或一串空格）：日历上的空主题会让那一周
    生成不出来（`NO_TOPIC_REPLY` 挡着），老师会以为是自己点错了地方。
    要"没有主题"就把周数改小，别留一个空壳在那儿。所以这里直接 422 挡掉，
    把错**报在保存的那一刻**，而不是等他去点生成的时候。
    """

    total_weeks: int | None = Field(default=None, ge=1, le=MAX_WEEK)
    schedule: dict[int, str] | None = None

    @field_validator("schedule")
    @classmethod
    def _sane_schedule(cls, schedule: dict[int, str] | None):
        if schedule is None:
            return None
        cleaned: dict[int, str] = {}
        for week, topic in schedule.items():
            if not 1 <= week <= MAX_WEEK:
                raise ValueError(f"周次必须是 1–{MAX_WEEK} 之间的整数，收到了 {week}")
            text = (topic or "").strip()
            if not text:
                raise ValueError(f"第 {week} 周的主题不能为空")
            cleaned[int(week)] = text
        return cleaned


class RewriteCommitBody(BaseModel):
    """保存改写后的学习目标。

    ★ **框里那句是可以改的**——老师不一定要模型给的那一版。所以
    `statement` 是**唯一**的内容来源，服务端不检查它是否等于模型建议的那句。

    ⚠️ `verb_level` 必须由前端一起传：`measurable` 是从它推的，而"这句话
    算不算可考"没有别的判据。服务层用 `is_measurable` 把关（< apply → 422）。
    """

    statement: str = Field(max_length=200)
    verb_level: VerbLevel
    # ★ 乐观锁。预览到确认之间计划被别人改过（另一个标签页、或者一个刚跑完的
    #   规划任务）时，拿这个对上库里的现句，对不上就 409——而不是静默覆盖。
    base_statement: str | None = Field(default=None, max_length=200)

    @field_validator("statement")
    @classmethod
    def _sane_statement(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("学习目标不能是空的")
        return text


class OutcomeCreateBody(BaseModel):
    """老师自己往计划里**加一条**学习目标。

    ★ 和 `RewriteCommitBody` 长得像，但**没有 `base_statement`**：
    新增没有"我看到的旧句"可言，乐观锁在这一路上不存在
    （`item_id` 那条路才有——见 `AssessmentWeightsBody`）。

    ⚠️ 这里**不拦"不可测量"的说法**（和改写提交相反的，是故意的）：
    老师可能先加一句占位、回头再改。要拦的话，页面上就没有任何地方
    能让他先把这条加进去。提醒交给页面上的橙色标签。
    """

    statement: str = Field(max_length=200)
    verb_level: VerbLevel

    @field_validator("statement")
    @classmethod
    def _sane_statement(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("学习目标不能是空的")
        return text


class AssessmentWeightsBody(BaseModel):
    """改考核项权重。**只传改过的那些**（`{"A-2": 0.3}`）。

    ⚠️ 权重是 **0..1 的小数**，不是百分数。页面上按 % 填，传输一律小数——
    这一层不替谁乘除，省得"到底哪一边乘了 100"变成两处各说各话。

    ★ **没有"合计必须等于 1"的校验**，服务层也不归一化（用户明确口径：
    不拦截保存）。合计不等于 100% 是真实现状（实验分常常单列），
    老师填 95% 就该存成 95%。合计由响应带回来，页面上提醒一句。

    ★ `item_id` 就是这一路的乐观锁：页面里的 `A-1…` 对不上库里的，
    说明计划被重生成过（或另一个标签页改过），整笔拒收、一个字节不写。
    """

    weights: dict[str, float] = Field(min_length=1)

    @field_validator("weights")
    @classmethod
    def _sane_weights(cls, weights: dict[str, float]) -> dict[str, float]:
        cleaned: dict[str, float] = {}
        for item_id, value in weights.items():
            key = (item_id or "").strip()
            if not key:
                raise ValueError("考核项编号不能是空的")
            if not 0.0 <= value <= 1.0:
                raise ValueError(
                    f"权重是 0 到 1 之间的小数（页面上的百分比除以 100），"
                    f"{key} 收到了 {value}"
                )
            cleaned[key] = float(value)
        return cleaned


class WeeksBody(BaseModel):
    """批量排课。`weeks` 是**周次**，不是数量。

    ⚠️ 这里**故意没有** `coverage` 字段。契约里 `LessonGenRequest.coverage`
    留着是给客户端渲染用的，而服务端一律重算（见 `contracts/lesson.py` 那段
    ⚠️）。pydantic 默认忽略未知字段，所以老师就算手工构造请求塞一个
    `coverage` 进来，也**到不了**服务层——这一层压根没有它的入口。
    """

    weeks: list[int] = Field(min_length=1, max_length=MAX_WEEKS_PER_BATCH)
    # 保留 `str` + 校验器而不是写成 `Literal["lesson"]`：报错信息里要能
    # 自己说明白「只能是 lesson」（见 `_sane_kind` 的 ★★）。
    kind: str = LESSON_KIND

    @field_validator("weeks")
    @classmethod
    def _sane_weeks(cls, weeks: list[int]) -> list[int]:
        bad = [w for w in weeks if not 1 <= w <= MAX_WEEK]
        if bad:
            raise ValueError(f"周次必须是 1–{MAX_WEEK} 之间的整数，收到了 {bad}")
        # 去重并排序：老师点「1-16 周」时前端可能把已生成的周也带上，
        # 而**顺序必须是周次顺序**——`enqueue_lesson_jobs` 的守卫
        # 靠 `week` 比较（见决策 4），乱序入队不影响正确性，
        # 但排序后日志和前端列表都好看得多。
        return sorted(set(weeks))

    @field_validator("kind")
    @classmethod
    def _sane_kind(cls, kind: str) -> str:
        # ★★ 这里原本放行 `("lesson", "course_plan")` —— **那就是洞**。
        #    批量入队路由把 `kind` 原样转给服务层，于是 `weeks` 被当成
        #    `total_weeks`，凭空排出一个规划任务；而这条路由**没有幂等检查**
        #    （`POST /courses/{id}/plan` 那条才有），跑完就把已有规划**覆盖掉**，
        #    且哪儿都不报错。
        #
        #    真实事故：验证脚本误发了 `kind: "course_plan"`，一份 6 周的规划
        #    被覆盖成 1 周，`total_weeks` 跟着从 6 缩到 1 —— 第 2 周此后
        #    **永远不进 `missing_weeks`**，老师看不出这门课缺了一周。
        #
        #    规划只有一条合法的路：`POST /courses/{id}/plan`。
        #    worker 侧另有一道闸门（`edge/lesson.py` 的 `PLAN_EXISTS_REPLY`），
        #    两道都要留着：一道堵住入口，一道保证「写规划」这个动作本身
        #    不可覆盖——入队的路不止一条，写规划的路只有一条。
        if kind != LESSON_KIND:
            raise ValueError(f"kind 只能是 {LESSON_KIND}")
        return kind


class SlideDraftBody(BaseModel):
    """让 AI 给课件大纲的**某一页**补要点与备注。

    ⚠️ `title` 是老师刚在抽屉里敲的那一行——**这时候它还没保存**，
    所以库里没有它，只能从请求里拿。它也是这一页"该写什么"的主要线索，
    空的话模型只能瞎猜 → 必填。

    ⚠️ `bullets` / `notes` 是这一页**现有**的内容（可能被老师改过）。
    传进来是为了让它"接着写"而不是"重写一遍"——老师已经敲的那几条
    不能被冲掉。
    """

    page: int = Field(ge=1)
    title: str = Field(max_length=200)
    bullets: list[str] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("title")
    @classmethod
    def _sane_title(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("这一页的标题不能是空的——AI 得知道这一页要讲什么")
        return text


def _fail(status: int, error: str, hint: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "hint": hint})


def _service_or_503():
    """拿服务，不可用就 503 + **具体原因**。

    ★ 这里的 `reason` 尤其不能省。教案依赖知识库，最常见的"不可用"其实是
    **这门课还没传资料**，而不是教案后端坏了（见 `interfaces/lesson_service.py`）。
    只说「教案不可用」，排查的人只能上盒子猜。
    """
    service = get_lesson_service()
    try:
        available = service.is_available()
    except Exception as exc:  # 探测本身出意外也是「不可用」的一种，不能 500
        raise _fail(
            503,
            f"教案状态探测失败：{exc.__class__.__name__}: {exc}",
            "看 `systemctl status gongzhi-web` 与 `journalctl -u gongzhi-web`。",
        ) from exc
    if not available:
        reason = getattr(service, "reason", "") or "这台机器上的教案后端没有就绪。"
        raise _fail(
            503,
            reason,
            "教案复用知识库的检索，所以知识库必须先就绪："
            "先在这门课下上传至少一份资料，再确认 BGE-M3 模型文件在位。",
        )
    return service


def _refuse_if_busy(
    service, course_id: str, *, consequence: str, hint: str,
    weeks: set[int] | None = None,
) -> None:
    """这门课有排队中/正在跑的任务就 409，**并点名是哪几个**。

    ★ 多处调用（改日历、预览改写、提交改写、改目标/权重）共用这一份实现。
    三份拷贝的话，将来加一种任务 kind，会只改到其中一两处——
    而"少拦了哪一种"是**看不出来**的。

    ⚠️ 点名时把「课程教学计划」和「第 N 周」分开报：老师看到的是一串
    「第 16 周」里夹一个规划任务，而规划任务**会重排 `outcome_id`**
    （按位置编号），那正是改写最怕的事。

    ## `weeks`：只在**真的会被覆盖**的时候才拦

    默认 `None` = 现在的行为（**任何**在飞任务都拦）。传一个周次集合 =
    只拦"规划任务"和"这些周自己在跑的任务"。

    ★ 为什么要有这个窄口子（2026-10-04 加）：给一页课件补内容**只读**
    「这一周 + 计划」。第 5 周在跑就拦掉第 12 周的补内容，等于生成一整个计划
    的那几分钟里（每周 16–52 秒，16 周就是好几分钟）这个按钮全程不可用——
    而它明明不会被影响。**拦得比必要的宽，和多拦一种一样是 bug**：
    它会让老师以为功能坏了。

    ⚠️ 规划任务**永远**拦，不管 `weeks` 是什么：它会把整份计划换掉
    （`save_course_plan` 连 `edited_json` 一起清），任何对着这份计划的读写都会失效。
    """
    busy = [
        j for j in (_quiet(lambda: service.list_jobs(course_id), []) or [])
        if j.state in (JobState.PENDING, JobState.RUNNING)
    ]
    if weeks is not None:
        busy = [j for j in busy if j.kind == COURSE_PLAN_KIND or j.week in weeks]
    if not busy:
        return
    where = "、".join(
        job_where_cn(j.kind, j.week)
        for j in sorted(busy, key=lambda j: (j.kind != COURSE_PLAN_KIND, j.week))
    )
    raise _fail(
        409,
        f"这门课还有 {len(busy)} 个任务在跑（{where}），{consequence}",
        hint,
    )


def _wrap(fn, hint: str):
    """把服务层异常翻译成带 `hint` 的 500。

    `NotImplementedError` 单独走 503：它是降级实现的标志，
    说明「后端没就绪」而不是「这一步写错了」。
    """
    try:
        return fn()
    except NotImplementedError as exc:
        raise _fail(503, str(exc), "教案后端没有就绪，先解决降级原因。") from exc
    except (HTTPException, PlanEditConflict, CloudCallError, UnknownAssessmentItems):
        # ★ 域错误**原样往上抛**，由调用点翻成 409 / 422 / 502。
        #   「要不要连教案一起删」「这条目标改不改得成」都是**正常的业务分支**，
        #   不是服务器出错——落到下面的 `except Exception` 里会变成 500，
        #   前端弹的是"内部错误"。
        #   ⚠️ 这一条不能省：没有它，调用点那些
        #   `except PlanEditConflict` / `except CloudCallError` /
        #   `except UnknownAssessmentItems` **永远轮不到**（`_wrap` 先吞了）。
        raise
    except Exception as exc:
        raise _fail(
            500, f"{exc.__class__.__name__}: {exc}",
            hint,
        ) from exc


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


@router.get("/status")
def lesson_status() -> dict[str, Any]:
    """教案能力与就绪状态。**教案页面每次进来先调这个。**

    ★ 后端不可用也返回 **200**（`available: false`），同 `/api/kb/status`：
    我们要回答的是「能不能干活」，不是一个错误。前端据此渲染
    「不可用 + 原因」，而不是让整页塌掉剩一个报错框。
    """
    service = get_lesson_service()
    try:
        available = bool(service.is_available())
    except Exception:
        available = False

    payload: dict[str, Any] = {
        "available": available,
        "capabilities": sorted(_quiet(service.capabilities, set())),
        "formats": sorted(_quiet(service.export_formats, ["markdown"])),
        "max_weeks_per_batch": MAX_WEEKS_PER_BATCH,
    }
    if not available:
        payload["reason"] = (
            getattr(service, "reason", "") or "教案后端没有就绪。"
        )
    return payload


# --------------------------------------------------------------------------
# 课程教学计划
# --------------------------------------------------------------------------


@router.get("/courses/{course_id}/plan")
def get_course_plan(course_id: str) -> dict[str, Any]:
    """当前规划。没生成过就是 `plan: null`（200，不是 404）。

    `lessons` 与 `coverage` 是**读取时算出来的**——库里只存规划本身
    （见 `contracts/lesson.py` 的 `CoverageState`：持久化折算结果
    等于把「第二个真相来源」请回来）。
    """
    service = get_lesson_service()
    plan = _wrap(
        lambda: service.get_course_plan(course_id),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {
        "available": bool(getattr(service, "is_available", lambda: False)()),
        "course_id": course_id,
        "plan": plan.model_dump(mode="json") if plan is not None else None,
    }


@router.post("/courses/{course_id}/plan", status_code=202)
def create_course_plan(course_id: str, body: PlanBody) -> dict[str, Any]:
    """生成课程教学计划。**202**：一次云端调用，16–52 秒。

    ★ 幂等：这门课已有规划时**不重新生成**，回现有规划。
    重生成会让 `outcome_id` 全部重排（`O-1`/`O-2`…是按位置分配的），
    而 `covered_outcome_ids` 是覆盖折算里唯一的硬保证（id 对 id）——
    重排之后已生成的教案全部对不上，且**哪儿都不报错**。
    老师真要重排，走 `DELETE /courses/{id}/plan`（会连教案一起删）。
    """
    service = _service_or_503()
    existing = _wrap(
        lambda: service.get_course_plan(course_id),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if existing is not None:
        return {
            "job_id": None,
            "plan_id": existing.plan_id,
            "created": False,
            # ★ 这句话是**给老师看的 toast**，所以要给出下一步动作，
            #   而不是解释我们为什么不重生成。原先写的是
            #   「重生成会让目标 id 重排」——"目标 id"是内部词，
            #   老师既看不懂，也不知道看懂了能干什么。
            "note": "这门课已经有规划了，没有重新生成。"
                    "想重排这门课，请点「删除规划」——它会连已生成的教案一起删掉。",
        }

    job_id = _wrap(
        lambda: service.generate_course_plan(course_id, body.total_weeks),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {
        "job_id": job_id,
        "plan_id": None,
        "created": True,
        "total_weeks": body.total_weeks,
    }


@router.delete("/courses/{course_id}/plan")
def delete_course_plan(
    course_id: str, cascade: bool = Query(False),
) -> dict[str, Any]:
    """删掉课程教学计划，**连同已经生成的逐周教案**。

    ★ 为什么要有这个接口：这是「整门课重排一遍」的唯一正路。
    规划不删就生成不了新的（worker 侧 `PLAN_EXISTS_REPLY` 挡着），
    而在这之前，**页面上没有这个入口**——`PLAN_EXISTS_REPLY` 和
    `CREATE` 的 docstring 都在教人"先删掉现有规划"，而那个动作不存在。
    老师照着做，只会发现没有那个按钮。

    ## 两道闸门，都要有

    1. **有任务在跑 → 409。** 删掉规划之后那个任务会写进一个不存在的课，
       而老师只会看到"生成成功了但什么都不见了"。
    2. **有教案、且没带 `cascade=true` → 409。** 这条防的是**裸调接口**：
       页面上确认框已经把"会删掉 N 周教案"说清楚了，所以前端会直接带
       `cascade=true`；不带就说明调用方不知道自己在删什么。

    ⚠️ 两个数字（周数、任务数）都要**报回去**。删完只说一句"已删除"，
       老师没法确认删掉的是不是他以为的那些。
    """
    service = _service_or_503()

    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(404, "这门课还没有课程教学计划。", "刷新页面。")

    # ── 闸门 1：有在飞的任务 ──────────────────────────────────
    # ⚠️ 数的是**这门课**的 pending/running，不分 kind——所以一条正在跑的
    #    「生成规划」任务也拦得住（那正是最该拦的一种）。
    # ★★ 报回去的是**哪几周**，不是一个数字。2026-10-03 在盒子上撞出来的：
    #    老师点新加的「重新生成」之后那一周照旧写着「已生成」（前端那个 bug
    #    已单独修掉），他把整张周次表看完也找不到那个任务，于是连点五次删除
    #    规划——而提示只说"等周次表的状态变成「已生成」"，**它现在就是
    #    「已生成」**，这句话没法照做。数字帮不上忙，得点名。
    #
    # ⚠️ 这一段的**报法**已经和「改教学日历」「改写目标」共用一份实现
    #    （`_refuse_if_busy`）。三份拷贝的话，将来加一种任务 kind 会只改到
    #    其中一两处，而"少拦了哪一种"是看不出来的。
    #
    # ⚠️ 提示语里**原先还有一句**「实在要现在停，去盒子执行
    #    `systemctl restart gongzhi-web`」。删掉了：老师不是运维，
    #    SSH 上去敲 systemd 不是他能做的事，写在那儿只会让他觉得自己漏了
    #    一步、或者真去试然后更慌。周次表的「状态」列足够他判断。
    _refuse_if_busy(
        service, course_id,
        consequence="现在删计划会把它们删到一半。",
        hint="等这几周跑完再删——跑着的任务在周次表的「状态」列里看得见："
             "没有教案的周写着「排队中」「生成中」，**已经有教案的周在重新生成时"
             "写的是「重新生成中」**（那一周不会退回「未生成」，教案还是旧的那份）。",
    )

    # ── 闸门 2：会连带删掉教案，必须显式确认 ────────────────────
    lessons = _quiet(lambda: service.list_lessons(course_id), []) or []
    if lessons and not cascade:
        weeks = sorted(r.week for r in lessons)
        raise _fail(
            409,
            f"这门课已经有 {len(weeks)} 周教案（第 {'、'.join(map(str, weeks))} 周），"
            "删规划会把它们**连同你改过的内容**一起删掉，而且找不回来。",
            "确认要连教案一起删，请重发一次并带上 `?cascade=true`；"
            "只想删某一周的话用 `DELETE /courses/{id}/lessons/{week}`。",
        )

    ok, gone_lessons, gone_jobs = _wrap(
        lambda: service.delete_course_plan(course_id),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if not ok:
        raise _fail(404, "这门课还没有课程教学计划。", "刷新页面。")
    return {
        "deleted": True,
        "course_id": course_id,
        # ★ 如实报出连带删掉了什么。只说 `"deleted": true` 的话，
        #   老师不知道那 12 周教案也没了——而那才是他真正失去的东西。
        "deleted_lessons": gone_lessons,
        "deleted_jobs": gone_jobs,
    }


@router.patch("/courses/{course_id}/plan")
def update_course_plan(
    course_id: str, body: PlanPatchBody, drop_lessons: bool = Query(False),
) -> dict[str, Any]:
    """改教学日历：周数、若干周的主题。**改完告诉老师哪几周要重新生成。**

    ★ 为什么要有这个接口：规划排出来的主题是模型按资料猜的，猜得不对时
    老师原先唯一的办法是**删掉课程教学计划重排一遍**——那会连他已经改好的
    12 周教案一起删掉。真实抱怨（2026-10-03）："教学日历规定了十六周
    不可以修改，你的课真的会持续十六周嘛。"

    ## ★★ 改完**不自动重新生成**

    重生成一周是一次云端调用（16–52 秒 + 约 14 500 输入 token）。
    改了 4 周的主题就自动跑 4 次，老师既没同意也不知道在花钱。
    所以这里只回一份 `need_regeneration` 的**周次清单**，让老师自己点。

    判断依据是 `LessonRecord.source_topic`（生成这一周时日历上写的主题），
    **精确比对、零猜测**。拿教案标题去模糊比对会把"主题改了但标题碰巧还像"
    判成没过期，而那种错**不报错**。
    ⚠️ `source_topic is None`（v3 之前生成的老教案）= **不知道**，**不标过期**：
    猜"老教案都过期"会让老师把十几周全部重生成（十几次云端调用）。

    ## 四道闸门

    1. **没有规划 → 404**。没有日历可改。
    2. **有任务在飞 → 409**（同 `DELETE /plan` 的闸门 1）。改小周数时，
       一条正在跑的「第 14 周」会写进一个**已经不存在的周**。
    3. **有教案会掉到新课表外面、且没带 `drop_lessons=true` → 409**，
       **点名是哪几周**。这条防的是**裸调接口**：页面上确认框已经把
       "会删掉哪几周"说清楚了，所以前端总是带这个参数；不带就说明
       调用方不知道自己在删什么。
    4. **主题为空 / 周次超出新周数 → 422**（`PlanPatchBody` 的校验器 +
       下面那段跨字段检查）。

    ⚠️ 越界教案**必须连它们一起删**，不能留着：`coverage_from_lessons()`
       是纯折叠（`edge/audit.py`），**不看周数上限**——留着的第 13–16 周
       知识点仍然进「已覆盖，禁止重复」清单，后面几周会去回避
       **没人教的内容**，而且不报错。同 `DELETE /plan`。
    """
    service = _service_or_503()

    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有教学日历可改。",
            "先点「生成课程教学计划」——周次和主题都在它里面。",
        )

    # ── 闸门 2：有在飞的任务（同 `DELETE /plan`，也要**点名**）───
    _refuse_if_busy(
        service, course_id,
        consequence="现在改周数会把它们写到一个不存在的周上。",
        hint="等这几周跑完再改——周次表的「状态」列里看得见，"
             "已经有教案的周在重新生成时写的是「重新生成中」。",
    )

    # ── 闸门 4 的跨字段部分：新日历里不许有超出周数的周 ──────────
    # ★ 没带 `total_weeks` 就是"**不动**周数"，所以底数是**现在这个**——
    #   写死 16 的话，一门 12 周的课带上 `schedule={13: "..."}` 会被放行，
    #   而那一周此后永远生成不出来（没有主题）。同 `total_weeks` 的接口说明。
    new_total = (
        body.total_weeks if body.total_weeks is not None
        else _quiet(lambda: service.total_weeks(course_id), 16)
    )
    out_of_range = sorted(
        w for w in (body.schedule or {}) if w > new_total
    )
    if out_of_range:
        raise _fail(
            422,
            f"第 {'、'.join(map(str, out_of_range))} 周超出了新的周数"
            f"（{new_total} 周），这些周的主题没地方放。",
            "要么把周数改大一点，要么把这几周的主题去掉。",
        )

    # ── 改 ────────────────────────────────────────────────────
    try:
        result = _wrap(
            lambda: service.update_course_plan(
                course_id,
                schedule=body.schedule,
                total_weeks=body.total_weeks,
                drop_lessons=drop_lessons,
            ),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    except PlanEditConflict as exc:
        weeks = "、".join(map(str, exc.weeks))
        raise _fail(
            409,
            f"改成 {new_total} 周之后，第 {weeks} 周的教案会掉到课表外面，"
            "会被**连同你改过的内容**一起删掉，而且找不回来。",
            "确认要连这几周的教案一起删，请重发一次并带上 `?drop_lessons=true`；"
            "只想改主题不想动周数的话，请求里不要带 `total_weeks`。",
        ) from exc

    if result is None:                       # 理论上到不了：上面已经 404 过了
        raise _fail(404, "这门课还没有课程教学计划。", "刷新页面。")
    _, gone_lessons, gone_jobs, dropped_weeks = result

    # ── 「哪几周需要重新生成」────────────────────────────────
    # ⚠️ 用 `course_schedule` 而不是 `get_course_plan`：后者会顺带把
    #    全部教案折叠一遍（16 份 JSON 各解析一次）并算一次覆盖，
    #    而这里只要日历。
    schedule = _quiet(lambda: service.course_schedule(course_id), {}) or {}
    records = _quiet(lambda: service.list_lessons(course_id), []) or []
    need = sorted(
        r.week for r in records
        # ★ `is not None` 那一半不能省：`None` 是"**不知道**这一周是按
        #   哪个主题生成的"（v3 之前的老教案），猜它过期会让老师把
        #   十几周全部重生成。同 `LessonRecord.source_topic` 的纪律。
        if r.source_topic is not None and schedule.get(r.week) != r.source_topic
    )

    # ★★ 本来就存在的越界教案（`week` > 周数），**如实报出来**。
    #
    #   产生它的路只有一条：周数被改小过、而当时还没这道闸门（历史遗留）。
    #   盒上的「验证课程」现在正是这样（1 周、教案在第 1、3、4 周）。
    #
    #   ⚠️ 不删、也不拦（见 `store.update_course_plan` 里 `shrinking` 的注释：
    #   调用方没要求改小，就没有任何理由删他的教案）。但也**不能不说**——
    #   这些教案照样进「已覆盖，禁止重复」清单（`coverage_from_lessons`
    #   是纯折叠，不看周数上限），后面几周会去回避没人教的内容，
    #   而**哪儿都不报错**。这正是本模块一路在防的那种事。
    stale_weeks = sorted(r.week for r in records if r.week > new_total)

    return {
        "updated": True,
        "course_id": course_id,
        "total_weeks": new_total,
        # ★ 删了什么要**如实报出来**。只说"已保存"的话，老师不知道
        #   第 13–16 周那 4 份教案已经没了——而那才是他真正失去的东西。
        "dropped_lessons": gone_lessons,
        "dropped_jobs": gone_jobs,
        "dropped_weeks": dropped_weeks,
        # ★ 就地算出来，toast 能直接说「第 5、9 周需要重新生成」，
        #   老师不用自己在 16 行里找。
        "need_regeneration": need,
        # ↑ 这次改出来的；↓ 本来就有的。两者**不能混进同一个字段**：
        #   `need_regeneration` 是"这次保存造成的"，老师据此决定要不要重跑；
        #   这个是"之前就坏的"，一句"已保存"盖过去就等于永远不说。
        "out_of_range_lessons": stale_weeks,
        "note": _plan_patch_note(need, gone_lessons, dropped_weeks, stale_weeks),
    }


# --------------------------------------------------------------------------
# 学习目标一键改写
# --------------------------------------------------------------------------
#
# ★★ 这两个接口**故意是同步的**，是本模块房规（见文件头 7–11 行
#    「生成类接口一律 202 + job_id」）的**明确例外**。理由：
#    - 提示词里**没有资料片段、没有教学日历**，整份不到 1000 字
#    - 产出是两个字段的 JSON，量级 3–10 秒
#    - 老师就盯着对比框等，没有"关掉页面回头再看"的需求
#    那条房规针对的是 16–52 秒的教案/规划调用，不是这个。
# ★ 2026-10-04 加**第三条**同类例外：`slides/draft`（课件大纲补内容，
#   见它自己的 docstring）。同一条理由——小提示词、无检索、秒级。
#
# ★ 拆成两个接口而不是一个带 `?commit=` 的：
#    预览**花钱不写库**，提交**写库不花钱**——副作用类别不同、幂等性也不同
#    （提交可安全重试，预览重试就是重花钱）。塞进一个 handler 就是
#    「一个口子两个含义」，而 `base_statement` 这个乐观锁也只有提交需要。

#: `CloudCallError.kind` → `(状态码, 下一步做什么)`。
#: ⚠️ **表必须覆盖全 `CloudCallError.KINDS`**，有测试钉着——
#:    漏一个的后果是 `KeyError` 落成 500，而 500 会把排查方向引向"服务器坏了"。
#: ★ 这张表现在**服务三条同步路由**（改目标的两条 + 课件补内容一条），
#:   所以名字不叫 `_REWRITE_STATUS` 了。`stale`/`unmeasurable` 只有改目标那两条会抛。
_CALL_STATUS: dict[str, tuple[int, str]] = {
    "redaction": (
        422,
        # ★ 说「框里」不说「对比框」：这张表服务**三条**同步路由，而对比框
        #   只有「重新改写」有——课件补内容那条根本没有（2026-10-04 在盒子上
        #   打这条负路径时打出来的）。error 那句早就改成通用了，这句忘了跟。
        "这跟知识库里的资料没关系，是这句话本身踩到了触发词。"
        "把明显敏感的那几个字去掉再试一次，或者直接在框里自己改一句。",
    ),
    "model": (
        502,
        "这是生成服务那边的问题，**不是你的资料或写法有问题**。"
        "重试一次通常就好；一直这样请把下面这句给管理员。",
    ),
    "stale": (409, "刷新页面重新改写一次。"),
    "unmeasurable": (
        422,
        "在对比框里把动词换成「能分析…」「能应用…」这样的说法再保存。",
    ),
}


def _call_error(exc: CloudCallError) -> HTTPException:
    """把服务层**同步付费调用**的失败翻成 HTTP（改目标、课件补内容都走它）。

    ⚠️ `kind` 未知时**不静默兜底成 500**：那会把一个"我们表没写全"的 bug
    伪装成"服务器出错了"。用 `AssertionError` 之类直接炸出来更好查——
    但生产上不能因为一个没登记的 kind 就把请求搞挂，所以退回 502 并**如实说明**。
    """
    status, hint = _CALL_STATUS.get(exc.kind, (502, "重试一次；一直这样请联系管理员。"))
    return _fail(status, str(exc), hint)


@router.post("/courses/{course_id}/plan/outcomes/{outcome_id}/rewrite")
def rewrite_outcome(course_id: str, outcome_id: str) -> dict[str, Any]:
    """请模型把**一条**学习目标改写成能出题考的说法。**预览，不落库。**

    返回 `original` / `proposed` 两份，前端据此弹对比框。老师可以在框里
    改完再调下面的 PATCH 保存。

    ## 为什么 `outcome_id` 走路径而不是 body

    它是**稳定身份**（`O-1`…），`AssessmentItem.covers_outcome_ids` 和
    `CoverageState.covered_outcome_ids` 都按它指着目标。放进 body 就有
    "路径里一个、body 里一个"的分歧可能——`edit_lesson` 专门防过这一类。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 / 没有这个 `outcome_id` | 404 |
    | 这门课有任务在飞 | 409 |
    | 脱敏闸门拦住（那句话本身有触发词） | 422 |
    | 模型/网关没产出可用的东西 | **502** |

    ⚠️ 502 是「生成失败不是 5xx」（见文件头 19–31 行）的例外：那条纪律成立
    是因为**异步任务有 `job.error` 字段**可以承载结果。同步路由没有 job，
    模型失败只能走 HTTP 状态码。
    """
    service = _service_or_503()
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有学习目标可改。",
            "先点「生成课程教学计划」。",
        )

    # ★ 在飞的任务必须先拦：一条跑着的规划任务会**重排 `outcome_id`**
    #   （按位置编号），于是预览对着的是一个马上就不存在的 id。
    _refuse_if_busy(
        service, course_id,
        consequence="现在改写会对上一个马上就不存在的目标编号。",
        hint="等它跑完再改写——「状态」列里看得见。",
    )

    try:
        result = _wrap(
            lambda: service.rewrite_outcome(course_id, outcome_id),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    except CloudCallError as exc:
        raise _call_error(exc) from exc

    if result is None:
        raise _fail(
            404, f"这门课里没有编号为 {outcome_id} 的学习目标。",
            "刷新页面——它可能被重新生成过了（编号会变）。",
        )
    return {
        "course_id": result.course_id,
        "outcome_id": result.outcome_id,
        "original": result.original.model_dump(mode="json"),
        "proposed": result.proposed.model_dump(mode="json"),
        "warning": result.warning,
        "note": result.note,
    }


@router.patch("/courses/{course_id}/plan/outcomes/{outcome_id}")
def update_course_plan_outcome(
    course_id: str, outcome_id: str, body: RewriteCommitBody,
) -> dict[str, Any]:
    """保存改写后的学习目标，**并重算对齐审计**。

    ★ 返回的 `alignment` 是**重算后**的，前端的面板直接用它刷新，
    不用再拉一次计划。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 / 没有这个 `outcome_id` | 404 |
    | 这门课有任务在飞 | 409 |
    | `base_statement` 与库里现句不符（预览后被别人改过） | 409 |
    | 空句子 / 超 200 字 / 枚举非法 | 422（pydantic） |
    | `verb_level` 低于可测量下限 | 422 |

    ⚠️ **不因为 `alignment.passed == false` 就拒保存**：那门课可能**本来**
    就有别的缺口，跟这次改的这条没关系。这里只管这一条目标可不可考——
    用服务层的 `is_measurable`，和审计**同一把尺子**。
    """
    service = _service_or_503()
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有学习目标可改。",
            "先点「生成课程教学计划」。",
        )

    _refuse_if_busy(
        service, course_id,
        consequence="现在保存会对上一个马上就不存在的目标编号。",
        hint="等它跑完再保存——「状态」列里看得见。",
    )

    try:
        result = _wrap(
            lambda: service.update_course_plan_outcome(
                course_id, outcome_id,
                statement=body.statement,
                verb_level=body.verb_level,
                base_statement=body.base_statement,
            ),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    except CloudCallError as exc:
        raise _call_error(exc) from exc

    if result is None:
        raise _fail(
            404, f"这门课里没有编号为 {outcome_id} 的学习目标。",
            "刷新页面——它可能被重新生成过了（编号会变）。",
        )
    return {
        "saved": True,
        "course_id": result.course_id,
        "outcome_id": result.outcome_id,
        "outcome": result.outcome.model_dump(mode="json"),
        "alignment": result.alignment.model_dump(mode="json"),
        "note": result.note,
    }


@router.post("/courses/{course_id}/plan/outcomes")
def add_course_plan_outcome(course_id: str, body: OutcomeCreateBody) -> dict[str, Any]:
    """往计划里**加一条**学习目标，**并返回重算后的对齐审计**。

    ★ 新编号由存储层分配（`max + 1`，且不低于教案历史上用过的号）。
    路由**不回显编号规则**——老师只需要看到新那一行的编号是什么。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 | 404 |
    | 这门课有任务在飞 | 409 |
    | 空句子 / 超 200 字 / 枚举非法 | 422（pydantic） |

    ⚠️ **"不可测量"的说法在这里是允许的**（和 `update_course_plan_outcome`
    相反）：老师可能先加一句占位、回头用「重新改写」改。拦他的话，
    页面上就没有任何地方能让他先把这条加进去。提醒交给行上的橙色标签。
    """
    service = _service_or_503()
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有地方可以加学习目标。",
            "先点「生成课程教学计划」。",
        )

    _refuse_if_busy(
        service, course_id,
        consequence="现在加的这条会被整份替换掉。",
        hint="等它跑完再加——「状态」列里看得见。",
    )

    result = _wrap(
        lambda: service.add_course_plan_outcome(
            course_id, statement=body.statement, verb_level=body.verb_level,
        ),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if result is None:
        # 上面查过一次，这里是竞态兜底（计划在这两步之间被删掉了）。
        raise _fail(
            404, "这门课还没有课程教学计划，没有地方可以加学习目标。",
            "刷新页面——计划可能刚被删掉。",
        )
    return {
        "added": True,
        "course_id": result.course_id,
        "outcome": result.outcome.model_dump(mode="json"),
        "alignment": result.alignment.model_dump(mode="json"),
        "note": result.note,
    }


@router.delete("/courses/{course_id}/plan/outcomes/{outcome_id}")
def delete_course_plan_outcome(course_id: str, outcome_id: str) -> dict[str, Any]:
    """删掉一条学习目标，**并返回重算后的对齐审计**。

    ★ 返回的 `orphaned_assessments` 是**删完之后挂空了的考核项编号**。
    前端要拿它在 toast 里点名——因为页面上唯一会报警的对齐面板是关着的
    （`SHOW_ALIGNMENT_PANEL = false`），不点名的话这次删除**没有任何提示**。

    ⚠️ 引用过它的考核项**一个字节都不改**（页面上没有编辑那些引用的入口，
    清了就等于永远删不掉）。审计会把它当成一类正式缺口
    （`GAP_ASSESSMENT_ORPHAN`），所以下面的 `alignment` 里看得见。

    ⚠️ 已经生成的教案里那份 `outcomes` 拷贝**不动**，所以**别的周不用重新生成**
    ——这一点和改日历不同（改日历会让受影响的周真的过期）。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 / 没有这个 `outcome_id` | 404 |
    | 这门课有任务在飞 | 409 |
    """
    service = _service_or_503()
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有学习目标可删。",
            "先点「生成课程教学计划」。",
        )

    _refuse_if_busy(
        service, course_id,
        consequence="现在删会对上一个马上就不存在的编号。",
        hint="等它跑完再删——「状态」列里看得见。",
    )

    result = _wrap(
        lambda: service.delete_course_plan_outcome(course_id, outcome_id),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if result is None:
        raise _fail(
            404, f"这门课里没有编号为 {outcome_id} 的学习目标。",
            "刷新页面——它可能被重新生成过了（编号会变）。",
        )
    return {
        "deleted": True,
        "course_id": result.course_id,
        "outcome_id": result.outcome_id,
        "alignment": result.alignment.model_dump(mode="json"),
        "orphaned_assessments": result.orphaned_assessments,
        "note": result.note,
    }


@router.patch("/courses/{course_id}/plan/assessments")
def update_course_plan_weights(
    course_id: str, body: AssessmentWeightsBody,
) -> dict[str, Any]:
    """改考核项权重，**只传改过的那些**。返回全部考核项与**合计**。

    ★ **不校验合计、不归一化**（用户明确口径）：填 95% 就存 95%。
    `total_weight` 是 0..1 的小数，页面负责 ×100 显示 + 提醒。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 | 404 |
    | 这门课有任务在飞 | 409 |
    | `weights` 里有不认识的 `item_id` | **409，一个字节都不写** |
    | 权重不在 0..1 / 空的 `weights` | 422（pydantic） |

    ★ `item_id` 对不上**就是**这一路的乐观锁：计划被重新生成过的话，
    `A-1…` 全变，这一发正好被挡住，不用另引入 base 快照。
    回 409 而不是 422 —— 这不是"你写错了"，是"你看到的和库里不是一回事"，
    和 `PlanEditConflict`、`CloudCallError("stale")` 同一类，
    三种"页面过期了"共用一个状态码，前端一套话术。
    """
    service = _service_or_503()
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有考核权重可改。",
            "先点「生成课程教学计划」。",
        )

    _refuse_if_busy(
        service, course_id,
        consequence="现在保存的权重会被整份替换掉。",
        hint="等它跑完再保存——「状态」列里看得见。",
    )

    try:
        result = _wrap(
            lambda: service.update_course_plan_weights(course_id, body.weights),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    except UnknownAssessmentItems as exc:
        raise _fail(
            409,
            f"这几项考核在这门课的计划里不存在：{'、'.join(exc.item_ids)}。"
            "一个字节都没写。",
            "刷新页面重新打开这一栏——计划可能刚被重新生成过（编号会变）。",
        ) from exc

    if result is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有考核权重可改。",
            "刷新页面——计划可能刚被删掉。",
        )
    return {
        "saved": True,
        "course_id": result.course_id,
        "assessments": [a.model_dump(mode="json") for a in result.assessments],
        "total_weight": result.total_weight,
        "alignment": (
            result.alignment.model_dump(mode="json")
            if result.alignment is not None else None
        ),
        "note": result.note,
    }


def _plan_patch_note(
    need: list[int], gone_lessons: int, dropped_weeks: list[int],
    out_of_range: list[int] | None = None,
) -> str:
    """保存后的那句话。**每一句都要给出下一步动作。**

    ⚠️ 顺序是"先说失去了什么"——删掉教案比"需要重新生成"严重得多，
    而两件事同时发生是完全可能的（改小周数 + 顺手改了某周主题）。
    """
    parts = ["教学日历已保存。"]
    if dropped_weeks:
        parts.append(
            f"第 {'、'.join(map(str, dropped_weeks))} 周掉到了课表外面，"
            f"{gone_lessons} 份教案已经跟着删掉了。"
        )
    if need:
        parts.append(
            f"第 {'、'.join(map(str, need))} 周的主题改过了，"
            "教案还是按旧主题生成的——需要重新生成。"
            "在周次表里点这几周的「重新生成」。"
        )
    # ⚠️ 这一段**不是这次改动造成的**，所以语气上要分开：它说的是"这门课
    #   早就有一处不一致"，而不是"你刚才干了什么"。混进上面两段里的话，
    #   老师会以为是自己的操作把教案弄丢了。
    if out_of_range:
        # ⚠️ 这里**不能**写"把周数改小一次就能清掉"：这门课的周数可能已经是
        #   1 周了，再改小没有意义，而闸门只在**严格改小**时才删。
        #   让老师照着做一件做不到的事，比不说更糟。
        parts.append(
            f"另外，第 {'、'.join(map(str, out_of_range))} 周的教案超出了这门课的"
            "周数——它们不在周次表里（所以页面上点不到），但内容仍然算作"
            "「已讲过」，后面几周会避开它们。这处不一致是以前留下来的，"
            "要清掉只能删掉课程教学计划重新生成。"
        )
    return "".join(parts)


# --------------------------------------------------------------------------
# 逐周教案
# --------------------------------------------------------------------------


@router.get("/courses/{course_id}/lessons")
def list_lessons(course_id: str) -> dict[str, Any]:
    """周次表：每一周的教案状态 + 缺口 + 覆盖 + **人工修改率**。

    ★ `missing_weeks` 必须报出来：第 4 周永久失败后第 5 周仍会生成
    （这是对的，一个坏周不该卡死 12 周），但老师必须知道第 4 周是空的。

    ★ `edit_stats` 是 PRD 6.1 的验收指标（≤ 20%）。它和 `coverage` 并列
      挂在这个接口上，用的是**同一份 `records`**——不另开接口，
      也不加 Protocol 方法：那是纯函数，而 `records` 已经在这儿了。
      另开一个接口 = 两个快照（见 `contracts/tasks.py` 对「三次往返」的批判）。
    """
    service = get_lesson_service()
    records = _wrap(
        lambda: service.list_lessons(course_id),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    total = _quiet(lambda: service.total_weeks(course_id), 16)
    weeks_with_lesson = {r.week for r in records}
    # ⚠️ 用 `course_schedule` 而不是上面那个 `get_course_plan`：后者会把
    #    全部教案再折叠一遍（16 份 JSON 各解析一次）并算一次覆盖，
    #    而这里只要日历。周次表是最常刷的接口（每 2 秒轮询一次）。
    schedule = _quiet(lambda: service.course_schedule(course_id), {}) or {}
    return {
        "available": bool(getattr(service, "is_available", lambda: False)()),
        "course_id": course_id,
        "total_weeks": total,
        "lessons": [_record_payload(r, schedule) for r in records],
        "missing_weeks": [w for w in range(1, total + 1) if w not in weeks_with_lesson],
        "coverage": _quiet(
            lambda: service.coverage(course_id).model_dump(mode="json"), None
        ),
        # ★ **刻意不套 `_quiet`**：上面几项跨服务边界（可能连不上库），
        #   而这一项只吃手上已有的 `records`，是纯函数。它要真抛了，
        #   就是**每门课每次都抛**——那正是我们要它响的时候，
        #   不该被 `_quiet` 吞成一个永远是 `None` 的字段（「算了但没算对、
        #   还不报错」是这个仓库最防的一类失败）。
        "edit_stats": edit_stats(records).model_dump(mode="json"),
        "jobs": [j.model_dump(mode="json") for j in _quiet(
            lambda: service.list_jobs(course_id), []
        )],
        "pending": _quiet(lambda: service.count_pending(course_id), 0),
    }


@router.post("/courses/{course_id}/lessons", status_code=202)
def enqueue_lessons(course_id: str, body: WeeksBody) -> dict[str, Any]:
    """把若干周**一次**排进队列。**全成或全不成**（见 `store.enqueue_lesson_jobs`）。

    ⚠️ 这里**故意不照抄** `kb.py` 的批量上传（那里逐个报告成败、
    允许部分成功，注释写着「五份里坏了一份，不该把另外四份一起退掉」）。
    教案批量要的恰恰相反：半途而入的批量会产生「1–7 周有、8–16 周永远没有」
    的课程，**且哪儿都不报错**。

    ⚠️ 已经在排队的周会被**忽略**（不是报错）：老师连点两次不该炸。
    所以返回的 `added` 可能少于 `weeks`，`skipped` 如实报出被忽略的周。
    """
    service = _service_or_503()
    # ⚠️ 这里的 `kind` 只可能是 `"lesson"`——`WeeksBody._sane_kind` 挡着
    #    （见那里的 ★★）。所以「必须先有规划」这条**每次**都成立，
    #    不再需要按 kind 分支。
    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            409,
            "这门课还没有课程教学计划，不能生成逐周教案。",
            "先生成课程教学计划——逐周教案的目标与考核都挂在它上面。",
        )

    # ★★ 没有主题的周**不许入队**。教案是按主题去检索资料、拼提示词的，
    #   没有主题那次调用就是**白花钱**，而且生成出来的东西名不副实——
    #   而这两件事都不报错。周数改大之后新增的周正是这样。
    #   ⚠️ worker 侧另有一道同样的闸门（`NO_TOPIC_REPLY`）。两道都要：
    #   入队的路不止一条，而 worker 那道是最后一道。
    no_topic = sorted(
        w for w in body.weeks
        if not (plan.schedule.get(w) or "").strip()
    )
    if no_topic:
        raise _fail(
            409,
            f"第 {'、'.join(map(str, no_topic))} 周在教学日历上还没有主题，"
            "生成不了——教案是**按主题**去检索资料、拼提示词的。",
            "打开「编辑教学日历」给这几周填上主题，再点生成。",
        )

    job_ids = _wrap(
        lambda: service.enqueue_weeks(course_id, body.weeks, body.kind),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    return {
        "course_id": course_id,
        "kind": body.kind,
        "job_ids": job_ids,
        "added": len(job_ids),
        # ⚠️ **不要**写成 `... if job_ids else []`：新建 0 条时被忽略的
        #    恰恰是**全部**周次，写 `[]` 会反过来说「一条都没被跳过」。
        "skipped": sorted(set(body.weeks) - _weeks_of(job_ids)),
        "pending": _quiet(lambda: service.count_pending(course_id), 0),
    }


@router.get("/courses/{course_id}/lessons/{week}")
def get_lesson(course_id: str, week: int) -> dict[str, Any]:
    """一周的教案：**生成版 + 编辑版都给**。

    ★ 两版都给是为了让「人工修改率」在页面上看得见——它是 PRD 的验收指标
    （≤20%），而只看编辑版是算不出这个数的。
    """
    service = _service_or_503()
    record = _wrap(
        lambda: service.get_lesson(course_id, week),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if record is None:
        raise _fail(
            404,
            f"第 {week} 周还没有教案。",
            "在周次表里勾选这一周，点「生成」。",
        )
    schedule = _quiet(lambda: service.course_schedule(course_id), {}) or {}
    return {
        "course_id": course_id, "week": week,
        **_record_payload(record, schedule),
    }


@router.put("/courses/{course_id}/lessons/{week}")
def edit_lesson(course_id: str, week: int, plan: LessonPlan) -> dict[str, Any]:
    """记录老师改过的那一版。

    ⚠️ 只写编辑版，**生成版一个字节都不动**——「人工修改率」是两者比出来的。
    覆盖折算取生效版本，所以改完立刻就影响后面几周要回避的知识点。

    请求体就是完整的 `LessonPlan`（前端拿到 `GET` 的结果改完整个发回来），
    不做字段级 patch：教案是老师看着一整页改的，每次都想看到改完的整体。
    """
    service = _service_or_503()
    if plan.week != week or plan.course_id != course_id:
        # ⚠️ 路径参数和请求体里的身份对不上，是**前端串了页面**的典型信号。
        #    照单全收会把 A 课的教案写到 B 课名下，且不报错。
        raise _fail(
            400,
            f"请求体里的身份与路径不符：路径是 {course_id} 第 {week} 周，"
            f"体里是 {plan.course_id} 第 {plan.week} 周。",
            "刷新页面重试；若反复出现，看浏览器控制台是不是有并发请求写错了课程。",
        )
    ok = _wrap(
        lambda: service.edit_lesson(course_id, week, plan),
        "看 `journalctl -u gongzhi-web -n 50`。",
    )
    if not ok:
        raise _fail(
            404,
            f"第 {week} 周还没有教案，改不了。",
            "先生成这一周，再改。",
        )
    return {"saved": True, "course_id": course_id, "week": week}


@router.delete("/courses/{course_id}/lessons/{week}")
def delete_lesson(course_id: str, week: int) -> dict[str, Any]:
    """删掉一周。覆盖折算会**自然**少掉它的知识点——第 8 周就不必再回避它。"""
    service = _service_or_503()
    if not _wrap(
        lambda: service.delete_lesson(course_id, week),
        "看 `journalctl -u gongzhi-web -n 50`。",
    ):
        raise _fail(404, f"第 {week} 周本来就没有教案。", "刷新周次表。")
    return {"deleted": True, "course_id": course_id, "week": week}


# --------------------------------------------------------------------------
# 课件大纲：让 AI 给一页补内容（同步，不落库）
# --------------------------------------------------------------------------


@router.post("/courses/{course_id}/lessons/{week}/slides/draft")
def draft_slide(course_id: str, week: int, body: SlideDraftBody) -> dict[str, Any]:
    """按**这一周的教案**，给课件大纲的第 `page` 页起草要点与备注。

    ## ★ 这是第三条同步付费路由

    房规是「生成类一律 202 + `job_id`」（见文件头 7–11 行）。这条和
    「学习目标一键改写」那两条一样是**书面例外**：提示词里**没有检索片段**，
    依据只是这一周已经生成好的教案（几百字），产出是两个字段的 JSON，
    量级几秒——老师加完一页标题、点一下就盯着等结果。

    ## ★ 草稿**不落库**

    产出只回给前端，写进抽屉的表单字段。老师核对、改完，点「保存修改」
    走的是现有的整对象 `PUT /lessons/{week}`。所以这条路由**不写任何东西**，
    存储层零改动。关掉抽屉 = 丢掉草稿。

    ⚠️ 因此**保存之后**这一页的 `citations` 仍然是生成那一刻的来源，
    不含这一页。前端**不许**让页面暗示这一页"有依据"（见文档 §3.1）。

    ## 状态码

    | 情形 | 码 |
    |---|---|
    | 没有课程教学计划 / 这一周没有教案 | 404 |
    | 计划任务、或**这一周自己**在飞 | 409（点名） |
    | `title` 空 / `page < 1` / 超长 | 422（pydantic） |
    | 脱敏闸门拦住（这一页的标题/内容踩到触发词） | 422 |
    | 模型/网关没产出可用的东西 | **502** |

    ★ 别的周在飞**不拦**：这条路只读「这一周 + 计划」，第 5 周在跑不影响
    第 12 周补内容。生成一整个计划要好几分钟，全拦等于这个按钮全程不可用
    （见 `_refuse_if_busy` 的 `weeks` 参数）。
    """
    service = _service_or_503()

    plan = _quiet(lambda: service.get_course_plan(course_id), None)
    if plan is None:
        raise _fail(
            404, "这门课还没有课程教学计划，没有可依据的教案内容。",
            "先点「生成课程教学计划」，再生成这一周的教案。",
        )

    # ★ 窄闸门：只拦规划任务和**这一周**自己的任务（见 docstring）。
    _refuse_if_busy(
        service, course_id,
        consequence="现在补出来的内容会跟着一个马上被换掉的教案一起作废。",
        hint="等它跑完再补——「状态」列里看得见。",
        weeks={week},
    )

    try:
        result = _wrap(
            lambda: service.draft_slide(
                course_id, week,
                page=body.page, title=body.title,
                bullets=body.bullets, notes=body.notes,
            ),
            "看 `journalctl -u gongzhi-web -n 50`。",
        )
    except CloudCallError as exc:
        raise _call_error(exc) from exc

    if result is None:
        raise _fail(
            404, f"第 {week} 周还没有教案，没有可以依据的内容。",
            "在周次表里勾选这一周，点「生成」。",
        )
    return {
        "course_id": result.course_id,
        "week": result.week,
        "page": result.page,
        "bullets": list(result.bullets),
        "notes": result.notes,
        "note": result.note,
    }


# --------------------------------------------------------------------------
# 导出
# --------------------------------------------------------------------------


@router.get("/courses/{course_id}/lessons/{week}/preview")
def preview_lesson(
    course_id: str, week: int, fmt: str = Query(default="markdown"),
) -> dict[str, Any]:
    """教案渲染成文本预览（默认 markdown）。

    ★ markdown 那条路**零依赖**，渲染库整个没装也照样能用
    （见 `edge/export.py`）。页面预览走它，老师任何时候都有得看。
    """
    service = _service_or_503()
    if fmt not in ("markdown", "md"):
        raise _fail(
            400, f"预览只支持 markdown，收到了 {fmt!r}。",
            "docx / pptx 是二进制，用 `/export` 下载，别当预览读。",
        )
    out = _export_or_fail(service, course_id, week, "markdown")
    return {
        "course_id": course_id,
        "week": week,
        "markdown": out[0].decode("utf-8"),
    }


@router.get("/courses/{course_id}/lessons/{week}/export")
def export_lesson(course_id: str, week: int, fmt: str = Query()) -> Response:
    """导出成 pptx / docx / markdown。**直接流字节，不落盘**。

    ★ 落盘会被 `store.sweep_orphan_files()` 在重启后静默删掉
    （它会清掉 `data/files/` 下所有文件名前缀不是已登记 `doc_id` 的文件）。
    老师只会发现「上周导出的文件不见了」，而且不报错。

    ★ 中文文件名必须 RFC 5987 编码，否则浏览器拿到的是乱码文件名。
    """
    service = _service_or_503()
    data, media_type, filename = _export_or_fail(service, course_id, week, fmt)

    # ⚠️ 这是本文件**唯一**一处 import `edge`，而且是**函数内** import，理由说清楚：
    #
    # 那条分层纪律（`tests/test_kb_imports.py` 的 `test_web_layer_never_imports_edge`）
    # 要防的是「**模型在不在**这个判断漏到路由层」——以后换检索后端、
    # 把知识库挪到另一个进程，都不该改到路由。而 `content_disposition`
    # 是纯字符串处理（`urllib.parse` 是标准库），**碰不到任何模型**，
    # 也不做任何可用性判断，所以它不在这条纪律要防的范围里。
    #
    # 不把它复制一份到 `web/`：RFC 5987 编码写两遍，将来改一处漏一处，
    # 而症状是「中文文件名变乱码」——一个不会报错、只会让人困惑的 bug。
    # 真要有第二处用到，就把它挪进 `interfaces/`，别再多一处函数内 import。
    from edge.export import content_disposition

    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": content_disposition(filename)},
    )


def _export_or_fail(service, course_id: str, week: int, fmt: str):
    """渲染，并把三种失败翻译成状态码。

    ⚠️ **`ImportError` 必须单独接住**：渲染库没装时它是从 `edge/export.py`
    的函数内 import 抛出来的，落到通用兜底会变成 500 ——
    而这是**部署问题**（盒子上的 pip install 没跑完），不是程序出错。
    500 会让排查的人去翻代码，503 + 「装什么」才是能照着做的。
    """
    try:
        out = service.export_lesson(course_id, week, fmt)
    except ImportError as exc:
        raise _fail(
            503,
            f"导出 {fmt} 需要的渲染库没装：缺 {exc.name or '未知模块'}。",
            '在盒子上装：venv/bin/pip install -e ".[export]"（markdown 预览不受影响）',
        ) from exc
    except ValueError as exc:
        raise _fail(400, str(exc), "可用格式见 `/api/lesson/status` 的 formats。") from exc
    except NotImplementedError as exc:
        raise _fail(503, str(exc), "教案后端没有就绪。") from exc
    except Exception as exc:
        raise _fail(
            500, f"导出失败：{exc.__class__.__name__}: {exc}",
            "看 `journalctl -u gongzhi-web -n 50`。",
        ) from exc
    if out is None:
        raise _fail(
            404, f"第 {week} 周还没有教案，导不出。",
            "在周次表里生成这一周。",
        )
    return out


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------


@router.get("/jobs")
def list_jobs(course_id: str | None = None) -> dict[str, Any]:
    """任务列表。`course_id` 不传就是全部。"""
    service = get_lesson_service()
    return {
        "available": bool(getattr(service, "is_available", lambda: False)()),
        "jobs": [
            j.model_dump(mode="json")
            for j in _quiet(lambda: service.list_jobs(course_id), [])
        ],
    }


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    """单条任务。**前端轮询用它。**

    ★ 生成失败**不是 5xx**，是 200 + `state: "failed"` + `error`。
    失败原因（资料不足 / 被脱敏闸门拦下 / 模型回复坏了）是业务结果，
    前端要按 `state` 渲染成一行的说明，而不是弹一个红色的错误框。
    """
    service = get_lesson_service()
    job = _quiet(lambda: service.get_job(job_id), None)
    if job is None:
        raise _fail(404, f"没有这条任务：{job_id}", "刷新页面，任务可能已经被清理。")
    return {"job": job.model_dump(mode="json")}


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _record_payload(record, schedule: dict[int, str]) -> dict[str, Any]:
    """一周教案的 JSON。

    ★ `edited is None` 表示**老师还没看过**，不是「看过但没改」——
    这两件事在指标里不一样（见 `contracts/lesson.py` 的 `LessonRecord`），
    所以这里原样把 `None` 传出去，让前端自己决定怎么显示。

    `schedule` 是**教学日历**（`week -> 主题`），只用来算 `stale`。
    ⚠️ 这里**不改** `effective` / `effective_is_edited`：过期的教案仍然是
    **当前存在的最好信息**，覆盖折算和导出继续用它（见下面 `stale` 的说明）。
    """
    return {
        "lesson_id": record.lesson_id,
        "week": record.week,
        "generated": record.generated.model_dump(mode="json"),
        "edited": (
            record.edited.model_dump(mode="json")
            if record.edited is not None else None
        ),
        # 省得前端自己判断取哪一版。★ 覆盖折算和导出用的都是它。
        "effective_is_edited": record.edited is not None,
        # ★ 生成这一周时日历上写的主题。老师改过主题之后，这一周就"过期"了。
        "source_topic": record.source_topic,
        # ★★ 「这一周的教案是按**旧**主题生成的」，前端据此打「需重新生成」。
        #
        # 判断是**精确比对**，零猜测。拿教案标题去模糊比对会把"主题改了但
        # 标题碰巧还像"判成没过期，而那种错**不报错**。
        #
        # ⚠️ `source_topic is None`（v3 之前生成的老教案）= **不知道**，
        #    **不标过期**。猜"老教案都过期"会让老师把十几周全部重生成
        #    （十几次云端调用）；猜"都没过期"会漏掉真的过期的。
        #    不知道就说不知道——同 `_state_of` 的纪律。
        #
        # ⚠️ 过期的教案**照旧**参与覆盖折算（`effective` 不动）。
        #    让标记牵着覆盖走，后面每一周的生成结果都会随这个标记变，
        #    不可复现。这是**已知局限**，写在交付说明里。
        "stale": (
            record.source_topic is not None
            and schedule.get(record.week) != record.source_topic
        ),
    }


def _weeks_of(job_ids: list[str]) -> set[int]:
    """从新建的任务里取回周次，用来算 `skipped`。

    ⚠️ 回查一次而不是让 `enqueue_weeks` 多返回一个值：那是接口层的形状，
    不该为了少查一次库去改服务层的签名（服务层还有别的调用方）。
    """
    service = get_lesson_service()
    weeks: set[int] = set()
    for job_id in job_ids:
        job = _quiet(lambda jid=job_id: service.get_job(jid), None)
        if job is not None:
            weeks.add(job.week)
    return weeks


def _quiet(fn, default):
    """调一个不该让接口倒下的读接口。失败就给默认值（同 `kb.py`）。"""
    try:
        return fn()
    except Exception:
        return default
