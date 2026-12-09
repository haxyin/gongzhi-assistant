"""契约与接口的冒烟测试。

不是覆盖率测试——目的是确认四件事：

1. 五个模块的契约能互相拼起来（跨模块类型流转不报错）
2. **减速带确实存在且不可绕过**（见 §3 的两道）
3. **脱敏网关与评分闸门的出口约束是硬的**（拒绝时真的抛异常）
4. 学生评级的三条法律义务（可核验 / 可解释 / 可申诉）落在类型上

2026-09-23 随 PRD V1.0 重写。旧的行为分析测试已随模块一起归档。

跑法：python -m pytest tests/ -q
"""

from __future__ import annotations

from datetime import datetime, date

import pytest

from contracts import (
    GRADING_POLICY,
    AcademicRecord,
    ActivityRecord,
    AppealState,
    Assignment,
    AwardLevel,
    AwardRecord,
    CompositeRating,
    CourseRef,
    CoverageState,
    GradingResult,
    ItemScore,
    KnowledgePoint,
    LessonGenRequest,
    LectureSession,
    LiveDashboard,
    MediaAsset,
    ModuleId,
    PositionLevel,
    PositionRecord,
    QAAnswer,
    QACitation,
    QAQuery,
    QuizQuestion,
    QuizSession,
    RatingAppeal,
    RatingConfig,
    RatingGrade,
    RatingWeights,
    RecordSource,
    RedactedPayload,
    RedactionHit,
    RedactionReport,
    ScheduleSlot,
    SensitiveKind,
    StudentResponse,
    Submission,
    TeacherConfirmation,
    Term,
    VerificationStatus,
    compute_rating,
    grade_for,
)
from interfaces import UnavailableQAService, get_qa_service

NOW = datetime(2026, 9, 23, 8, 0)
TERM = Term(year=2026, half=1)


@pytest.fixture
def course() -> CourseRef:
    return CourseRef(
        course_id="CS301",
        name="编译原理",
        code="CS301-2026",
        term=TERM,
        credits=3.5,
        hours_total=64,
    )


# --------------------------------------------------------------------------
# 1. 跨模块类型流转
# --------------------------------------------------------------------------


def test_course_ref_shares_across_all_modules(course: CourseRef) -> None:
    """同一门课被各模块同时引用——这是共用底座的前提。"""
    lesson = LessonGenRequest(course=course, week=3, topic="词法分析")
    quiz = QuizSession(quiz_id="q1", session_id="s1", course=course, started_at=NOW)
    assignment = Assignment(
        assignment_id="a1",
        course=course,
        title="词法分析器实现",
        kind="subjective",
        description="实现一个简单的词法分析器",
        due_at=NOW,
    )
    assert lesson.course.course_id == quiz.course.course_id
    assert assignment.course.term.label() == "2026-2027学年 第1学期"


def test_coverage_state_prevents_repetition_across_weeks(course: CourseRef) -> None:
    """课程级 State 是 16 周不重复不遗漏的保障。"""
    coverage = CoverageState(course_id=course.course_id)
    for point in ("正则表达式", "有限自动机", "NFA→DFA"):
        coverage.covered_points.add(point)
    coverage.last_week = 3

    req = LessonGenRequest(course=course, week=4, topic="语法分析", coverage=coverage)
    assert "有限自动机" in req.coverage.covered_points
    assert req.coverage.last_week == 3


def test_schedule_slot_still_needed(course: CourseRef) -> None:
    """课表模型仍要保留——课中互动的触发与课后命题都依赖它。"""
    slot = ScheduleSlot(
        slot_id="slot-01",
        course_id="CS301",
        weekday=2,
        start_time="08:00",
        end_time="09:40",
        location="教三-201",
        effective_from=date(2026, 9, 1),
        weeks=list(range(1, 17)),
    )
    assert len(slot.weeks) == 16


# --------------------------------------------------------------------------
# 2. 课中互动问答（PRD 6.2）—— 2026-09-23 新增
# --------------------------------------------------------------------------


def test_quiz_session_defaults_to_not_feeding_rating(course: CourseRef) -> None:
    """★ 新减速带：课堂作答数据默认不进评级。

    旧设计的减速带是「Actor 枚举里没有个体学生」，已被 PRD 6.2 推翻
    （它要求记录每位学生的作答）。风险没有消失，只是转移到了数据流上：
    **作答数据无约束地流进综合评级**。

    所以 `feeds_rating` 默认为 False——想让它参与评级必须显式打开，
    而不是靠默认行为悄悄流过去。
    """
    quiz = QuizSession(quiz_id="q1", session_id="s1", course=course, started_at=NOW)
    assert quiz.feeds_rating is False, (
        "课堂作答默认不得进入学生评级；要参与必须显式设 feeds_rating=True"
    )


def test_student_response_is_recorded_but_not_a_grade(course: CourseRef) -> None:
    """PRD 6.2 要求记录每位学生的作答——记录 ≠ 可用于评优。"""
    resp = StudentResponse(
        response_id="r1",
        quiz_id="q1",
        question_id="qq1",
        student_id="2023001",
        answered_at=NOW,
        response_s=12.5,
        raw_answer="B",
        is_correct=True,
    )
    assert resp.is_correct is True
    # 主观题的 AI 判定只能进 ai_hint，不是分数
    subjective = StudentResponse(
        response_id="r2",
        quiz_id="q1",
        question_id="qq2",
        student_id="2023001",
        answered_at=NOW,
        response_s=40.0,
        raw_answer="因为……",
        ai_hint="要点基本覆盖，缺少边界讨论",
    )
    assert subjective.is_correct is None
    assert not hasattr(subjective, "score")


def test_knowledge_point_requires_time_span(course: CourseRef) -> None:
    """PRD 6.3 验收要求「题干可回溯到时间片段」——时间戳是必填的。"""
    kp = KnowledgePoint(
        kp_id="kp1",
        session_id="s1",
        title="NFA 到 DFA 的确定化",
        t_start=1234.0,
        t_end=1680.5,
        source_doc_id="doc-3",
        source_locator="第3章 P78",
        confidence=0.86,
    )
    assert kp.t_end > kp.t_start

    with pytest.raises(Exception):
        KnowledgePoint(kp_id="kp2", session_id="s1", title="缺时间")  # type: ignore[call-arg]


def test_lecture_session_carries_media_and_knowledge_points(course: CourseRef) -> None:
    """采集与存储现在就做——M3 命题链路直接消费，不迁移历史数据。"""
    asset = MediaAsset(
        asset_id="m1",
        session_id="s1",
        kind="audio",
        uri="/var/lib/gongzhi/media/s1.wav",   # 本地路径
        started_at=NOW,
        duration_s=5400,
        sample_rate=16000,
    )
    kp = KnowledgePoint(
        kp_id="kp1", session_id="s1", title="词法分析", t_start=0.0, t_end=300.0
    )
    session = LectureSession(
        session_id="s1",
        course=course,
        slot_id="slot-01",
        started_at=NOW,
        duration_s=5400,
        assets=[asset],
        knowledge_points=[kp],
    )
    assert session.assets[0].uri.startswith("/var/lib")   # 不是 http(s)
    assert session.knowledge_points[0].kp_id == "kp1"


def test_live_dashboard_shape() -> None:
    """教师端实时看板（PRD 6.2）的结构就位。"""
    dash = LiveDashboard(
        quiz_id="q1",
        generated_at=NOW,
        total_students=60,
        responded_students=52,
        weak_knowledge_points=["kp1"],
    )
    assert dash.responded_students <= dash.total_students


def test_quiz_question_can_come_from_knowledge_base() -> None:
    q = QuizQuestion(
        question_id="qq1",
        stem="下列哪个不是正则表达式的运算？",
        kind="single_choice",
        options=["连接", "选择", "闭包", "积分"],
        answer_key="D",
        source_doc_id="doc-3",
        time_limit_s=60,
    )
    assert q.kind == "single_choice"
    assert q.answer_key == "D"


# --------------------------------------------------------------------------
# 3. 答疑的两道闸门（决策 R3 之后，这是关键路径）
# --------------------------------------------------------------------------


def test_qa_answer_without_citations_is_rejected() -> None:
    """★ 闸门一：有答案就必须有出处。构造不出来这种对象。"""
    with pytest.raises(Exception) as exc:
        QAAnswer(query_id="q1", answered=True, answer="因为……")   # 没有 citations
    assert "citation" in str(exc.value).lower()


def test_qa_refusal_requires_reason() -> None:
    """★ 闸门二：拒答也要说明依据。"""
    with pytest.raises(Exception) as exc:
        QAAnswer(query_id="q1", answered=False)                   # 没有 refusal_reason
    assert "refusal" in str(exc.value).lower()


def test_qa_answer_with_citations_is_valid() -> None:
    """正常路径：有答案 + 有引用，能指回知识库具体位置。"""
    ans = QAAnswer(
        query_id="q1",
        answered=True,
        answer="词法分析是编译的第一阶段……",
        citations=[
            QACitation(
                source_doc_id="doc-1",
                source_title="编译原理（第3版）",
                locator="第3章 P78",
                snippet="词法分析器将字符流转换为记号流……",
            )
        ],
        top_similarity=0.83,
    )
    assert ans.answered is True
    assert ans.citations[0].locator == "第3章 P78"


def test_qa_service_unavailable_reports_cleanly() -> None:
    """答疑服务未就绪时，应用层要能干净地判断出来。"""
    svc = get_qa_service()
    assert isinstance(svc, UnavailableQAService)
    assert svc.is_available() is False
    assert svc.capabilities() == set()


def test_qa_service_unavailable_submit_raises() -> None:
    """调用方本就不该在 unavailable 时提问——要明确报错而非静默返回。"""
    query = QAQuery(query_id="q1", course=CourseRef(
        course_id="CS301", name="编译原理", term=TERM
    ), question="什么是词法分析？", asked_at=NOW)
    with pytest.raises(NotImplementedError):
        get_qa_service().answer(query)


# --------------------------------------------------------------------------
# 4. 脱敏网关的硬约束（未变）
# --------------------------------------------------------------------------


def test_redaction_refusal_blocks_cloud_upload() -> None:
    """判定为高敏感时必须抛异常——防止漏检内容流出的最后一道闸门。"""
    payload = RedactedPayload(
        payload="<NAME_A> 的实验报告显示，我们的 <ORG_1> 方案在测试集上…",
        mapping={"<NAME_A>": "张三", "<ORG_1>": "内部代号X"},
        report=RedactionReport(
            policy="lesson",
            hits=[
                RedactionHit(
                    kind=SensitiveKind.UNPUBLISHED_MARK,
                    layer="model",
                    placeholder="<MARK_1>",
                    span=(0, 4),
                )
            ],
            passed=False,
            refusal_reason="检测到未发表成果标记，拒绝上云",
        ),
    )
    with pytest.raises(PermissionError):
        payload.to_cloud()


def test_redaction_payload_passes_when_clean() -> None:
    payload = RedactedPayload(
        payload="<NAME_A> 提交的作业第 3 题解答如下：…",
        mapping={"<NAME_A>": "张三"},
        report=RedactionReport(policy="grading", hits=[], passed=True),
    )
    assert payload.to_cloud().startswith("<NAME_A>")


def test_redaction_report_summary_counts_by_kind() -> None:
    """审计日志按类型汇总——给学校看的就是这个。"""
    report = RedactionReport(
        policy="grading",
        hits=[
            RedactionHit(kind=SensitiveKind.STUDENT_NAME, layer="dictionary",
                         placeholder="<N1>", span=(0, 2)),
            RedactionHit(kind=SensitiveKind.STUDENT_NAME, layer="dictionary",
                         placeholder="<N2>", span=(10, 12)),
            RedactionHit(kind=SensitiveKind.STUDENT_ID, layer="regex",
                         placeholder="<ID1>", span=(20, 30)),
        ],
    )
    assert report.summary() == {"student_name": 2, "student_id": 1}


def test_grading_policy_keeps_question_content() -> None:
    """判分场景只剥离身份，不能把题目内容也抹掉。"""
    assert SensitiveKind.STUDENT_NAME in GRADING_POLICY.enabled_kinds
    assert SensitiveKind.UNPUBLISHED_MARK not in GRADING_POLICY.enabled_kinds
    assert SensitiveKind.UNPUBLISHED_MARK in GRADING_POLICY.refuse_on


# --------------------------------------------------------------------------
# 5. 评分闸门：AI 分数绝不直接入库（未变）
# --------------------------------------------------------------------------


def test_ai_grade_requires_teacher_confirmation() -> None:
    """GradingResult 只产出 suggested_total；最终分只能来自 TeacherConfirmation。"""
    result = GradingResult(
        grading_id="g1",
        submission_id="sub1",
        items=[
            ItemScore(
                item_id="q1",
                question_type="short_answer",
                max_score=10,
                suggested_score=7.5,
                confidence=0.82,
                feedback="论证基本完整，但缺少边界条件讨论",
            )
        ],
        suggested_total=7.5,
        needs_human_review=True,
        created_at=NOW,
    )
    assert not hasattr(result, "final_total")
    assert result.needs_human_review is True

    confirmation = TeacherConfirmation(
        grading_id="g1",
        teacher_id="t1",
        confirmed_at=NOW,
        final_scores={"q1": 8.0},
        final_total=8.0,
        modified=True,
    )
    assert confirmation.modified is True


def test_submission_media_stays_local() -> None:
    """作业图片是本地路径——图片一旦上云，文本层脱敏就全失效了。"""
    sub = Submission(
        submission_id="sub1",
        assignment_id="a1",
        student_id="2023001",
        student_name="张三",
        submitted_at=NOW,
        image_uri="/var/lib/gongzhi/homework/sub1.jpg",
        ocr_text="第3题：设文法 G…",
    )
    assert sub.image_uri.startswith("/var/lib")
    assert not sub.image_uri.startswith("http")


# --------------------------------------------------------------------------
# 6. 学生评级（PRD 第 7 章）—— 三条法律义务落在类型上
# --------------------------------------------------------------------------


def _record_kwargs(rid: str, verified: bool = True) -> dict:
    return dict(
        record_id=rid,
        student_id="2023001",
        term=TERM,
        source=RecordSource.COUNSELOR if verified else RecordSource.SELF_REPORTED,
        verification=(
            VerificationStatus.VERIFIED if verified else VerificationStatus.UNVERIFIED
        ),
    )


def test_rating_is_explainable() -> None:
    """★ 义务一：可解释。breakdown 是必填，构造不出没有分解的评级。"""
    rating = compute_rating(
        student_id="2023001",
        term=TERM,
        computed_at=NOW,
        config=RatingConfig(),
        academic=[
            AcademicRecord(**_record_kwargs("a1"), course_id="CS301", score_100=90.0)
        ],
        positions=[
            PositionRecord(**_record_kwargs("p1"), title="学生会主席", level=PositionLevel.PRESIDIUM)
        ],
        activities=[
            ActivityRecord(**_record_kwargs(f"act{i}"), activity_name=f"活动{i}")
            for i in range(3)
        ],
        awards=[
            AwardRecord(**_record_kwargs("aw1"), award_name="省级竞赛一等奖", level=AwardLevel.PROVINCIAL)
        ],
    )
    # 90*0.5 + 100*0.2 + 45*0.15 + 80*0.15 = 45 + 20 + 6.75 + 12 = 83.75
    assert rating.total == pytest.approx(83.75, abs=0.01)
    assert rating.grade is RatingGrade.A

    # 每个维度都能追溯到具体 record_id
    assert len(rating.breakdown) == 4
    academic_dim = next(d for d in rating.breakdown if d.dimension == "学科成绩")
    assert academic_dim.included_records == ["a1"]

    # 人可读的分解说明（学生申诉时直接展示这个）
    text = rating.explain()
    assert "A" in text and "学科成绩" in text


def test_rating_breakdown_is_mandatory() -> None:
    """没有 breakdown 的评级在类型上就构造不出来。"""
    with pytest.raises(Exception):
        CompositeRating(  # type: ignore[call-arg]
            student_id="2023001",
            term=TERM,
            computed_at=NOW,
            config_version="x",
            total=85.0,
            grade=RatingGrade.A,
            verified_only=False,
        )


def test_rating_is_verifiable_by_exclusion() -> None:
    """★ 义务二：可核验。未核验记录在 verified_only 模式下被排除。

    PRD 6.6 的数据来源是"学生自评"，而结果用于评优——激励虚报。
    所以"只用已核验记录"必须是一个能打开的开关。
    """
    records = [
        PositionRecord(**_record_kwargs("p1", verified=True), title="部长", level=PositionLevel.MINISTER),
        PositionRecord(**_record_kwargs("p2", verified=False), title="主席", level=PositionLevel.PRESIDIUM),
    ]
    # 默认：全部计入（但标记）
    loose = compute_rating(
        student_id="2023001", term=TERM, computed_at=NOW,
        config=RatingConfig(verified_only=False), positions=records,
    )
    pos = next(d for d in loose.breakdown if d.dimension == "学生职务")
    assert pos.raw_score == 100.0          # 未核验的"主席"也算进去了
    assert set(pos.included_records) == {"p1", "p2"}

    # 严格：只算已核验
    strict = compute_rating(
        student_id="2023001", term=TERM, computed_at=NOW,
        config=RatingConfig(verified_only=True), positions=records,
    )
    pos = next(d for d in strict.breakdown if d.dimension == "学生职务")
    assert pos.raw_score == 80.0           # 只剩已核验的"部长"
    assert pos.included_records == ["p1"]
    assert pos.excluded_records == ["p2"]


def test_rating_is_appealable() -> None:
    """★ 义务三：可申诉。申诉期间结果冻结，不应对外使用。"""
    appeal = RatingAppeal(
        appeal_id="ap1",
        student_id="2023001",
        # ★ `term` 是必填的：评级按学期算，不知道学期就说不清冻结的是
        #   哪一份结果。这条原来是漏的，2026-10-07 补上——
        #   所以这个构造函数也必须补。
        term=TERM,
        rating_config_version="prd-v1.0-default",
        filed_at=NOW,
        reason="活动记录漏计 2 次",
        disputed_dimensions=["校园活动"],
    )
    assert appeal.state is AppealState.OPEN
    assert appeal.freezes() is True

    rating = compute_rating(
        student_id="2023001", term=TERM, computed_at=NOW,
        config=RatingConfig(),
    )
    frozen = rating.model_copy(update={"disputed": True, "appeal_id": "ap1"})
    assert "申诉" in frozen.explain()


def test_rejected_records_never_counted() -> None:
    """被驳回的记录，任何模式下都不计入。"""
    bad = ActivityRecord(
        record_id="act-x",
        student_id="2023001",
        term=TERM,
        source=RecordSource.SELF_REPORTED,
        verification=VerificationStatus.REJECTED,
        activity_name="虚报的活动",
    )
    rating = compute_rating(
        student_id="2023001", term=TERM, computed_at=NOW,
        config=RatingConfig(verified_only=False), activities=[bad],
    )
    act = next(d for d in rating.breakdown if d.dimension == "校园活动")
    assert act.raw_score == 0.0
    assert act.excluded_records == ["act-x"]


# --------------------------------------------------------------------------
# 7. 评分配置：职务与活动是独立维度
# --------------------------------------------------------------------------


def test_position_and_activity_are_independent_dimensions() -> None:
    """★ 回归测试：职务与活动是两个独立维度，权重不同，不会互相等同。

    这条测试钉住一个**曾经犯过的错误判断**——曾以为
    「参加 7 次活动 == 学生会主席团」是 PRD 的设计矛盾，并写进了文档。

    实际不成立。两者权重不同（职务 20%、活动 15%），各自只在自己的维度内
    计分。两个维度的原始分都封顶在 100，只是因为都归一化到了 0–100 区间，
    这是加权求和模型的标准做法，**不是矛盾**。

    错误来源：把两个不同权重维度的原始分（都是 100）当成了对总分的贡献。
    """
    config = RatingConfig()
    base = dict(
        student_id="2023001", term=TERM, computed_at=NOW, config=config,
        academic=[
            AcademicRecord(**_record_kwargs("a1"), course_id="CS301", score_100=80.0)
        ],
    )

    # A：学生会主席，不参加活动
    a = compute_rating(
        **base,
        positions=[
            PositionRecord(
                **_record_kwargs("p1"), title="学生会主席", level=PositionLevel.PRESIDIUM
            )
        ],
    )
    # B：无职务，参加 7 次活动（活动维度已封顶）
    b = compute_rating(
        **base,
        activities=[
            ActivityRecord(**_record_kwargs(f"act{i}"), activity_name=f"活动{i}")
            for i in range(7)
        ],
    )

    # 80×0.5 + 100×0.2 = 60
    assert a.total == pytest.approx(60.0)
    # 80×0.5 + 100×0.15 = 55
    assert b.total == pytest.approx(55.0)
    # 职务权重更高，所以主席得分更高——这正是 PRD 权重设计的意图
    assert a.total != b.total
    assert a.total > b.total

    # 两个维度的原始分确实都是 100，但这不意味着它们可以互相比较
    a_pos = next(d for d in a.breakdown if d.dimension == "学生职务")
    b_act = next(d for d in b.breakdown if d.dimension == "校园活动")
    assert a_pos.raw_score == b_act.raw_score == 100.0
    assert a_pos.contribution == pytest.approx(20.0)   # 100 × 20%
    assert b_act.contribution == pytest.approx(15.0)   # 100 × 15%


def test_calibration_notes_state_facts_without_judging() -> None:
    """`calibration_notes()` 只陈述事实，不下"这是错的"的判断。

    赋分与权重是价值判断，算法裁定不了。它该做的是把
    "这套配置实际会产生什么效果"讲清楚，让人自己核对。
    """
    notes = RatingConfig().calibration_notes()
    assert notes
    joined = " ".join(notes)

    # 应陈述事实：封顶门槛、各维度对总分的绝对贡献
    assert "封顶" in joined
    assert "20" in joined and "15" in joined

    # 不应包含那条错误判断的措辞
    assert "等同于" not in joined
    assert "矛盾" not in joined


def test_weights_must_sum_to_one() -> None:
    with pytest.raises(Exception):
        RatingWeights(academic=0.5, position=0.5, activity=0.5, award=0.5)


def test_grade_mapping_matches_prd() -> None:
    """PRD 7.3 的等级映射。"""
    assert grade_for(90) is RatingGrade.A_PLUS
    assert grade_for(89.99) is RatingGrade.A
    assert grade_for(80) is RatingGrade.A
    assert grade_for(70) is RatingGrade.B
    assert grade_for(60) is RatingGrade.C
    assert grade_for(59.99) is RatingGrade.D


# --------------------------------------------------------------------------
# 8. 模块标识与归档边界
# --------------------------------------------------------------------------


def test_module_registry_matches_prd() -> None:
    """与 PRD §4 能力层的五个模块一一对应。"""
    assert {m.value for m in ModuleId} == {
        "lesson", "classroom", "authoring", "grading", "analytics"
    }


def test_legacy_behavior_is_not_exported() -> None:
    """旧的行为分析设计已归档，不应从 contracts 包导出。

    保留而不删除（本目录不在 git 下），但新代码不该够得着它——
    要用必须显式 import 归档模块，这个动作本身就是提醒。
    """
    import contracts

    for name in ("Actor", "FlandersMatrix", "EventKind", "ClassroomSessionReport"):
        assert not hasattr(contracts, name), (
            f"{name} 属于已停用的行为分析设计，不应从 contracts 导出；"
            "见 contracts/_legacy_behavior.py"
        )
