"""量「真课、真检索、真提示词」在**生产预算**下到底够不够。只读、只在盒子上跑。

## 为什么要单独写这个

`bench/preflight-lesson.py` 用的是**合成提示词**（一段固定的《编译原理》要求，
约 600 字）。2026-10-03 那次它一次通过、`output_tokens=1176`，离 6000 的预算
远得很——**而生产上同一门课（数据结构，14 周）连失败 3 次**。

差别只有一个：生产提示词里**带着从知识库检索出来的资料片段**。
600 字的合成提示词量不出这个失败，必须用**真课、真检索、真提示词**。

## 用法（盒子上，仓库根）

    ./venv/bin/python bench/repro-real-prompt.py plan   <course_id> [总周数] [预算…]
    ./venv/bin/python bench/repro-real-prompt.py lesson <course_id> <第几周> [预算…]

两个形状都能量，**因为它们都往提示词里塞资料片段**（`render_hits`），
所以 `LESSON_MAX_TOKENS` 有和 `COURSE_PLAN_MAX_TOKENS` 一模一样的风险。
不传预算时默认跑「生产值」和「生产值 ×2」两次——两次放一起就能判死
「是预算不够，还是这条提示词根本过不去」。

`lesson` 形状要求这门课**还有规划**（`outcomes` 只能从规划里来）。
数据结构那门课的规划 2026-10-03 被级联删掉了，量不了；用还有规划的课。

### `--plan-db=<库文件>`：拿备份库里的规划来量

★ 光靠"还有规划的那门课"会**量偏**：2026-10-04 用 验证课程2 量出来
`output=1929`（离 6000 远得很），但那门课检索只出 **2 条 / 478 字**，
而数据结构的规划提示词带的是 **12 条 / 4673 字**——**资料量差一个数量级，
产出量也就差一个数量级**，量出来的下限偏乐观。

所以要量「资料很厚的课」时，指一个**含那份规划的备份库**：

    --plan-db=/path/to/kb-backup.sqlite3

只从那个库读 `course_plans` 和 `lessons`（`mode=ro`，**一个字节都不写**），
检索仍然走**当前的活库**。这样量出来的就是生产那份提示词。


## 判据（同 preflight）

- `output_tokens` 是否**正好顶到预算** → 顶到就是截断（加预算有用）
- 正文是不是那句兜底话术（`AGENT_FAILURE_MARK`）
- `status` 只作旁证：实测截断和 agent 失败时它**都**报 `completed`

⚠️ 它**不写任何东西**：不建 job、不落库、不改配置，只发请求、只打印。
"""

from __future__ import annotations

import sys
import time

APP_DIR = "/home/inspur/gongzhi"
sys.path.insert(0, APP_DIR)

from edge.audit import coverage_from_lessons, missing_weeks  # noqa: E402
from edge.lesson import (  # noqa: E402
    PLAN_HITS,
    PLAN_MAX_PER_DOC,
    WEEK_MAX_PER_DOC,
    WEEK_SEARCH_HITS,
    _select_week_hits,
)
from edge.llm import (  # noqa: E402
    AGENT_FAILURE_MARK,
    _read_token,
    extract_text,
    get_client,
)
from edge.prompt import (  # noqa: E402
    COURSE_PLAN_MAX_TOKENS,
    LESSON_MAX_TOKENS,
    build_course_plan_prompt,
    build_lesson_prompt,
)
from interfaces.lesson_service import get_lesson_service  # noqa: E402

USAGE = (
    "用法: repro-real-prompt.py plan   <course_id> [总周数] [预算…]\n"
    "      repro-real-prompt.py lesson <course_id> <第几周> [预算…]\n"
    "      lesson 可以带 --plan-db=<备份库> —— 规划被删了的课也能量（见 docstring）"
)


def _search(service, query: str, course_id: str, *, top_k: int, max_per_doc: int):
    started = time.monotonic()
    hits = service._search(query, course_id, top_k=top_k, max_per_doc=max_per_doc)
    print(
        f"检索: {len(hits)} 条，共 "
        f"{sum(len(h.chunk.text or '') for h in hits)} 字，"
        f"耗时 {time.monotonic() - started:.1f}s",
        flush=True,
    )
    return hits


def _take_flag(argv: list[str], name: str) -> tuple[list[str], str | None]:
    """摘掉 `--name=value`，返回剩下的位置参数和那个值。"""
    prefix = f"--{name}="
    kept, value = [], None
    for arg in argv:
        if arg.startswith(prefix):
            value = arg[len(prefix):]
        else:
            kept.append(arg)
    return kept, value


def _from_backup(db_path: str, course_id: str):
    """从**备份库**读这门课的规划与教案。`mode=ro`，一个字节都不写。

    ⚠️ 不能用 `Store()` 打开备份库——它的构造函数会**跑迁移**，
    等于拿一个只读的备份去写（而且备份正停在旧版本上，见文件名）。
    直接 `sqlite3` 读行、用 `Store` 的模块级解码函数还原。
    """
    import sqlite3

    from edge.store import _lesson_record_from_row

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM course_plans WHERE course_id = ? "
            "ORDER BY created_at DESC LIMIT 1", (course_id,),
        ).fetchone()
        if row is None:
            print(f"✗ 备份库里没有 {course_id} 的规划：{db_path}", flush=True)
            return None, None, 0
        plan, why = _decode_plan(row)
        if plan is None:
            print(f"✗ 备份库里的规划读不出来：{why}", flush=True)
            return None, None, 0
        records = [
            r for r in (
                _lesson_record_from_row(x)[0]
                for x in conn.execute("SELECT * FROM lessons WHERE course_id = ?", (course_id,))
            ) if r is not None
        ]
        # ⚠️ `total_weeks` 是**列**、不在 `CoursePlan` 上（见
        #    `Store.get_course_plan_row` 的 docstring），只能从 row 里拿。
        return plan, [r.effective for r in records], row["total_weeks"]
    finally:
        conn.close()


def _decode_plan(row):
    """★ 用 `Store` 自己的生效版本口径（`edited` 优先），
    和生产 `get_course_plan()` 读到的就是同一份。**不自己解析 JSON**——
    自己写一份就又多一处会和生产走岔的代码。"""
    from edge.store import _effective_plan_from_row

    plan = _effective_plan_from_row(row)
    return plan, (None if plan else "载荷版本不符或 JSON 坏了（见 unreadable_course_plan_rows）")


def _plan_shape(service, course_id: str, argv: list[str]) -> tuple[str, tuple[int, ...]]:
    argv, total_weeks_arg = _take_flag(argv, "weeks")
    total_weeks = int(total_weeks_arg or (argv[0] if argv else 14))
    budgets = tuple(int(b) for b in argv[1:]) or (
        COURSE_PLAN_MAX_TOKENS, COURSE_PLAN_MAX_TOKENS * 2,
    )
    name = service._course_ref(course_id).name
    print(f"课程: {name}（{course_id}），{total_weeks} 周", flush=True)
    hits = _search(service, name, course_id, top_k=PLAN_HITS, max_per_doc=PLAN_MAX_PER_DOC)
    return build_course_plan_prompt(name, total_weeks, hits), budgets


def _lesson_shape(service, course_id: str, argv: list[str]) -> tuple[str, tuple[int, ...]]:
    argv, plan_db = _take_flag(argv, "plan-db")
    if not argv:
        print(f"✗ lesson 形状要说是第几周。\n{USAGE}", flush=True)
        raise SystemExit(2)
    week = int(argv[0])
    budgets = tuple(int(b) for b in argv[1:]) or (
        LESSON_MAX_TOKENS, LESSON_MAX_TOKENS * 2,
    )

    if plan_db:
        print(f"规划来源: {plan_db}（只读）", flush=True)
        plan, lessons, total_weeks = _from_backup(plan_db, course_id)
    else:
        plan = service._store.get_course_plan(course_id)
        lessons = service._store.effective_lessons(course_id)
        total_weeks = service.total_weeks(course_id)
    if plan is None:
        print(
            f"✗ {course_id} 没有规划，`outcomes` 取不到，量不了逐周教案。"
            f"（规划被删了的话，用 `--plan-db=<备份库>` 从备份里取）",
            flush=True,
        )
        raise SystemExit(2)

    topic = (plan.schedule.get(week) or "").strip()
    if not topic:
        print(f"✗ 第 {week} 周没有主题，生产上这一周根本不会发请求。", flush=True)
        raise SystemExit(2)

    print(f"课程: {plan.course.name}（{course_id}），第 {week} 周：{topic}", flush=True)

    # ★ 下面几步是**照抄** `LessonStudio._generate_lesson` 的取数顺序，
    #   少一步打出来的就不是生产那份提示词了。
    cov = coverage_from_lessons(course_id, lessons)
    missing = missing_weeks(lessons, total_weeks)
    print(
        f"上下文: 已存在教案 {len(lessons)} 份，已覆盖知识点 {len(cov.covered_points)} 个，"
        f"缺周 {list(missing)}",
        flush=True,
    )

    hits = _search(
        service, f"{plan.course.name} {topic}", course_id,
        top_k=WEEK_SEARCH_HITS, max_per_doc=WEEK_MAX_PER_DOC,
    )
    hits = _select_week_hits(hits, topic)
    print(f"重排后: {len(hits)} 条", flush=True)

    prompt = build_lesson_prompt(
        course_name=plan.course.name, week=week, topic=topic,
        outcomes=plan.outcomes,
        covered_points=sorted(cov.covered_points),
        covered_outcome_ids=sorted(cov.covered_outcome_ids),
        missing_weeks=missing, hits=hits,
    )
    return prompt, budgets


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("plan", "lesson"):
        print(USAGE, flush=True)
        return 2

    shape, course_id, rest = argv[0], argv[1], argv[2:]
    service = get_lesson_service()
    print(f"服务: {type(service).__name__}", flush=True)
    if not getattr(service, "available", True):
        print("✗ 教案服务不可用，量不了。", flush=True)
        return 1

    if shape == "plan":
        prompt, budgets = _plan_shape(service, course_id, rest)
    else:
        prompt, budgets = _lesson_shape(service, course_id, rest)

    print(f"提示词: {len(prompt)} 字（生产用的就是这一份）\n", flush=True)

    client = get_client()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_read_token()}",
    }

    results: list[tuple[int, int | None, bool]] = []   # (预算, output_tokens, 有没有兜底)
    for budget in budgets:
        started = time.monotonic()
        try:
            payload = client._post(
                {"model": client.model, "input": prompt, "max_output_tokens": budget},
                headers, 600.0,
            )
        except Exception as exc:          # noqa: BLE001 —— 探针要把话原样报出来
            print(f"预算 {budget}：✗ {type(exc).__name__}: {exc}\n", flush=True)
            results.append((budget, None, False))
            continue

        text = extract_text(payload)
        usage = payload.get("usage") or {}
        out_tokens = usage.get("output_tokens")
        capped = out_tokens == budget
        agent_failed = AGENT_FAILURE_MARK in text
        results.append((budget, out_tokens, agent_failed))
        print(
            f"预算 {budget}：output={out_tokens}  input={usage.get('input_tokens')}  "
            f"status={payload.get('status')!r}  正文 {len(text)} 字  "
            f"{time.monotonic() - started:.1f}s  "
            f"{'← agent 兜底话术  ' if agent_failed else ''}"
            f"{'← 顶到上限' if capped else ''}",
            flush=True,
        )
        print(f"          正文开头：{text[:150]!r}\n", flush=True)

    # ★ 结论按**每一次的结果**推，不给一句和事实无关的套话。
    #   （上一版在这里写死「能过 ⇒ 失败是偶发的」，而它只在翻倍那次才走得到，
    #     读起来像是生产预算也能过——恰恰相反。）
    prod = COURSE_PLAN_MAX_TOKENS if shape == "plan" else LESSON_MAX_TOKENS
    print("── 结论 ──", flush=True)
    for budget, out_tokens, agent_failed in results:
        if out_tokens is None:
            continue
        if not agent_failed:
            print(f"   预算 {budget}：通过（用了 {out_tokens} token）", flush=True)
        elif out_tokens == budget:
            print(
                f"   预算 {budget}：✗ 兜底话术，output 正好 {out_tokens} 顶到上限 "
                f"⇒ **截断**，加预算有用",
                flush=True,
            )
        else:
            print(
                f"   预算 {budget}：✗ 兜底话术，output {out_tokens} **没顶到**上限 "
                f"⇒ 不是预算的事，是这条提示词让网关的 agent 层跑崩了",
                flush=True,
            )

    print(f"\n   生产预算（{shape}）= {prod}", flush=True)
    ok = [b for b, t, bad in results if t is not None and not bad]
    if ok:
        print(f"   实测能过的最小预算 = {min(ok)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
