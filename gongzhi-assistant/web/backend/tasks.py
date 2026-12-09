"""侧边栏「任务队列」面板的数据。

★ 为什么要一个聚合接口、为什么两条泳道是两个并列的 list、以及「在飞」的
  唯一定义住在哪——全在 `contracts/tasks.py` 的模块 docstring 里，这里不重复。

★ 这个接口是**只读的**，不参与任何写操作的判定。删课成不成，唯一说了算的是
  `Store.delete_course` 事务里那一次读取（见 `contracts/kb.py` 的 `CourseBusy`）。
  谁要是拿它当闸门，就等于把那个事务的原子性拆成两步。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from contracts.common import JobState
from contracts.kb import INGEST_STATE_CN, IngestState
from contracts.lesson import COURSE_PLAN_KIND, job_where_cn
from contracts.tasks import (
    IN_FLIGHT_INGEST,
    IN_FLIGHT_JOB,
    JOB_STATE_CN,
    TaskItem,
    TaskLane,
    TaskQueue,
)
from interfaces.kb_service import get_kb_service
from interfaces.lesson_service import get_lesson_service

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def _quiet(fn, default):
    """调一个不该让接口倒下的读接口。失败就给默认值（同 `kb.py`/`lesson.py`）。

    ★ 本模块**返回空而不是抛异常**是刻意的：面板是个**被动状态部件**，
    返空最多让老师没看见一个任务，**不会放行任何写操作**——所以它不属于
    `UnavailableKBService.deletion_preview` 那种「返空 = 放行一次注定 503 的
    删除」的情形（那条纪律在 `interfaces/kb_service.py`）。
    """
    try:
        return fn()
    except Exception:
        return default


def _course_names() -> dict[str, str]:
    """`course_id -> 课程名`，用来把任务挂到老师认得出的名字上。

    ★ 用**全部**课程，不要 `only_with_documents=True`：一门课的资料全删光了，
    它的课程行还在（教案引用它），而它照样可能有在跑的教案任务。
    """
    kb = get_kb_service()
    return {
        c.course_id: c.name
        for c in (_quiet(lambda: kb.list_courses(), []) or [])
    }


def _ingest_items(names: dict[str, str]) -> list[TaskItem]:
    """资料入库泳道。**按上传先后**——和 worker 认领的顺序一致
    （`Store.claim_next_pending` 是 `ORDER BY uploaded_at ASC`）。"""
    kb = get_kb_service()
    items: list[TaskItem] = []
    for d in _quiet(lambda: kb.list_documents(None), []) or []:
        if d.state not in IN_FLIGHT_INGEST:
            continue
        items.append(
            TaskItem(
                lane=TaskLane.INGEST,
                task_id=d.doc.doc_id,
                course_id=d.doc.course_id,
                course_name=names.get(d.doc.course_id, d.doc.course_id),
                label=d.doc.filename,
                state=d.state.value,
                state_cn=INGEST_STATE_CN.get(d.state, d.state.value),
                # ★ 只有向量化阶段才是真百分比。解析开始时那个 0.5 是哨兵，
                #   照单全收会把扫描件的进度条钉死在 50%（见 `contracts/tasks.py`）。
                progress=d.progress if d.state is IngestState.EMBEDDING else None,
                queued_at=d.doc.uploaded_at,
            )
        )
    # 同一时刻上传的两份（理论上不会，时间戳带微秒）用 doc_id 兜底，
    # 只是为了让输出确定，不代表 worker 也按这个次序认领。
    items.sort(key=lambda t: (t.queued_at, t.task_id))
    return items


def _lesson_items(names: dict[str, str]) -> list[TaskItem]:
    """教案泳道。**正在跑的在最前，其余按周次**——让「一门课里依次一周接一周」
    在视觉上成立（那个次序是被 `Store.claim_next_lesson_job` 的同课程周次守卫
    钉死的：不排完第 3 周不会碰第 4 周）。"""
    svc = get_lesson_service()
    items: list[TaskItem] = []
    for j in _quiet(lambda: svc.list_jobs(None), []) or []:
        if j.state not in IN_FLIGHT_JOB:
            continue
        is_plan = j.kind == COURSE_PLAN_KIND
        items.append(
            TaskItem(
                lane=TaskLane.LESSON,
                task_id=j.job_id,
                course_id=j.course_id,
                course_name=names.get(j.course_id, j.course_id),
                # ★ 认 kind 在 `job_where_cn` 里，**只此一份**。前端的
                #   `label` 也是这一份——TS 里不该再有 `'course_plan'` 字面量。
                label=job_where_cn(j.kind, j.week),
                state=j.state.value,
                state_cn=JOB_STATE_CN.get(j.state, j.state.value),
                queued_at=j.created_at,
                kind=j.kind,
                # ★ `course_plan` 的 `week` 列存的是**总周数**。把它填进 `week`
                #   会渲染出一个不存在的「第 16 周」；总周数走 `total_weeks`。
                week=None if is_plan else j.week,
                total_weeks=j.week if is_plan else None,
            )
        )
    # 跑着的排最前；再按周次（`course_plan` 的周次算 -1，于是它排在这一门课的
    # 逐周任务前面——规划在语义上就是第 0 步）；最后用入队时刻兜底。
    items.sort(
        key=lambda t: (
            t.state != JobState.RUNNING.value,
            t.week if t.week is not None else -1,
            t.queued_at,
        )
    )
    return items


@router.get("")
def list_tasks() -> dict[str, Any]:
    """老师看得懂的「系统现在正在干什么」。**两个线程会同时跑，所以是两条泳道。**

    ★ 后端不可用时**返回空 + `*_available: False`，不抛**——理由见 `_quiet`。
    """
    names = _course_names()
    ingest = _ingest_items(names)
    lesson = _lesson_items(names)
    queue = TaskQueue(
        ingest=ingest,
        lesson=lesson,
        total=len(ingest) + len(lesson),
        kb_available=bool(
            _quiet(lambda: get_kb_service().is_available(), False)
        ),
        lesson_available=bool(
            _quiet(lambda: get_lesson_service().is_available(), False)
        ),
    )
    return queue.model_dump(mode="json")
