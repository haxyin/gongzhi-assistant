"""侧边栏「任务队列」面板的视图契约。

老师点完「生成教案」、传完资料之后，需要一眼看见**系统现在正在干什么**。
这个模块定义那个视图的形状。

## ★ 为什么是一个聚合接口，而不是前端自己打三个现成接口拼

`GET /api/kb/documents`（不传 course_id 回全部）、`GET /api/lesson/jobs`（同上）、
`GET /api/kb/courses`（给课程名）都在，前端拼得出来。但有三个硬伤：

1. **「在飞」的定义会被复制到 TypeScript。** 面板必须和删课闸门
   （`Store.delete_course` → `CourseBusy` → 409）问**同一个问题**：
   哪些状态算「还在跑」。现在这个集合只在 Python 侧存在。搬到 TS 之后
   一旦漂移，症状是**面板说「空闲」而删课回 409**——两边都不报错，
   而 `tests/test_frontend_contract_drift.py` 整个文件就是在治这类静默漂移。
2. **`course_plan` 的 `week` 陷阱会再开一个口子。** 那个任务的 `week` 列
   存的是**总周数**（见 `contracts/lesson.py` 的 `job_where_cn`）。前端要拼
   标签就得自己认 `kind`，于是在 TS 里写下又一份 `'course_plan'` 字面量。
   ⇒ 所以 `label` 由**服务端**拼好，前端**原样渲染**；`kind` 只作只读信息。
3. **三次往返 = 三个不一致的快照。** 两次请求之间任务可能刚好跑完，
   两条泳道的数据来自不同时刻。

聚合把 (1)(2) 收在服务端唯一一处，并让「整块隐藏」有一个不含糊的判据：
`TaskQueue.total`。

## ★ 两条泳道是两个并列的 list，不是一个 list 加类型字段

`kb-ingest` 和 `lesson-gen` 是**两个独立的后台线程**，各自认领自己的队列，
只在向量化/OCR 那一段抢推理锁——它们**会同时跑**。「依次执行」只在
**教案泳道内部**是真的（同一门课不排完第 3 周不会碰第 4 周）。
类型上就不给「看成一条队」的机会：画成一条会在「传了三份 PDF 又点了生成」
的时候说假话。

## 只读，不是闸门

这个视图**不参与任何写操作的判定**。删课成不成，唯一说了算的是
`Store.delete_course` 事务里那一次读取（见 `contracts/kb.py` 的 `CourseBusy`）。
把它当闸门 = 把那个事务的原子性拆成两步。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from ._compat import StrEnum
from .common import JobState
from .kb import IngestState


class TaskLane(StrEnum):
    """两条流水线。取值即泳道，前端按它分块渲染。"""

    INGEST = "ingest"      # 资料入库（`kb-ingest` 线程）
    LESSON = "lesson"      # 教案生成（`lesson-gen` 线程）


#: 教案任务状态的中文说法。老师看不懂 `running`。
#:
#: ★ 只列**在飞的两种**——面板只显示在飞的（`succeeded`/`failed` 不进面板：
#:   失败态是页面上那行的说明，不是「正在干什么」）。取值方用
#:   `.get(state, state.value)` 兜底，将来加状态会退化成英文而不是 KeyError。
#:
#: ⚠️ 前端 `Lesson.tsx` 的 `JOB_STATE` 表里有一份同义的文案，那份**照旧独立**
#:    ——跨语言没法共享。这里共享的是 Python 侧。
JOB_STATE_CN: dict[JobState, str] = {
    JobState.PENDING: "排队中",
    JobState.RUNNING: "生成中",
}


#: ★★ **「在飞」的唯一定义。** 哪些状态算「系统还在干这件事」。
#:
#: 这和删课闸门（`edge/store.py` 的 `_busy_for_course` → `CourseBusy` → 409）
#: 问的是**同一个问题**，只是那边的集合写在 SQL 的 `state IN (…)` 里。
#: 两处一旦不一致，症状是**面板说「空闲」而删课回 409**，且两边都不报错。
#:
#: ⇒ `tests/test_kb_store.py` 有一条**参数化遍历每一个枚举成员**的测试，
#:   钉住「某状态被删课拒绝 ⟺ 它在这个集合里」。改这里之前先看那条测试。
#:
#: ⚠️ 这里**不反过来去改 `_busy_for_course` 的 SQL 引用这两个集合**：
#:   那条路径是 2026-10-04 刚验收过的，为了消除重复去动它不划算。
#:   靠测试钉一致性，而不是靠共享代码。
IN_FLIGHT_INGEST: frozenset[IngestState] = frozenset(
    {IngestState.PENDING, IngestState.PARSING, IngestState.EMBEDDING}
)
IN_FLIGHT_JOB: frozenset[JobState] = frozenset({JobState.PENDING, JobState.RUNNING})


class TaskItem(BaseModel):
    """面板上的一行：一件事 **+ 它属于哪门课**。"""

    lane: TaskLane
    #: `doc_id` | `job_id`。★ 只作 React 的 key / 去重用，不承诺能拿它去查别的接口。
    task_id: str
    course_id: str
    #: 课程名。由课程表 join 出来；查不到时**退回 `course_id`**
    #: （同 `Knowledge.tsx` 的 `nameOf` 兜底），绝不编一个空字符串。
    course_name: str
    #: ★ 服务端拼好的人话（文件名 / 「第 3 周」/「课程教学计划」），前端原样渲染。
    #:   拼在服务端是为了让「认 kind」只有一处——见模块 docstring 第 2 条。
    label: str
    state: str
    #: 状态的中文说法，取自 `INGEST_STATE_CN` / `JOB_STATE_CN`。
    state_cn: str
    #: ★ **只有 `lane == INGEST` 且 `state == embedding` 时才非 None。**
    #:
    #:   `documents.progress` 在解析开始时会被置成 `0.5`，那是一个**哨兵值
    #:   不是进度**；只有向量化阶段的每批更新才是真百分比。照单全收的话，
    #:   一份走 OCR 的扫描件（一页 5.2 秒、几百页要十几分钟）会让进度条
    #:   **一动不动地钉在 50%**——而**卡住的进度条比没有进度条更糟**。
    #:   所以服务端在这里就把它滤成 `None`，前端不必知道这个区别。
    progress: float | None = None
    #: 入队时刻（`documents.uploaded_at` / `lesson_jobs.created_at`）。
    #:
    #: ★ 用它算出来的话是**「已经等了 N 分钟」，不是「已运行 N 分钟」**：
    #:   两张表都**没有 `started_at`**，我们无法区分「在排队」和「正在跑」，
    #:   就不声称能区分。**不为了这个加列。**
    queued_at: datetime
    #: 仅 `lane == LESSON` 有值：`lesson` | `course_plan`。
    kind: str | None = None
    #: ★ **`course_plan` 恒为 `None`。** 那个任务的 `week` 列存的是总周数，
    #:   填进来就会渲染出一个不存在的「第 16 周」。总周数走下面的
    #:   `total_weeks`——**名字不同是刻意的**，免得哪个调用点顺手念了 `week`。
    week: int | None = None
    #: 仅 `course_plan` 有值：这门课一共几周。
    total_weeks: int | None = None


class TaskQueue(BaseModel):
    """面板要的全部数据。**两条泳道并列，不是一个队列。**"""

    ingest: list[TaskItem]
    lesson: list[TaskItem]
    #: `len(ingest) + len(lesson)`。★ 前端**唯一**的显隐判据：
    #: 为 0 就整块不渲染（含折叠态的徽标）。
    total: int
    #: 后端是否就绪。★ **只作诊断用，不参与显隐判定**——不可用时两列都是空的、
    #: `total` 也是 0，整块自然不出现；再拿它多做一层判断只会让「到底是没有任务
    #: 还是不可以用」变得说不清。照实报出来，是为了排查时能区分这两种情况。
    kb_available: bool
    lesson_available: bool
