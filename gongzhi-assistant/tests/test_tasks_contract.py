"""`contracts/tasks.py` 与两个「叶子词」的契约测试。

这些是**跨模块共用的措辞与集合**，被判错的地方不止一处：
`job_where_cn` 同时喂 409 文案（删课 / 删计划 / 改日历）和侧边栏面板，
`IN_FLIGHT_*` 是面板与删课闸门共用的「在飞」定义。

★ 这里**不测 UI**，测的是「这一份说法本身对不对」——措辞漂移是**静默**的，
而这两处的错法各有一种特别难发现的：

1. `course_plan` 报出周次 → 界面上出现一个**根本不存在**的任务（「第 16 周」）。
2. 「在飞」集合少一个状态 → 面板说「空闲」而删课回 409，两边都不报错。

第 2 条的另一半（删课闸门是不是真的按这个集合拦）在
`tests/test_kb_store.py` 里，用**真 SQLite** 参数化遍历每个枚举成员钉住。
"""

from __future__ import annotations

from contracts.common import JobState
from contracts.kb import INGEST_STATE_CN, IngestState
from contracts.lesson import COURSE_PLAN_KIND, LESSON_KIND, job_where_cn
from contracts.tasks import (
    IN_FLIGHT_INGEST,
    IN_FLIGHT_JOB,
    JOB_STATE_CN,
)


# --------------------------------------------------------------------------
# ★ 认 kind 的唯一点
# --------------------------------------------------------------------------


def test_a_plan_job_never_says_a_week() -> None:
    """★ `course_plan` 的 `week` 存的是**总周数**。

    这条断言的重点不是「等于课程教学计划」，是**那个数字绝不能出现**——
    报成「第 16 周」就是在界面上编一个不存在的任务。
    """
    text = job_where_cn(COURSE_PLAN_KIND, 16)
    assert text == "课程教学计划"
    assert "16" not in text, "总周数不是周次——报出来就是一个不存在的任务"
    assert "周" not in text


def test_a_weekly_job_says_the_week() -> None:
    assert job_where_cn(LESSON_KIND, 3) == "第 3 周"


def test_an_unknown_kind_falls_back_to_the_week() -> None:
    """将来加一种 kind，退化成「第 N 周」而不是崩——和 `INGEST_STATE_CN`
    用 `.get(…, 原值)` 兜底是同一个纪律。"""
    assert job_where_cn("quiz", 5) == "第 5 周"


# --------------------------------------------------------------------------
# 中文说法：只覆盖在飞的
# --------------------------------------------------------------------------


def test_ingest_words_cover_exactly_the_in_flight_states() -> None:
    assert INGEST_STATE_CN[IngestState.PENDING] == "排队中"
    assert INGEST_STATE_CN[IngestState.PARSING] == "解析中"
    assert INGEST_STATE_CN[IngestState.EMBEDDING] == "向量化中"
    # 完成/失败不进面板也不进 409，不需要有词——但取值方一律用
    # `.get(state, state.value)`，所以缺了也不会 KeyError。
    assert set(INGEST_STATE_CN) == set(IN_FLIGHT_INGEST)


def test_job_words_cover_exactly_the_in_flight_states() -> None:
    assert JOB_STATE_CN[JobState.PENDING] == "排队中"
    assert JOB_STATE_CN[JobState.RUNNING] == "生成中"
    assert set(JOB_STATE_CN) == set(IN_FLIGHT_JOB)


# --------------------------------------------------------------------------
# ★ 「在飞」的唯一定义
# --------------------------------------------------------------------------


def test_the_in_flight_sets_are_exactly_what_the_enums_call_in_flight() -> None:
    """两边都得说清：**属于**的要全在，**不属于**的一个都不能混进来。

    只测「包含」是不够的——多算一个状态（比如把 `failed` 也算在飞）会让
    面板永远显示一条早就死掉的任务，而且删课会被它无休止地拦着。
    """
    assert IN_FLIGHT_INGEST == {
        IngestState.PENDING, IngestState.PARSING, IngestState.EMBEDDING,
    }
    assert IngestState.READY not in IN_FLIGHT_INGEST
    assert IngestState.FAILED not in IN_FLIGHT_INGEST

    assert IN_FLIGHT_JOB == {JobState.PENDING, JobState.RUNNING}
    assert JobState.SUCCEEDED not in IN_FLIGHT_JOB
    assert JobState.FAILED not in IN_FLIGHT_JOB
