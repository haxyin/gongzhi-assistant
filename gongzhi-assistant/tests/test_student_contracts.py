"""`contracts/student.py` 的守卫测试——纯契约，不碰 Store、不碰 FastAPI、不碰模型。

跑法：
    .venv/Scripts/python.exe -m pytest tests/test_student_contracts.py -q

这一层测的是**定义本身**，不是接线。里面最重要的是
`test_a_student_without_records_gets_no_rating`：把「无样本」与
「考了 0 分」分开的那道闸门——它是 `edit_stats` 那条
「分母为 0 给 None、绝不给 0.0」的纪律在评级模块上的复用点。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from contracts.common import Term
from contracts.student import (
    AcademicRecord,
    ActivityRecord,
    AwardLevel,
    AwardRecord,
    CompositeRating,
    ImportBatch,
    ImportCounts,
    ImportKind,
    ImportRow,
    ImportUnresolved,
    MatchState,
    PositionLevel,
    PositionRecord,
    RatingConfig,
    RatingDisputed,
    RatingGrade,
    RatingWeights,
    RecordSource,
    Resolution,
    StudentHasRecords,
    StudentRating,
    VerificationStatus,
    compute_rating,
    grade_for,
)

_TERM = Term(year=2025, half=1)
_NOW = datetime(2026, 10, 7, 12, 0, 0)
_STUDENT = "S1"


# --------------------------------------------------------------------------
# 工厂 helper —— 没有 fixture，同 test_lesson_edit_stats.py 的范式
# --------------------------------------------------------------------------


def _base(record_id: str, **over) -> dict:
    fields = {
        "record_id": record_id,
        "student_id": _STUDENT,
        "term": _TERM,
        "source": RecordSource.TEACHER,
        "verification": VerificationStatus.VERIFIED,
    }
    fields.update(over)
    return fields


def _academic(record_id: str, score: float, **over) -> AcademicRecord:
    return AcademicRecord(course_id="C1", score_100=score, **_base(record_id, **over))


def _position(record_id: str, level: PositionLevel, **over) -> PositionRecord:
    return PositionRecord(title="干事", level=level, **_base(record_id, **over))


def _activity(record_id: str, **over) -> ActivityRecord:
    return ActivityRecord(activity_name="志愿活动", **_base(record_id, **over))


def _award(record_id: str, level: AwardLevel, **over) -> AwardRecord:
    return AwardRecord(award_name="奖学金", level=level, **_base(record_id, **over))


def _rating(config: RatingConfig | None = None, **kw) -> CompositeRating:
    return compute_rating(
        student_id=_STUDENT,
        term=_TERM,
        computed_at=_NOW,
        config=config or RatingConfig(),
        **kw,
    )


def _row(row_id: str, match: MatchState, resolution: Resolution = Resolution.PENDING) -> ImportRow:
    return ImportRow(
        row_id=row_id,
        import_id="I1",
        row_number=1,
        match_state=match,
        resolution=resolution,
    )


# --------------------------------------------------------------------------
# 等级映射
# --------------------------------------------------------------------------


def test_grade_for_boundaries() -> None:
    """★ 边界是包含关系，差 0.01 就该掉一档——这条一旦漂了没人看得出。"""
    cases = [
        (100.0, RatingGrade.A_PLUS),
        (90.0, RatingGrade.A_PLUS),
        (89.99, RatingGrade.A),
        (80.0, RatingGrade.A),
        (79.99, RatingGrade.B),
        (70.0, RatingGrade.B),
        (69.99, RatingGrade.C),
        (60.0, RatingGrade.C),
        (59.99, RatingGrade.D),
        (0.0, RatingGrade.D),
    ]
    for total, expected in cases:
        assert grade_for(total) is expected, f"{total} 应该落在 {expected}"


def test_weights_must_sum_to_one() -> None:
    RatingWeights(academic=0.5, position=0.2, activity=0.15, award=0.15)
    with pytest.raises(ValueError):
        RatingWeights(academic=0.5, position=0.5, activity=0.15, award=0.15)


# --------------------------------------------------------------------------
# counted() —— 「可核验」的最小语义
# --------------------------------------------------------------------------


def test_counted_semantics() -> None:
    """★ REJECTED 是**两种设置下都不算**的——被驳回的记录不该因为放宽口径复活。"""
    verified = _academic("a", 90.0, verification=VerificationStatus.VERIFIED)
    pending = _academic("b", 90.0, verification=VerificationStatus.PENDING)
    rejected = _academic("c", 90.0, verification=VerificationStatus.REJECTED)

    assert verified.counted(False) is True
    assert verified.counted(True) is True

    assert pending.counted(False) is True
    assert pending.counted(True) is False

    assert rejected.counted(False) is False
    assert rejected.counted(True) is False


def test_verifying_strictly_can_only_lower_or_keep_the_total() -> None:
    """★★ `verified_only` 是**收紧**口径，不是重算——

    松口径下的总分必须是不折不扣的上界。这条一红，说明核验过滤把
    某些记录放进来了，而那是「学生自评就能刷高评级」的那条路。
    """
    records = dict(
        academic=[
            _academic("a1", 90.0, verification=VerificationStatus.VERIFIED),
            _academic("a2", 100.0, verification=VerificationStatus.UNVERIFIED),
        ],
        awards=[
            _award("w1", AwardLevel.NATIONAL, verification=VerificationStatus.VERIFIED),
            _award("w2", AwardLevel.NATIONAL, verification=VerificationStatus.PENDING),
        ],
    )
    loose = _rating(RatingConfig(verified_only=False), **records)
    strict = _rating(RatingConfig(verified_only=True), **records)

    assert strict.total <= loose.total
    for lo, st in zip(loose.breakdown, strict.breakdown):
        assert len(st.included_records) <= len(lo.included_records)
        assert len(st.excluded_records) >= len(lo.excluded_records)

    # 具体到数字：松口径成绩维度是 (90+100)/2 = 95，紧口径只有 90
    assert loose.breakdown[0].raw_score == pytest.approx(95.0)
    assert strict.breakdown[0].raw_score == pytest.approx(90.0)


# --------------------------------------------------------------------------
# 可解释 —— breakdown 是必填
# --------------------------------------------------------------------------


def test_breakdown_is_mandatory() -> None:
    """没有分解的评级结果在类型上就构造不出来（PIPL 第 24 条的可解释义务）。"""
    with pytest.raises(ValueError):
        CompositeRating(
            student_id=_STUDENT,
            term=_TERM,
            computed_at=_NOW,
            config_version="v1",
            total=80.0,
            grade=RatingGrade.A,
            breakdown=[],
            verified_only=False,
        )


def test_explain_mentions_the_appeal_when_disputed() -> None:
    rating = _rating(academic=[_academic("a", 88.0)])
    quiet = rating.explain()
    assert "申诉" not in quiet

    frozen = rating.model_copy(update={"disputed": True, "appeal_id": "AP1"})
    told = frozen.explain()
    assert "AP1" in told
    assert "不应对外使用" in told


# --------------------------------------------------------------------------
# ★★ 无样本 ≠ 0 分 —— 这个文件里最重要的一组
# --------------------------------------------------------------------------


def test_compute_rating_still_reports_zero_for_an_empty_student() -> None:
    """**记录事实**：契约本身对零记录的学生返回 `total=0.0, grade=D`。

    这条不是在背书那个行为，恰恰相反——它是下面那条
    `StudentRating` 闸门存在的**理由**。如果哪天契约改成返回别的东西，
    这条会红，好提醒我们重新想一遍包装层还对不对。
    """
    empty = _rating()
    assert empty.total == 0.0
    assert empty.grade is RatingGrade.D
    assert empty.breakdown[0].notes == ["无已确认成绩记录"]


def test_a_student_without_records_gets_no_rating() -> None:
    """★★ 零记录 ⇒ `rating is None` + 说清原因，**不是 0 分**。

    同 `EditStats`：分母为 0 一律给 `None`。把「还没录数据」显示成
    「考了 0 分 / D 等」是**凭空造一个坏消息**，而 D 等要影响评优。
    """
    got = StudentRating(
        student_id=_STUDENT,
        name="张三",
        term=_TERM,
        record_count=0,
        counted_count=0,
        rating=None,
        reason="暂无任何记录，无法评级",
    )
    assert got.rating is None
    assert got.reason


def test_records_that_all_get_excluded_also_produce_no_sample() -> None:
    """★★ 有记录但**一条都没被计入**，同样是「无样本」。

    最容易漏的一路：老师录了三条活动，一条都没核验，而配置是
    `verified_only=True`。这时候 `record_count == 3` 而
    `counted_count == 0`——看上去「有数据」，实际上评级出不来。

    ★ 而它还**必须**是 `None`：`RatingConfig.verified_only` 默认是
    `False`，所以同一份记录在默认配置下是算数的。如果包装层只看
    `record_count > 0`，那这个学生就会在「默认配置下算分、严配置下
    算分」之间横跳——两次读同一条数据给出两个不同的等级。
    """
    unverified = [dict(verification=VerificationStatus.UNVERIFIED) for _ in range(3)]
    activities = [
        _activity(f"x{i}", **u) for i, u in enumerate(unverified)
    ]
    loose = _rating(RatingConfig(verified_only=False), activities=activities)
    strict = _rating(RatingConfig(verified_only=True), activities=activities)
    counted = sum(len(d.included_records) for d in strict.breakdown)

    assert loose.total > 0.0, "前提没成立：松口径下这些记录本该计分"
    assert counted == 0, "前提没成立：紧口径下本该一条都不计"

    got = StudentRating(
        student_id=_STUDENT,
        name="张三",
        term=_TERM,
        record_count=3,
        counted_count=counted,
        rating=None,
        reason="3 条记录都未通过核验，按当前配置不计分",
    )
    assert got.rating is None


def test_student_rating_refuses_a_rating_without_a_sample() -> None:
    """★ 闸门本身：把「无样本」这条纪律钉在类型上，不靠调用方自觉。"""
    with pytest.raises(ValueError, match="没有任何记录被计入"):
        StudentRating(
            student_id=_STUDENT,
            name="张三",
            term=_TERM,
            counted_count=0,
            rating=_rating(),  # 凭空塞一个 0 分的评级进来
        )


def test_student_rating_refuses_none_when_there_is_a_sample() -> None:
    """反向也要拦：有样本却给 None，等于把「有数据」显示成「没数据」。"""
    with pytest.raises(ValueError, match="却给了 None"):
        StudentRating(
            student_id=_STUDENT,
            name="张三",
            term=_TERM,
            counted_count=2,
            rating=None,
            reason="随便写的",
        )


def test_no_sample_must_say_why() -> None:
    """没有样本又不写原因，界面就只能显示一片空白——老师说不出哪里不对。"""
    with pytest.raises(ValueError, match="必须写清原因"):
        StudentRating(
            student_id=_STUDENT, name="张三", term=_TERM, counted_count=0, rating=None
        )


# --------------------------------------------------------------------------
# 导入 —— 只有两类，且「未决」是唯一挡确认的东西
# --------------------------------------------------------------------------


def test_import_kind_has_exactly_two_values() -> None:
    """★ 职务 / 活动 / 奖励**刻意不做导入**——它们没有自然键，重导会重复计分。

    这条钉住的是那个决定本身：哪天有人加第三个取值，他得先回答
    「这份表凭什么保证不会把同一次活动数两遍」。
    """
    assert {k.value for k in ImportKind} == {"roster", "scores"}


def test_a_batch_defaults_to_teacher_sourced_records() -> None:
    batch = ImportBatch(
        import_id="I1", kind=ImportKind.SCORES, filename="成绩.xlsx", created_at=_NOW
    )
    assert batch.default_source is RecordSource.TEACHER
    assert batch.state.value == "staged"
    assert batch.confirmed_at is None


def test_import_counts_tally_every_match_state() -> None:
    rows = [
        _row("r1", MatchState.MATCHED, Resolution.ACCEPT),
        _row("r2", MatchState.NAME_MISMATCH),
        _row("r3", MatchState.UNMATCHED),
        _row("r4", MatchState.DUPLICATE, Resolution.IGNORE),
        _row("r5", MatchState.NAME_MISMATCH, Resolution.REMAP),
    ]
    n = ImportCounts.from_rows(rows)

    assert (n.total, n.matched, n.name_mismatch, n.unmatched, n.duplicate) == (
        5, 1, 2, 1, 1
    )
    # 只有 r2、r3 没被处置
    assert n.pending == 2


def test_the_pending_count_is_the_only_thing_blocking_a_confirm() -> None:
    """★ 「绝不静默接受」的执行点：`pending` 是「还没处置」的**唯一**定义。

    这条同时钉住了另一种写法：如果 `pending` 改成数「非 matched 的行」，
    那老师已经处置过的 `name_mismatch` 会永远挡着确认，界面就没法用了。
    """
    settled = [
        _row("r1", MatchState.MATCHED, Resolution.ACCEPT),
        _row("r2", MatchState.NAME_MISMATCH, Resolution.REMAP),
        _row("r3", MatchState.UNMATCHED, Resolution.IGNORE),
        _row("r4", MatchState.DUPLICATE, Resolution.IGNORE),
    ]
    assert ImportCounts.from_rows(settled).pending == 0

    settled.append(_row("r5", MatchState.NAME_MISMATCH))
    assert ImportCounts.from_rows(settled).pending == 1


def test_import_unresolved_says_how_many_are_left() -> None:
    counts = ImportCounts.from_rows(
        [_row("r1", MatchState.NAME_MISMATCH), _row("r2", MatchState.UNMATCHED)]
    )
    err = ImportUnresolved(counts)
    assert err.counts.pending == 2
    assert "2 行" in str(err)


# --------------------------------------------------------------------------
# ⚠️ 领域异常的消息不许带个人信息
# --------------------------------------------------------------------------


def test_domain_exception_messages_never_carry_names_or_ids() -> None:
    """★ 异常消息会进 traceback，而 traceback 进 journalctl 就等于
    把学生的姓名学号写进日志。定位用的 id 留在属性上，不进消息。
    """
    messages = [
        str(ImportUnresolved(ImportCounts(pending=1, name_mismatch=1))),
        str(StudentHasRecords("20220114", count=7)),
        str(RatingDisputed("20220114", "AP-abc123")),
    ]
    assert "20220114" not in messages[1]
    assert "20220114" not in messages[2]
    # 申诉 id 不是个人信息，带着反而好排查
    assert "AP-abc123" in messages[2]

    for msg in messages:
        assert "张三" not in msg


def test_student_has_records_keeps_the_id_on_the_attribute() -> None:
    err = StudentHasRecords("20220114", count=3)
    assert err.student_id == "20220114"
    assert err.count == 3
