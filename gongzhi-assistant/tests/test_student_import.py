"""导入管线：`edge/rating.py` 的 `RatingStudio`。

跑法：
    .venv/Scripts/python.exe -m pytest tests/test_student_import.py -q

这个文件盯的是**一条纪律**：在老师点「确认本批」之前，
`student_records` 里一个字节都不许有。理由不是洁癖——
`RatingConfig.verified_only` 默认是 **False**，所以未复核的行一旦先落进真相表，
它们**在默认配置下就会被计入评级**。老师导完一个班、还没复核就去开评级总览，
看到的就是一个含未复核数据的分数，而那些行会一直待在那里。

本层（`edge/rating.py`）**不用模型栈**：只有标准库 + sqlite。
所以这里的测试在开发机上就能跑完，包括那份现造的最小 xlsx。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from contracts.common import Term
from contracts.student import (
    AppealState,
    ImportKind,
    ImportMappingError,
    ImportRowError,
    ImportUnresolved,
    MatchState,
    RatingAppeal,
    RatingConfig,
    RatingDisputed,
    RecordSource,
    Resolution,
    RowDecision,
    StudentHasRecords,
    StudentProfile,
    VerificationStatus,
)
from edge.rating import RatingStudio, StudentIndex, guess_mapping

_TERM = Term(year=2026, half=1)

_XLSX_ROWS = [("2023001", "张三", "88"), ("2023002", "李四", "70")]


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture()
def studio(tmp_path) -> RatingStudio:
    s = RatingStudio(data_dir=tmp_path)
    s.upsert_student(StudentProfile(student_id="2023001", name="张三",
                                    class_name="计科2301"))
    return s


def _csv(studio: RatingStudio, text: str, filename: str = "成绩.csv") -> str:
    """把文件写进暂存路径，返回 `import_id`。同 `allocate_import` 的用法。"""
    import_id, path = studio.allocate_import(filename)
    path.write_bytes(text.encode("utf-8"))
    return import_id


def _stage_scores(studio: RatingStudio, text: str, **over) -> str:
    import_id = _csv(studio, text)
    studio.stage_import(
        import_id, filename="成绩.csv", kind=ImportKind.SCORES,
        course_id=over.pop("course_id", "C-1"), term=over.pop("term", _TERM),
        created_by=over.pop("created_by", "王老师"), **over,
    )
    return import_id


def _state_of(studio: RatingStudio, import_id: str) -> dict[int, str]:
    return {r.row_number: r.match_state.value for r in studio.import_rows(import_id)}


def _resolve_all(studio: RatingStudio, import_id: str, resolution: Resolution) -> None:
    studio.resolve_rows(import_id, [
        RowDecision(row_id=r.row_id, resolution=resolution)
        for r in studio.import_rows(import_id)
        if r.resolution is Resolution.PENDING
    ])


def _records(studio: RatingStudio, student_id: str) -> list:
    return [r for _, r in studio.records_for(student_id, term=_TERM)]


# --------------------------------------------------------------------------
# 列识别
# --------------------------------------------------------------------------


def test_the_usual_headers_are_recognised() -> None:
    assert guess_mapping(ImportKind.SCORES, ["学号", "姓名", "成绩"]) == {
        "student_id": "学号", "name": "姓名", "score": "成绩",
    }
    # 教务处导出来的常见变体
    assert guess_mapping(ImportKind.ROSTER, ["学籍号", "学生姓名"]) == {
        "student_id": "学籍号", "name": "学生姓名",
    }
    assert guess_mapping(ImportKind.SCORES, ["Student ID", "Name", "Score"]) == {
        "student_id": "Student ID", "name": "Name", "score": "Score",
    }


def test_a_missing_column_rejects_the_whole_file_with_a_named_error(
    studio: RatingStudio,
) -> None:
    """★★ 少一列 → **整批拒绝**，而不是「那一列当空」。

    当空的症状是：文件看起来完全正常、没有一行报错，而导进去的每一行
    都缺同一个字段。老师要等看到评级全是 0 才会发现。

    ★ 消息里**只有列名**，没有单元格内容——表头不是个人信息，
    这一行下面的东西才是。
    """
    import_id = _csv(studio, "学号,出生日期\n2023001,2004-01-01\n")
    with pytest.raises(ImportMappingError) as caught:
        studio.stage_import(
            import_id, filename="成绩.csv", kind=ImportKind.SCORES,
            course_id="C-1", term=_TERM,
        )
    assert caught.value.missing == ["姓名", "成绩"]
    assert "2004-01-01" not in str(caught.value)


# --------------------------------------------------------------------------
# 三种结局
# --------------------------------------------------------------------------


def test_the_three_outcomes_are_told_apart(studio: RatingStudio) -> None:
    """★★ 双中 / 学号中姓名不符 / 名册外，各自落进对应的结局。"""
    studio.upsert_student(StudentProfile(student_id="2023002", name="李四"))
    import_id = _stage_scores(
        studio,
        "学号,姓名,成绩\n"
        "2023001,张三,88\n"          # 双中
        "2023002,李泗,70\n"          # 学号中、姓名不符
        "2023999,王五,60\n",         # 名册外
    )
    assert _state_of(studio, import_id) == {
        2: "matched", 3: "name_mismatch", 4: "unmatched",
    }


def test_a_matched_row_is_already_settled(studio: RatingStudio) -> None:
    """★ 双中的行**直接算处置完毕**。

    学号命中 + 姓名一致没有歧义。让老师为几百行里已经没问题的那些
    挨个点「接受」，实际结果是所有人都去点「全部接受」——
    那才是真正的静默接受。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    row = studio.import_rows(import_id)[0]
    assert row.match_state is MatchState.MATCHED
    assert row.resolution is Resolution.ACCEPT
    assert studio.import_counts(import_id).pending == 0


def test_an_unmatched_row_only_gets_a_suggestion(studio: RatingStudio) -> None:
    """★ 姓名唯一命中只是**建议**，绝不自动采纳。

    同名同姓在一个学院里是常事，自动采纳会把整份成绩记到另一个人头上。
    """
    studio.upsert_student(StudentProfile(student_id="2023002", name="王五"))
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999,王五,60\n")
    row = studio.import_rows(import_id)[0]
    assert row.match_state is MatchState.UNMATCHED
    assert row.suggested_student_id == "2023002"
    assert row.matched_student_id is None
    assert row.resolution is Resolution.PENDING


def test_duplicate_names_do_not_produce_a_suggestion(studio: RatingStudio) -> None:
    studio.upsert_student(StudentProfile(student_id="2023002", name="王五"))
    studio.upsert_student(StudentProfile(student_id="2023003", name="王五"))
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999,王五,60\n")
    row = studio.import_rows(import_id)[0]
    assert row.suggested_student_id is None
    assert "2 个同名" in (row.message or "")


def test_a_second_import_of_the_same_course_is_a_duplicate(studio: RatingStudio) -> None:
    """★ 同一学期同一门课已经有成绩 → `duplicate`，老师选覆盖或跳过。

    不判重复的话，重导一次就多一条成绩，**把均分拉偏**，而两条记录
    看上去都完全正常。
    """
    first = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(first, confirmed_by="王老师")

    second = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,92\n")
    row = studio.import_rows(second)[0]
    assert row.match_state is MatchState.DUPLICATE
    assert row.resolution is Resolution.PENDING


def test_a_different_course_is_not_a_duplicate(studio: RatingStudio) -> None:
    """★ 反面也要钉：只有 (学号, 学期, **课程**) 三键相同才算重复。
    两门课各有一条成绩是正常的，不该被拦下来。"""
    first = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(first, confirmed_by="王老师")

    second = _stage_scores(
        studio, "学号,姓名,成绩\n2023001,张三,75\n", course_id="C-2"
    )
    assert studio.import_rows(second)[0].match_state is MatchState.MATCHED


def test_accepting_a_duplicate_really_overwrites_the_old_score(
    studio: RatingStudio,
) -> None:
    """★★ 「覆盖」必须**真的覆盖**——不是"再插一条"。

    界面上给老师的两个选择是「覆盖」与「跳过」，那句话由 `_parse_rows`
    写在 `message` 里。只插不删的话，同一个学生同一门课会留下**两条成绩**，
    学科均分被悄悄拉偏，而两条记录看上去都完全正常、哪儿都不报错。

    ★ 这条是 2026-10-07 前端接线时发现的：`duplicate` 判得没错，但
    `confirm_import` 只做 `INSERT`，把"覆盖"那句话变成了假的。
    """
    first = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(first, confirmed_by="王老师")

    second = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,92\n")
    _resolve_all(studio, second, Resolution.ACCEPT)
    studio.confirm_import(second, confirmed_by="王老师")

    scores = [r.score_100 for r in _records(studio, "2023001")]
    assert scores == [92.0], f"旧成绩没被覆盖，同一门课成了两条：{scores}"


def test_skipping_a_duplicate_keeps_the_old_score(studio: RatingStudio) -> None:
    """★ 上面那条的反向守卫：选「跳过」时旧成绩**原封不动**。

    少了这一条，「覆盖」那半边的修法可以退化成"见到重复行就删旧的"，
    而那会把老师明确选择保留的成绩删掉——比不覆盖更糟。
    """
    first = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(first, confirmed_by="王老师")

    second = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,92\n")
    _resolve_all(studio, second, Resolution.IGNORE)
    studio.confirm_import(second, confirmed_by="王老师")

    scores = [r.score_100 for r in _records(studio, "2023001")]
    assert scores == [88.0], f"选「跳过」却动了旧成绩：{scores}"


def test_the_normalization_trace_is_visible_to_the_teacher(
    studio: RatingStudio,
) -> None:
    """★ raw 与 norm 都留着，`normalized` 标出我们改过值。

    不留痕的话，老师看见「２０２３００１」被匹配上时，分不清是**我们动了手**
    还是**文件里本来就那样**。
    """
    import_id = _stage_scores(
        studio,
        "学号,姓名,成绩\n"
        "２０２３００１ ,张 三,88\n",   # 全角数字 + 空格 + 姓名里带空格
    )
    row = studio.import_rows(import_id)[0]
    assert row.raw_student_id.strip() != row.norm_student_id
    assert row.norm_student_id == "2023001"
    assert row.raw_name == "张 三"
    assert row.norm_name == "张三"
    assert row.normalized is True
    assert row.match_state is MatchState.MATCHED, "归一化之后才匹配得上"


# --------------------------------------------------------------------------
# ★★ 确认之前，一个字节都不写
# --------------------------------------------------------------------------


def test_nothing_reaches_the_truth_table_before_a_confirm(studio: RatingStudio) -> None:
    """★★★ 「绝不静默接受」的执行点。

    双中的那条也**没有**落库——它只是把处置置成了「接受」。
    真正的写点是 `confirm_import`，而它要求 `pending == 0`。
    """
    import_id = _stage_scores(
        studio,
        "学号,姓名,成绩\n2023001,张三,88\n2023999,王五,60\n",
    )
    assert studio.import_counts(import_id).pending == 1
    assert _records(studio, "2023001") == [], "确认之前真相表必须是空的"

    with pytest.raises(ImportUnresolved) as caught:
        studio.confirm_import(import_id)
    assert caught.value.counts.pending == 1
    assert _records(studio, "2023001") == [], "被 409 挡下之后仍然一个字节都没写"


def test_confirming_names_every_row_it_wrote(studio: RatingStudio) -> None:
    """★★ 「老师导完一个班，评级还是 0」的修复点。

    `verification` 默认是 UNVERIFIED，而 `verified_only` 打开时未核验记录
    不计分。老师点「确认本批」**就是**教师确认最终成绩，所以整批一次置成
    VERIFIED，并把**点确认的那个人**记在 `verified_by` 上。

    可观测性用 `counted(verified_only=True)` 验：确认前数不到（记录不存在），
    确认后数得到。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(import_id, confirmed_by="王老师")

    record = _records(studio, "2023001")[0]
    assert record.verification is VerificationStatus.VERIFIED
    assert record.verified_by == "王老师"
    assert record.counted(verified_only=True) is True
    assert record.final_grade_ref == f"import:{import_id}:2"
    assert record.source is RecordSource.TEACHER


def test_unresolved_rows_never_reach_the_truth_table(studio: RatingStudio) -> None:
    """★★ `name_mismatch` 的行**绝不在 `student_records` 里**。

    这才是「静默接受」真正会发生的地方：`verified_only` 默认是 **False**，
    一条未解析的同名行一旦落库，就会在**默认配置下**被计入评级。
    所以它只能待在 `import_rows` 里等老师裁决。
    """
    studio.upsert_student(StudentProfile(student_id="2023002", name="李四"))
    import_id = _stage_scores(
        studio, "学号,姓名,成绩\n2023002,李泗,70\n"
    )
    _resolve_all(studio, import_id, Resolution.IGNORE)
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert _records(studio, "2023002") == []


def test_a_verifying_config_does_not_change_the_pre_confirm_answer(
    studio: RatingStudio,
) -> None:
    """★★ 两层包装在**两种配置下**必须给同一个答案。

    默认（`verified_only=False`）才是真正危险的那种：它会把未核验的行
    算进去。所以「确认前是 0 条」这件事必须在**默认配置**下也成立。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    for verified_only in (False, True):
        studio.save_config(RatingConfig(verified_only=verified_only))
        rating = studio.compute_one("2023001", _TERM)
        assert rating.counted_count == 0
        assert rating.rating is None, "确认前不该算出任何数字"
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.compute_one("2023001", _TERM).counted_count == 1


def test_confirm_is_not_repeatable_into_two_records(studio: RatingStudio) -> None:
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(import_id, confirmed_by="王老师")
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.compute_one("2023001", _TERM).record_count == 1


def test_a_confirmed_batch_cannot_be_discarded(studio: RatingStudio) -> None:
    """已确认的批次不许丢：记录已经落成，删掉批次只会让那批记录变成
    无主的——`final_grade_ref` 会指向一个不存在的批次。"""
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(import_id, confirmed_by="王老师")
    with pytest.raises(KeyError):
        studio.discard_import(import_id)
    assert studio.get_import(import_id) is not None


def test_discarding_takes_the_original_file_with_it(studio: RatingStudio) -> None:
    """★★ 原件必须跟着走。

    它是一份**没被确认的**、带姓名和学号的表格，躺在 `data/imports/` 里
    没有任何用处，却是一份货真价实的个人敏感数据。
    「批次在界面上删掉了、原件还留在盘上」正是那种「以为删干净了」的状态。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    stored = list(studio.store.imports_dir.glob(f"{import_id}.*"))
    assert stored, "原件应该已经落盘了"
    assert b"\xe5\xbc\xa0\xe4\xb8\x89" in stored[0].read_bytes(), "落盘的是原件"

    studio.discard_import(import_id)
    assert list(studio.store.imports_dir.glob(f"{import_id}.*")) == []


# --------------------------------------------------------------------------
# 逐行处置
# --------------------------------------------------------------------------


def test_accepting_a_name_mismatch_uses_the_roster_name(studio: RatingStudio) -> None:
    """老师处置成「以学号为准」时才落库——而且落的是**名册上那个人**。"""
    studio.upsert_student(StudentProfile(student_id="2023002", name="李四"))
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023002,李泗,70\n")
    _resolve_all(studio, import_id, Resolution.ACCEPT)

    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023002").name == "李四", "名册没被文件里的错字覆盖"
    assert _records(studio, "2023002")[0].student_id == "2023002"


def test_creating_an_unmatched_row_writes_the_normalized_id(
    studio: RatingStudio,
) -> None:
    """★ 落的是**归一化之后**的学号。

    存原始形态（比如 `2023999.0`）的话，下一次同一个学号会再次判「名册外」，
    老师得永远手工点下去。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999.0,王五,60\n")
    row = studio.import_rows(import_id)[0]
    assert row.norm_student_id == "2023999"
    _resolve_all(studio, import_id, Resolution.CREATE)

    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023999").name == "王五"
    assert _records(studio, "2023999")[0].score_100 == 60.0


def test_remapping_points_the_row_at_another_student(studio: RatingStudio) -> None:
    """学号打错了 → 老师手工指定改挂到谁名下。"""
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999,张三,60\n")
    row = studio.import_rows(import_id)[0]
    studio.resolve_rows(import_id, [
        RowDecision(row_id=row.row_id, resolution=Resolution.REMAP,
                    student_id="2023001")
    ])
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert [r.record_id for r in _records(studio, "2023001")]
    assert studio.get_student("2023999") is None, "不该顺手建一个新学生"


def test_a_remap_without_a_target_is_refused(studio: RatingStudio) -> None:
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999,王五,60\n")
    row = studio.import_rows(import_id)[0]
    with pytest.raises(ImportRowError) as caught:
        studio.resolve_rows(import_id, [
            RowDecision(row_id=row.row_id, resolution=Resolution.REMAP)
        ])
    assert caught.value.row_number == 2


def test_ignoring_a_row_produces_nothing(studio: RatingStudio) -> None:
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023999,王五,60\n")
    _resolve_all(studio, import_id, Resolution.IGNORE)
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023999") is None
    assert _records(studio, "2023001") == []


@pytest.mark.parametrize(
    "cell", ["", " ", "　"],
    ids=["trailing-comma", "spaces", "ideographic-space"],
)
def test_an_empty_score_never_becomes_zero(studio: RatingStudio, cell: str) -> None:
    """★★★ 空格子 → `None`，**绝不 → `0.0`**。

    `0.0` 是「考了零分」，它会实实在在把这个学生的均分拉下来——
    而老师在表里只是留了个空。

    ★ 三种空法都要覆盖：逗号后面什么都没有（`csv` 给出空串）、
    敲了几个空格、以及**全角空格**（中文输入法下最容易出现的那个）。
    少覆盖一种，`_parse_score` 里两道空值判断就有一道没人盯着。
    """
    import_id = _stage_scores(studio, f"学号,姓名,成绩\n2023001,张三,{cell}\n")
    row = studio.import_rows(import_id)[0]
    assert row.score is None
    assert row.resolution is Resolution.PENDING, "空成绩必须停在待处置"
    assert "空的" in (row.message or "")

    with pytest.raises(ImportRowError) as caught:
        _resolve_all(studio, import_id, Resolution.ACCEPT)
    assert caught.value.row_number == 2
    assert caught.value.column == "成绩"

    _resolve_all(studio, import_id, Resolution.IGNORE)
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.compute_one("2023001", _TERM).rating is None


def test_a_non_numeric_score_names_the_cell(studio: RatingStudio) -> None:
    """★ 整批拒绝 + **指名道姓**。

    「这一行跳过」的症状是导进去少了几个人而没人报错；
    而老师手里有一份具体的行号，改起来只要几秒。

    ★ 消息里**没有格子内容**——那一格很可能是学号或姓名。
    """
    import_id = _csv(studio, "学号,姓名,成绩\n2023001,张三,优秀\n")
    with pytest.raises(ImportRowError) as caught:
        studio.stage_import(
            import_id, filename="成绩.csv", kind=ImportKind.SCORES,
            course_id="C-1", term=_TERM,
        )
    assert caught.value.row_number == 2
    assert caught.value.column == "成绩"
    assert "优秀" not in str(caught.value)


def test_an_out_of_range_score_is_refused(studio: RatingStudio) -> None:
    """150 分显然不是百分制。放进去会被 `AcademicRecord` 的 `le=100` 拦住，
    而那时读回路径只会把它算成「一行坏数据」——在这里拦住更说得清。"""
    import_id = _csv(studio, "学号,姓名,成绩\n2023001,张三,150\n")
    with pytest.raises(ImportRowError) as caught:
        studio.stage_import(
            import_id, filename="成绩.csv", kind=ImportKind.SCORES,
            course_id="C-1", term=_TERM,
        )
    assert "0–100" in caught.value.why


# --------------------------------------------------------------------------
# 名册导入
# --------------------------------------------------------------------------


def test_a_roster_batch_creates_students_and_no_records(studio: RatingStudio) -> None:
    import_id, path = studio.allocate_import("名册.csv")
    path.write_bytes("学号,姓名\n2023001,张三\n2023002,李四\n".encode("utf-8"))
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)

    row = studio.import_rows(import_id)[1]
    assert row.score is None
    _resolve_all(studio, import_id, Resolution.CREATE)
    studio.confirm_import(import_id, confirmed_by="王老师")

    assert studio.get_student("2023002").name == "李四"
    assert _records(studio, "2023002") == [], "名册批次不产生记录"


def test_a_roster_row_is_not_gated_on_a_score(studio: RatingStudio) -> None:
    """★ 名册批次的行本来就没有成绩，别拿成绩去卡它。"""
    import_id, path = studio.allocate_import("名册.csv")
    path.write_bytes("学号,姓名\n2023999,王五\n".encode("utf-8"))
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)
    _resolve_all(studio, import_id, Resolution.CREATE)      # 不该抛
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023999") is not None


def test_a_roster_batch_binds_the_class_column(studio: RatingStudio) -> None:
    """★ 名册里的「班级」列要**真的绑上**，不是读完就丢。

    导入之前这条路根本不存在：`_HEADER_HINTS` 里没有班级、名册行确认时
    直接 `continue`、建学生的 INSERT 只有 `(student_id, name)` 两列。
    结果是文件里白纸黑字写着的班级，导进去之后几十号人**全是空的**，
    只能到「学生与记录」里一个一个手填（而且那个表单还要求重打姓名）。
    """
    import_id = _csv(studio, "学号,姓名,班级\n2023002,李四,计科2302\n", "名册.csv")
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)

    assert studio.import_rows(import_id)[0].class_name == "计科2302"

    _resolve_all(studio, import_id, Resolution.CREATE)
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023002").class_name == "计科2302"


def test_reimporting_a_roster_overwrites_the_existing_class(
    studio: RatingStudio,
) -> None:
    """★★ **覆盖**语义（2026-10-08 定）：名册是权威。

    学生转班、重新分班之后，重导一次名册就对齐了，不用一个人一个人手填。
    这是它与下面两条「不覆盖」的分界——**文件里写了什么就以什么为准**，
    没写才不动。

    ★ 双中的行（学号对、姓名也对）是**自动接受**的，老师根本不用逐行点，
      所以「重导名册改班级」对几十号人来说就是一次确认的事。
    """
    # 夹具里 2023001 张三 已经是「计科2301」
    import_id = _csv(studio, "学号,姓名,班级\n2023001,张三,计科2302\n", "名册.csv")
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)

    assert _state_of(studio, import_id)[2] == "matched"
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023001").class_name == "计科2302"


def test_a_roster_without_a_class_column_leaves_the_class_alone(
    studio: RatingStudio,
) -> None:
    """★ 「没有这一列」**不等于**「把班级改成空」。

    只填学号姓名的名册很常见。它要是顺手把班级一起抹了，症状是
    **哪儿都不报错**，而几百个人的班级一次全没了，只能靠人翻着名册发现。
    """
    import_id = _csv(studio, "学号,姓名\n2023001,张三\n", "名册.csv")
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)

    assert studio.import_rows(import_id)[0].class_name is None
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023001").class_name == "计科2301"


def test_an_empty_class_cell_leaves_the_class_alone(studio: RatingStudio) -> None:
    """有「班级」这一列、但这一格空着 —— 和「没有这一列」是同一个意思：`None`。

    `""` 与 `None` 在这里必须分开：前者是「把他改成没班级」，
    后者是「这份名册没写他」。CSV 里 `2023001,张三,` 的第三个格子是空串，
    `_cell` 会把它折成 `None`，`_parse_class` 再折一次。
    """
    import_id = _csv(studio, "学号,姓名,班级\n2023001,张三,\n", "名册.csv")
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)

    assert studio.import_rows(import_id)[0].class_name is None
    studio.confirm_import(import_id, confirmed_by="王老师")
    assert studio.get_student("2023001").class_name == "计科2301"


def test_a_too_long_class_name_names_the_row_and_not_the_value(
    studio: RatingStudio,
) -> None:
    """班级上限与手工录入那条路一致（`StudentBody.class_name` 是 64）。
    两条路写的是同一个字段，上限就不该有两个数。

    ★ 报错仍然**只带行号和列名**，不带格子里那串字——`ImportRowError`
      的规矩：它会经路由的 hint 一路回到浏览器、也会进 journalctl。
    """
    too_long = "计" * 65
    import_id = _csv(studio, f"学号,姓名,班级\n2023002,李四,{too_long}\n", "名册.csv")
    with pytest.raises(ImportRowError) as caught:
        studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)
    assert caught.value.row_number == 2
    assert caught.value.column == "班级"
    assert too_long not in str(caught.value)


def test_the_class_survives_the_import_row_roundtrip(studio: RatingStudio) -> None:
    """班级走的是 `payload` 那列 JSON 增量（和成绩**同一个机制**），
    没有新加数据库列——一个值两个地方存，改了 `payload` 忘了列就开始漂。

    ★ 这里**重新从库里读**，不是拿内存里那份：复核台面上显示出来的班级，
    和确认那一刻真正绑上去的班级，必须是同一个值。
    """
    import_id = _csv(studio, "学号,姓名,班级\n2023002,李四,计科2302\n", "名册.csv")
    studio.stage_import(import_id, filename="名册.csv", kind=ImportKind.ROSTER)
    assert studio.store.import_rows(import_id)[0].class_name == "计科2302"


def test_a_scores_row_carries_no_class(studio: RatingStudio) -> None:
    """成绩文件里没有班级这一列，成绩行也不该凭空长出一个班级。

    （成绩行建出来的新生因此是**无班级**的——他们的班级要靠随后的
      名册导入来绑，这正是「名册带班级」这件事存在的理由。）
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    assert studio.import_rows(import_id)[0].class_name is None


def test_a_scores_batch_without_a_term_is_refused(studio: RatingStudio) -> None:
    """没有学期就不知道算哪一学期——那会**静默算错一整个学期**。"""
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n",
                              term=None)
    with pytest.raises(ValueError, match="学期"):
        studio.confirm_import(import_id, confirmed_by="王老师")


# --------------------------------------------------------------------------
# 改列映射 & 重解析
# --------------------------------------------------------------------------


def test_reparsing_swaps_the_whole_batch(studio: RatingStudio) -> None:
    """老师手工指定列 → 用**留存的原件**重解析。

    原件必须留着就是为了这件事：不重读原件的话，「改映射」就得让老师
    重新上传一次文件。
    """
    # 表头猜不出来：三列都不是「学号/姓名/成绩」那几种说法
    import_id = _csv(studio, "甲,乙,丙\n2023001,张三,88\n", "随便.csv")
    with pytest.raises(ImportMappingError) as caught:
        studio.stage_import(import_id, filename="随便.csv",
                            kind=ImportKind.SCORES, course_id="C-1", term=_TERM)
    assert caught.value.missing == ["学号", "姓名", "成绩"]
    assert "甲" in str(caught.value), "要把读到的表头原样报出来"

    # 老师手工指定 —— 一张有**两个分数列**的表，他先挑错了那个
    import_id = _csv(
        studio,
        "学号,姓名,平时分,期末分\n2023001,张三,30,88\n",
        "成绩.csv",
    )
    batch = studio.stage_import(
        import_id, filename="成绩.csv", kind=ImportKind.SCORES,
        course_id="C-1", term=_TERM,
        column_map={"student_id": "学号", "name": "姓名", "score": "平时分"},
    )
    assert batch.total_rows == 1
    assert batch.column_map["score"] == "平时分"
    assert studio.import_rows(import_id)[0].score == 30.0
    assert studio.import_rows(import_id)[0].match_state is MatchState.MATCHED

    # 改映射 → 用**留存的原件**重解析，整批换掉
    batch = studio.reparse_import(
        import_id,
        column_map={"student_id": "学号", "name": "姓名", "score": "期末分"},
    )
    assert batch.detected_columns == ["学号", "姓名", "平时分", "期末分"]
    rows = studio.import_rows(import_id)
    assert len(rows) == 1, "整批换掉，不是在旧行上打补丁"
    assert rows[0].score == 88.0
    assert rows[0].row_number == 2


def test_reparsing_a_confirmed_batch_is_refused(studio: RatingStudio) -> None:
    """确认之后重解析会让已落成的记录与行对不上（`record_id` 回填的是
    旧行的 id）。更正走重导，或逐条补录。"""
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(import_id, confirmed_by="王老师")
    with pytest.raises(ValueError, match="已经确认"):
        studio.reparse_import(import_id, column_map={"student_id": "学号"})


# --------------------------------------------------------------------------
# xlsx 与编码
# --------------------------------------------------------------------------


def _write_xlsx(path: Path, rows: list[tuple[str | None, ...]],
                headers: tuple[str, ...], *, shared: bool = True) -> None:
    """现造一个最小 xlsx。**不用 openpyxl** —— 开发机上没装，也不该装。

    ★ 空格子**完全不出现在 XML 里**（Excel 就是这么写的），
    这正是 `edge/tabular.py` 那个「缺格子不能让整行左移」的坑。
    """
    strings: list[str] = []
    for row in rows:
        for cell in row:
            if cell is not None and cell not in strings:
                strings.append(cell)
    for header in headers:
        if header not in strings:
            strings.append(header)

    def col(index: int) -> str:
        return chr(ord("A") + index)

    def sheet_cell(row_number: int, index: int, value: str) -> str:
        ref = f"{col(index)}{row_number}"
        if shared:
            return f'<c r="{ref}" t="s"><v>{strings.index(value)}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'

    header_cells = "".join(
        sheet_cell(1, i, h) for i, h in enumerate(headers)
    )
    body = []
    for r, row in enumerate(rows, start=2):
        # ★ `None` 的格子**完全不出现**——Excel 就是这么写的。
        cells = "".join(
            sheet_cell(r, i, value)
            for i, value in enumerate(row) if value is not None
        )
        body.append(f'<row r="{r}">{cells}</row>')

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats'
            '.org/package/2006/relationships"><Relationship Id="rId1" Type="http://'
            'schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"'
            ' Target="worksheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" count="%d" uniqueCount="%d">%s</sst>'
            % (len(strings), len(strings),
               "".join(f"<si><t>{s}</t></si>" for s in strings)),
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main"><sheetData>'
            f'<row r="1">{header_cells}</row>' + "".join(body) +
            "</sheetData></worksheet>",
        )


def test_an_xlsx_with_a_missing_cell_does_not_shift_the_columns(
    studio: RatingStudio,
) -> None:
    """★★★ 这条是**整个导入链条上最险的一处**。

    Excel 写出来的 `<row>` 里**只有非空的格子**。中间少一个，整行就会左移
    —— 「88」会落到「姓名」列上，**成绩算到相邻那一列的人头上**，
    而且整行看上去完全正常，谁也不会发现。

    `edge/tabular.py` 按每个格子自己的 `r="C5"` 定位，这一层只是把它用对。
    """
    import_id, path = studio.allocate_import("成绩.xlsx")
    _write_xlsx(path, [("2023001", None, "88")], ("学号", "姓名", "成绩"))
    studio.stage_import(import_id, filename="成绩.xlsx",
                        kind=ImportKind.SCORES, course_id="C-1", term=_TERM)

    row = studio.import_rows(import_id)[0]
    assert row.raw_student_id == "2023001"
    assert row.raw_name is None            # ★ 空格子仍是空格子
    assert row.score == 88.0               # ★ 它没有跑到姓名列上去
    assert row.match_state is MatchState.NAME_MISMATCH


def test_a_numeric_student_id_stays_a_string(studio: RatingStudio) -> None:
    """★ xlsx 里学号常常是**数字单元格**，读出来是 2023001 而不是
    「2023001.0」——归一化那一层兜底，但源头上就不该变成 float。"""
    import_id, path = studio.allocate_import("成绩.xlsx")
    _write_xlsx(path, [("2023001", "张三", "88")], ("学号", "姓名", "成绩"),
                shared=False)
    studio.stage_import(import_id, filename="成绩.xlsx",
                        kind=ImportKind.SCORES, course_id="C-1", term=_TERM)
    row = studio.import_rows(import_id)[0]
    assert row.norm_student_id == "2023001"
    assert row.match_state is MatchState.MATCHED


def test_a_gb18030_csv_is_read(studio: RatingStudio) -> None:
    """教务处导出的 CSV 在中文 Windows 上常常是 GBK。"""
    import_id, path = studio.allocate_import("成绩.csv")
    path.write_bytes("学号,姓名,成绩\n2023001,张三,88\n".encode("gb18030"))
    studio.stage_import(import_id, filename="成绩.csv",
                        kind=ImportKind.SCORES, course_id="C-1", term=_TERM)
    assert studio.import_rows(import_id)[0].match_state is MatchState.MATCHED


def test_a_semicolon_csv_is_read(studio: RatingStudio) -> None:
    """★ 中文 Excel 在有些区域设置下「另存为 CSV」吐的是分号。"""
    import_id, path = studio.allocate_import("成绩.csv")
    path.write_bytes("学号;姓名;成绩\n2023001;张三;88\n".encode("utf-8-sig"))
    studio.stage_import(import_id, filename="成绩.csv",
                        kind=ImportKind.SCORES, course_id="C-1", term=_TERM)
    row = studio.import_rows(import_id)[0]
    assert row.match_state is MatchState.MATCHED
    assert row.norm_student_id == "2023001"


def test_an_old_xls_is_refused_with_a_hint(studio: RatingStudio) -> None:
    import_id, path = studio.allocate_import("成绩.xls")
    path.write_bytes(b"\xd0\xcf\x11\xe0old binary format")
    from edge.tabular import TabularError

    with pytest.raises(TabularError) as caught:
        studio.stage_import(import_id, filename="成绩.xls",
                            kind=ImportKind.SCORES, course_id="C-1", term=_TERM)
    assert "另存为" in str(caught.value)


# --------------------------------------------------------------------------
# 评级那一层：样本与冻结
# --------------------------------------------------------------------------


def test_a_student_without_records_is_not_a_zero(studio: RatingStudio) -> None:
    """★★★ `rating is None`，**不是 0 分**。

    `compute_rating` 对零记录的学生返回 `total=0.0, D 等` —— 那是个假数字：
    它把「没数据」说成「考了 0 分」，而 D 等是要影响评优的。
    """
    rating = studio.compute_one("2023001", _TERM)
    assert rating.rating is None
    assert rating.record_count == 0
    assert rating.reason and "暂无评级" in rating.reason
    assert studio.explain("2023001", _TERM) == [rating.reason]


def test_records_that_are_all_rejected_are_also_not_a_zero(
    studio: RatingStudio,
) -> None:
    """★★ 分母是**被计入的记录数**，不是记录数。

    「有 3 条记录，但一条都没被采用」同样是「无样本」。只看记录数就会在
    这里放行一个 0 分。**驳回**是默认配置下就会发生的那一种
    （`verified_only=False` 时未核验的记录仍然计入）。
    """
    for i in range(3):
        studio.add_record(studio.build_record(
            "academic", student_id="2023001", term=_TERM,
            source=RecordSource.TEACHER,
            verification=VerificationStatus.REJECTED,
            course_id=f"C-{i}", score_100=90.0,
        ))
    rating = studio.compute_one("2023001", _TERM)
    assert rating.record_count == 3
    assert rating.counted_count == 0
    assert rating.rating is None
    assert "全部被排除在外" in (rating.reason or "")


def test_unverified_records_under_a_verifying_config_are_also_no_sample(
    studio: RatingStudio,
) -> None:
    """★ 同一批记录、换一个配置：`verified_only=True` 时未核验的不计分，
    于是同样落进「无样本」——但**理由那句话不一样**，因为老师要做的
    下一步完全不同（一种是去补核验，一种是记录本身就没用）。"""
    for i in range(2):
        studio.add_record(studio.build_record(
            "academic", student_id="2023001", term=_TERM,
            source=RecordSource.TEACHER,
            verification=VerificationStatus.PENDING,
            course_id=f"C-{i}", score_100=90.0,
        ))
    studio.save_config(RatingConfig(verified_only=True))

    rating = studio.compute_one("2023001", _TERM)
    assert rating.record_count == 2
    assert rating.counted_count == 0
    assert rating.rating is None
    assert "只采用已核验记录" in (rating.reason or "")
    assert "核验" in (rating.reason or "")

    # 反面：默认配置下这两条是**算数**的（那正是「静默接受」的危险所在）
    studio.save_config(RatingConfig(verified_only=False))
    assert studio.compute_one("2023001", _TERM).counted_count == 2


def test_the_explanation_comes_from_the_server(studio: RatingStudio) -> None:
    """★ 分解文本由服务端产出，前端只负责显示。

    让前端拿 `raw_score` 和 `weight` 自己乘出贡献分，就有两个地方在算
    同一个数——而它们迟早会因为四舍五入或改字段而分叉，
    屏幕上显示的和库里存的不是一回事，且哪儿都不报错。
    """
    studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=88.0,
    ))
    lines = studio.explain("2023001", _TERM)
    assert any("学科成绩：88 × 权重 0.5 = 44.00 分" == line for line in lines)
    assert any(line.startswith("合计 44.00 分") for line in lines)
    # 标定提示也在里面——那是「请校方核对」那条要求的落地
    assert any("各维度对总分的最大贡献" in line for line in lines)


def test_an_appeal_freezes_the_result_via_the_read_path(studio: RatingStudio) -> None:
    """★★ 冻结是**算出来的**，不是存出来的。

    往记录或评级里写一个「冻结标志」的话，「申诉已裁决」与「冻结标志」
    就成了两份必须同步的状态，而它们一定会漂（裁决接口忘了清标志就够了）。
    """
    studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=88.0,
    ))
    assert studio.compute_one("2023001", _TERM).rating.disputed is False

    appeal = studio.file_appeal("2023001", _TERM, reason="成绩录错了",
                                filed_by="王老师")
    frozen = studio.compute_one("2023001", _TERM).rating
    assert frozen.disputed is True
    assert frozen.appeal_id == appeal.appeal_id
    assert any("申诉中" in line for line in studio.explain("2023001", _TERM))

    studio.resolve_appeal(appeal.appeal_id, state=AppealState.UPHELD,
                          resolved_by="王老师", resolution_note="维持")
    assert studio.compute_one("2023001", _TERM).rating.disputed is False


def test_the_snapshot_survives_a_record_change(studio: RatingStudio) -> None:
    """★★ 快照回答「学生提出异议的那一刻是多少」，重算回答「现在是多少」。

    申诉期间老师又核验了一条记录 → 重算就变了。快照是那个时刻的
    唯一凭据，**必须落库**，不能靠读时重算。
    """
    studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=60.0,
    ))
    appeal = studio.file_appeal("2023001", _TERM, reason="漏了一条")
    assert appeal.disputed_rating.total == 30.0

    studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-2", score_100=100.0,
    ))
    assert studio.compute_one("2023001", _TERM).rating.total == 40.0
    # ★ 快照还是当时那个数
    assert studio.get_appeal(appeal.appeal_id).disputed_rating.total == 30.0


def test_an_appeal_from_a_student_with_no_sample_keeps_a_null_snapshot(
    studio: RatingStudio,
) -> None:
    """★ 零样本时快照就是 `None`，不许塞一个 0 分的 `CompositeRating` 进去——
    那会把「当时还没数据」记成「当时是 0 分」，而申诉正是要拿这个数字对质。"""
    appeal = studio.file_appeal("2023001", _TERM, reason="我的活动没录上")
    assert appeal.disputed_rating is None
    assert appeal.state is AppealState.OPEN


def test_a_second_appeal_for_the_same_term_is_refused(studio: RatingStudio) -> None:
    """两条未裁决的申诉各自写着不同的快照——冻结的是哪一个就说不清了。"""
    studio.file_appeal("2023001", _TERM, reason="第一条")
    with pytest.raises(RatingDisputed):
        studio.file_appeal("2023001", _TERM, reason="第二条")


def test_deleting_a_record_is_blocked_while_an_appeal_is_open(
    studio: RatingStudio,
) -> None:
    """★ 申诉期间删记录，等于让裁决没有依据可查。"""
    record = studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=88.0,
    ))
    appeal = studio.file_appeal("2023001", _TERM, reason="成绩录错了")
    with pytest.raises(RatingDisputed) as caught:
        studio.delete_record(record.record_id)
    assert caught.value.appeal_id == appeal.appeal_id
    assert studio.compute_one("2023001", _TERM).record_count == 1

    studio.resolve_appeal(appeal.appeal_id, state=AppealState.ADJUSTED,
                          resolved_by="王老师", resolution_note="改")
    studio.delete_record(record.record_id)              # 裁决之后才行
    assert studio.compute_one("2023001", _TERM).record_count == 0


def test_resolving_an_unknown_appeal_is_a_404(studio: RatingStudio) -> None:
    with pytest.raises(KeyError):
        studio.resolve_appeal("从来没有过", state=AppealState.UPHELD)


def test_deleting_a_student_with_records_is_a_409(studio: RatingStudio) -> None:
    studio.add_record(studio.build_record(
        "academic", student_id="2023001", term=_TERM,
        source=RecordSource.TEACHER, verification=VerificationStatus.VERIFIED,
        course_id="C-1", score_100=88.0,
    ))
    with pytest.raises(StudentHasRecords) as caught:
        studio.delete_student("2023001")
    assert caught.value.count == 1
    assert "2023001" not in str(caught.value), "异常消息里不许出现学号"


def test_deleting_an_appealed_student_is_a_409(studio: RatingStudio) -> None:
    """申诉是**法律事件**，把学生删掉等于让它消失，「可回溯」当场作废。"""
    studio.file_appeal("2023001", _TERM, reason="我的活动没录上")
    with pytest.raises(StudentHasRecords):
        studio.delete_student("2023001")


# --------------------------------------------------------------------------
# 导入是同步的
# --------------------------------------------------------------------------


def test_importing_creates_no_background_job(studio: RatingStudio) -> None:
    """★ 对照仓里的判据（异步且耗时 / 必须扛重启 + 进度）：名册与成绩解析
    是纯本地、无云端、无模型、班级量级、亚秒完成——**两条判据都不成立**。

    所以整条链路是同步的，`rating` 没有后台 worker。这条测试就是那句话的
    可执行版本：`RatingStudio` 上不该长出线程或任务表。
    """
    import_id = _stage_scores(studio, "学号,姓名,成绩\n2023001,张三,88\n")
    studio.confirm_import(import_id, confirmed_by="王老师")

    assert not hasattr(studio, "_thread")
    assert not hasattr(studio, "_wake")
    tables = {
        row[0] for row in studio.store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert "lesson_jobs" in tables, "任务表在别的模块里，这条只是确认我们没在查错表"
    assert "import_jobs" not in tables, "导入不该有自己的任务表"


# --------------------------------------------------------------------------
# 名册索引
# --------------------------------------------------------------------------


def test_the_student_index_is_built_from_one_listing(studio: RatingStudio) -> None:
    """★ 索引**一次建好**，逐行匹配时不再查库。

    一个班几百行，每行查两次库就是上千次 `BEGIN`/`COMMIT`。
    """
    studio.upsert_student(StudentProfile(student_id="2023002", name="李四"))
    index = StudentIndex(studio.list_students())
    assert set(index.by_id) == {"2023001", "2023002"}
    # 姓名的键是**归一化之后**的，所以文件里的「李 四」也找得到
    assert [s.student_id for s in index.by_name["李四"]] == ["2023002"]


def test_the_same_name_maps_to_several_students() -> None:
    index = StudentIndex([
        StudentProfile(student_id="2023002", name="王五"),
        StudentProfile(student_id="2023003", name="王五"),
    ])
    assert len(index.by_name["王五"]) == 2
