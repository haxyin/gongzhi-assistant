"""`web/backend/lesson.py` 的接口回归测试。

## 这一层测什么，不测什么

**不测**生成质量、不测覆盖折算、不测事务原子性——那些在
`test_lesson_service.py` / `test_lesson_store.py` 里，用真 `LessonStudio` 测。
这里测的是**接口层自己的职责**：

1. ★ **路由顺序**：`/api/lesson/*` 必须命中 JSON，而不是被 SPA 兜底回一份
   `index.html`。顺序错了以后的报错是「JSON 解析失败」，跟「注册晚了一行」
   看起来毫无关系。
2. ★ **调用方传的 `coverage` 被忽略**。契约里留着这个字段（给客户端渲染用），
   但只要它有一个入口能走到服务层，一个 HTTP 请求就能注入空集合强制重复、
   或注入满集合压制内容，**而且不报错**。
3. ★ **批量入队不许排规划任务**（`kind` 只认 `lesson`）。放行 `course_plan`
   等于给「覆盖已有规划」开了一条**没有幂等检查**的后门，而且是静默的
   —— 见 `test_enqueue_refuses_to_impersonate_a_course_plan`。
4. **降级分层次**：后端没就绪 503 / 渲染库没装 503 / 格式不认识 400 /
   这一周没有 404 / 生成失败 200。这五种混成一种，老师就不知道该干什么。
5. **导出真的带回能用的响应头**（中文文件名 RFC 5987），不是只有字节。

假服务是关键：不注入的话这些测试全得在盒子上跑，等于不测。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from contracts.common import CourseRef, JobState, Term
from contracts.homework import QACitation
from contracts.lesson import (
    AlignmentGap,
    AlignmentReport,
    AssessmentItem,
    AssessmentWeightsApplied,
    CoursePlan,
    CoverageState,
    LearningOutcome,
    LessonJob,
    LessonPlan,
    LessonRecord,
    # PRD 6.1 的「人工修改率」。定义在 contracts，路由直接拿 records 折算。
    edit_stats,
    OutcomeAdded,
    OutcomeDeleted,
    OutcomeRewrite,
    OutcomeRewriteApplied,
    CloudCallError,
    PlanEditConflict,
    SlideDraft,
    SlideOutline,
    UnknownAssessmentItems,
    VerbLevel,
)
from interfaces.lesson_service import UnavailableLessonService, set_lesson_service
from web.backend.app import app

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


def _plan(week: int = 3, *, title: str = "词法分析") -> LessonPlan:
    return LessonPlan(
        lesson_id=f"C-1:W{week}", course_id="C-1", week=week, title=title,
        outcomes=[LearningOutcome(outcome_id="O-1", statement="能转换",
                                  verb_level="apply")],
        knowledge_points=["记号"],
        slides_outline=[SlideOutline(title="引言", bullets=["字符流"])],
        citations=[QACitation(source_doc_id="d1", source_title="编译原理",
                              locator="p.12", snippet="...")],
    )


def _course_ref() -> CourseRef:
    return CourseRef(course_id="C-1", name="编译原理", term=Term(year=2026, half=1))


def _course_plan(*, weeks: int = 4, **over) -> CoursePlan:
    """一份**日历填满**的规划。

    ⚠️ 默认周次是 4（= `FakeLesson.total_weeks()` 的默认值），别写 16：
    周数写大了，`{"weeks": [5]}` 这类请求会因为**第 5 周没有主题**被网关掉，
    而那条测试想测的根本不是这件事。
    """
    base = dict(
        plan_id="C-1:plan",
        course=_course_ref(),
        schedule={w: f"第 {w} 周主题" for w in range(1, weeks + 1)},
    )
    base.update(over)
    return CoursePlan(**base)


def _job(state: JobState = JobState.SUCCEEDED, **over) -> LessonJob:
    base: dict[str, Any] = dict(
        job_id="j1", course_id="C-1", week=3, kind="lesson",
        state=state, attempts=1, created_at=NOW,
    )
    base.update(over)
    return LessonJob(**base)


class FakeLesson:
    """够用的假教案服务。**不碰模型、不碰 SQLite、不起线程。**"""

    name = "fake"

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.reason = "假服务：后端没就绪"
        self.records: dict[int, LessonRecord] = {3: LessonRecord(
            lesson_id="C-1:W3", course_id="C-1", week=3, generated=_plan(3),
        )}
        self.plan: CoursePlan | None = None
        #: 这门课当前是几周。路由算「新周数」时会读它（不传 `total_weeks`
        #: 就是"不动周数"），所以要跟 `plan` 一起被 `update_course_plan` 改。
        self.plan_total = 4
        self.jobs: list[LessonJob] = []
        self.enqueued: list[tuple[str, list[int], str]] = []
        self.enqueue_result: list[str] | None = None
        #: `update_course_plan` 收到的**全部实参**，一条条记下来给测试断言。
        self.plan_updates: list[dict[str, Any]] = []
        self.export_error: Exception | None = None
        self.edited: list[tuple[str, int, LessonPlan]] = []
        self.deleted: list[int] = []
        self.plans_deleted: list[str] = []
        self.started = 0
        self.stopped = 0
        # ── 学习目标改写（本次新增的两个同步接口）──
        #: 预览调了哪些 `(course_id, outcome_id)`，用来断言"预览不落库"
        self.rewrites: list[tuple[str, str]] = []
        #: 提交收到的**全部实参**（含 `base_statement`——乐观锁要看得见）
        self.outcome_updates: list[dict[str, Any]] = []
        #: 让服务层抛哪个域错误（路由该翻成 409/422/502 的那个）
        self.sync_error: Exception | None = None
        self.rewrite_proposed: LearningOutcome | None = None
        self.rewrite_warning: str | None = None
        #: 提交返回的那份审计。**故意和 `plan.alignment` 不同**——
        #   路由要是把计划里那份原样回给前端（而不是服务层重算的），
        #   老师的页面上就会一直挂着一条已经修好的缺口。
        self.commit_alignment = AlignmentReport(
            passed=True, score=1.0, gaps=[], created_at=NOW,
        )
        # ── 老师直接改规划：加/删目标、改权重（本次新增的三条）──
        #: 加目标收到的**全部实参**
        self.outcome_adds: list[dict[str, Any]] = []
        #: 删目标收到的 `(course_id, outcome_id)`
        self.outcome_deletes: list[tuple[str, str]] = []
        #: 改权重收到的 `(course_id, weights)`
        self.weight_updates: list[tuple[str, dict[str, float]]] = []
        #: 新目标分配的编号（真实现由存储层算，这里由测试钉死）
        self.next_outcome_id = "O-3"
        #: 删目标时返回的**挂空的考核项**（真实现是算出来的）
        self.orphans: list[str] = []
        # ── 课件大纲补内容（第四条同步接口）──
        #: 补内容收到的**全部实参**（含 `page`/`title`/`bullets`/`notes`）
        self.slide_drafts: list[dict[str, Any]] = []

    # ── 能力 ──
    def capabilities(self) -> set[str]:
        return {"course_plan", "lesson", "export"}

    def is_available(self) -> bool:
        return self.available

    def export_formats(self) -> list[str]:
        return ["docx", "markdown", "pptx"]

    # ── 规划 ──
    def get_course_plan(self, course_id: str) -> CoursePlan | None:
        return self.plan

    def generate_course_plan(self, course_id: str, total_weeks: int = 16) -> str:
        self.jobs.append(_job(kind="course_plan", week=total_weeks))
        return "job-plan"

    def course_schedule(self, course_id: str) -> dict[int, str]:
        """★ 读接口安静地返回空（同 `get_course_plan`）：没有规划就是空日历。"""
        return dict(self.plan.schedule) if self.plan is not None else {}

    def update_course_plan(self, course_id: str, *, schedule=None,
                           total_weeks=None, drop_lessons: bool = False):
        """模拟真实现的**关键形状**（局部合并 / 先问再删）。

        ⚠️ 这里必须照着 `edge/store.py` 的语义写，不能图省事直接返回一个
        固定元组：`schedule` 是整体替换的话，「只改一周不抹掉其余几周」
        这条测试会**空洞地通过**（假实现抹了，测试却发现不了）。
        """
        self.plan_updates.append({
            "course_id": course_id, "schedule": schedule,
            "total_weeks": total_weeks, "drop_lessons": drop_lessons,
        })
        if self.plan is None:
            return None

        current_total = self.plan_total
        new_total = current_total if total_weeks is None else int(total_weeks)
        merged = dict(self.plan.schedule)
        merged.update(schedule or {})

        # ★★ 「先问再删」只在调用方**明确要求改小**时发生。
        #   判据不能是「有没有越界教案」——盒上「验证课程」就是
        #   `total_weeks=1` 而教案在第 1、3、4 周，按后者判的话
        #   老师连改个错别字都会被拦住（见 `store.update_course_plan`）。
        shrinking = total_weeks is not None and new_total < current_total
        beyond: list[int] = []
        if shrinking:
            beyond = sorted(w for w in self.records if w > new_total)
            if beyond and not drop_lessons:
                raise PlanEditConflict(beyond)
            for w in beyond:
                self.records.pop(w, None)
            merged = {w: t for w, t in merged.items() if w <= new_total}

        self.plan = self.plan.model_copy(update={"schedule": merged})
        self.plan_total = new_total
        return new_total, len(beyond), 0, beyond

    # ── 学习目标改写 ──
    def rewrite_outcome(self, course_id: str, outcome_id: str):
        """预览。★ 只**记**调用，不改 `self.plan`——真实现也不落库。

        顺手把 `self.plan` 改掉的话，「预览不落库」这条测试会因为是
        假实现自己改的而**空洞地通过**。
        """
        self.rewrites.append((course_id, outcome_id))
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None:
            return None
        target = next(
            (o for o in self.plan.outcomes if o.outcome_id == outcome_id), None,
        )
        if target is None:
            return None
        return OutcomeRewrite(
            course_id=course_id, outcome_id=outcome_id, original=target,
            proposed=self.rewrite_proposed or target,
            warning=self.rewrite_warning,
            note="改写只改措辞，不改要教的内容。",
        )

    def update_course_plan_outcome(
        self, course_id: str, outcome_id: str, *,
        statement: str, verb_level: VerbLevel, base_statement: str | None = None,
    ):
        self.outcome_updates.append({
            "course_id": course_id, "outcome_id": outcome_id,
            "statement": statement, "verb_level": verb_level,
            "base_statement": base_statement,
        })
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None:
            return None
        target = next(
            (o for o in self.plan.outcomes if o.outcome_id == outcome_id), None,
        )
        if target is None:
            return None
        updated = LearningOutcome(
            outcome_id=outcome_id, statement=statement, verb_level=verb_level,
            measurable=True,
        )
        return OutcomeRewriteApplied(
            course_id=course_id, outcome_id=outcome_id, outcome=updated,
            alignment=self.commit_alignment,
            note="已保存。已经生成的教案里还是旧的写法。",
        )

    # ── 老师直接改规划（三条新的写接口）──
    def add_course_plan_outcome(self, course_id: str, *, statement: str,
                                verb_level: VerbLevel):
        self.outcome_adds.append({
            "course_id": course_id, "statement": statement,
            "verb_level": verb_level,
        })
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None:
            return None
        added = LearningOutcome(
            outcome_id=self.next_outcome_id, statement=statement,
            verb_level=verb_level, measurable=True,
        )
        self.plan = self.plan.model_copy(
            update={"outcomes": [*self.plan.outcomes, added]},
        )
        return OutcomeAdded(
            course_id=course_id, outcome=added,
            alignment=self.commit_alignment, note="已加进计划。",
        )

    def delete_course_plan_outcome(self, course_id: str, outcome_id: str):
        self.outcome_deletes.append((course_id, outcome_id))
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None:
            return None
        if not any(o.outcome_id == outcome_id for o in self.plan.outcomes):
            return None
        self.plan = self.plan.model_copy(update={"outcomes": [
            o for o in self.plan.outcomes if o.outcome_id != outcome_id
        ]})
        # ★ note 的措辞照真实现拼（`edge/lesson.py`）：挂空的考核项**要在
        #   这句话里点名**——页面唯一会报警的面板是关着的，就靠这句话。
        if self.orphans:
            note = (
                f"已删除。有 {len(self.orphans)} 项考核"
                f"（{'、'.join(self.orphans)}）原来挂在它上面，现在挂空了。"
            )
        else:
            note = "已删除。没有考核项挂在它上面，不用再改别的。"
        return OutcomeDeleted(
            course_id=course_id, outcome_id=outcome_id,
            alignment=self.commit_alignment,
            orphaned_assessments=list(self.orphans), note=note,
        )

    def update_course_plan_weights(self, course_id: str,
                                   weights: dict[str, float]):
        self.weight_updates.append((course_id, dict(weights)))
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None:
            return None
        known = {a.item_id for a in self.plan.assessments}
        unknown = [i for i in weights if i not in known]
        if unknown:
            # ★ 真实现：存储层算出"哪些不认识"，服务层抛这个异常。
            #   这里照着服务层**观察得到的**形状抛，路由的 except 才测得着。
            raise UnknownAssessmentItems(unknown)
        items = [
            a.model_copy(update={"weight": weights[a.item_id]})
            if a.item_id in weights else a
            for a in self.plan.assessments
        ]
        total = round(sum(a.weight for a in items), 4)
        self.plan = self.plan.model_copy(update={"assessments": items})
        return AssessmentWeightsApplied(
            course_id=course_id, assessments=items, total_weight=total,
            alignment=self.commit_alignment,
            note="已保存。" if total == 1.0 else f"已保存。合计是 {round(total * 100)}%，不是 100%。",
        )

    # ── 课件大纲补内容 ──
    def draft_slide(self, course_id: str, week: int, *, page: int, title: str,
                    bullets=None, notes=None):
        """★ 只**记**调用，不改任何东西——真实现也不落库。

        顺手改 `self.records` 的话，「草稿不落库」那条测试会因为是假实现
        自己改的而**空洞地通过**。
        """
        self.slide_drafts.append({
            "course_id": course_id, "week": week, "page": page,
            "title": title, "bullets": list(bullets or []), "notes": notes,
        })
        if self.sync_error is not None:
            raise self.sync_error
        if self.plan is None or week not in self.records:
            return None
        return SlideDraft(
            course_id=course_id, week=week, page=page,
            bullets=["先划出这一页要讲的两个概念", "再看一个最小例子"],
            notes="这节课的重点在第 3 条。",
            # ⚠️ 这句进 toast，**不许有 markdown 星号**（会原样显示给老师）。
            note="这是 AI 起草的草稿，还没保存。改完点「保存修改」才会写进去；"
                 "关掉这个抽屉就丢了。",
        )

    # ── 教案 ──
    def list_lessons(self, course_id: str) -> list[LessonRecord]:
        return list(self.records.values())

    def get_lesson(self, course_id: str, week: int) -> LessonRecord | None:
        return self.records.get(week)

    def enqueue_weeks(self, course_id: str, weeks: list[int],
                      kind: str = "lesson") -> list[str]:
        # ★ 记下**收到的全部参数**——测试靠它断言调用方传的 coverage
        #   根本没走到这里来
        self.enqueued.append((course_id, list(weeks), kind))
        if self.enqueue_result is not None:
            return self.enqueue_result
        ids = [f"j{w}" for w in weeks]
        for w, jid in zip(weeks, ids):
            self.jobs.append(_job(job_id=jid, week=w, state=JobState.PENDING))
        return ids

    def edit_lesson(self, course_id: str, week: int, plan: LessonPlan) -> bool:
        self.edited.append((course_id, week, plan))
        return week in self.records

    def delete_course_plan(self, course_id: str) -> tuple[bool, int, int]:
        """★ 真实现是**一个事务**里连表带教案带任务一起删。
        这里用一份内存状态模拟同样的连带效果——不然「删了规划但教案还在」
        这种半拉子状态在测试里根本造不出来，而它正是要防的东西。
        """
        self.plans_deleted.append(course_id)
        had = self.plan is not None
        gone_lessons = len(self.records)
        gone_jobs = len(self.jobs)
        self.plan = None
        self.records.clear()
        self.jobs.clear()
        return had, gone_lessons, gone_jobs

    def delete_lesson(self, course_id: str, week: int) -> bool:
        self.deleted.append(week)
        return self.records.pop(week, None) is not None

    def coverage(self, course_id: str) -> CoverageState:
        return CoverageState(course_id=course_id, covered_points={"记号"})

    def missing_weeks(self, course_id: str, total_weeks: int) -> list[int]:
        return [w for w in range(1, total_weeks + 1) if w not in self.records]

    def total_weeks(self, course_id: str, default: int = 16) -> int:
        return self.plan_total

    def export_lesson(self, course_id: str, week: int, fmt: str):
        if self.export_error is not None:
            raise self.export_error
        if week not in self.records:
            return None
        if fmt not in ("markdown", "md", "docx", "pptx"):
            raise ValueError(f"不支持的导出格式：{fmt!r}")
        data = ("# 词法分析\n".encode("utf-8") if fmt in ("markdown", "md")
                else b"PK\x03\x04fake")
        return data, "text/markdown; charset=utf-8", f"第{week}周-词法分析.{fmt}"

    # ── 任务 ──
    def list_jobs(self, course_id: str | None = None) -> list[LessonJob]:
        if course_id is None:
            return list(self.jobs)
        return [j for j in self.jobs if j.course_id == course_id]

    def get_job(self, job_id: str) -> LessonJob | None:
        return next((j for j in self.jobs if j.job_id == job_id), None)

    def count_pending(self, course_id: str | None = None) -> int:
        return sum(1 for j in self.jobs if j.state == JobState.PENDING)

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1


@pytest.fixture()
def lesson():
    service = FakeLesson()
    set_lesson_service(service)
    yield service
    # ★ 一定清掉单例：`get_lesson_service()` 是模块级全局。
    #   注意 `_clean_singleton` 那个 autouse fixture 只在 test_lesson_service.py 里，
    #   这里是另一个文件，得自己清。
    set_lesson_service(None)


@pytest.fixture()
def client(lesson) -> TestClient:
    return TestClient(app)


# --------------------------------------------------------------------------
# ★ 路由顺序：这一条是整个文件里最值钱的
# --------------------------------------------------------------------------


def test_lesson_routes_are_registered_before_the_spa_catch_all(client) -> None:
    """★ `/api/lesson/*` 必须回 JSON，不能被 SPA 兜底吞成 `index.html`。

    `app.py` 末尾那条 `@app.get("/{full_path:path}")` 会对**任何**未匹配路径
    返回 index.html，状态码 200。注册晚了的话这里会拿到一个 200 的 HTML，
    而前端的报错是「JSON 解析失败」，跟「注册晚了一行」毫无关系。
    """
    for path in (
        "/api/lesson/status",
        "/api/lesson/courses/C-1/plan",
        "/api/lesson/courses/C-1/lessons",
        "/api/lesson/jobs",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.headers["content-type"].startswith("application/json"), path
        assert not resp.text.lstrip().startswith("<"), path


def test_every_documented_route_exists(client, lesson) -> None:
    """路由清单对一遍——`405` 说明路径在但方法不对，`404` 才是漏注册。

    ⚠️ 用 `/api/lesson/jobs/does-not-exist` 这种会回 404 的路径**区分不了**
    「路由没注册」和「路由在了但对象不存在」，所以这里只查方法是否被接受。

    ⚠️ 所以**每个对象都必须真的存在**——`DELETE .../plan` 尤其要注意：
       没有规划时它会回 404，而那个 404 和「路由没挂上」长得一模一样。
       这里先把规划立起来，让它走到闸门（409）去。
    """
    lesson.plan = _planned()
    routes = [
        ("GET", "/api/lesson/status", None),
        ("GET", "/api/lesson/courses/C-1/plan", None),
        ("POST", "/api/lesson/courses/C-1/plan", {"total_weeks": 4}),
        ("GET", "/api/lesson/courses/C-1/lessons", None),
        # ★ 课件补内容（同步）。⚠️ 必须排在**下面那条批量入队之前**：
        #   入队会给第 3 周排一个 PENDING 任务，而这条的窄闸门
        #   （`weeks={3}`）会拦它 → 409。409 也证明"路径在、方法被接受"，
        #   但那是**闸门**在起作用，不是我们想验的那件事。
        ("POST", "/api/lesson/courses/C-1/lessons/3/slides/draft",
         {"page": 2, "title": "最小例子"}),
        ("POST", "/api/lesson/courses/C-1/lessons", {"weeks": [3]}),
        ("GET", "/api/lesson/courses/C-1/lessons/3", None),
        ("PUT", "/api/lesson/courses/C-1/lessons/3", _plan(3).model_dump(mode="json")),
        ("GET", "/api/lesson/courses/C-1/lessons/3/preview", None),
        ("GET", "/api/lesson/courses/C-1/lessons/3/export?fmt=markdown", None),
        ("GET", "/api/lesson/jobs", None),
        # ★ 学习目标改写那两条（同步）。⚠️ `PATCH` 那条会**真的改掉**假服务里
        #   的目标——排在后面几条之前的话，`plan.outcomes` 的措辞就变了。
        #   这里它改的是 O-2，下面没有别的条目依赖 O-2 的原文，所以安全。
        ("POST", "/api/lesson/courses/C-1/plan/outcomes/O-1/rewrite", None),
        ("PATCH", "/api/lesson/courses/C-1/plan/outcomes/O-2",
         {"statement": "能分析词法错误", "verb_level": "analyze"}),
        # ★ 老师直接改规划的三条（同步，不花钱）。⚠️ 加/删要**成对**排：
        #   `DELETE .../O-3` 排在同一段里（假服务真的会删），删的是上面 POST
        #   刚加的那条，没有别的条目依赖 O-3，所以安全。
        #   改权重那条动的是 `assessments`，后面的条目都不看它。
        ("POST", "/api/lesson/courses/C-1/plan/outcomes",
         {"statement": "能设计词法分析器", "verb_level": "create"}),
        ("DELETE", "/api/lesson/courses/C-1/plan/outcomes/O-3", None),
        ("PATCH", "/api/lesson/courses/C-1/plan/assessments",
         {"weights": {"A-1": 0.4}}),
        # ⚠️ 带副作用的放在**最后**：假服务是真的会删的，
        #    先删掉第 3 周，后面的 preview/export 就全变 404 了 ——
        #    而那是**测试顺序**造成的，看着却像路由没注册。
        # ⚠️ `PATCH .../plan` 也排在这里：它会改周数和主题，而前面几条
        #    （第 3 周的详情 / 编辑）依赖 `plan.schedule` 里还有第 3 周。
        #    改的是**周数之外的**一个主题，别在顺手的路径上把周数改小——
        #    那会连带删教案，把后面的条目变成另一种 404。
        ("PATCH", "/api/lesson/courses/C-1/plan", {"schedule": {1: "绪论"}}),
        ("DELETE", "/api/lesson/courses/C-1/lessons/3", None),
        # ⚠️ 删规划**必须排在最后一条**：它会把教案和任务一起清掉。
        #    这里不带 `cascade` 会回 409（有教案），但 409 仍然证明
        #    「路径在、方法被接受」——而这正是这条测试要问的问题。
        ("DELETE", "/api/lesson/courses/C-1/plan", None),
    ]
    for method, path, body in routes:
        resp = client.request(method, path, json=body)
        assert resp.status_code != 405, f"{method} {path} 没注册"
        # 405 = 路径在、方法不认；404 = **路由本身就没挂上**。
        # 上面每一条的路径与对象都存在，所以只可能是路由问题。
        assert resp.status_code != 404, f"{method} {path} 没注册（404）"


# --------------------------------------------------------------------------
# 状态与降级
# --------------------------------------------------------------------------


def test_status_reports_unavailable_with_the_reason_instead_of_failing() -> None:
    """★ 后端不可用是 **200 + `available: false` + `reason`**，不是 5xx。

    同 `/api/kb/status`：我们要回答的是「能不能干活」，不是一个错误。
    前端据此渲染「不可用 + 原因」，而不是让整页塌掉剩一个报错框。

    而且这里**必须**用真的降级实现——假服务测不出 `reason` 是怎么拼的。
    """
    set_lesson_service(UnavailableLessonService("教案依赖知识库，而知识库不可用。"))
    try:
        resp = TestClient(app).get("/api/lesson/status")
    finally:
        set_lesson_service(None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert "知识库" in body["reason"]
    assert body["capabilities"] == []
    # ★ 格式照列：导出本身失败由 `/export` 各自报，这里回空列表会让
    #   前端连下拉框都渲染不出来，老师只会以为页面坏了。
    # 顺序是**字典序**（路由层统一 `sorted`）——不按各实现自己的顺序，
    # 否则降级实现和真实实现给出的下拉框顺序会不一样，而且没人会发现。
    # 页面上哪个按钮放第一个，由前端决定，不由这个列表决定。
    assert body["formats"] == ["docx", "markdown", "pptx"]


def test_reads_on_an_unavailable_backend_are_quiet() -> None:
    """读接口安静回空——页面要能正常渲染。写接口才报 503。"""
    set_lesson_service(UnavailableLessonService("没就绪"))
    try:
        client = TestClient(app)
        assert client.get("/api/lesson/courses/C-1/lessons").json()["lessons"] == []
        assert client.get("/api/lesson/jobs").json()["jobs"] == []
        assert client.get("/api/lesson/courses/C-1/plan").json()["plan"] is None
        resp = client.post("/api/lesson/courses/C-1/lessons", json={"weeks": [1]})
    finally:
        set_lesson_service(None)

    assert resp.status_code == 503
    # 503 是 `_service_or_503` 在调服务**之前**抛的，转述的是服务自己的
    # `reason`（真实场景下是「教案依赖知识库，而知识库不可用。」这种整句），
    # 不是 `UnavailableLessonService` 内部那句通用的「尚未就绪」。
    assert "没就绪" in resp.json()["detail"]["error"]


def test_write_on_an_unavailable_backend_carries_the_reason_and_a_hint() -> None:
    set_lesson_service(UnavailableLessonService("缺 onnxruntime"))
    try:
        resp = TestClient(app).post(
            "/api/lesson/courses/C-1/plan", json={"total_weeks": 16}
        )
    finally:
        set_lesson_service(None)

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert "缺 onnxruntime" in detail["error"]
    assert detail["hint"], "503 必须带 hint——老师要能照着做"


def test_status_survives_a_broken_availability_probe(client, lesson) -> None:
    """探测本身抛异常也是「不可用」的一种，不能 500。"""
    def boom() -> bool:
        raise OSError("假装探测坏了")

    lesson.is_available = boom
    resp = client.get("/api/lesson/status")
    assert resp.status_code == 200
    assert resp.json()["available"] is False


# --------------------------------------------------------------------------
# ★ 调用方传的 coverage 必须被忽略
# --------------------------------------------------------------------------


def test_caller_supplied_coverage_never_reaches_the_service(client, lesson) -> None:
    """★★ 契约里 `LessonGenRequest.coverage` 留着，但**服务端一律重算**。

    不堵住这个洞的话，一个 HTTP 请求就能注入**空集合**（强制重复已讲过的内容）
    或**满集合**（压制本该讲的内容），而且**不报错**——没有任何地方会发现。

    这里从接口层验：请求体里塞一个 `coverage`，
    服务层收到的入参里**压根没有这个字段**（`enqueue_weeks` 签名里就没有它）。
    """
    lesson.plan = _course_plan()
    resp = client.post("/api/lesson/courses/C-1/lessons", json={
        "weeks": [3],
        # 伪造一份「什么都讲过了」的覆盖集合
        "coverage": {
            "course_id": "C-1",
            "covered_points": ["全书都讲完了"],
            "covered_outcome_ids": ["O-1", "O-2", "O-3"],
            "last_week": 16,
        },
    })

    assert resp.status_code == 202
    assert lesson.enqueued == [("C-1", [3], "lesson")], (
        "服务层收到的入参多出了东西——coverage 有入口漏进去了"
    )


# --------------------------------------------------------------------------
# 整门课规划
# --------------------------------------------------------------------------


def test_creating_a_plan_twice_does_not_regenerate(client, lesson) -> None:
    """★ 已有规划时**不重新生成**，回现有的。

    重生成会让 `outcome_id` 全部重排（`O-1`/`O-2`… 是按位置分配的），
    而 `covered_outcome_ids` 是覆盖折算里唯一的硬保证（id 对 id）——
    重排之后已生成的教案全部对不上，且**哪儿都不报错**。
    """
    lesson.plan = _course_plan()
    resp = client.post("/api/lesson/courses/C-1/plan", json={"total_weeks": 16})

    assert resp.status_code == 202
    body = resp.json()
    assert body["created"] is False
    assert body["job_id"] is None
    # ★ note 是**给老师看的 toast**，所以要给出下一步动作。
    #   之前这里断言的是「未重新生成」——而那句话只说清了「做不到什么」，
    #   老师看完还是不知道该干什么（"那我要怎么重排？"）。
    assert "没有重新生成" in body["note"]
    assert "删除规划" in body["note"], "说了不能重生成，就得说清楚怎么才能重生成"


def test_creating_a_plan_returns_a_job_id(client, lesson) -> None:
    resp = client.post("/api/lesson/courses/C-1/plan", json={"total_weeks": 12})
    assert resp.status_code == 202
    assert resp.json() == {
        "job_id": "job-plan", "plan_id": None, "created": True, "total_weeks": 12,
    }


def test_plan_body_rejects_an_absurd_week_count(client) -> None:
    """422 而不是接受——排 500 周就是 500 次云端调用。"""
    assert client.post(
        "/api/lesson/courses/C-1/plan", json={"total_weeks": 500}
    ).status_code == 422


# --------------------------------------------------------------------------
# ★ 删除整门课规划
# --------------------------------------------------------------------------
#
# 这组测试守的是一个**曾经不存在的能力**：`PLAN_EXISTS_REPLY` 和
# `create_course_plan` 的 note 都在教老师「先删掉现有规划」，而页面上
# 从来没有那个入口。文案改成指向「删除规划」按钮之后，这个按钮必须
# **真的存在、真的删得掉、真的如实报出连带删了什么**。


def test_deleting_a_plan_with_lessons_needs_cascade(client, lesson) -> None:
    """★ 有教案、又不带 `cascade=true` → **409**，而且要点名是哪几周。

    这条防的是**裸调接口**：页面的确认框已经把「会删掉 N 周教案」说清楚了，
    所以前端一定会带 `cascade=true`；不带就说明调用方不知道自己在删什么。

    ⚠️ 报周次而不是只报个数——「3 周教案」和「第 3、7、12 周」对老师来说
       是两种信息：后者他能对上自己记得的那几周。
    """
    lesson.plan = _course_plan()

    resp = client.delete("/api/lesson/courses/C-1/plan")

    assert resp.status_code == 409
    error = resp.json()["detail"]["error"]
    assert "改过" in error, "没提「你改过的内容也会没」——那是老师真正会失去的东西"
    assert "3" in error
    assert lesson.plans_deleted == [], "被闸门拦下了就不该真去删"
    assert lesson.records, "被闸门拦下了教案就不该少"


def test_deleting_a_plan_with_cascade_reports_what_went_with_it(
    client, lesson,
) -> None:
    """★ 连带删掉的东西**必须报回去**。

    只回 `{"deleted": true}` 的话，老师不知道那几周教案也没了，
    下次打开页面只会看到「周次表空了」，然后以为系统丢了数据。
    """
    lesson.plan = _course_plan()
    lesson.jobs = [_job(job_id="j1", week=3)]

    resp = client.delete("/api/lesson/courses/C-1/plan?cascade=true")

    assert resp.status_code == 200
    assert resp.json() == {
        "deleted": True,
        "course_id": "C-1",
        "deleted_lessons": 1,
        "deleted_jobs": 1,
    }
    assert lesson.plans_deleted == ["C-1"]
    assert lesson.plan is None
    assert lesson.records == {}, "删了规划却留着教案——那是最糟的半拉子状态"


def test_plan_is_gone_from_the_api_after_deleting_it(client, lesson) -> None:
    """删完之后 `GET /plan` 必须回「没有规划」，不能还留着。

    真实现里删规划会让 `list_lessons` 过滤掉孤儿教案（它们挂的
    `outcome_id` 已经不存在了）。留给老师的观感必须是「这门课回到没排过
    规划的状态」，也就是能重新生成一份新的。
    """
    lesson.plan = _course_plan()
    assert client.delete(
        "/api/lesson/courses/C-1/plan?cascade=true"
    ).status_code == 200

    after = client.get("/api/lesson/courses/C-1/plan")
    assert after.status_code == 200
    assert after.json()["plan"] is None


def test_deleting_a_plan_while_jobs_run_is_a_409(client, lesson) -> None:
    """★ 有任务在飞 → 409，**不能带 `cascade` 绕过**。

    放行的话那个任务会把结果写进一个已经不存在的课，而老师看到的是
    「生成成功了，但页面上什么都没有」——比直接报错难查得多。

    ⚠️ 闸门 1 排在闸门 2 **前面**，所以这里哪怕带了 `cascade=true` 也要拦。
       顺序反了的话，正在跑的任务会先连队一起被删掉，闸门 1 就永远碰不到。

    ★★ 提示必须**点名是哪一周**，不能只说"1 个任务在跑"。2026-10-03
       在盒子上撞出来的：老师点完「重新生成」，那一周在页面上照旧显示
       「已生成」（前端 bug，已单独修掉），一个数字帮不了他，他连点了五次
       删除规划。数字换成「第 1 周」他才知道该去盯哪一行。
    """
    lesson.plan = _course_plan()
    lesson.jobs = [_job(job_id="j9", week=1, state=JobState.PENDING)]

    for query in ("", "?cascade=true"):
        resp = client.delete(f"/api/lesson/courses/C-1/plan{query}")
        assert resp.status_code == 409, query
        error = resp.json()["detail"]["error"]
        assert "第 1 周" in error, error
    assert lesson.plans_deleted == []


def test_deleting_a_plan_names_a_running_course_plan_job(client, lesson) -> None:
    """在飞的**计划**任务也要点名，而且要说成「课程教学计划」不是「第 16 周」。

    规划任务的 `week` 列存的是**总周数**（不是周次），照周次报出来就是一句
    「第 16 周在跑」——而老师去周次表第 16 行看，那一行安安静静。他会以为
    这句提示是错的，然后不再相信它。

    ★ 断言用的词（`课程教学计划`）**必须和按钮上那句话一致**
    （`Lesson.tsx` 的「生成课程教学计划」）。老师是照着提示去找按钮的，
    两处措辞不一样他会找不到。`test_frontend_contract_drift.py`
    里有一条把这件事钉死。
    """
    lesson.plan = _course_plan()
    lesson.jobs = [_job(
        job_id="j9", week=16, kind="course_plan", state=JobState.RUNNING,
    )]

    resp = client.delete("/api/lesson/courses/C-1/plan?cascade=true")
    assert resp.status_code == 409
    error = resp.json()["detail"]["error"]
    assert "课程教学计划" in error, error
    assert "第 16 周" not in error, error
    assert lesson.plans_deleted == []


def test_deleting_a_plan_that_does_not_exist_is_a_404(client, lesson) -> None:
    """没规划可删 → 404。回 200 的话前端会弹一句「已删除」，
    而屏幕上什么都没变——老师只会再点一次。"""
    assert lesson.plan is None
    assert client.delete(
        "/api/lesson/courses/C-1/plan?cascade=true"
    ).status_code == 404
    assert lesson.plans_deleted == []


# ── 改教学日历 ────────────────────────────────────────────────────
#
# 这一组盯的是**改不报错但后果很重**的事：
# - 改小周数悄悄删掉教案 / 该删不删让越界知识点污染覆盖折算
# - 没有主题的周照样入队（花一次云端调用生成一份名不副实的东西）
# - `stale` 猜错方向（把不知道当过期 → 十几周全部重生成）

def test_patching_a_missing_plan_is_a_404(client, lesson) -> None:
    assert lesson.plan is None
    assert client.patch(
        "/api/lesson/courses/C-1/plan", json={"total_weeks": 12}
    ).status_code == 404
    assert lesson.plan_updates == [], "没规划就不该走到服务层"


def test_patching_a_plan_while_jobs_run_is_a_409(client, lesson) -> None:
    """★ 有任务在飞 → 409，**不能带 `drop_lessons` 绕过**（同 `DELETE /plan`）。

    放行的话，一条正在跑的「第 6 周」会把结果写进一个**已经不存在的周**——
    而且写入是成功的、不报错。

    ★ 同样要**点名**（同 `DELETE /plan` 那条，理由见那边的注释）。
    """
    lesson.plan = _course_plan()
    lesson.jobs = [_job(job_id="j9", week=1, state=JobState.PENDING)]

    for query in ("", "?drop_lessons=true"):
        resp = client.patch(
            f"/api/lesson/courses/C-1/plan{query}", json={"total_weeks": 2}
        )
        assert resp.status_code == 409, query
        error = resp.json()["detail"]["error"]
        assert "第 1 周" in error, error
    assert lesson.plan_updates == [], "被拦下了就不该真去改"


def test_shrinking_weeks_needs_drop_lessons_and_names_the_weeks(
    client, lesson,
) -> None:
    """★★ 改小周数会删教案 → **默认 409，并点名是哪几周**。

    这条防的是**裸调接口**：页面上确认框已经把"会删掉哪几周"说清楚了，
    所以前端总是带 `drop_lessons=true`；不带就说明调用方不知道自己在删什么。
    ⚠️ 断言"点名"——只说「会删掉教案」的话，老师没法判断该不该确认。
    """
    lesson.plan = _course_plan()
    # ⚠️ 教案**显式列出来**，别蹭夹具里的默认第 3 周：蹭的话断言里的
    #    「第 3、4 周」就依赖一个和这条测试无关的默认值，
    #    哪天夹具改了，这条会以一句看不懂的断言失败。
    lesson.records = {
        w: LessonRecord(lesson_id=f"C-1:W{w}", course_id="C-1", week=w,
                        generated=_plan(w))
        for w in (3, 4)
    }

    resp = client.patch("/api/lesson/courses/C-1/plan", json={"total_weeks": 2})

    assert resp.status_code == 409
    assert "第 3、4 周" in resp.json()["detail"]["error"], "没点名是哪几周"
    assert set(lesson.records) == {3, 4}, "被拒绝的请求不该删掉教案"
    assert lesson.plan_total == 4, "被拒绝的请求不该改到周数"


def test_shrinking_weeks_with_drop_lessons_reports_what_went_with_it(
    client, lesson,
) -> None:
    """★ 真的删了就要**如实报数**，不能只说一句「已保存」。"""
    lesson.plan = _course_plan()
    lesson.records = {
        4: LessonRecord(lesson_id="C-1:W4", course_id="C-1", week=4,
                        generated=_plan(4)),
    }

    resp = client.patch(
        "/api/lesson/courses/C-1/plan?drop_lessons=true", json={"total_weeks": 2}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["total_weeks"] == 2
    assert body["dropped_lessons"] == 1
    assert body["dropped_weeks"] == [4]
    assert "第 4 周" in body["note"], "note 里没说失去了哪一周"
    assert lesson.records == {}


def test_patching_only_the_schedule_does_not_move_the_week_count(
    client, lesson,
) -> None:
    """★★ 只改主题的请求**不许动周数**。

    不带 `total_weeks` 就是"不动"——把它当成 0 或默认值的话，老师改一个
    主题就把整门课砍成 16 周（甚至 1 周），而且**哪儿都不报错**。
    ⚠️ 顺带钉住"局部合并"：只带第 2 周，第 1 周的主题必须还在。
    """
    lesson.plan = _course_plan()

    resp = client.patch(
        "/api/lesson/courses/C-1/plan", json={"schedule": {2: "词法分析器"}}
    )

    assert resp.status_code == 200
    assert resp.json()["total_weeks"] == 4
    assert lesson.plan_updates[0]["total_weeks"] is None, "不该替调用方编一个周数"
    assert lesson.plan.schedule[1] == "第 1 周主题", "只改第 2 周，第 1 周被抹了"
    assert lesson.plan.schedule[2] == "词法分析器"


@pytest.mark.parametrize("bad", ["", "   ", "\n"])
def test_an_empty_topic_is_rejected_at_save_time(client, lesson, bad) -> None:
    """★ 空主题在**保存的那一刻**就 422，不等他去点生成才发现。

    日历上留一个空主题，那一周是生成不出来的（`NO_TOPIC_REPLY` 挡着）——
    老师点生成时看到失败，只会以为是自己点错了地方。
    """
    lesson.plan = _course_plan()
    resp = client.patch(
        "/api/lesson/courses/C-1/plan", json={"schedule": {2: bad}}
    )
    assert resp.status_code == 422
    assert lesson.plan_updates == []


def test_a_topic_beyond_the_new_week_count_is_rejected(client, lesson) -> None:
    """★★ 改成 2 周、却给第 4 周填主题 → 422，而不是**接受之后丢掉**。

    接受的话，那一周的主题存进了日历、周数还是 2，于是它**永远生成不出来**
    也永远不报错。跨字段的约束只能在路由层查：校验器看不到 `total_weeks`。
    """
    lesson.plan = _course_plan()

    resp = client.patch(
        "/api/lesson/courses/C-1/plan",
        json={"total_weeks": 2, "schedule": {4: "语义分析"}},
    )

    assert resp.status_code == 422
    assert "第 4 周" in resp.json()["detail"]["error"]
    assert lesson.plan_updates == []


def test_the_same_topic_in_range_is_accepted(client, lesson) -> None:
    """★ 上一条的对照：**范围之内**的第 2 周该照收。

    没有这一条，把跨字段检查写成"只要带 `total_weeks` 就拒绝"也能全绿。
    """
    lesson.plan = _course_plan(weeks=2)
    lesson.records = {}                      # 没有教案 → 改小周数无越界之虞
    resp = client.patch(
        "/api/lesson/courses/C-1/plan",
        json={"total_weeks": 2, "schedule": {2: "词法分析器"}},
    )
    assert resp.status_code == 200
    assert lesson.plan.schedule[2] == "词法分析器"


def test_patching_reports_which_weeks_need_regenerating(client, lesson) -> None:
    """★★ 改完主题要**就地算出**哪几周需要重新生成。

    ★ 判断依据是 `source_topic`（生成时日历上写的主题），**精确比对**。
    这条同时钉住两件相反的事：

    - 第 3 周：`source_topic` 是"词法分析"，日历改成了别的 → **要点名**
    - 第 4 周：`source_topic` 是 `None`（v3 之前生成的老教案）= **不知道**
      → **不许标**。猜它过期会让老师把十几周全部重生成（十几次云端调用）；
        猜它没过期会漏掉真的过期的。不知道就说不知道。
    """
    lesson.plan = _course_plan()
    lesson.records = {
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic="词法分析"),
        4: LessonRecord(lesson_id="C-1:W4", course_id="C-1", week=4,
                        generated=_plan(4), source_topic=None),
    }

    resp = client.patch(
        "/api/lesson/courses/C-1/plan", json={"schedule": {3: "语法分析"}}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["need_regeneration"] == [3], "不知道主题的那一周被当成了过期"
    assert "第 3 周" in body["note"], "note 里没点名，老师还得自己在 16 行里找"


def test_a_week_whose_topic_did_not_change_is_not_flagged(client, lesson) -> None:
    """★ 对照：主题**没变**的周不许标 `stale`（否则会诱导老师白花钱）。"""
    lesson.plan = _course_plan()
    lesson.records = {
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic="第 3 周主题"),
    }

    resp = client.patch(
        "/api/lesson/courses/C-1/plan", json={"schedule": {2: "新主题"}}
    )

    assert resp.status_code == 200
    assert resp.json()["need_regeneration"] == []


def test_patching_a_topic_reports_pre_existing_out_of_range_lessons(
    client, lesson,
) -> None:
    """★★ 本来就存在的越界教案，**要如实报出来**，而且不挡这次改主题。

    ⚠️ 盒上的真实数据就是这样（「验证课程」`total_weeks=1`、教案在第 1、3、4 周）。
    两个要求同时成立：

    1. **不许拦**。原先按「有没有越界教案」判，于是老师想改个错别字，
       得到的是「第 3、4 周的教案会掉到课表外面」——而他从头没动过周数；
       唯一的出口是删教案，页面上又走不到。那条路是死的。
    2. **不许不说**。这些教案不在周次表里（点不到），但照样进「已覆盖」清单，
       后面几周会去回避没人教的内容——这正是本项目一路在防的「不报错」。

    所以走"改得成，但嘴上说清楚"：`out_of_range_lessons` 单独一个字段，
    和 `need_regeneration`（**这次**改出来的）分开——混在一起的话老师会
    以为是自己刚才把教案弄丢了。
    """
    lesson.plan = _course_plan(weeks=2)          # 日程是 {1: 第 1 周主题, 2: 第 2 周主题}
    lesson.plan_total = 2
    lesson.records = {
        # 第 1 周在范围内，主题和日历**一致** → 既不越界也不过期
        1: LessonRecord(lesson_id="C-1:W1", course_id="C-1", week=1,
                        generated=_plan(1), source_topic="第 1 周主题"),
        # 第 3、4 周越界（> 2 周）。`source_topic=None` = v3 之前的老教案，
        # **不知道**它按哪个主题生成的 → 不许当过期（否则这条测的就不是越界了）
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic=None),
        4: LessonRecord(lesson_id="C-1:W4", course_id="C-1", week=4,
                        generated=_plan(4), source_topic=None),
    }

    # 周数**不动**（不带 `total_weeks`），只改第 2 周的主题
    resp = client.patch(
        "/api/lesson/courses/C-1/plan", json={"schedule": {2: "词法分析器"}}
    )

    assert resp.status_code == 200, "改个主题被越界教案挡住了"
    body = resp.json()
    assert body["out_of_range_lessons"] == [3, 4]
    assert body["need_regeneration"] == [], "越界和过期是两件事，别混"
    assert body["dropped_lessons"] == 0, "调用方没要求改小，一份都不许删"
    assert "第 3、4 周" in body["note"], "报出来了但老师看不到"


# --------------------------------------------------------------------------
# 批量排课
# --------------------------------------------------------------------------


def test_enqueueing_weeks_without_a_plan_is_a_409(client, lesson) -> None:
    """★ 没有课程教学计划就排逐周教案 → **409**，理由要能照着做。

    放行的话会生成一批**没有目标、没有考核**的教案：逐周教案的目标与
    考核都挂在课程计划上，缺了它生成出来的东西看着像教案但审计是空的。

    ★ 文案里那两个字（`课程教学计划`）就是按钮上的字，见上一段的说明。
    """
    assert lesson.plan is None
    resp = client.post("/api/lesson/courses/C-1/lessons", json={"weeks": [1, 2]})

    assert resp.status_code == 409
    assert "课程教学计划" in resp.json()["detail"]["error"]
    assert lesson.enqueued == [], "被拒了就不该真的入队"


def test_enqueueing_a_week_without_a_topic_is_a_409(client, lesson) -> None:
    """★★ 日历上没有主题的周**不许入队**，并点名是哪几周。

    这是**钱**的闸门：一周 = 一次云端调用（16–52 秒 + 约 14 500 输入 token）。
    放行的话那一周会带着「第 5 周」这种**不是主题的主题**去生成一份名不副实
    的教案，而且**全程不报错**——老师只会奇怪这一周讲的和标题对不上。

    ⚠️ worker 侧另有一道同样的闸门（`NO_TOPIC_REPLY`）。这条只钉入口这道；
    两道都得在，因为入队的路不止一条。
    """
    lesson.plan = _course_plan(weeks=2)      # 日历只排到第 2 周

    resp = client.post(
        "/api/lesson/courses/C-1/lessons", json={"weeks": [2, 3, 4]}
    )

    assert resp.status_code == 409
    assert "第 3、4 周" in resp.json()["detail"]["error"], "没点名是哪几周"
    assert lesson.enqueued == [], "没主题的周照样入队了——钱白花"


def test_a_whitespace_only_topic_also_blocks_enqueueing(client, lesson) -> None:
    """★★ 主题是一串空格也**等于没填**——两道闸门必须用**同一个**判据。

    路由这道只写 `or ""` 不带 `strip()` 的话，空白主题会被**放行入队**，
    再被 worker 那道拦下。结果看着一样（那一周还是没生成），但老师拿到的是
    202「已排上」+ 一条失败的周次，而不是当场被告知「先去填主题」——
    而他已经在周次表前面等过一次云端调用的时间了。
    """
    lesson.plan = _course_plan(
        weeks=2, schedule={1: "第 1 周主题", 2: "   "}
    )

    resp = client.post("/api/lesson/courses/C-1/lessons", json={"weeks": [2]})

    assert resp.status_code == 409
    assert "第 2 周" in resp.json()["detail"]["error"]
    assert lesson.enqueued == [], "空白主题照样入队了"


def test_a_week_with_a_topic_still_enqueues(client, lesson) -> None:
    """★ 对照：有主题的周照排——没有这一条，把关写成"一律拒绝"也是全绿。"""
    lesson.plan = _course_plan()
    assert client.post(
        "/api/lesson/courses/C-1/lessons", json={"weeks": [1, 2]}
    ).status_code == 202
    assert lesson.enqueued == [("C-1", [1, 2], "lesson")]


def test_enqueue_reports_which_weeks_were_skipped(client, lesson) -> None:
    """★ 已经在排队的周被**忽略**，但要**如实报出来**。

    老师连点两次「生成 1-4 周」不该炸，也不该让他以为排了两遍（那是两倍的钱）。
    """
    lesson.plan = _course_plan()
    # 第 1、2 周已经在队列里了 → 这次只新建 3、4
    lesson.enqueue_result = ["j3", "j4"]
    lesson.jobs = [_job(job_id="j3", week=3, state=JobState.PENDING),
                   _job(job_id="j4", week=4, state=JobState.PENDING)]

    body = client.post(
        "/api/lesson/courses/C-1/lessons", json={"weeks": [1, 2, 3, 4]}
    ).json()
    assert body["added"] == 2
    assert body["skipped"] == [1, 2]


def test_enqueue_reports_every_week_as_skipped_when_nothing_was_added(
    client, lesson,
) -> None:
    """★ 一条都没新建时，被忽略的是**全部**周次。

    ⚠️ 这里防的是一个具体写法：`skipped = ... if job_ids else []`。
    新建 0 条时那个写法会回一个**空列表**，也就是「一条都没被跳过」——
    正好把事实说反，而老师据此以为「4 周都排上了」。
    """
    lesson.plan = _course_plan()
    lesson.enqueue_result = []

    body = client.post(
        "/api/lesson/courses/C-1/lessons", json={"weeks": [1, 2, 3]}
    ).json()
    assert body["added"] == 0
    assert body["skipped"] == [1, 2, 3]


def test_enqueue_dedupes_and_sorts_the_weeks(client, lesson) -> None:
    """老师在页面上勾了两次、或者勾了倒序，都不该原样传给服务层。"""
    lesson.plan = _course_plan()
    client.post("/api/lesson/courses/C-1/lessons", json={"weeks": [3, 1, 3, 2]})
    assert lesson.enqueued == [("C-1", [1, 2, 3], "lesson")]


@pytest.mark.parametrize("weeks", [[0], [31], [-1], []])
def test_enqueue_rejects_impossible_weeks(client, lesson, weeks) -> None:
    lesson.plan = _course_plan()
    assert client.post(
        "/api/lesson/courses/C-1/lessons", json={"weeks": weeks}
    ).status_code == 422


def test_enqueue_rejects_an_unknown_kind(client, lesson) -> None:
    """`kind` 是内部概念，写错了一律 422——放行的话会排出一批
    没有任何 worker 认领的任务，永远停在 pending。"""
    assert client.post(
        "/api/lesson/courses/C-1/lessons",
        json={"weeks": [1], "kind": "homework"},
    ).status_code == 422


def test_enqueue_refuses_to_impersonate_a_course_plan(client, lesson) -> None:
    """★★ 批量入队**不许**排规划任务——`course_plan` 也必须 422。

    这一条比上一条重要得多：`course_plan` 曾经是**放行**的（校验器里写着
    `("lesson", "course_plan")`），而它一路通到服务层后 `weeks` 会被当成
    `total_weeks`。批量入队路由**没有**幂等检查（只有
    `POST /courses/{id}/plan` 那条才有），于是：

    1. 凭空排出一个规划任务（一次云端调用，白花钱）
    2. 跑完把已有的规划**覆盖掉**——`total_weeks` 跟着变
    3. `missing_weeks` 是按 `total_weeks` 算的，缩了以后
       **缺失的周次再也不报出来**，老师看不出这门课缺了一周

    真实事故就是这样：验证脚本误发了一次，6 周的规划被覆盖成 1 周。
    所以这里断言的是「**压根没有这个入口**」，不是「这一条请求碰巧没炸」。
    """
    lesson.plan = _course_plan()
    resp = client.post(
        "/api/lesson/courses/C-1/lessons",
        json={"weeks": [4], "kind": "course_plan"},
    )
    assert resp.status_code == 422
    assert lesson.enqueued == [], "规划任务被排进队列了——它会覆盖已有规划"
    assert [j for j in lesson.jobs if j.kind == "course_plan"] == []


# --------------------------------------------------------------------------
# 单周教案：读 / 改 / 删
# --------------------------------------------------------------------------


def test_lesson_detail_returns_both_versions(client, lesson) -> None:
    """★ 生成版和编辑版**都要给**——「人工修改率」是两者比出来的。"""
    body = client.get("/api/lesson/courses/C-1/lessons/3").json()

    assert body["generated"]["title"] == "词法分析"
    assert body["edited"] is None
    # `edited is None` = **老师还没看过**，不是「看过但没改」。
    # 前端要能区分这两件事，所以就给一个布尔省得它自己算错。
    assert body["effective_is_edited"] is False


def test_lesson_list_reports_missing_weeks(client, lesson) -> None:
    """★ 缺口必须报出来。

    第 4 周永久失败后第 5 周仍会生成（这是对的，一个坏周不该卡死 12 周），
    但老师必须知道第 4 周是空的。
    """
    body = client.get("/api/lesson/courses/C-1/lessons").json()

    assert body["total_weeks"] == 4
    assert [x["week"] for x in body["lessons"]] == [3]
    assert body["missing_weeks"] == [1, 2, 4]


def test_lesson_list_reports_edit_stats(client) -> None:
    """★ PRD 6.1 的「人工修改率」挂在周次表接口上。

    假服务里第 3 周 `edited is None`——**老师还没看过**。所以这一门课
    「还没有样本」：`edit_rate` 必须是 `None`，**不是 `0.0`**。
    （`0.0` 会让页面显示「0% 达标」，而事实是一门都没审。）
    """
    body = client.get("/api/lesson/courses/C-1/lessons").json()
    stats = body["edit_stats"]

    assert stats["weeks_generated"] == 1
    assert stats["weeks_reviewed"] == 0
    assert stats["edit_rate"] is None
    assert stats["avg_change"] is None
    assert stats["review_coverage"] == 0.0


def test_edit_stats_counts_a_reviewed_and_a_changed_week(client, lesson) -> None:
    """审了 2 周、其中 1 周改过 → 50%。分母是**已审阅**，不是已生成。"""
    lesson.records[1] = LessonRecord(
        lesson_id="C-1:W1", course_id="C-1", week=1, generated=_plan(1)
    )
    lesson.records[2] = LessonRecord(
        lesson_id="C-1:W2", course_id="C-1", week=2, generated=_plan(2)
    )
    # 第 1 周：审过、原样通过（一次通过）
    lesson.records[1] = lesson.records[1].model_copy(
        update={"edited": lesson.records[1].generated}
    )
    # 第 2 周：审过、改了标题
    lesson.records[2] = lesson.records[2].model_copy(
        update={"edited": _plan(2, title="词法分析（改过）")}
    )

    stats = client.get("/api/lesson/courses/C-1/lessons").json()["edit_stats"]

    # 还有第 3 周没审过，所以生成数是 3、审阅数是 2
    assert stats["weeks_generated"] == 3
    assert stats["weeks_reviewed"] == 2
    assert stats["weeks_changed"] == 1
    assert stats["edit_rate"] == 0.5
    assert stats["review_coverage"] == 2 / 3


def test_saving_a_plan_you_did_not_touch_is_a_one_pass(client, lesson) -> None:
    """★★「打开抽屉 → 什么都不改 → 点保存」必须算**一次通过**，不能算改过。

    老师把服务端给的 `generated` **原样 PUT 回来**——这条路径必须保内容。
    一旦保不住（表单把 `None` 变成 `""`、动了顺序、重算了派生字段），
    每一次「打开即保存」都会被算成改过，指标系统性偏高。
    而这个失效**不报错**，前端也没有测试框架守得住它。

    ⚠️ 这里只盖得住**后端这一段的往返**。真正的 antd 表单在浏览器里
      怎么把 `homework: null` 变成 `""` 的，由 `contracts/lesson.py`
      的空串归一兜住（见 `lesson_content_projection` 的 docstring）。
    """
    generated = client.get("/api/lesson/courses/C-1/lessons/3").json()["generated"]

    assert client.put("/api/lesson/courses/C-1/lessons/3", json=generated).status_code == 200

    # 服务层收到的就是老师保存的那一版
    _, week, saved = lesson.edited[-1]
    assert week == 3

    record = lesson.records[3].model_copy(update={"edited": saved})
    stats = edit_stats([record])

    assert stats.weeks_reviewed == 1
    assert stats.weeks_changed == 0
    assert stats.edit_rate == 0.0


def test_edit_stats_degrades_quietly_when_the_backend_is_down() -> None:
    """降级时是 `200 + available: false`，`edit_stats` 全是 0/None——不是 5xx。

    `UnavailableLessonService.list_lessons` 回 `[]`，所以折算出来
    「一门课都没生成」，三个比率都是 `None`。这是**安静的空**，
    和「真的没生成过教案」在页面上是同一副样子——正是要的效果。
    """
    set_lesson_service(UnavailableLessonService("教案依赖知识库，而知识库不可用。"))
    try:
        resp = TestClient(app).get("/api/lesson/courses/C-1/lessons")
    finally:
        set_lesson_service(None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert body["edit_stats"]["weeks_generated"] == 0
    assert body["edit_stats"]["edit_rate"] is None


def test_missing_week_is_404_not_500(client) -> None:
    resp = client.get("/api/lesson/courses/C-1/lessons/9")
    assert resp.status_code == 404
    assert "第 9 周还没有教案" in resp.json()["detail"]["error"]


def test_editing_records_only_the_edited_version(client, lesson) -> None:
    resp = client.put("/api/lesson/courses/C-1/lessons/3",
                      json=_plan(3, title="词法分析（改过）").model_dump(mode="json"))

    assert resp.status_code == 200
    assert lesson.edited[0][0] == "C-1"
    assert lesson.edited[0][2].title == "词法分析（改过）"


def test_editing_with_a_mismatched_body_is_rejected(client, lesson) -> None:
    """★ 路径说第 3 周、体里说第 5 周 → **400**。

    照单全收会把 A 课（或另一周）的教案写到这个位置，而且**不报错**。
    这种不一致几乎只有一个来源：前端并发请求写错了对象。
    """
    resp = client.put("/api/lesson/courses/C-1/lessons/3",
                      json=_plan(5).model_dump(mode="json"))

    assert resp.status_code == 400
    assert "不符" in resp.json()["detail"]["error"]
    assert lesson.edited == []


def test_editing_a_missing_week_is_404(client, lesson) -> None:
    resp = client.put("/api/lesson/courses/C-1/lessons/8",
                      json=_plan(8).model_dump(mode="json"))
    assert resp.status_code == 404


def test_deleting_a_missing_week_is_404(client) -> None:
    assert client.delete("/api/lesson/courses/C-1/lessons/9").status_code == 404


def test_deleting_a_week_calls_the_service(client, lesson) -> None:
    assert client.delete("/api/lesson/courses/C-1/lessons/3").status_code == 200
    assert lesson.deleted == [3]


# ── `stale`：这一周的教案是不是按旧主题生成的 ─────────────────────
#
# ★ 三种情况必须分得开，猜错任何一个方向都会让老师多花十几次云端调用
#   （猜"都过期"）或者永远修不好那一周（猜"都不过期"）。

def _week_payload(client, lesson, week: int) -> dict[str, Any]:
    body = client.get("/api/lesson/courses/C-1/lessons").json()
    return next(x for x in body["lessons"] if x["week"] == week)


def test_a_lesson_without_a_recorded_topic_is_never_stale(client, lesson) -> None:
    """★★ `source_topic is None` = **不知道**这一周是按哪个主题生成的。

    v3 迁移之前生成的教案就是这样（盒子上有 23 份）。这种情况**不许标过期**：
    猜"老教案都过期"会让老师把十几周全部重生成——十几次云端调用，
    每次 16–52 秒；猜"都没过期"会漏掉真的过期的。不知道就说不知道，
    同 `_state_of` 的纪律。
    """
    lesson.plan = _course_plan()
    lesson.records = {
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic=None),
    }

    row = _week_payload(client, lesson, 3)

    assert row["source_topic"] is None
    assert row["stale"] is False, "把「不知道」当成了「过期」"


def test_a_lesson_is_stale_only_when_the_topic_actually_moved(
    client, lesson,
) -> None:
    """★ 精确比对：主题**一样**不标，**不一样**才标。

    拿教案标题去模糊比对的话，"主题改了但标题碰巧还像"会被判成没过期——
    而那种错**不报错**，老师只会觉得"我明明改了主题怎么没反应"。
    """
    lesson.plan = _course_plan()
    lesson.records = {
        1: LessonRecord(lesson_id="C-1:W1", course_id="C-1", week=1,
                        generated=_plan(1), source_topic="第 1 周主题"),
        2: LessonRecord(lesson_id="C-1:W2", course_id="C-1", week=2,
                        generated=_plan(2), source_topic="老主题"),
    }

    assert _week_payload(client, lesson, 1)["stale"] is False, "主题没变却标了过期"
    assert _week_payload(client, lesson, 2)["stale"] is True, "主题变了却没标"


def test_a_lesson_whose_topic_was_removed_is_stale(client, lesson) -> None:
    """★ 主题从日历上**消失**了（改小周数、或那一周被删掉）也算过期。

    `schedule.get(week)` 取不到 → `None != source_topic` → 标过期。这是对的：
    那一周现在**没有**主题，教案是按一个已经不存在的主题生成的。
    """
    lesson.plan = _course_plan(weeks=2)
    lesson.records = {
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic="第 3 周主题"),
    }

    assert _week_payload(client, lesson, 3)["stale"] is True


def test_stale_does_not_change_which_version_is_effective(client, lesson) -> None:
    """★★ 过期的教案**照旧**是生效版本（覆盖折算、导出都还用它的内容）。

    让 `stale` 把 `effective` 挪走的话，那一周会看起来"没有教案"——
    而它明明还在，老师下一步也只是重生成它。更糟的是覆盖折算会随这个
    标记变，于是**后面每一周的生成结果都不可复现**。
    这是**已知局限**，写在交付说明里。
    """
    lesson.plan = _course_plan()
    lesson.records = {
        3: LessonRecord(lesson_id="C-1:W3", course_id="C-1", week=3,
                        generated=_plan(3), source_topic="老主题",
                        edited=_plan(3, title="老师改过的")),
    }

    row = _week_payload(client, lesson, 3)

    assert row["stale"] is True
    assert row["effective_is_edited"] is True, "过期不该把老师的编辑版顶掉"
    detail = client.get("/api/lesson/courses/C-1/lessons/3").json()
    assert detail["stale"] is True


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------


def test_a_failed_job_is_a_200_not_an_error(client, lesson) -> None:
    """★★ 生成失败**不是 5xx**，是 200 + `state: failed` + `error`。

    「资料不足，拒答」是知识库门控正常工作的结果，不是系统故障。
    把它变成 5xx 会让老师以为盒子坏了，然后反复重试——
    每次都是十几秒的云端调用，**而且每次都会得到同样的拒答**。
    """
    lesson.jobs = [_job(state=JobState.FAILED, error="资料不足：检索不到相关资料。")]
    body = client.get("/api/lesson/jobs/j1").json()

    assert body["job"]["state"] == "failed"
    assert "资料不足" in body["job"]["error"]


def test_unknown_job_is_404(client) -> None:
    assert client.get("/api/lesson/jobs/nope").status_code == 404


def test_job_list_can_be_filtered_by_course(client, lesson) -> None:
    lesson.jobs = [_job(job_id="a"), _job(job_id="b", course_id="C-9")]
    assert [j["job_id"] for j in client.get("/api/lesson/jobs").json()["jobs"]] \
        == ["a", "b"]
    assert [j["job_id"] for j in
            client.get("/api/lesson/jobs?course_id=C-9").json()["jobs"]] == ["b"]


# --------------------------------------------------------------------------
# 导出
# --------------------------------------------------------------------------


def test_export_sets_an_rfc5987_content_disposition(client) -> None:
    """★★ 中文文件名必须走 `filename*=UTF-8''...`。

    只写 `filename="第3周-词法分析.md"` 的话，HTTP 头是 latin-1 的，
    浏览器拿到的是**乱码文件名**——而且不报错，老师只会觉得"这软件有点糙"。
    """
    resp = client.get("/api/lesson/courses/C-1/lessons/3/export?fmt=markdown")

    assert resp.status_code == 200
    assert resp.content == "# 词法分析\n".encode("utf-8")
    assert resp.headers["content-type"].startswith("text/markdown")
    disposition = resp.headers["content-disposition"]
    assert "filename*=UTF-8''" in disposition
    assert "%E7%AC%AC3%E5%91%A8" in disposition          # "第3周"
    assert disposition.startswith("attachment")


def test_export_without_a_format_is_422(client) -> None:
    """`fmt` 是**必填**的。给它一个默认值会让人以为"不填就是 pptx"。"""
    assert client.get(
        "/api/lesson/courses/C-1/lessons/3/export"
    ).status_code == 422


def test_export_of_an_unknown_format_is_400(client) -> None:
    resp = client.get("/api/lesson/courses/C-1/lessons/3/export?fmt=pdf")
    assert resp.status_code == 400
    assert "不支持的导出格式" in resp.json()["detail"]["error"]


def test_export_of_a_missing_week_is_404(client) -> None:
    assert client.get(
        "/api/lesson/courses/C-1/lessons/9/export?fmt=pptx"
    ).status_code == 404


def test_a_missing_rendering_library_is_503_with_the_install_command(
    client, lesson,
) -> None:
    """★★ 渲染库没装是**部署问题**，必须 503 + 「装什么」，不是 500。

    500 会让排查的人去翻代码；而真因是盒子上的 pip install 没跑完
    （见 `web/deploy.sh` 第 4 步）。这条路径**只在盒子上**会真的走到，
    所以更要有测试钉着——本机装着 pptx，撞不出来。
    """
    lesson.export_error = ImportError("No module named 'pptx'")
    lesson.export_error.name = "pptx"      # type: ignore[attr-defined]

    resp = client.get("/api/lesson/courses/C-1/lessons/3/export?fmt=pptx")

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert "pptx" in detail["error"]
    assert "[export]" in detail["hint"]


def test_markdown_preview_returns_text(client) -> None:
    body = client.get("/api/lesson/courses/C-1/lessons/3/preview").json()
    assert body["markdown"].startswith("# 词法分析")


def test_preview_refuses_binary_formats(client) -> None:
    """★ 预览只收 markdown：docx/pptx 是二进制，当预览读出来就是乱码。"""
    resp = client.get("/api/lesson/courses/C-1/lessons/3/preview?fmt=pptx")
    assert resp.status_code == 400
    assert "别当预览读" in resp.json()["detail"]["hint"]


# --------------------------------------------------------------------------
# lifespan
# --------------------------------------------------------------------------


def test_lifespan_starts_and_stops_the_lesson_worker(lesson) -> None:
    """★ 少了 `start()`，排进去的教案任务**永远不会被认领**。

    接口回 202、行也真的写进了库，但状态永远停在 pending，
    而日志里一条错误都没有——老师看到的是「一直排队中」。
    """
    with TestClient(app):
        assert lesson.started == 1
    assert lesson.stopped == 1


def test_lifespan_survives_a_backend_that_cannot_start(lesson) -> None:
    """★ 教案起不来**不许**让整个应用起不来。

    教案的问题让老师的概览页也打不开，是最糟的失败模式。
    """
    def boom() -> None:
        raise RuntimeError("线程起不来")

    lesson.start = boom
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}


# --------------------------------------------------------------------------
# 学习目标一键改写（两条**同步**路由）
# --------------------------------------------------------------------------
#
# 这一节盯的是**状态码**：五条失败路径各有各的处置，混成一种老师就不知道
# 该干什么。尤其是：
# - `model` → **502**，是「生成失败不是 5xx」那条纪律的例外（没有 job 承载错误）
# - `redaction` → 422 而不是 409：那是**内容问题**，老师能自己改
# - 在飞任务 → 409 且**点名**，因为规划任务会重排 `outcome_id`

_ALIGN_GAP = AlignmentGap(
    kind="outcome_not_measurable", outcome_id="O-1",
    detail="「理解词法分析」这个说法没法直接出题考",
)


def _outcomes() -> list[LearningOutcome]:
    return [
        LearningOutcome(outcome_id="O-1", statement="理解词法分析",
                        verb_level=VerbLevel.UNDERSTAND, measurable=False),
        LearningOutcome(outcome_id="O-2", statement="能分析词法错误",
                        verb_level=VerbLevel.ANALYZE),
    ]


def _assessments() -> list[AssessmentItem]:
    """三项考核，权重加起来是 1.0——改权重的测试自己把它改成别的数。"""
    return [
        AssessmentItem(item_id="A-1", kind="exam", description="期末笔试",
                       weight=0.5, covers_outcome_ids=["O-1", "O-2"],
                       level=VerbLevel.ANALYZE),
        AssessmentItem(item_id="A-2", kind="quiz", description="随堂小测",
                       weight=0.3, covers_outcome_ids=["O-1"],
                       level=VerbLevel.UNDERSTAND),
        AssessmentItem(item_id="A-3", kind="project", description="课程设计",
                       weight=0.2, covers_outcome_ids=["O-2"],
                       level=VerbLevel.CREATE),
    ]


def _planned() -> CoursePlan:
    """带目标、考核项、且**审计里挂着一条已经过期的缺口**的规划。

    ★ 那条缺口是故意的：提交接口必须回**服务层重算后**的审计，
    而不是把计划里这份原样带回去。两份不一样，才能验出来。
    """
    return _course_plan(
        outcomes=_outcomes(),
        assessments=_assessments(),
        alignment=AlignmentReport(passed=False, score=0.5, gaps=[_ALIGN_GAP],
                                  created_at=NOW),
    )


def _rewrite_url(outcome_id: str = "O-1") -> str:
    return f"/api/lesson/courses/C-1/plan/outcomes/{outcome_id}/rewrite"


def _add_url() -> str:
    return "/api/lesson/courses/C-1/plan/outcomes"


def _weights_url() -> str:
    return "/api/lesson/courses/C-1/plan/assessments"


def _commit_url(outcome_id: str = "O-1") -> str:
    return f"/api/lesson/courses/C-1/plan/outcomes/{outcome_id}"


def test_previewing_a_rewrite_returns_both_sides_and_writes_nothing(
    client, lesson,
) -> None:
    """★ 预览：200 + `original`/`proposed` 两份，**库里一个字节都不改**。

    对比框要的就是这两句。落库的话老师每点一次"重新改写"就改掉一次他的
    课程计划，而他还没确认。
    """
    lesson.plan = _planned()
    lesson.rewrite_proposed = LearningOutcome(
        outcome_id="O-1", statement="能分析词法分析", verb_level=VerbLevel.ANALYZE,
    )

    resp = client.post(_rewrite_url())

    assert resp.status_code == 200
    body = resp.json()
    assert body["original"]["statement"] == "理解词法分析"
    assert body["proposed"]["statement"] == "能分析词法分析"
    assert body["proposed"]["measurable"] is True
    assert body["warning"] is None
    assert body["outcome_id"] == "O-1"
    assert lesson.rewrites == [("C-1", "O-1")]
    assert lesson.plan.outcomes[0].statement == "理解词法分析", "预览把库改了"
    assert lesson.outcome_updates == [], "预览走了提交那条路"


def test_a_preview_that_still_cannot_be_examined_is_a_200_with_a_warning(
    client, lesson,
) -> None:
    """★ 模型改完**仍然不可考**：200 + `warning`，**不是错误**。

    报错的话老师看不到那个（可能已经接近可用的）写法，还会再点一次
    ——**又是一次云端调用**。
    """
    lesson.plan = _planned()
    lesson.rewrite_warning = "模型这次给的写法仍然没法直接出题考"

    resp = client.post(_rewrite_url())

    assert resp.status_code == 200
    assert resp.json()["warning"] == lesson.rewrite_warning


def test_the_preview_is_a_404_without_a_plan_or_that_outcome(client, lesson) -> None:
    """没有规划 / 没有这个编号 → 都回 404。

    ⚠️ **没有规划**时服务一次都没被调到（路由先读了计划）；
    **编号不存在**时服务会被调到一次——查编号这件事在服务层
    （`rewrite_outcome` 找目标**在拼提示词之前**就返回了，所以不会花钱，
    见 `test_rewriting_without_a_plan_or_outcome_never_calls_the_cloud`）。
    这两层各自负责一半，别把断言写成"路由不许调服务"——
    那会把编号校验逼到路由里，而它需要的是计划里的 `outcomes`。
    """
    resp = client.post(_rewrite_url())
    assert resp.status_code == 404
    assert lesson.rewrites == [], "没有规划还是把服务调了"

    lesson.plan = _planned()
    resp = client.post(_rewrite_url("O-9"))
    assert resp.status_code == 404
    assert lesson.rewrites == [("C-1", "O-9")], "编号校验在服务层"
    assert lesson.outcome_updates == []


def test_both_rewrite_routes_refuse_while_a_job_is_in_flight(client, lesson) -> None:
    """★★ 有任务在飞 → 409，而且**点名**是哪一个。

    `course_plan` 任务跑完会**重排 `outcome_id`**（按位置编号），
    于是预览/提交对着的是一个马上就不存在的编号——两个方向都必须拦。

    ★ 点名里那个词（「课程教学计划」）就是按钮上的字，
      `test_frontend_contract_drift.py` 把前后端同一件事钉在一起。
    """
    lesson.plan = _planned()
    lesson.jobs.append(_job(job_id="jp", week=4, kind="course_plan",
                            state=JobState.PENDING))

    for method, path, body in (
        ("POST", _rewrite_url(), None),
        ("PATCH", _commit_url(), {"statement": "能分析词法分析",
                                  "verb_level": "analyze"}),
    ):
        resp = client.request(method, path, json=body)
        assert resp.status_code == 409, f"{method} {path}"
        assert "课程教学计划" in resp.json()["detail"]["error"], (
            "没点名是哪个任务——老师不知道要等什么"
        )
    assert lesson.rewrites == [] and lesson.outcome_updates == []
    assert (lesson.plan.outcomes[0].statement == "理解词法分析"), "拦下了却已经改了"


def test_committing_returns_the_recomputed_audit_not_the_stale_one(
    client, lesson,
) -> None:
    """★★ 提交回的 `alignment` 必须是**重算后**的，不是计划里那份过期的。

    回错的话：老师把不可考的那句改好、保存成功，面板上却仍然挂着
    「这个说法没法直接出题考」——他会以为没保存上，然后再点一次。

    ★ 同时钉住 `base_statement` **原样透传**到服务层（乐观锁靠它）。
    """
    lesson.plan = _planned()

    resp = client.patch(_commit_url(), json={
        "statement": "能分析词法分析", "verb_level": "analyze",
        "base_statement": "理解词法分析",
    })

    assert resp.status_code == 200
    body = resp.json()
    assert body["saved"] is True
    assert body["outcome"]["statement"] == "能分析词法分析"
    # 计划里那份**带着**一条缺口；回给前端的不许带
    assert lesson.plan.alignment.gaps, "前提：计划里那份审计是过期的"
    assert body["alignment"]["gaps"] == [], "回的是计划里那份过期的审计"
    assert lesson.outcome_updates[0]["base_statement"] == "理解词法分析"


def test_committing_an_empty_statement_is_a_422(client, lesson) -> None:
    """空白句子 → 422（pydantic 的 `_sane_statement`），**服务没被调到**。

    放它进去的话，库里会存下一条空目标，而它会在周次表和导出里
    变成一个空行——没有任何地方报错。
    """
    lesson.plan = _planned()
    for blank in ("", "   ", "\n"):
        resp = client.patch(_commit_url(), json={"statement": blank,
                                                 "verb_level": "analyze"})
        assert resp.status_code == 422, f"{blank!r} 被放过去了"
    assert lesson.outcome_updates == []


def test_committing_an_overlong_statement_is_a_422(client, lesson) -> None:
    """超长（> 200）→ 422。上限存在的意义是**客户端塞不进超大提示词**。"""
    lesson.plan = _planned()
    resp = client.patch(_commit_url(), json={"statement": "能" * 201,
                                             "verb_level": "analyze"})
    assert resp.status_code == 422
    assert lesson.outcome_updates == []


def test_committing_an_unmeasurable_level_is_a_422(client, lesson) -> None:
    """★ `verb_level < apply` → **422**（功能契约：改写的目的是变成能考的）。"""
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError(
        "unmeasurable", "「理解」这种动词还是没法直接出题考。",
    )

    resp = client.patch(_commit_url(), json={"statement": "能分析词法分析",
                                             "verb_level": "understand"})

    assert resp.status_code == 422
    assert "理解" in resp.json()["detail"]["error"]
    assert resp.json()["detail"]["hint"], "422 也要给出下一步做什么"


def test_a_stale_base_statement_is_a_409_with_a_refresh_hint(client, lesson) -> None:
    """★ 预览到确认之间计划被人改过 → **409**，提示是"刷新页面"。

    静默覆盖的话，另一个标签页里刚改好的那句**没有任何提示**地消失了。
    """
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError("stale", "这条学习目标在你确认之前被改过了。")

    resp = client.patch(_commit_url(), json={"statement": "能分析词法分析",
                                             "verb_level": "analyze"})

    assert resp.status_code == 409
    assert "刷新" in resp.json()["detail"]["hint"]


def test_a_redaction_refusal_is_a_422_not_a_409(client, lesson) -> None:
    """★ 闸门拦下 → **422**、不是 409：那是**这句话本身**的问题，老师能自己改。

    409 会让前端提示"刷新页面"，而刷新解决不了任何事——
    下次点还是同一句话、同一个触发词。
    """
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError(
        "redaction", "学习目标「了解内部资料的分类」里出现了触发词。",
    )

    resp = client.post(_rewrite_url())

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "知识库" in detail["hint"], "要把'跟资料无关'说清楚，不然老师会去翻资料"
    # ★ 要给出他能立刻做的那个动作。★ 钉的是**动作**，不是"对比框"这个名词：
    #   `_CALL_STATUS` 三条同步路由共用，而对比框只有「重新改写」有——
    #   课件补内容那条没有（2026-10-04 加它时，盒子上真打出了「对比框」）。
    assert "去掉" in detail["hint"] and "自己改一句" in detail["hint"], \
        "要给出他能立刻做的那个动作"


def test_a_model_failure_is_a_502_not_a_generic_500(client, lesson) -> None:
    """★ 模型/网关没产出可用的东西 → **502**。

    这是「生成失败不是 5xx」（文件头 19–31 行）的**明确例外**：那条纪律
    成立是因为异步任务有 `job.error` 字段承载结果，而同步路由没有 job。
    落成 500 的话，排查方向会变成"服务器坏了"。
    """
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError("model", "生成服务没能产出内容：超时")

    resp = client.post(_rewrite_url())

    assert resp.status_code == 502
    hint = resp.json()["detail"]["hint"]
    assert "不是你的" in hint, "要把责任说清，否则老师会去改自己的资料"


def test_every_call_error_kind_is_mapped_to_a_status() -> None:
    """★ `_CALL_STATUS` 必须覆盖 `CloudCallError.KINDS` **全集**。

    漏一个的话 `_call_error` 会退回 502「服务器出问题了」——
    把一个"我们表没写全"的 bug 伪装成上游故障，排查方向直接错。
    """
    from web.backend.lesson import _CALL_STATUS

    missing = set(CloudCallError.KINDS) - set(_CALL_STATUS)
    assert not missing, f"这些 kind 没有状态码：{sorted(missing)}"
    for kind, (status, hint) in _CALL_STATUS.items():
        assert 400 <= status < 600, f"{kind} 的 {status} 不是 HTTP 状态码"
        assert hint.strip(), f"{kind} 没有 hint——老师只看到一句错误，不知道下一步"


def test_committing_without_a_plan_is_a_404(client, lesson) -> None:
    """没有规划 → 404，**服务没被调到**。"""
    resp = client.patch(_commit_url(), json={"statement": "能分析词法分析",
                                             "verb_level": "analyze"})
    assert resp.status_code == 404
    assert lesson.outcome_updates == []


# --------------------------------------------------------------------------
# 老师直接改规划：加目标 / 删目标 / 改权重
# - 加/删都回**重算后**的审计
# - 删目标要把**挂空的考核项**点名
# - ★ 合计 ≠ 100% 是 200，不是 422（用户口径：只提醒、不拦）
# - 三条在飞时都 409


def test_adding_an_outcome_returns_the_recomputed_audit(client, lesson) -> None:
    """★ 加目标：200 + 新那一行 + **服务层重算后**的审计。

    同提交那条：计划里那份审计带着一条已经修好的缺口，路由要是把它原样
    回给前端，老师加完一条目标会看到旧的缺口还挂在那儿。
    """
    lesson.plan = _planned()

    resp = client.post(_add_url(), json={"statement": "能设计词法分析器",
                                         "verb_level": "create"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["added"] is True
    assert body["outcome"]["outcome_id"] == "O-3"
    assert body["outcome"]["statement"] == "能设计词法分析器"
    assert lesson.plan.alignment.gaps, "前提：计划里那份审计是过期的"
    assert body["alignment"]["gaps"] == [], "回的是计划里那份过期的审计"
    assert body["note"]
    assert lesson.outcome_adds == [{
        "course_id": "C-1", "statement": "能设计词法分析器",
        "verb_level": VerbLevel.CREATE,
    }]


def test_adding_a_bad_verb_is_allowed_here_but_not_when_rewriting(
    client, lesson,
) -> None:
    """★ 加一条**不可测量**的目标是**允许的**（和改写提交相反）。

    老师可能先加一句占位、回头再改。拦他的话页面上就没有任何地方
    能让他先把这条加进去。提醒交给行上的橙色标签。
    """
    lesson.plan = _planned()

    resp = client.post(_add_url(), json={"statement": "了解词法分析的历史",
                                         "verb_level": "understand"})

    assert resp.status_code == 200
    assert lesson.outcome_adds[0]["verb_level"] == VerbLevel.UNDERSTAND


def test_adding_an_empty_or_overlong_outcome_is_a_422(client, lesson) -> None:
    """空/超长 → 422，**服务没被调到**（同改写提交的上限）。"""
    lesson.plan = _planned()
    for payload in (
        {"statement": "   ", "verb_level": "create"},
        {"statement": "能" * 201, "verb_level": "create"},
        {"statement": "能设计词法分析器"},          # 缺 verb_level
    ):
        resp = client.post(_add_url(), json=payload)
        assert resp.status_code == 422, payload
    assert lesson.outcome_adds == []


def test_adding_without_a_plan_is_a_404(client, lesson) -> None:
    """没有规划 → 404，**服务没被调到**。"""
    resp = client.post(_add_url(), json={"statement": "能设计词法分析器",
                                         "verb_level": "create"})
    assert resp.status_code == 404
    assert lesson.outcome_adds == []


def test_deleting_an_outcome_names_the_orphaned_assessments(
    client, lesson,
) -> None:
    """★★ 删目标必须**点名**挂空了的考核项。

    ★ 页面上唯一会报警的对齐面板是关着的（`SHOW_ALIGNMENT_PANEL = false`），
    而「覆盖目标」那栏把失效的 id 渲染得和有效的一样。不点名的话，
    这次删除**没有任何提示**，老师要到导出教学大纲时才发现考核挂空了。
    """
    lesson.plan = _planned()
    lesson.orphans = ["A-1", "A-2"]

    resp = client.delete(_commit_url("O-1"))

    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] is True
    assert body["outcome_id"] == "O-1"
    assert body["orphaned_assessments"] == ["A-1", "A-2"]
    assert "A-1" in body["note"] and "A-2" in body["note"], "没点名"
    assert body["alignment"]["gaps"] == [], "回的是计划里那份过期的审计"
    assert lesson.outcome_deletes == [("C-1", "O-1")]
    assert [o.outcome_id for o in lesson.plan.outcomes] == ["O-2"], "没删掉"


def test_deleting_a_missing_outcome_is_a_404(client, lesson) -> None:
    """没有这个编号 → 404（服务调到了，它回 `None`——编号校验在服务层）。"""
    lesson.plan = _planned()
    assert client.delete(_commit_url("O-9")).status_code == 404
    assert client.delete(_commit_url("O-1")).status_code == 200
    # 删过之后同一个编号再来一次
    assert client.delete(_commit_url("O-1")).status_code == 404


def test_deleting_without_a_plan_is_a_404(client, lesson) -> None:
    """没有规划 → 404，**服务没被调到**。"""
    assert client.delete(_commit_url("O-1")).status_code == 404
    assert lesson.outcome_deletes == []


def test_a_weight_total_below_100_percent_is_a_200_not_a_422(
    client, lesson,
) -> None:
    """★★ 合计 95% 存得进去。

    老师填的就是他要的数（实验分常常单列、不在试卷里），系统不替他改。
    ★ 归一化到 1 的话，页面显示 95%、刷新后变 100%——
    老师会以为自己填错了，然后再填一遍，反复几次之后就不敢用这个功能了。
    """
    lesson.plan = _planned()

    resp = client.patch(_weights_url(), json={"weights": {
        "A-1": 0.35, "A-2": 0.4, "A-3": 0.2,
    }})

    assert resp.status_code == 200
    body = resp.json()
    assert body["saved"] is True
    assert body["total_weight"] == pytest.approx(0.95)
    assert "95%" in body["note"]
    assert [a["weight"] for a in body["assessments"]] == [0.35, 0.4, 0.2]
    assert [a.weight for a in lesson.plan.assessments] == [0.35, 0.4, 0.2], (
        "存进去的不是老师填的数"
    )


def test_only_the_changed_weights_are_sent(client, lesson) -> None:
    """★ 只传改过的那些——别的三项原样留在库里。"""
    lesson.plan = _planned()

    resp = client.patch(_weights_url(), json={"weights": {"A-2": 0.5}})

    assert resp.status_code == 200
    assert lesson.weight_updates == [("C-1", {"A-2": 0.5})]
    assert [a["weight"] for a in resp.json()["assessments"]] == [0.5, 0.5, 0.2]


def test_an_unknown_weight_item_id_is_a_409_and_writes_nothing(
    client, lesson,
) -> None:
    """★★ 编号不认识 → **409**、一个字节都不写，而且**点名是哪几项**。

    ★ 这就是这一路的乐观锁：计划被重新生成过的话 `A-1…` 全变，
    这一发正好被挡住，不用另引入 base 快照。
    ★ 为什么是 409 而不是 422：这不是"你写错了"，是"你看到的和库里不是一回事"
    ——和 `PlanEditConflict`、`CloudCallError("stale")` 同一类，
        三种"页面过期了"共用一个状态码，前端一套话术。
    ⚠️ 静默成功更糟：老师填的三个权重里有两个还停在旧数上，
       **页面却已经显示成他填的数**。
    """
    lesson.plan = _planned()

    resp = client.patch(_weights_url(), json={"weights": {"A-9": 0.5}})

    assert resp.status_code == 409
    assert "A-9" in resp.json()["detail"]["error"], "没点名是哪一项"
    assert "刷新" in resp.json()["detail"]["hint"]
    assert [a.weight for a in lesson.plan.assessments] == [0.5, 0.3, 0.2], "却已经改了"


def test_weights_outside_zero_to_one_are_a_422(client, lesson) -> None:
    """★ 权重是 **0..1 的小数**。填 95（当成百分数了）→ 422，服务没被调到。

    放过去的话：pydantic 在 `AssessmentItem` 那一层才炸，而那时事务已经开了
    ——报出来的是一句数据库层的 422/500，跟"你把百分比当小数填了"毫无关系。
    """
    lesson.plan = _planned()
    for bad in ({"A-1": 95}, {"A-1": -0.1}, {}):
        resp = client.patch(_weights_url(), json={"weights": bad})
        assert resp.status_code == 422, bad
    assert lesson.weight_updates == []


def test_weights_without_a_plan_is_a_404(client, lesson) -> None:
    """没有规划 → 404，**服务没被调到**。"""
    resp = client.patch(_weights_url(), json={"weights": {"A-1": 0.5}})
    assert resp.status_code == 404
    assert lesson.weight_updates == []


def test_all_three_plan_write_routes_refuse_while_a_job_is_in_flight(
    client, lesson,
) -> None:
    """★★ 三条写规划的路**都**要在飞时 409，而且点名。

    ★ 在飞的 `course_plan` 任务跑完会 `save_course_plan` **整份替换计划、
    连 `edited_json` 一起清**（`edge/store.py`）——这期间的改动会被无声吞掉。
    少拦一条，老师就会看到"保存成功"然后打开发现没了。
    """
    lesson.plan = _planned()
    lesson.jobs.append(_job(job_id="jp", week=4, kind="course_plan",
                            state=JobState.PENDING))
    calls = [
        ("POST", _add_url(), {"statement": "能设计词法分析器",
                              "verb_level": "create"}),
        ("DELETE", _commit_url("O-1"), None),
        ("PATCH", _weights_url(), {"weights": {"A-1": 0.4}}),
    ]

    for method, path, body in calls:
        resp = client.request(method, path, json=body)
        assert resp.status_code == 409, f"{method} {path}"
        assert "课程教学计划" in resp.json()["detail"]["error"], (
            f"{method} {path} 没点名是哪个任务"
        )
    assert lesson.outcome_adds == [] and lesson.outcome_deletes == []
    assert lesson.weight_updates == []
    assert [a.weight for a in lesson.plan.assessments] == [0.5, 0.3, 0.2], "拦下了却改了"


# --------------------------------------------------------------------------
# 课件大纲补内容（第三条**同步**付费路由）
# --------------------------------------------------------------------------
#
# 这一节盯两件事：
# 1. **草稿不落库**——它是"回给前端、老师核对后再走整对象 PUT"，路由这一层
#    一个字节都不该写。假实现照真实现的规矩**只记不改**，测试才验得出来。
# 2. ★ **窄闸门**（`_refuse_if_busy(weeks={week})`）——这条路只读这一周 + 计划，
#    别的周在跑不该拦。拦宽了会让老师以为按钮坏了（生成一整个计划要好几分钟）。


def _draft_url(week: int = 3) -> str:
    return f"/api/lesson/courses/C-1/lessons/{week}/slides/draft"


def test_drafting_a_slide_returns_bullets_and_writes_nothing(client, lesson) -> None:
    """★ 200：要点与备注回来，**库里一个字节都没动**。"""
    lesson.plan = _planned()
    before = lesson.records[3].model_dump(mode="json")

    resp = client.post(_draft_url(), json={
        "page": 2, "title": "最小例子", "bullets": ["先讲词法单元"],
        "notes": "老师已经敲的一句",
    })

    assert resp.status_code == 200
    body = resp.json()
    assert body["page"] == 2 and body["week"] == 3
    assert body["bullets"], "没回要点"
    assert body["notes"]
    assert body["note"], "没告诉老师这是草稿、还没保存"
    assert "**" not in body["note"], "星号会原样显示给老师看"
    # ★ 老师的标题**不由模型改写**（契约 `SlideDraft` 压根没有这个字段）；
    #   请求里已经敲的那几条也要原样带到服务，好让它"接着写"。
    assert lesson.slide_drafts == [{
        "course_id": "C-1", "week": 3, "page": 2, "title": "最小例子",
        "bullets": ["先讲词法单元"], "notes": "老师已经敲的一句",
    }]
    assert lesson.records[3].model_dump(mode="json") == before, "草稿落库了"


def test_drafting_without_a_plan_is_a_404(client, lesson) -> None:
    """没有规划 → 404，**服务没被调到**（别为一次要花钱的调用白跑）。"""
    resp = client.post(_draft_url(), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 404
    assert "计划" in resp.json()["detail"]["error"]
    assert lesson.slide_drafts == []


def test_drafting_a_week_without_a_lesson_is_a_404(client, lesson) -> None:
    """有规划、但这一周没教案 → 404（没有可以依据的内容）。"""
    lesson.plan = _planned()

    resp = client.post(_draft_url(week=4), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 404
    assert "第 4 周" in resp.json()["detail"]["error"]


@pytest.mark.parametrize("bad", [
    {"page": 1, "title": "   "},        # 标题只有空白
    {"page": 1, "title": ""},
    {"page": 1},                        # 没有标题
    {"page": 0, "title": "绪论"},        # 页码从 1 开始
    {"page": 1, "title": "x" * 201},    # 超长
])
def test_an_empty_or_impossible_slide_request_is_a_422(client, lesson, bad) -> None:
    """标题必填、页码从 1 起、标题有上限——**服务没被调到**。"""
    lesson.plan = _planned()

    resp = client.post(_draft_url(), json=bad)

    assert resp.status_code == 422, bad
    assert lesson.slide_drafts == [], "校验没过却已经花钱调了云端"


def test_a_redaction_refusal_on_the_slide_draft_is_a_422(client, lesson) -> None:
    """★ 脱敏闸门拦住 → **422**（内容问题，老师能自己改），不是 500。

    课件草稿走的是和改写**同一条**闸门（`_complete_json` → `_send`），
    所以 `CloudCallError` 的 kind 也由同一张 `_CALL_STATUS` 翻。
    """
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError(
        "redaction", "这一页的标题里有不该发出去的东西",
    )

    resp = client.post(_draft_url(), json={"page": 1, "title": "某某同学的案例"})

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "触发词" in detail["hint"]
    # ★ `_CALL_STATUS` 是三路共用的一张表，别把只在「重新改写」成立的说法
    #   漏进来：课件补内容这条**没有对比框**，老师照着找会找不到。
    #   2026-10-04 在盒子上打这条负路径时真打出了「对比框」。
    assert "对比框" not in detail["error"] + detail["hint"]


def test_a_model_failure_on_the_slide_draft_is_a_502(client, lesson) -> None:
    """★★ 模型失败 → **502**，不是 5xx 里的"服务器内部错误"。

    同步路由没有 `job.error` 承载失败（那条纪律成立的前提），只能走状态码。
    落成 500 的话老师会以为盒子坏了、去重启服务，而其实只是重试一次的事。
    """
    lesson.plan = _planned()
    lesson.sync_error = CloudCallError("model", "网关超时")

    resp = client.post(_draft_url(), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 502
    assert "重试" in resp.json()["detail"]["hint"]


def test_a_job_in_another_week_does_not_block_this_week(client, lesson) -> None:
    """★★ 窄闸门：**别的周**在跑不拦第 3 周的补内容。

    ★ 拦宽了就是 bug：生成一整个计划/一批周要好几分钟，全拦等于这个按钮
    那段时间全程不可用——而这条路**只读**第 3 周和计划，压根不会被影响。
    老师看到的却是"功能坏了"。
    """
    lesson.plan = _planned()
    lesson.jobs.append(_job(job_id="j9", week=9, state=JobState.PENDING))

    resp = client.post(_draft_url(), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 200
    assert len(lesson.slide_drafts) == 1


def test_a_job_in_this_week_still_blocks_the_slide_draft(client, lesson) -> None:
    """★ 但**这一周自己**在跑就要拦：那会替换掉它正要依据的那份教案。"""
    lesson.plan = _planned()
    lesson.jobs.append(_job(job_id="j3", week=3, state=JobState.PENDING))

    resp = client.post(_draft_url(), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 409
    assert "第 3 周" in resp.json()["detail"]["error"], "没点名是哪一周"
    assert lesson.slide_drafts == [], "拦下了却已经花钱调了云端"


def test_a_plan_job_blocks_the_slide_draft_even_for_another_week(
    client, lesson,
) -> None:
    """★★ 规划任务**永远**拦，不管 `weeks` 是什么。

    它跑完会把整份计划换掉（`outcome_id`、日历全变），这一周的教案也跟着作废
    ——这时候补出来的内容依据的是一份马上就不存在的东西。
    """
    lesson.plan = _planned()
    lesson.jobs.append(_job(job_id="jp", week=4, kind="course_plan",
                            state=JobState.PENDING))

    resp = client.post(_draft_url(), json={"page": 1, "title": "绪论"})

    assert resp.status_code == 409
    assert "课程教学计划" in resp.json()["detail"]["error"]
    assert lesson.slide_drafts == []
