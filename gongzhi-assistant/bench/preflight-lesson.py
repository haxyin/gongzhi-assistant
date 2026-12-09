"""教案模块的**开工前实测**——在盒子上跑，只读、不改任何东西。

## 为什么必须先量这一步

教案生成和答疑有一个本质区别：**答疑的输出是一段自由文本，教案的输出是一份
JSON 结构**。这带来两个我们**没量过、也不能假设**的未知数：

1. **网关会不会给可解析的 JSON？** 模型很爱加寒暄和 ```json 围栏。这个可以用
   宽容抽取解决（`edge/prompt.py` 的 `extract_json`），但"抽出来之后是合法 JSON"
   不能靠猜——**畸形就得改方案**（改成两段式生成），不是加正则硬凑。
2. **`max_output_tokens` 够不够塞一份教案？**

## ★★ 第一轮实测（2026-09-27）推翻了三条原假设

跑之前我以为要量的是"网关收不收这个参数"。量出来完全是另一回事：

**(1) 参数是受理的。** 800 那次 `output_tokens` = **正好 800**（顶到上限），
3000 那次 = 1180 且正常产出 1755 字。上限确实在起作用。

**(2) `output_tokens` 是「推理 + 正文」共享的预算，不是正文长度。**
探针 2 要一份 8 页课件的 JSON，结果 `output_tokens` = **正好 3000**、
`status='completed'`——模型把 3000 token 全烧在思考上，一个字正文都没留下。
所以预算要按**推理开销 + 正文**估，不能按"JSON 有多少字"估。

**(3) ★★ 截断不报错，而是回一句英文兜底话术，且 `status` 照样是 `completed`。**
正文拿到的是：

    ⚠️ Agent couldn't generate a response. Please try again.

**这条是三轮里最值钱的**：原计划的截断检测器是「看 JSON 最后有没有闭合」，
放在这个失败模式上**根本不触发**——拿到的是一句合法的短文本，会被当成
"模型没按 JSON 输出/写坏了"，于是往提示词方向查，查一天也查不出来。
真实原因（预算不够）和表面症状（模型不听话）**方向完全相反**。

→ `edge/lesson.py` 必须把这个串提成具名常量（`AGENT_FAILURE_MARK`）单独识别。
→ 顺带记一笔：**答疑那边同样会中招**，只是答疑不解析 JSON 所以一直没暴露。

**(4) ★ 还有第三种失败：闭合但是非法。** 第二轮量整门课规划时，预算 3000 那次
`output_tokens=2119`（**根本没顶到上限**）、`status='completed'`、JSON 有闭合的 `}`，
**但解析不过**——段落是正常的 16 周收尾，就是写坏了（少逗号 / 引号没转义之类）。
**token 用量比后来成功那次（2892）还低，所以这跟预算一点关系都没有。**

⇒ **三种失败得分开处理**，`extract_json` / `edge/lesson.py` 里一个都不能漏：

| 症状 | 真因 | 怎么办 |
|---|---|---|
| 正文是 `⚠️ Agent couldn't generate a response…` | 预算不够（推理烧光了） | 单独识别，报「网关 agent 失败」 |
| JSON 不闭合 | 多半是截断 | 继续加预算 / 重试 |
| 闭合但解析不过 | 模型写坏了 | **带校验错误重试一次**（`retry_count`） |

⚠️ **「有闭合的 `}`」不能用来排除截断**——`rfind("}")` 找的是最后一个 `}`，
截断在字符串中间时它落在更早的嵌套对象上，抽出来照样以 `}` 结尾。
第一版脚本在这里写的是「闭合了还错 = 模型写坏了」，**那个推理是错的**，
已改。能区分截断的只有 `output_tokens` 是否顶到上限。

## 第一轮的预算结论（2026-09-27，**已被推翻，只留作教训**）

| 形状 | 预算下限 | 当时的生产取 | 实测产出量 | 余量 |
|---|---|---|---|---|
| 逐周教案 | 3000（**临界**） | 6000 | 1327–2869 | 2–4.5× |
| 整门课规划（16 周） | 6000 | 6000 | 1010–2892 | 2–6× |

★ **3000 对逐周教案是临界值，不能取**：实测同一提示词产出量在 1371 / 1669 / 2869 /
3000（**顶格反弹成兜底话术**）之间大幅跳，只看一次通过会得出「3000 够用」的错结论。
**余量不是保守，是必须**——模型的啰嗦程度波动一倍是常态，贴着下限取迟早撞上失败。
这条推理**今天仍然成立**，出问题的是它的**输入**。

### ⚠️ 这张表错在哪（2026-10-04）

它量的是**合成提示词**——`LESSON_PROMPT` / `PLAN_PROMPT` 是写死的几百字,
**一段知识库资料都没有**。而生产提示词里`render_hits(hits)` 那部分是**主要**的
篇幅来源，也是产出量的来源。于是：

    合成提示词（600 字）        → 6000 够，产出 1176
    真提示词（6344 字 / 12 条） → 6000 **顶格失败**，12000 才过（只用 2321）

「量出来够用」和「生产上连挂 3 次」之间差的就是这一段。
**要量预算请用 `bench/repro-real-prompt.py`**（真课 + 真检索 + 真提示词）；
本脚本留着是因为它量的是**形状**——那个结论没受影响，也仍然有用。

★ 耗时（供估算整门课时长）：单次 16–52 秒。逐周教案 16 周 ≈ 5–14 分钟，
外加一次课程规划约 40 秒。

## 判据不能是"输出够不够长"

模型本来就可能写得短。所以量的是回包里的三个字段（Responses API 的标准结构）：
`usage.output_tokens` / `status` / `incomplete_details.reason`。
⚠️ **但实测 `status` 会撒谎**（见上 (3)），所以它只作旁证，
**主判据是「正文是不是那句兜底话术」+「output_tokens 是否正好顶到预算」**。

## 跑法（在盒子上）

```bash
venv/bin/python bench/preflight-lesson.py              # 全跑
venv/bin/python bench/preflight-lesson.py --budget 8000  # 指定起始预算
```

⚠️ 每次调用固定多花约 14 500 输入 token（OpenClaw 的 agent 脚手架，见
`edge/llm.py` docstring 第 2 条）。**那是厂商在付**，但别拿这个脚本当压测跑。

## 它不做的事

**不下结论、不写代码、不改任何配置。** 它只打印，人看着数字决定要不要开工。
"""

from __future__ import annotations

import argparse
import json
import sys
import time

APP_DIR = "/home/inspur/gongzhi"
sys.path.insert(0, APP_DIR)

from edge.llm import LLMError, get_client, extract_text   # noqa: E402

# ★★ 网关的 agent 层跑崩时的兜底话术。**不是模型的输出，是 OpenClaw 自己拼的。**
# 第一轮实测里它以 56 字的"正文"出现，`status` 仍然是 `completed`，
# `output_tokens` 正好顶到预算——三个信号里只有这一个说真话。
# 复刻到 `edge/lesson.py` 时要**逐字比对**（前缀匹配，后面的 "Please try again." 可能变）。
AGENT_FAILURE_MARK = "Agent couldn't generate a response"

# ★★ 这个数字**已经过期了，只作历史参照**。
#
#   2026-09-27 这里量出「整门课规划 6000 就够」，生产就取了 6000。
#   **那个结论是错的**，因为本脚本用的是**合成提示词**（约 600 字，没有知识库
#   资料片段）——它量的是"提示词短的时候够不够"。
#
#   2026-10-04 生产上数据结构（14 周）连失败 3 次，用**真课、真检索、真提示词**
#   重测（`bench/repro-real-prompt.py`，6344 字 / 12 条资料）：
#       预算  6000 → output=**6000 顶格**，正文变兜底话术
#       预算 12000 → 通过，只用 2321
#   于是 `edge/prompt.py` 的两个预算都上调到 12000。
#
#   ⚠️ **要重新量，别改这个数字，用 `bench/repro-real-prompt.py`**——
#      本脚本留着是因为它量的是**形状**（JSON 收不收、三种失败怎么分），
#      那部分结论仍然成立，也仍然有用。
PRODUCTION_BUDGET = 12000

# 教案 JSON 的真实形状（字段名与 `edge/prompt.py` 的 `_LessonDraft` 对齐）。
# 8 页课件是**故意**往大了要的：要量的是"最坏情况装不装得下"。
LESSON_PROMPT = """\
你只输出一个 JSON 对象。不要解释，不要寒暄，不要 markdown 围栏。

字段与类型：
{
  "title": 字符串,
  "outcomes": [{"text": 字符串, "verb_level": "REMEMBER|UNDERSTAND|APPLY|ANALYZE|EVALUATE|CREATE"}],
  "knowledge_points": [字符串],
  "key_points": [字符串],
  "difficult_points": [字符串],
  "activities": [字符串],
  "slides_outline": [{"title": 字符串, "bullets": [字符串], "notes": 字符串}],
  "homework": 字符串,
  "duration_min": 整数
}

要求：
- outcomes 4 条，knowledge_points 6 条，key_points 5 条，difficult_points 3 条，
  activities 5 条，slides_outline 8 页（每页 4 个 bullets），homework 一段话
- 全部用中文
- 主题：《编译原理》第 3 周「词法分析」
"""

# 探针 2 用：先确认"JSON 本身出得来吗"，把「模型不会写 JSON」和
# 「预算不够」两件事分开。不带这一条，探针 3 失败了也不知道该往哪边查。
TINY_JSON_PROMPT = """\
只输出一个 JSON 对象，不要任何其他文字：
{"ok": true, "n": 3, "topic": "词法分析"}
"""

# ★ 教案模块的第一步是「整门课规划」，它比单次教案**大得多**——16 周 × 每周
#   3 个知识点。单次教案能过不等于它也能过，所以必须单独量一遍。
#   ⚠️ 第一版脚本漏了这条，是复盘时才发现的：只量了逐周教案，
#   而实际流程里**最先跑的就是它**。漏量的后果是整条链路第一步就崩。
COURSE_PLAN_PROMPT = """\
你只输出一个 JSON 对象。不要解释，不要寒暄，不要 markdown 围栏。

字段与类型：
{
  "title": 字符串,
  "outcomes": [{"text": 字符串, "verb_level": "REMEMBER|UNDERSTAND|APPLY|ANALYZE|EVALUATE|CREATE"}],
  "schedule": [{"week": 整数, "topic": 字符串, "knowledge_points": [字符串]}],
  "assessments": [{"name": 字符串, "kind": "QUIZ|HOMEWORK|PROJECT|EXAM", "covers_outcome_ids": [字符串]}]
}

要求：
- outcomes 6 条
- schedule **16 周**，每周 3 个 knowledge_points
- assessments 4 项，kind 只用上面列出的四种
- 全部用中文
- 课程：《编译原理》一学期
"""

# 探针 3/4 跑哪一份。键给命令行用。
WHAT_PROMPTS = {"lesson": LESSON_PROMPT, "course": COURSE_PLAN_PROMPT}
# 各形状「装得下」的判据不同（课件页 vs 周次），抽成一个表免得写成 if
WHAT_SHAPE = {
    "lesson": "slides_outline 每页要是 {title, bullets} 结构",
    "course": "schedule 要有 16 周、每周 3 个 knowledge_points",
}


def _raw_call(prompt: str, max_output_tokens: int, timeout: float) -> dict:
    """发一次请求，把**整个回包**拿回来——不走 `generate()`。

    `generate()` 只回正文，而这一步要量的恰恰是正文之外的东西
    （`usage` / `status`）。用 `_post` 是不想在这里再抄一遍 urllib。
    """
    client = get_client()
    body = {
        "model": client.model,
        "input": prompt,
        "max_output_tokens": max_output_tokens,
    }
    from edge.llm import _read_token
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_read_token()}",
    }
    return client._post(body, headers, timeout)


def _facts(payload: dict, budget: int) -> dict:
    """从回包里挖出要量的字段，并**直接给出这次算不算失败**。

    挖不到就如实说挖不到——OpenClaw 是自研网关，不能假设字段一定在。
    """
    usage = payload.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    details = payload.get("incomplete_details") or {}
    if not isinstance(details, dict):
        details = {}
    text = extract_text(payload)
    out_tokens = usage.get("output_tokens")
    return {
        "text": text,
        "output_tokens": out_tokens,
        "input_tokens": usage.get("input_tokens"),
        "status": payload.get("status"),
        "incomplete_reason": details.get("reason"),
        # ★ 两个失败信号，都是第一轮实测出来的：
        "agent_failed": AGENT_FAILURE_MARK in text,
        "hit_cap": out_tokens == budget,
    }


def _strip_fence(text: str) -> str:
    """剥围栏 + 取第一个 `{` 到最后一个 `}`。

    这是 `edge/prompt.py` 的 `extract_json` 的**草案**——放在这里是为了让
    preflight 能独立判断"抽得出来吗"，不必等提示词写完才知道。
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start >= 0 and end > start else ""


def probe1_structure() -> bool:
    """探针 1：回包里到底有什么可量的字段。"""
    print("── 探针 1/4：回包结构（定判据用）" + "─" * 40)
    try:
        payload = _raw_call("说'好'一个字。", 64, timeout=120.0)
    except LLMError as exc:
        print(f"✗ 连不上或调不通：{exc}\n")
        return False

    facts = _facts(payload, 64)
    print(f"  顶层字段：{sorted(payload.keys())}")
    print(f"  status={facts['status']!r}  incomplete_reason={facts['incomplete_reason']!r}")
    print(f"  usage: input={facts['input_tokens']} output={facts['output_tokens']}（预算 64）")
    print(f"  正文 {len(facts['text'])} 字：{facts['text'][:60]!r}")

    if facts["output_tokens"] is None:
        print("  ⚠️ 没有 usage.output_tokens——主判据「是否顶到上限」用不了，只能看正文。")
    else:
        print("  ✅ 有 usage.output_tokens")
    print()
    return True


def probe2_tiny_json() -> bool:
    """探针 2：**JSON 本身出得来吗**。把「不会写 JSON」和「预算不够」分开。"""
    print("── 探针 2/4：最小 JSON（能不能出 JSON）" + "─" * 32)
    try:
        payload = _raw_call(TINY_JSON_PROMPT, 2000, timeout=180.0)
    except LLMError as exc:
        print(f"✗ 调用失败：{exc}\n")
        return False

    facts = _facts(payload, 2000)
    print(f"  output_tokens={facts['output_tokens']}  status={facts['status']!r}  "
          f"正文 {len(facts['text'])} 字：{facts['text'][:120]!r}")

    if facts["agent_failed"]:
        print("  ❌ 连最小 JSON 都撞上 agent 兜底话术——问题不在 JSON 的体量上，")
        print("     要先查网关/模型本身（换个简单提示词再试，看是不是普遍故障）。\n")
        return False

    try:
        data = json.loads(_strip_fence(facts["text"]))
    except (json.JSONDecodeError, TypeError) as exc:
        print(f"  ❌ 抽出来还不是合法 JSON：{exc}\n")
        return False

    print(f"  ✅ 合法 JSON：{data}")
    print("     ⇒ 模型会写 JSON。探针 3 若失败，那是**预算**问题不是格式问题。\n")
    return True


def _describe(kind: str, data: dict) -> tuple[str, bool]:
    """按形状报关键数字，并判断结构对不对。返回 (人看的描述, 结构是否合格)。"""
    if kind == "course":
        schedule = data.get("schedule") or []
        weeks = [s.get("week") for s in schedule if isinstance(s, dict)]
        kp_ok = all(isinstance(s.get("knowledge_points"), list) and s["knowledge_points"]
                    for s in schedule if isinstance(s, dict))
        desc = (f"《{data.get('title')}》 outcomes {len(data.get('outcomes') or [])} 条  "
                f"schedule {len(schedule)} 周（week {min(weeks, default='-')}–{max(weeks, default='-')}）  "
                f"assessments {len(data.get('assessments') or [])} 项")
        return desc, kp_ok and len(schedule) >= 16

    slides = data.get("slides_outline") or []
    shaped = all(isinstance(s, dict) and "title" in s for s in slides)
    desc = (f"《{data.get('title')}》 outcomes {len(data.get('outcomes') or [])} 条  "
            f"knowledge_points {len(data.get('knowledge_points') or [])} 条  "
            f"slides {len(slides)} 页")
    return desc, shaped


def probe3_budget(kind: str, start: int, ceiling: int) -> int | None:
    """探针 3：**逐级升预算**，找到这个形状装得下的那一档。

    返回能跑通的最小预算（找不到就 None）。
    取代了原计划里"发一次 3000 看行不行"——一次太脆，而且第一轮已经证伪：
    3000 那次正好顶格，反弹成兜底话术。

    ⚠️ 判据是**「多跑几轮」而非「一次通过」**。实测同一提示词产出量在
    1371–3000+ token 之间大幅波动，一次通过只说明**这一次**够。
    所以这里只找下限，稳定性归探针 4 管。
    """
    prompt = WHAT_PROMPTS[kind]
    print(f"── 探针 3/4：{kind} JSON 的预算下限（{start} 起，上限 {ceiling}）" + "─" * 12)
    budget = start
    while budget <= ceiling:
        started = time.monotonic()
        try:
            payload = _raw_call(prompt, budget, timeout=600.0)
        except LLMError as exc:
            print(f"  {budget:>6}：✗ 调用失败 {exc}\n")
            return None
        elapsed = time.monotonic() - started
        facts = _facts(payload, budget)

        flag = ""
        if facts["agent_failed"]:
            flag = "  ← agent 兜底话术（预算不够）"
        elif facts["hit_cap"]:
            flag = "  ← 顶到上限"
        print(f"  {budget:>6}：output={facts['output_tokens']:<6} "
              f"status={facts['status']!r:<13} 正文 {len(facts['text']):>5} 字 "
              f"{elapsed:>6.1f}s{flag}")

        if not facts["agent_failed"]:
            stripped = _strip_fence(facts["text"])
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, TypeError) as exc:
                pos = getattr(exc, "pos", None)
                print(f"          ❌ JSON 没解析出来：{getattr(exc, 'msg', exc)}")
                if isinstance(pos, int):
                    lo = max(0, pos - 60)
                    print(f"             出错位置 {pos} 附近：…{stripped[lo:pos + 60]!r}")
                # ⚠️ **「有闭合的 `}`」不能证明没被截断。** `_strip_fence` 用的是
                #    `rfind("}")`，截断在某个字符串中间时，它找到的是**更早的嵌套对象**
                #    的收尾括号，抽出来的串照样以 `}` 结尾、照样非法。
                #    第一版脚本在这里写"闭合了还错 = 模型写坏了"，**那个推理是错的**。
                #    真正能区分截断的只有 `output_tokens` 是否顶到上限。
                print(f"             output_tokens={facts['output_tokens']} / 预算 {budget}："
                      f"{'**顶到上限，疑似截断**' if facts['hit_cap'] else '没顶到，是模型写坏了'}")
                print("             ⇒ 写坏了就带校验错误重试一次（`QualityGateResult.retry_count`）")
            else:
                desc, shaped = _describe(kind, data)
                print(f"          ✅ 解析成功：{desc}")
                print(f"             形状要求：{WHAT_SHAPE[kind]} → {'✅' if shaped else '❌'}")
                print(f"\n  ⇒ **能跑通的最小预算 = {budget}**"
                      f"（推理开销吃掉一部分，实际正文约 {facts['output_tokens']} token）\n")
                return budget
        budget *= 2

    print(f"  ❌ 加到 {ceiling} 仍未跑通。→ 这个形状**单次调用装不下**，必须改方案"
          "（两段式生成 / 缩小 JSON）。\n")
    return None


def probe4_reliability(kind: str, budget: int, rounds: int = 3) -> bool:
    """探针 4：跑通**不等于稳定**。同一个提示词再发几次。

    ★ 这一条是**实测逼出来的**，不是谨慎：同一个提示词，产出量在
    1371 / 1669 / 2869 / 3000（失败）之间跳。**只看一次通过会得出
    「3000 够用」的结论，而实际上它正好卡在边界上。**
    """
    prompt = WHAT_PROMPTS[kind]
    print(f"── 探针 4/4：稳定性（{kind}，预算 {budget}，再发 {rounds} 次）" + "─" * 26)
    ok = 0
    used = []
    for i in range(rounds):
        started = time.monotonic()
        try:
            payload = _raw_call(prompt, budget, timeout=600.0)
        except LLMError as exc:
            print(f"  第 {i + 1} 次：✗ {exc}")
            continue
        elapsed = time.monotonic() - started
        facts = _facts(payload, budget)
        try:
            data = json.loads(_strip_fence(facts["text"]))
            _, shaped = _describe(kind, data)
        except (json.JSONDecodeError, TypeError):
            shaped = False
        ok += shaped
        if facts["output_tokens"] is not None:
            used.append(facts["output_tokens"])
        print(f"  第 {i + 1} 次：output={facts['output_tokens']:<6} "
              f"{'✅' if shaped else '❌'}  {elapsed:.1f}s"
              f"{'  ← agent 兜底话术' if facts['agent_failed'] else ''}")

    if used:
        lo, hi = min(used), max(used)
        headroom = budget / hi
        print(f"  → 产出量 {lo}–{hi} token（预算 {budget}，余量 {headroom:.1f}×）")
    print(f"  → {ok}/{rounds} 成功"
          f"{'。' if ok == rounds else ' ⚠️ **不稳定**——worker 的重试必须扛得住这个。'}\n")
    return ok == rounds


def main() -> int:
    ap = argparse.ArgumentParser(description="教案模块开工前的四项实测")
    ap.add_argument("--probe", type=int, choices=(1, 2, 3, 4), default=None,
                    help="只跑某一个探针（默认全跑）")
    ap.add_argument("--what", choices=sorted(WHAT_PROMPTS), default="lesson",
                    help="探针 3/4 量哪个形状（lesson=逐周教案 / course=整门课规划）")
    ap.add_argument("--budget", type=int, default=3000,
                    help="探针 3 的起始预算（默认 3000，逐级翻倍）")
    ap.add_argument("--ceiling", type=int, default=24000,
                    help="探针 3 的预算上限（默认 24000）")
    ap.add_argument("--rounds", type=int, default=3, help="探针 4 的重复次数")
    args = ap.parse_args()

    client = get_client()
    print(f"网关：{client.url}  模型：{client.model}")
    print(f"配置可读：{client.is_available()}\n")
    if not client.is_available():
        print("✗ 读不出 gateway.auth.token，后面全都白搭。先确认 OpenClaw 起来了。")
        return 1

    if args.probe in (None, 1) and not probe1_structure():
        return 1
    if args.probe == 2:
        return 0 if probe2_tiny_json() else 1
    if args.probe == 3:
        return 0 if probe3_budget(args.what, args.budget, args.ceiling) else 1
    if args.probe == 4:
        return 0 if probe4_reliability(args.what, args.budget, args.rounds) else 1

    # 全跑：结构 → 最小 JSON → 逐周教案 → 整门课规划
    if not probe2_tiny_json():
        return 1

    budgets = {}
    for kind in ("lesson", "course"):
        budget = probe3_budget(kind, args.budget, args.ceiling)
        if budget is None:
            return 1
        budgets[kind] = budget
        probe4_reliability(kind, budget, args.rounds)

    print("═" * 72)
    for kind, b in budgets.items():
        print(f"  {kind:<7} 本次量到的预算下限 {b:<6}（**合成提示词**）")
    print(
        f"  ★ 生产取 {PRODUCTION_BUDGET}——但那是用**真提示词**量的，"
        "见 `bench/repro-real-prompt.py` 与 `edge/prompt.py` 里那张表。\n"
        "    本脚本量的是**形状**（收不收 JSON、三种失败怎么分），"
        "量不了「这份提示词够不够」：合成提示词里没有知识库资料片段，"
        "而资料片段正是产出量的来源。"
    )
    print("⚠️ `edge/lesson.py` 要分开处理三种失败：AGENT_FAILURE_MARK / 不闭合 / "
          "闭合但非法。`status` 会说谎（截断和 agent 失败时都报 completed）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
