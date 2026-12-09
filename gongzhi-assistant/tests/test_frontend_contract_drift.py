"""跨语言契约的漂移守卫 —— 前端手抄的那几份表，和后端的事实来源对不对得上。

## 为什么非得用静态测试

这个项目里有一批**只能手抄、没法共享**的东西：`Lesson.tsx` 是 TypeScript，
`edge/audit.py` 是 Python，`GAP_KINDS` 和 `VerbLevel` 传不过去。

手抄的代价已经付过一次了：`GAP_TEXT` **漏了两个键**
（`outcome_not_measurable`、`level_undeclared`），页面于是直接显示
`outcome_not_measurable` 这种英文枚举值给老师看——而 `edge/audit.py` 那边
压根不知道。**没有测试的话，下一次加缺口种类会静静重复一遍。**

⚠️ 别指望 TypeScript 的 `Record<GapKind, string>`：
`npm run build` 只是 `vite build`，**不跑 `tsc`**，前端也没有测试框架。
`GAP_TEXT[g.kind] ?? g.kind`（[Lesson.tsx] 里那句）正是漏了也不报错的原因。

所以这里照 `tests/test_kb_imports.py` 的静态测试范式：**读源码、正则取键、断言相等**。

跑法：.venv/Scripts/python.exe -m pytest tests/test_frontend_contract_drift.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

from contracts.lesson import VerbLevel
from contracts.student import (
    FREEZING_APPEAL_STATES,
    RECORD_FIELDS,
    RECORD_MODELS,
    AppealState,
    AwardLevel,
    ImportKind,
    ImportState,
    MatchState,
    PositionLevel,
    RatingGrade,
    RecordSource,
    Resolution,
    VerificationStatus,
)
from edge.audit import GAP_KINDS
from edge.lesson import INSUFFICIENT_PLAN_REPLY, NO_PLAN_REPLY, PLAN_EXISTS_REPLY

ROOT = Path(__file__).resolve().parent.parent
PAGES = ROOT / "web" / "frontend" / "src" / "pages" / "Lesson.tsx"
API = ROOT / "web" / "frontend" / "src" / "api.ts"
#: 知识库页。★ 删课程那几条断言扫的是它——`PAGES` 是**教案页**，
#: 在那边找知识库页的按钮是找不到的，而找不到的方式是"断言恒假"或"恒真"，
#: 两种都不会自己报错。
KNOWLEDGE = ROOT / "web" / "frontend" / "src" / "pages" / "Knowledge.tsx"
#: 学生评级页。★★ 2026-10-07 加。这一页手抄的表**最多**（十张枚举翻译表），
#: 而且每一张漏一个键的症状都是**把英文枚举值印给老师看**——正是本文件
#: 开头那段说的 `GAP_TEXT` 事件。所以这个文件里的守卫大半是给它写的。
RATING = ROOT / "web" / "frontend" / "src" / "pages" / "Rating.tsx"
#: `capabilities()` 的所在地。**只读文件、不 import**——`edge/ingest.py`
#: 一 import 就把 onnxruntime 拖进来，开发机上没有它（本文件的模块 docstring 说的那件事）。
INGEST_PY = ROOT / "edge" / "ingest.py"

#: 侧边栏底部的任务队列面板，和挂它的那个壳。
#: ★ 2026-10-07 加。这里的断言盯的是**这个面板不许自己重新推导事实**——
#:   「哪些状态算在飞」「`course_plan` 的标签怎么拼」「进度条什么时候画」
#:   三件事都只能由服务端说了算（见 `contracts/tasks.py` 的模块 docstring）。
PANEL = ROOT / "web" / "frontend" / "src" / "TaskQueuePanel.tsx"
APP = ROOT / "web" / "frontend" / "src" / "App.tsx"
#: 面板与教案页共用的「等了多久」小工具。
TICK = ROOT / "web" / "frontend" / "src" / "useTick.ts"

#: 老师看到的那个动作叫什么。**这是本次术语改造定的词，不许单方面改。**
#: 为什么不用「教学大纲」：知识库那页已经教老师「上传一份**教学大纲**或教材」，
#: 同一个词指两个东西，老师会分不清哪个是传进去的。
PLAN_WORD = "课程教学计划"
#: 改掉的那个词。它只许活在**给开发看的注释**里（比如 `edge/lesson.py:159`
#: 解释为什么改名），不许再出现在老师眼前。
STALE_PLAN_WORD = "整门课规划"
#: 按钮上的原话。`NO_PLAN_REPLY` 让老师去点它，所以它必须真的存在。
BUTTON_LABEL = "生成课程教学计划"
#: 另一个被点名的按钮。`PLAN_EXISTS_REPLY` 和
#: `web/backend/lesson.py` 的「已存在」toast 都让老师去点它。
#: ⚠️ 它**不叫**「删除课程教学计划」——本次术语改造差点把回绝文案改成那个名字，
#:    而页面上的按钮从头到尾写的是「删除规划」。老师照着提示找不到按钮，
#:    只会以为是自己没权限。下面 `test_failure_replies_only_name_buttons_that_exist` 钉着它。
DELETE_BUTTON_LABEL = "删除规划"

_SOURCE = PAGES.read_text(encoding="utf-8")

_BLOCK_COMMENT = r"\{/\*.*?\*/\}|/\*.*?\*/"
_LINE_COMMENT = r"//[^\n]*"


def _blank(match: re.Match[str]) -> str:
    """把匹配到的注释换成**等长的空白**——换行留着，行号就不变。"""
    return "".join("\n" if ch == "\n" else " " for ch in match.group(0))


def _without_comments(source: str = _SOURCE) -> str:
    """源码里去掉注释的那一份，**行号与列位置都不变**。

    ★ 为什么不能只按行首判注释：JSX 里的注释块长这样——

        {/* ★★「删除规划」：
           老师会为了改一个主题去点删除规划，把十几周教案赔进去。 */}

    中间那一行**以中文开头**，只按行首过滤会把它当成代码留下，于是
    「这个按钮真的存在吗」的断言会被**注释里的一句话**满足掉——
    有人把按钮改名、注释没跟着改，测试照样绿。这正是要防的那种假绿。

    ⚠️ `//` 也出现在字符串里的话会被误伤。本文件扫的这两个源码文件里
    **没有**这种写法（`/api/...` 都是单斜杠，也没有 `http://`），
    所以不为此上 JS 解析器；哪天真出现了，这里的 `_LINE_COMMENT` 要跟着让路。

    ⚠️ **`re.DOTALL` 必须写成关键字**（2026-10-04 修）：`re.sub` 的第四个
    位置参数是 `count`，不是 `flags`——原来那句 `re.sub(_BLOCK_COMMENT,
    _blank, source, re.DOTALL)` 实际传的是 `count=16`，DOTALL **没生效**。
    于是跨行的 JSX 注释块**一个都没被剥掉**（`.*?` 不匹配换行），而上面
    那段 docstring 说的正是"要剥掉它们"——注释在说 A，代码在做 B。
    后果不是报错，是**假绿**：`_line_that_is_only` 之类的断言可以被
    注释里的一句话满足。同一个坑在别处的 `re.sub` 上也可能有，见到就查。
    """
    return re.sub(
        _LINE_COMMENT, _blank,
        re.sub(_BLOCK_COMMENT, _blank, source, flags=re.DOTALL),
    )


def _line_that_is_only(text: str, label: str) -> bool:
    """`label` 是否**独占一行**——也就是 JSX 里按钮文字子节点的写法：

        <Button danger icon={<DeleteOutlined />} onClick={onDelete}>
          删除规划
        </Button>

    ★ 为什么不能只判 `label in 源码`（这一版第一遍就是那么写的，是**假绿**）：
      「删除规划」在 `message.success(\\`已删除规划，连同 N 周教案。\\`)` 里
      就有一份，按钮改名之后那句话还在，断言照样通过。
      实际跑突变时 M1（按钮改名）和 M3（按钮那一行变成注释）**都没变红**，
      才发现这一点。老师看到的是**按钮**，那就得盯按钮本身。
    """
    return any(line.strip() == label for line in _without_comments(text).splitlines())


_KEY_LINE = re.compile(
    r"""^\s*(?:'([^']+)'|"([^"]+)"|(\w+))\s*:""",
    re.MULTILINE,
)


def _object_keys(name: str, source: str = _SOURCE, where: str = PAGES.name) -> set[str]:
    """取出 `const NAME: T = { … }` 里那些键。

    只认「一行一个键」的写法——这几张表就是这么写的。哪天有人把它改成
    单行对象，这里的 `assert` 会红，**这是故意的**：
    取不到键时宁可报错，也不能静默返回空集让断言变成"空 == 空"通过。

    ⚠️ **键可以带引号**（2026-10-07 加）：`GRADE_TEXT` 的第一个键是 `'A+'`，
      它不是合法标识符，只能写成字符串字面量。原来那句 `^\\s*(\\w+)\\s*:`
      取不到它，于是「等级表覆盖了每一个等级」会**永远少一个 `A+`**——
      要么直接红（那时至少看得见），要么在有人"顺手放宽成 ⊇"之后变成假绿。
      现在三种写法（`'x'` / `"x"` / `x`）都认，裸标识符的行为一字未变。
    """
    match = re.search(rf"const {name}\b(?::[^=]*)?=\s*\{{(.*?)\n\}}", source, re.DOTALL)
    assert match, f"在 {where} 里找不到 `const {name} = {{…}}`——改名了就把这里一起改"
    keys = {
        quoted_single or quoted_double or bare
        for quoted_single, quoted_double, bare in _KEY_LINE.findall(match.group(1))
    }
    assert keys, f"`{name}` 里一个键都没取到，写法变了"
    return keys


def _array_keys(name: str, source: str, where: str) -> dict[str, list[str]]:
    """取出 `const NAME: T = { kind: ['a', 'b'], … }` 里每个键对应的字符串表。

    给 `REQUIRED_FIELDS` 这种「一个维度一组字段名」的表用。
    """
    match = re.search(rf"const {name}\b(?::[^=]*)?=\s*\{{(.*?)\n\}}", source, re.DOTALL)
    assert match, f"在 {where} 里找不到 `const {name} = {{…}}`"
    found = re.findall(r"^\s*(\w+)\s*:\s*\[([^\]]*)\]", match.group(1), re.MULTILINE)
    assert found, f"`{name}` 里一个键都没取到，写法变了"
    return {key: re.findall(r"'([^']+)'", body) for key, body in found}


# ── 两张手抄表 ────────────────────────────────────────────────────

def test_gap_text_covers_every_gap_kind() -> None:
    """★ `GAP_TEXT` 的键必须**恰好**等于 `edge/audit.py` 的 `GAP_KINDS`。

    少一个键 → 页面上出现 `outcome_not_measurable` 这种英文（本次就是）。
    多一个键 → 后端删掉的种类还在页面上留着，永不复现的死文案。

    两种都算漂移，所以是 `==` 不是 `⊇`。
    """
    keys = _object_keys("GAP_TEXT")
    assert keys == set(GAP_KINDS), (
        f"前端 GAP_TEXT 与 edge.audit.GAP_KINDS 不一致：\n"
        f"  只在前端有：{sorted(keys - set(GAP_KINDS)) or '（无）'}\n"
        f"  只在后端有：{sorted(set(GAP_KINDS) - keys) or '（无）'}"
    )


def test_level_text_covers_every_verb_level() -> None:
    """★ `LEVEL_TEXT` 的键必须恰好等于 `VerbLevel` 的全部取值。

    漏一个 → 页面把 `evaluate` 这样的枚举值直接印给老师。
    这正是本次术语改造针对的病（`edge/audit.py` 的 `detail` 串里也犯过）。
    """
    keys = _object_keys("LEVEL_TEXT")
    assert keys == {v.value for v in VerbLevel}, (
        f"前端 LEVEL_TEXT 与 contracts.lesson.VerbLevel 不一致：\n"
        f"  只在前端有：{sorted(keys - {v.value for v in VerbLevel}) or '（无）'}\n"
        f"  只在后端有：{sorted({v.value for v in VerbLevel} - keys) or '（无）'}"
    )


# ── 术语：老师看到的那一个词 ──────────────────────────────────────

def test_the_button_the_refusal_tells_teachers_to_click_really_exists() -> None:
    """★ `NO_PLAN_REPLY` 让老师「点「生成课程教学计划」」，那按钮就得真的叫这个。

    `edge/lesson.py:164` 把这条纪律写进了注释（「文案里提到的入口必须真的存在」），
    这里把它变成**可执行**的。否则症状是：老师照着提示找按钮，找不到，
    然后以为是自己没权限。

    同时钉住前后端**同一个词**——后端说「课程教学计划」、按钮写「整门课规划」，
    老师同样找不到。
    """
    code = _without_comments()
    assert BUTTON_LABEL in NO_PLAN_REPLY, f"回绝文案里没有点名「{BUTTON_LABEL}」"
    assert _line_that_is_only(_SOURCE, BUTTON_LABEL), (
        f"{PAGES.name} 里找不到一个写「{BUTTON_LABEL}」的按钮"
    )
    assert PLAN_WORD in code, f"{PAGES.name} 里一处「{PLAN_WORD}」都没有"


def test_failure_replies_only_name_buttons_that_exist() -> None:
    """★ 文案里点名的入口**必须真的存在**——本次改造差点破了这条纪律。

    `PLAN_EXISTS_REPLY` 一度被改成「请点「删除课程教学计划」」，而页面上的按钮
    写的是「删除规划」。这类不一致的症状最坏：老师照着提示去面板上找，
    **找不到**，然后合理推断成"我没有这个权限"，于是不再提这件事。

    上面 `test_the_button_the_refusal_tells_teachers_to_click_really_exists`
    守的是「生成」那一半，这里补齐「删除」那一半——同一个毛病有两个出口。
    """
    for name, reply, label in (
        ("NO_PLAN_REPLY", NO_PLAN_REPLY, BUTTON_LABEL),
        ("PLAN_EXISTS_REPLY", PLAN_EXISTS_REPLY, DELETE_BUTTON_LABEL),
    ):
        assert label in reply, f"{name} 里没点名「{label}」——文案被改过了？"
        assert _line_that_is_only(_SOURCE, label), (
            f"回绝文案 {name} 让老师去点「{label}」，但 {PAGES.name} 里"
            f"没有一个按钮写这几个字（注释里提到、别处的 toast 里写着，都不算）"
        )


def test_backend_messages_for_teachers_never_use_the_old_word() -> None:
    """三条**老师会在失败面板上读到**的常量，不许再用旧词。

    这是本次最容易漏的一半：前端改完、失败提示还是旧词，页面上两种说法并存。
    """
    for name, text in (
        ("NO_PLAN_REPLY", NO_PLAN_REPLY),
        ("INSUFFICIENT_PLAN_REPLY", INSUFFICIENT_PLAN_REPLY),
        ("PLAN_EXISTS_REPLY", PLAN_EXISTS_REPLY),
    ):
        assert STALE_PLAN_WORD not in text, f"{name} 还在用旧词：{text!r}"
        assert PLAN_WORD in text, f"{name} 没跟上新词：{text!r}"


def _lines_where_the_old_word_is_visible(text: str) -> list[str]:
    """旧词出现在**非注释**的源码行上——也就是老师可能真的看到它的地方。

    判据来自 `_without_comments`：注释（含 JSX 的 `{/* … */}` 块）整段被
    换成空白，所以 `// 整门课规划`、`/** 整门课规划…`、
    `{/* … 这一行以中文开头 … */}` 里的中间行**都**放过，
    而 `message.success('正在生成整门课规划…')` 会被抓出来。

    ★ 行号仍然对得上——`_blank` 保留换行，就是为了让这里的报错能点到行。

    这不是 JS 解析器，够用就行：它只需要**在有人把旧词写回句子时变红**。
    """
    offenders: list[str] = []
    for number, line in enumerate(_without_comments(text).splitlines(), start=1):
        if STALE_PLAN_WORD in line:
            offenders.append(f"{number}: {(text.splitlines()[number - 1]).strip()}")
    return offenders


def test_teachers_never_see_the_old_word_in_the_frontend() -> None:
    """★ 前端**老师可见的字符串**里不许再有旧词。注释里允许留（那是开发看的）。

    本次前端要改 10 处，其中几处正是按钮和 toast——漏一处，老师就会同时
    看到「课程教学计划」和「整门课规划」两个名字指同一件事。
    """
    for path in (PAGES, API):
        offenders = _lines_where_the_old_word_is_visible(path.read_text(encoding="utf-8"))
        assert not offenders, (
            f"{path.name} 里旧词还在老师看得见的地方：\n  " + "\n  ".join(offenders)
        )


# ── 一个入口的可见性：按钮挂在哪些行上 ─────────────────────────────

#: 一键改写的按钮文字。它和后端路由、`capabilities` 里的 `rewrite` 是一套。
REWRITE_BUTTON_LABEL = "重新改写"
#: 「这条目标有毛病」的标记。它**只**该出现在真的没法考的那条上。
UNMEASURABLE_TAG = "这个说法没法直接考"
#: 上面那个标记的开关。整段取出来才能判「按钮在不在它里面」。
_MEASURABLE_GUARD = "{!o.measurable && ("


def _span_of_guard(source: str, opener: str) -> str:
    """取出 `{<条件> && ( … )}` 这整个表达式的源码，靠**括号配平**找收尾。

    ★ 为什么不能找下一个 `)}`：这段里嵌着别的 `{canRewrite && ( … )}`，
      朴素的找法会在内层提前收尾，于是「按钮在不在里面」就判错——**假绿**。

    ⚠️ 这不是 JS 解析器。`opener` 找不到、或括号配不平，都会 **assert 失败**
      （宁可红着说"写法变了"，也不能静默返回空串让断言变成"空里没有"而通过）。
    """
    assert opener in source, f"源码里找不到 {opener!r}——写法变了就把这里一起改"
    start = source.index(opener)
    depth = 0
    for i in range(start + len(opener) - 1, len(source)):
        if source[i] == "(":
            depth += 1
        elif source[i] == ")":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
    raise AssertionError(f"{opener!r} 的括号没配平——源码被改坏了？")


def test_the_rewrite_button_is_on_every_outcome_not_just_the_broken_ones() -> None:
    """★「重新改写」挂在**每一行**学习目标上，不跟着「这个说法没法直接考」走。

    2026-10-04 发现：按钮原先包在 `!o.measurable` 里，而课程计划的生成提示词
    本来就要求动词 apply 及以上——盒上三份计划 **29 条目标一条都没触发过那个标签**，
    于是老师永远看不到这个按钮。**功能做对了，入口藏没了。**

    而「换一种写法」对任何一条目标都是正当需求，不限于判错的那条
    （后端契约没放宽：提交时动词仍必须 apply 及以上）。
    """
    assert _line_that_is_only(_SOURCE, REWRITE_BUTTON_LABEL), (
        f"{PAGES.name} 里找不到一个写「{REWRITE_BUTTON_LABEL}」的按钮"
    )
    guard = _span_of_guard(_without_comments(), _MEASURABLE_GUARD)
    assert UNMEASURABLE_TAG in guard, (
        f"橙色标签「{UNMEASURABLE_TAG}」不在 `{_MEASURABLE_GUARD}` 里面了——"
        f"它只在目标真的没法考时才该出现，挂到每一行上会变成无差别报警。"
    )
    assert REWRITE_BUTTON_LABEL not in guard, (
        f"「{REWRITE_BUTTON_LABEL}」又回到 `{_MEASURABLE_GUARD}` 里面了。\n"
        f"那个条件在真实生成的数据上几乎不成立（动词本来就要求 apply 及以上），\n"
        f"等于把这个按钮藏起来——它得挂在每一行上。"
    )


def _span_between(source: str, opener: str, closer: str) -> str:
    """取出 `opener` 起、到其后**第一个** `closer` 止的源码（两端都含）。

    ★ 同 `_span_of_guard` 的纪律：任一标记找不到 / 收尾找不到，都 **assert
      失败**，绝不静默返回空串——空串会让「这段里没有 X」的断言**永远通过**，
      而这正是这个文件一路在防的那种假绿。
    """
    assert opener in source, f"源码里找不到 {opener!r}——写法变了就把这里一起改"
    start = source.index(opener)
    end = source.find(closer, start)
    assert end != -1, f"{opener!r} 之后找不到收尾的 {closer!r}——写法变了？"
    return source[start : end + len(closer)]


def test_the_two_outcome_actions_sit_at_the_end_of_the_row_in_one_style() -> None:
    """★★ 学习目标那一行的两个动作：**放在行尾**，而且**同一套观感**（2026-10-04）。

    改之前，两个按钮是 `type="link"` 且**跟在 statement 后面**挤在同一个
    `Space wrap` 里。老师的原话是「重新改写 和删除紧跟着文字比较突兀」——
    一行四十多个字的目标尾巴上挂着两个**文字样式的**按钮，看着像那句话的
    后续，而不像能点的动作。

    改之后：两个都进 `List.Item` 的 `actions`（antd 把这一栏渲染在每一行的
    **末端**），都是带图标的描边按钮；**只有删除用 `danger`** 区分危险动作，
    而不是靠"一个像链接、一个像按钮"这种样式上的不一致。

    所以这里钉两件事，各自对应老师提的那半句：

    1. **行尾**：这一个 `List.Item` 用了 `actions`（antd 的行末槽位）。
       不用 `actions` 的话，动作只能塞回内容 `Space` 里——就是原来那个样子。
    2. **同一套观感**：这段里**一个 `type="link"` 都没有**，且每一个
       `<Button` 都带 `size="small"`（数一数，不许有漏网的默认尺寸）。

    ⚠️ 为什么盯 `type="link"` 这么具体：它就是"看着像文字"的来源。谁哪天
      顺手把某个按钮改回链接样式，症状会原样回来，而页面上**不会报任何错**。
    ⚠️ 两个标签本身仍由
      `test_the_rewrite_button_is_on_every_outcome_not_just_the_broken_ones`
      和下面这两句钉「是按钮的子节点」——`_line_that_is_only` 排掉了
      toast 和注释里的同名文字。
    """
    row = _span_between(_without_comments(), "renderItem={(o) => {", "</List.Item>")
    assert "actions={" in row, (
        "学习目标那一行没用 `List.Item` 的 `actions`——两个动作又塞回内容里了，\n"
        "那正是老师说的「紧跟着文字比较突兀」。"
    )
    assert 'type="link"' not in row, (
        f"这一行里还有 `type=\"link\"` 的按钮——"
        f"文字样式的按钮正是「看着像那句话的后续」的来源。\n"
        f"两个动作要么都是描边按钮，要么就别叫一个功能。"
    )
    assert row.count("<Button") == row.count('size="small"'), (
        f"这一行里的按钮尺寸不一致——{row.count('<Button')} 个 `<Button`，"
        f"但只有 {row.count('size=\"small\"')} 个写了 `size=\"small\"`。"
    )
    for label in (REWRITE_BUTTON_LABEL, "删除"):
        assert _line_that_is_only(_SOURCE, label), (
            f"{PAGES.name} 里找不到一个写「{label}」的按钮"
        )
        assert label in row, f"「{label}」不在学习目标那一行里了"


# ── 老师直接改规划：加/删目标、改权重（2026-10-04）─────────────────

LESSON_PY = ROOT / "edge" / "lesson.py"


def test_the_weight_footnote_stopped_claiming_the_system_averages_it() -> None:
    """★★ 权重脚注改词：能改、有合计、合计不等于 100% 只提醒不拦。

    旧那句「权重是系统按考核项数量平均分的」现在**既不准确**（数由老师按
    大纲定），也会让老师以为不该动它——而这一栏现在正是要他去改的。
    页面上留着「系统分的」，他连碰都不会碰。

    ★ 为什么用 `_without_comments`：那句话在旁边的注释里也留了一份
      （解释为什么删）。不剥注释的话这里会**永远红**，然后有人会顺手把注释
      也删掉——把"为什么"一起丢了。反过来，注释里留着、代码里没有，
      正是我们要的状态（同这个文件里其它几条的写法）。
    """
    src = _without_comments()
    assert "系统按考核项数量平均分" not in src, (
        "旧的「系统平均分」说法还在老师眼前——它会让人以为这一栏不该改"
    )
    assert "保存权重" in src, "改权重的按钮不见了（`patchAssessmentWeights` 没入口）"
    assert "合计" in src, "没显示合计——老师看不出自己填的数对不对"
    assert "不是 100%" in src, "合计不等于 100% 的时候一句话都不说"


def test_plan_edit_is_advertised_and_the_ui_actually_checks_it() -> None:
    """★★ 能力串「后端报了」和「UI 真的检查它」**两边一起钉**。

    只钉一边都是**假绿**：

    - 后端报了 `plan_edit` 而前端不检查 → 加/删目标、改权重那几块根本不出现；
    - 前端检查了而后端不报 → 同样永远隐藏，而且没人报错。
      （降级实现 `UnavailableLessonService` 报**空集**，所以"隐藏"这条路
      本身是对的——正因如此，两处都必须声明，少一处就是**静默失效**。）

    ⚠️ 断言 `edit.canEdit` 出现**至少三次**而不是"出现过"：三块 UI
      （加目标、删目标、改权重）各自门控，少接一块就等于少一个功能，
      而"出现过"的写法只看得到其中任意一块。
    """
    src = _without_comments()
    lesson_src = LESSON_PY.read_text(encoding="utf-8")
    assert "'plan_edit'" in src, "前端没检查能力 `plan_edit`"
    assert '"plan_edit"' in lesson_src, "`edge/lesson.py` 的 `capabilities()` 没报 `plan_edit`"
    assert src.count("edit.canEdit") >= 3, (
        "`plan_edit` 检查到了却没接到三块 UI 上（加目标 / 删目标 / 改权重）"
    )
    assert "addOutcome" in src and "deleteOutcome" in src, "加/删目标没接到页面上"
    assert "patchAssessmentWeights" in src, "改权重没接到页面上"


# ── 课件大纲：增页 / 删页 / 让 AI 补内容（2026-10-04）──────────────


def test_the_slide_outline_can_add_and_remove_pages() -> None:
    """★★ `Form.List` 的渲染回调必须解构出 `add` / `remove`。

    ★ 这是**突变守卫 12**：原先写的是 `{(fields) => …}`——只能改每一页的
    内容，**加不了页也删不了页**（这正是本次要补的能力）。
    退回 `(fields) =>` 的话，`add`/`remove` 无处可取，那两个按钮必然消失，
    而「按钮不见了」在页面上是**没有报错**的。

    ⚠️ 一起钉「模型无权回标题」：标题是老师自己敲的那个，
    AI 只填要点与备注；回标题会出现"老师改完又被覆盖回去"。
    """
    src = _without_comments()
    assert "(fields, { add, remove })" in src, (
        "`Form.List` 的渲染回调没解构 `{ add, remove }`——加页/删页按钮做不出来"
    )
    assert "添加一页" in src, "没有加页的入口"
    assert "删页" in src, "没有删页的入口"


def test_slide_draft_is_advertised_and_the_ui_actually_checks_it() -> None:
    """★★ 能力串「后端报了」和「UI 真的检查它」**两边一起钉**（同 `plan_edit`）。

    只钉一边都是假绿：后端报了而前端不检查 → 按钮永远不出现；
    前端检查了而后端不报 → 同样永远隐藏，而且没人报错。
    （降级实现报**空集**，"隐藏"这条路本身是对的——正因如此两边都得声明。）

    ★ 还要钉「草稿不许自动保存」：这条路的产出只写表单字段，老师核对后
    走现有的整对象 `PUT`。哪天有人顺手加一句保存调用，页面上会变成
    "AI 一写就直接改掉老师的教案"，而他还没看过。
    """
    src = _without_comments()
    lesson_src = LESSON_PY.read_text(encoding="utf-8")
    assert "'slide_draft'" in src, "前端没检查能力 `slide_draft`"
    assert '"slide_draft"' in lesson_src, (
        "`edge/lesson.py` 的 `capabilities()` 没报 `slide_draft`"
    )
    assert "draftSlide" in src, "补内容没接到页面上"
    assert "让 AI 写这一页" in src, "按钮不见了"
    # ★ 产出只进表单字段——不许在这条路里顺手调保存。
    assert "setFieldValue" in src, "AI 的产出没写进表单字段"
    assert "saveLesson(" not in src.split("async function doDraft")[1].split(
        "function doRemovePage"
    )[0], (
        "「让 AI 写这一页」里出现了保存调用——草稿必须由老师核对后自己保存"
    )


def test_the_source_list_says_it_does_not_cover_ai_written_pages() -> None:
    """★ 「依据」那张表是**生成那一刻**的来源，不含后来手工/AI 加的内容。

    不说清楚的话，老师会以为每一页都能在那张表里找到出处——而 AI 补的这一页
    依据的是**这一周的教案本身**，不是某一份资料。
    """
    src = _without_comments()
    assert "让 AI" in src and "不在里面" in src, (
        "没说清「AI 补的内容不在依据清单里」——老师会以为每一页都有出处"
    )


# ── 删课程（2026-10-04）────────────────────────────────────────────
#
# ★ 这一组扫的是**第三个源文件** `Knowledge.tsx`。前面所有断言都只读
#   `Lesson.tsx` 和 `api.ts`，而删课程落在知识库页上——不把这份加进来，
#   下面这些检查会**读着 Lesson.tsx 去找知识库页上的按钮**，全部假绿。


def _knowledge() -> str:
    """知识库页去掉注释的那一份。"""
    return _without_comments(KNOWLEDGE.read_text(encoding="utf-8"))


def test_course_delete_is_advertised_and_the_ui_actually_checks_it() -> None:
    """★★ 能力串「后端报了」和「UI 真的检查它」**两边一起钉**（同 `plan_edit`）。

    只钉一边都是假绿：

    - 后端报了 `course_delete` 而前端不检查 → 删除按钮永远不出现，
      而那门误建的课还是删不掉（本次要解决的正是它）；
    - 前端检查了而后端不报 → 同样永远隐藏，而且没人报错。

    ★ 还要钉**两处入口各用各的课程列表**：管理卡片必须用 `fetchCourses(false)`
      （全部课程），上传下拉继续用 `fetchCourses(true)`（只列还有资料的）。
      这半边最容易在重构时被"统一"掉——而一旦统一成 `true`，
      **空课就再也删不掉了**，恰恰是这批课最需要被删。
    """
    src = _knowledge()
    api_src = API.read_text(encoding="utf-8")
    ingest_src = INGEST_PY.read_text(encoding="utf-8")

    assert "'course_delete'" in src, "前端没检查能力 `course_delete`"
    assert '"course_delete"' in ingest_src, (
        "`edge/ingest.py` 的 `capabilities()` 没报 `course_delete`"
    )
    assert "deleteCourse" in src, "删课程没接到页面上"
    assert "previewCourseDeletion" in src, (
        "确认框没有现取预览——计数会变成写死的、或者根本没有"
    )
    # ⚠️ 上面两句只在**页面**里找名字。改一下 `api.ts` 的导出名，页面里的
    #    引用还在，那两句照样绿（实测过）——所以这一半要盯 `api.ts` 本身。
    for name in ("deleteCourse", "previewCourseDeletion"):
        assert f"export const {name} =" in api_src, (
            f"`api.ts` 不再导出 `{name}`——页面那边的调用会打到空气上"
        )
    # 门控必须同时看 `available` 和能力串，少一半都是"点了必然报错"的按钮
    assert "canDeleteCourse" in src and src.count("canDeleteCourse") >= 2, (
        "`course_delete` 检查到了却没接到按钮上"
    )
    # ★ 两个列表必须真的不同：`load()` 里两次 `fetchCourses` 的实参不一样
    assert "fetchCourses(false)" in src, "管理卡片用了过滤后的课程列表——空课就删不掉了"
    assert "fetchCourses(true)" in src, "上传下拉的过滤被去掉了（空课会重新杵在下拉里）"


def test_the_delete_confirm_warns_about_edited_lessons() -> None:
    """★★ 确认框必须说清「**包括你在「编辑」里改过的内容**」。

    ★ 这条抄的是 `Lesson.tsx` 删计划那个确认框**被老师读对过**的措辞。
    老师最可能失去的不是系统生成的那几周，而是他熬时间改过的那几处；
    而「删掉教案」这句话读起来很容易被理解成只删系统生成的部分。
    少这一句，损失就发生在**他以为自己看懂了**的时候。

    ★ 还有一条：有活在飞时要**提前警告**，别等老师点下去才被 409 挡回来。
    """
    src = _knowledge()

    assert "改过的内容" in src, "确认框没说清会删掉老师改过的那几处"
    assert "找不回来" in src, "确认框没说这一步不可撤销"
    assert "会被拒绝" in src, (
        "有在飞任务时没有提前警告——老师点下去才被 409 挡回来，"
        "而他刚看过的确认框里一个字都没提"
    )


# ── 侧边栏「任务队列」面板 ────────────────────────────────────────
#
# ★ 这个面板的危险不在于它会坏，而在于它会**说假话**——而假话不会自己报错。
#   下面五条各钉一种说假话的方式：
#
#   1. 把两条并发的流水线画成一条队（「传了三份 PDF 又点了生成」时就错了）；
#   2. 解析阶段画一个钉死在 50% 的进度条（那 0.5 是哨兵不是进度）；
#   3. 自己认 `course_plan` 拼标签（那个任务的 `week` 存的是总周数）；
#   4. 没任务时还杵着一个「0」；
#   5. 后端报了数据但前端没接上（两边都绿，面板永远不出现）。


def _panel() -> str:
    """面板源码去掉注释的那一份。"""
    return _without_comments(PANEL.read_text(encoding="utf-8"))


def _app() -> str:
    return _without_comments(APP.read_text(encoding="utf-8"))


def _api_src() -> str:
    return _without_comments(API.read_text(encoding="utf-8"))


def test_the_panel_shows_both_lanes_and_says_they_are_independent() -> None:
    """★ 入库和教案是**两个线程**，会同时跑。

    画成一条队（或者只画一条、把另一条藏在说明文字里）就是在「传了三份 PDF
    又点了生成」的时候误导老师。所以：两条泳道的标题都要在，
    而且还要有一句**明说它们各自独立**的话——两条泳道上下叠着，
    不写这句读起来就是一条队。
    """
    src = _panel()

    assert "资料入库" in src, "入库那条泳道不见了"
    assert "教案生成" in src, "教案那条泳道不见了"
    assert "各自独立" in src, (
        "少了那句「两条流水线各自独立，会同时跑」——"
        "两条泳道叠在一起不写这句，读起来就是一条队"
    )
    # ★ 「依次」只许挂在教案那条泳道里（它只在那条泳道内部是真的）
    assert "依次一周接一周" in src


def test_the_panel_does_not_reinvent_what_counts_as_in_flight() -> None:
    """★★ 「哪些状态算在飞」只能由服务端说了算。

    抄到 TS 里一旦漂移，症状是**面板说「空闲」而删课回 409**——
    两边都不报错。所以面板源码里**不许出现**这两个状态字面量，
    也不许出现 `course_plan`（那个 kind 的标签是服务端拼好的 `label`）。
    """
    src = _panel()

    for literal in ("'pending'", '"pending"', "'running'", '"running"'):
        assert literal not in src, (
            f"面板自己在判断状态 {literal}——"
            f"「在飞」的定义只能有一份，在后端 `contracts/tasks.py` 的 `IN_FLIGHT_*` 里"
        )

    assert "'course_plan'" not in src and '"course_plan"' not in src, (
        "面板自己认了 kind——`course_plan` 的 `week` 存的是总周数，"
        "认错就会渲染出一个不存在的「第 16 周」。标签用服务端给的 `label`"
    )


def test_the_panel_only_draws_a_progress_bar_when_the_backend_gave_one() -> None:
    """★ **只有 `progress !== null` 才画。**

    入库解析开始时 `progress` 会被置成 0.5——那是**哨兵不是进度**。
    照单全收的话，一份走 OCR 的扫描件（一页 5.2 秒、几百页十几分钟）
    会让进度条**一动不动地钉在 50%**，而卡住的进度条比没有进度条更糟。
    """
    src = _panel()
    assert "progress !== null" in src, (
        "面板改成无条件画进度条了——解析阶段会钉死在 50%"
    )
    assert ".busy" not in src, (
        "面板按 `busy` 判断要不要画进度条了——那是知识库页改掉的那个写法"
    )


def test_the_panel_hides_itself_when_nothing_is_running() -> None:
    """★ 产品决定：没有任务在跑时**整块不渲染**，折叠态的徽标也不渲染。"""
    src = _panel()
    assert "total === 0" in src, "没有任务时面板还杵在那儿"
    assert "return null" in src


def test_the_panel_is_wired_up_end_to_end() -> None:
    """★ 只钉一边是假绿：接口有了而面板没接，或者面板接了而壳里没挂。"""
    api_src = _api_src()
    app_src = _app()

    assert "export const fetchTasks =" in api_src, "`api.ts` 没有导出 `fetchTasks`"
    assert "export const TASKS_CHANGED_EVENT =" in api_src, (
        "写操作后敲门的事件名没有导出——面板就等不到「立刻刷新」"
    )
    assert "TASKS_CHANGED_EVENT" in _panel(), "面板没监听敲门事件"

    assert "<TaskQueuePanel" in app_src, "面板没挂到侧边栏里"
    # ★ 位置也要对：必须在 `<Menu` 之后（贴底），且在 `</Sider>` 之前（还在栏里）
    assert app_src.index("<TaskQueuePanel") > app_src.index("<Menu"), (
        "面板跑到菜单上面去了——它要在侧边栏**底部**"
    )
    assert app_src.index("<TaskQueuePanel") < app_src.index("</Sider>"), (
        "面板挂到 `</Sider>` 外面了"
    )


def test_the_sidebar_is_pinned_to_the_viewport() -> None:
    """★★ 侧栏必须钉在**视口**上，否则那块面板会掉到整页的最底下。

    外面那个 `Layout` 只有 `minHeight: '100vh'`——**不是** `height`。
    所以页面内容一长，它就跟着长；`Sider` 是它的 flex 子项，
    默认被 `align-items: stretch` 拉到同高。于是 flex 列里那个「贴底」
    变成了「贴**整页**的底」：几十份资料的课程能把它顶到几千像素以下。

    2026-10-07 用户报的就是这个症状：「想看任务得先翻到最下面，
    翻到最下面时菜单又滚上去了，左侧一片空白」。
    ★ 两种毛病同源——面板够不着，**并且**侧栏空出一大块。

    ⇒ 判据是 `position: 'sticky'` 和 `height: '100vh'` **同时**在 `Sider` 上：
      只写 `height` 不 sticky，侧栏照样跟着页面滚走；
      只写 sticky 不给高度，它还是会跟内容一起长高（sticky 的容器比它高才行）。

    ⚠️ 断言限定在 `<Sider…</Sider>` 这一段里，别处（比如外层 `Layout` 的
      `minHeight`）出现同样的字眼不算数。
    """
    src = _app()
    sider = src[src.index("<Sider") : src.index("</Sider>")]

    assert "position: 'sticky'" in sider, (
        "侧栏没钉在视口上——页面一长，任务队列面板就又掉到整页最底下、"
        "而菜单会滚出屏幕，左侧空出一大块"
    )
    assert "height: '100vh'" in sider, (
        "侧栏没有固定高度——只 sticky 是不行的：它的容器（整页）比它高，"
        "不给出定量高度它仍会跟着内容一起长"
    )


def test_the_elapsed_time_helper_is_shared_not_copied() -> None:
    """★ 「等了多久」的算法只许有一份（尤其是「解析不出来返回 0 而不是 NaN」）。

    教案页原来把它写在自己文件里，面板要用就得抄一份——而两份迟早会分岔，
    分岔的症状是某个地方显示出 `NaN%` 或者一个负数。
    """
    tick = _without_comments(TICK.read_text(encoding="utf-8"))
    assert "export function useTick" in tick
    assert "export function elapsedSeconds" in tick

    assert "from './useTick'" in _panel(), "面板没复用那份工具"
    assert "from '../useTick'" in _without_comments(_SOURCE), "教案页没复用那份工具"


# ── 顺手改掉的两句假话 ────────────────────────────────────────────


def test_the_save_toast_does_not_promise_that_existing_weeks_change() -> None:
    """★★ 旧句「后面几周会按你改过的内容避开重复的知识点」是**假**的。

    已经生成的那几周不会自动跟着变——覆盖只有**下一次生成**时才被读进去。
    老师按旧句理解，会以为改完就生效了，然后在课堂上发现第 5 周还在讲他
    刚删掉的知识点。所以这句**不许复活**，新句必须在。
    """
    src = _without_comments(_SOURCE)

    assert "后面几周会按你改过的内容避开重复的知识点" not in src, (
        "那句假话回来了——它对**已经生成**的后面几周不成立"
    )
    assert "已经生成的那几周不会自动跟着变" in src, "保存提示没说实话"


def test_the_batch_banner_points_at_the_task_panel() -> None:
    """批次横幅仍是本批**分母的唯一来源**，但「进度在哪看」要指向面板。"""
    src = _without_comments(_SOURCE)
    assert "左下角的「任务队列」" in src, (
        "批量横幅没告诉老师进度在侧边栏面板里——他还得自己去两个页面找"
    )


def test_the_knowledge_page_does_not_draw_a_progress_bar_while_parsing() -> None:
    """★ 知识库页原来对**每个 busy 状态**都画进度条，同样会把扫描件钉在 50%。

    和面板一个道理，只是它在表格的「状态」列里。
    """
    src = _knowledge()
    assert "s === 'embedding'" in src, (
        "知识库页又对所有忙碌状态画进度条了——解析阶段会钉死在 50%"
    )
    assert "STATE[s].busy &&" not in src, "那个「只要 busy 就画」的写法回来了"


# ── 人工修改率：PRD 6.1 的验收指标（2026-10-07）─────────────────────
#
# 这个数**从来没被算过**，直到这次。算出来当天，用户又拍板**页面上不显示**
# ——理由是这个数超不超过 20% 对项目都没有实际影响，老师自己心里有数就行。
# 所以现状是：**算，但不展示**。这一组守卫钉的就是这个状态。

LESSON_ROUTE_PY = ROOT / "web" / "backend" / "lesson.py"
AUDIT_PY = ROOT / "edge" / "audit.py"
#: 挂起时把展示组件整个挪去了这里（本目录不在 git 下，删掉就是真没了，
#: 所以照 `contracts/_legacy_behavior.py` 的做法**归档不删**）。
SUSPENDED_BAR = ROOT / "web" / "frontend" / "src" / "pages" / "_suspended_edit_stats_bar.tsx"


def test_the_edit_rate_is_computed_but_deliberately_not_shown() -> None:
    """★★ 现状是「**算，但不展示**」——两半都要钉住，缺一边就是假绿。

    - 只钉「后端还在算」：哪天后端悄悄不给了，没人发现，要恢复时才发现数据没了；
    - 只钉「页面没显示」：看不出它到底是**有意挂起**还是**忘了接前端**
      （后者是这个仓库最防的那类「算了但没人用」）。

    ⚠️ 反过来，**这条也是防止有人顺手把它加回来**：重新上架是一次产品决定，
      不是一次重构。真要恢复，改这里的断言是**必须走的**那一步
      （步骤写在 `SUSPENDED_BAR` 开头的注释里）。
    """
    src = _without_comments()
    api_src = _api_src()
    route_src = LESSON_ROUTE_PY.read_text(encoding="utf-8")

    # —— 底下全都留着
    assert '"edit_stats"' in route_src, "周次表接口没给 `edit_stats`——挂起不等于把数据扔掉"
    assert "export interface EditStats" in api_src, "`api.ts` 没声明 `EditStats`"
    assert "edit_stats: EditStats" in api_src, "`LessonList` 没接上 `edit_stats`"

    # —— 界面确实摘掉了
    assert "<EditStatsBar" not in src, "`EditStatsBar` 又渲染回页面上了——挂起是产品决定，别顺手加回来"
    assert "list.edit_stats.weeks_generated > 0 &&" not in src, "那个渲染门控又回来了"

    # —— 摘掉的是**挪走**，不是删掉：归档文件必须还在，且 component 还在里头
    assert SUSPENDED_BAR.is_file(), "归档文件不见了——本目录不在 git 下，删了就真没了"
    bar_src = SUSPENDED_BAR.read_text(encoding="utf-8")
    assert "export function EditStatsBar" in bar_src, "归档文件里没有组件本体"


def test_the_suspended_bar_still_refuses_to_render_zero_without_a_sample() -> None:
    """★★ 这条**假话**的防线跟着组件一起搬了家，但没退休。

    「还没审过任何一周」和「审了 10 周、10 周都没改」是两件完全不同的事：
    后者是「一次通过」的好消息，前者是**没有样本**。后端在分母为 0 时给的是
    `null`；只要 `?? 0` 兜一下，页面就会显示一个漂亮的「修改率 0% ✓ 达标」，
    而事实是一门都没审——**拿一个不存在的数字去汇报**。

    挂起期间它谁也骗不到（没渲染），但**恢复的那一刻就会生效**，
    所以规则跟组件一起留在归档文件里，并由这条测试守着它别烂掉。
    """
    bar_src = SUSPENDED_BAR.read_text(encoding="utf-8")
    assert "还没有审过任何一周" in bar_src, "没有样本时不说人话——空态被谁改掉了"
    for bad in ("edit_rate ?? 0", "edit_rate || 0", "edit_rate!) ?? 0"):
        assert bad not in bar_src, f"`edit_rate` 被兜成了 0（`{bad}`）——没样本会画成「0% 达标」"


def test_the_audit_docstring_no_longer_points_at_a_nonexistent_definition() -> None:
    """★ `edge/audit.py` 曾把「人工修改率的定义」说成在 `edge/lesson.py`——
    那里从来就没有；而 `web/` 也不许 import `edge`，所以它本来就住不进去。
    定义现在在 `contracts/lesson.py`。

    旧说法不只是过时：它还捎带一个**已经作废的定义**（「字段级 diff 占比」——
    整段重写和改一个标点同权），留着会被下一个人照着实现。
    """
    audit_src = AUDIT_PY.read_text(encoding="utf-8")
    assert "字段级 diff 占比" not in audit_src, "那个作废的定义又回来了"
    assert "contracts/lesson.py" in audit_src, "没指向真实的定义所在地"


def test_the_edit_form_stops_claiming_the_number_is_nowhere() -> None:
    """★ `Lesson.tsx` 里那句「这个数字哪儿都没算」现在不成立了。

    ⚠️ 必须读**没去注释的原文**（`_SOURCE`）：那句话本身就在 JSX 注释里，
      拿 `_without_comments()` 去查会永远查不到——**恒真**，比恒假更难发现。
    """
    assert "这个数字哪儿都没算" not in _SOURCE, (
        "那句「这个数字哪儿都没算」还留着——数已经算了，它只会误导下一个人"
    )


# ══════════════════════════════════════════════════════════════════════
# 学生评级页 —— 2026-10-07 接线
#
# 这一页要手抄十张「枚举值 → 老师看得懂的话」的表，是本仓手抄最多的一页。
# 每一张漏一个键的症状都一样：页面上直接印出 `name_mismatch` 这种英文
# （= 本文件开头那个 `GAP_TEXT` 事件原样重演）。
#
# ⚠️ 为什么 `Record<AppealState, string>` 这层类型**挡不住**：`npm run build`
#   只跑 `vite build`，不跑 `tsc`；前端也没有测试框架。类型标注在 CI 里
#   等于不存在。所以只能在这里静态读源码。
# ══════════════════════════════════════════════════════════════════════


def _rating_src() -> str:
    return _without_comments(RATING.read_text(encoding="utf-8"))


#: 文案表 → 它必须恰好覆盖的那个枚举。
_ENUM_TEXT_TABLES = [
    ("GRADE_TEXT", RatingGrade),
    ("APPEAL_STATE_TEXT", AppealState),
    ("MATCH_STATE_TEXT", MatchState),
    ("RESOLUTION_TEXT", Resolution),
    ("IMPORT_STATE_TEXT", ImportState),
    ("IMPORT_KIND_TEXT", ImportKind),
    ("SOURCE_TEXT", RecordSource),
    ("VERIFICATION_TEXT", VerificationStatus),
    ("POSITION_TEXT", PositionLevel),
    ("AWARD_TEXT", AwardLevel),
]

#: 颜色表。少一个键的症状比少一句文案轻（antd 会用默认色，不崩），
#: 但「重复」是紫色、「名册外」是蓝色这层区分正是老师扫一眼复核台面的依据，
#: 掉成清一色默认灰就等于没有区分。
_ENUM_COLOR_TABLES = [
    ("GRADE_COLOR", RatingGrade),
    ("APPEAL_STATE_COLOR", AppealState),
    ("MATCH_STATE_COLOR", MatchState),
    ("VERIFICATION_COLOR", VerificationStatus),
]


def test_every_rating_enum_has_a_teacher_facing_word_for_every_value() -> None:
    """★★ 十张表，键集必须**恰好等于**枚举取值——不是 ⊇。

    用 `==` 而不是 `⊇`：多出来的键是一条**永不复现的死文案**，它说明有人
    以为枚举里有个值其实没有（或者值被改名了），这种误会留着就是下一次漏键。
    """
    src = _rating_src()
    for name, enum_cls in _ENUM_TEXT_TABLES + _ENUM_COLOR_TABLES:
        expected = {member.value for member in enum_cls}
        actual = _object_keys(name, src, RATING.name)
        assert actual == expected, (
            f"`{name}` 与 {enum_cls.__name__} 对不上："
            f"缺 {sorted(expected - actual)}（页面会印英文枚举值），"
            f"多 {sorted(actual - expected)}（死文案）"
        )


def test_kind_text_covers_every_record_kind() -> None:
    """★ 四个维度没有 `RecordKind` 这个枚举类——事实来源是 `RECORD_MODELS`
    的键集。`contracts/__init__.py` 也没导出 `RecordKind`，所以这里不能
    「照抄上面那条」，得换个来源，否则会 ImportError（比假绿好，但没必要）。
    """
    actual = _object_keys("KIND_TEXT", _rating_src(), RATING.name)
    assert actual == set(RECORD_MODELS), f"`KIND_TEXT` 与 RECORD_MODELS 对不上：{actual}"


def test_the_frontend_freezing_list_is_the_contract_one() -> None:
    """★★ 「哪些申诉状态算冻结」只能有一份定义，且在 `contracts` 里。

    前端那份（`api.ts` 的 `FREEZING_APPEAL_STATES`）是**镜像**，所以两个方向
    都要钉：镜像本身要对得上，页面也必须**用它**而不是自己再写一遍
    `['open', 'under_review']`——两份定义分叉的那天，症状是「申诉裁决了但
    评级还显示冻结中」，而两边各自的测试都绿。
    """
    api = _api_src()
    match = re.search(r"FREEZING_APPEAL_STATES[^=]*=\s*\[([^\]]*)\]", api)
    assert match, "`api.ts` 里找不到 `FREEZING_APPEAL_STATES` 的字面量列表"
    listed = set(re.findall(r"'([^']+)'", match.group(1)))
    expected = {state.value for state in FREEZING_APPEAL_STATES}
    assert listed == expected, (
        f"前端那份冻结状态列表与契约对不上：缺 {sorted(expected - listed)}，"
        f"多 {sorted(listed - expected)}"
    )

    assert "['open', 'under_review']" not in _rating_src(), (
        "评级页把「冻结中」的判据又抄了一遍——请用 `FREEZING_APPEAL_STATES`"
    )


def test_the_record_form_fields_are_the_contract_ones() -> None:
    """★ 逐条补录的表单从服务端的 `record_fields` 生成（见下面那条断言），
    但**哪些是必填**只能写在前端。那份必填表有两个会静默出错的死角：

    - 必填了一个契约里**不存在**的字段 → 那个框画不出来，于是这个维度的表单
      **永远提交不了**，而报错是「还要填：XXX」这种看似合理的话；
    - 维度名写错（比如 `academics`）→ 那个维度的必填校验整个**静默失效**，
      一路 422 到后端，老师看到的是 FastAPI 的字段级报错。
    """
    required = _array_keys("REQUIRED_FIELDS", _rating_src(), RATING.name)
    assert set(required) == set(RECORD_MODELS), (
        f"`REQUIRED_FIELDS` 的维度与 RECORD_MODELS 对不上：{sorted(required)}"
    )
    for kind, fields in required.items():
        unknown = set(fields) - set(RECORD_FIELDS[kind])
        assert not unknown, (
            f"`REQUIRED_FIELDS.{kind}` 里要求了契约没有的字段 {sorted(unknown)}"
            f"——这个维度的表单会永远提交不了"
        )


def test_every_record_field_has_a_chinese_label() -> None:
    """★ 漏一个标签的症状是表单上出现 `final_grade_ref` 这种英文名。

    这里是 `⊇`（字段标签多一个无害，少一个就是英文露给老师看）。
    """
    labels = _object_keys("FIELD_TEXT", _rating_src(), RATING.name)
    every_field = {f for fields in RECORD_FIELDS.values() for f in fields}
    missing = every_field - labels
    assert not missing, f"这些字段没有中文标签，表单上会印英文：{sorted(missing)}"


def test_a_student_with_no_samples_is_never_rendered_as_a_zero() -> None:
    """★★★ 本模块最要紧的一条：**没有样本 ≠ 0 分**。

    `StudentRating.rating` 为 `null` 的意思是「这一学期没有可计入的记录」。
    只要在 TS 里兜一下（`rating?.total ?? 0`），页面就会给出一个漂漂亮亮的
    「0.00 分 · D 待提升」——而 D 等是要影响评优的。**拿一个不存在的数字
    去汇报**，和 `edit_stats` 那条是同一个病（见本文件另一条同名守卫）。

    两半都要钉：界面确实说了人话（`暂无记录——无法评级`），且没有任何一处
    把它兜成 0。
    """
    src = _rating_src()

    assert "暂无记录——无法评级" in src, (
        "零样本那一格不说人话——空态被谁改掉了"
    )
    assert "item.rating === null" in src, (
        "`rating === null` 这个分支不见了——`null` 是不是被当成「假值」走别的路去了"
    )

    # ★ 只禁**评级类**的 `?? 0`。别处（名册人数、班级数、权重输入框清空）
    #   兜 0 是对的：那些数字真的是 0。一刀切成「全文不许出现 `?? 0`」会
    #   逼着后人去写 `|| 0` 或者绕开，反而更糟。
    banned = re.compile(r"(?:total|rating|counted_count|score)\b[^\n]*?\?\?\s*0")
    hit = banned.search(src)
    assert hit is None, (
        f"把「没有样本」兜成了 0 分：{hit.group(0).strip()!r}"
        if hit
        else ""
    )


def test_the_explanation_is_the_servers_words_not_a_recomputation() -> None:
    """★★ `explanation` 是**服务端产出**的，前端原样渲染。

    它是给老师和申诉学生当**依据**看的文字。前端要是自己再算一遍
    `raw_score * weight` 拼一份，那就成了两个地方在算同一个数——
    规则一改（权重、四舍五入、维度命名）两边就分叉，而分叉出来的那个数
    看起来一样地可信。
    """
    src = _rating_src()

    assert "detail.explanation" in src or "data.explanation" in src, (
        "解释不是从服务端那份 `explanation` 来的"
    )
    for bad in ("raw_score *", "* weight", "contribution *", "raw_score) *"):
        assert bad not in src, (
            f"前端在重算评级（`{bad}`）——`explanation` 只能原样渲染服务端那份"
        )


def test_a_disputed_rating_says_so_where_it_is_shown() -> None:
    """★ 申诉中（`disputed`）的结果**不该对外使用**，不是「仅供参考」那么轻。

    列表行里要看得见（红标签），展开的分解里要有一句完整的话——只做前者的话，
    老师正盯着四行分解做判断的时候，看不到手里这份是冻结的。
    """
    src = _rating_src()
    assert "结果冻结中，不应对外使用" in src, "冻结中的评级没有一句像样的警告"
    assert "申诉中" in src, "列表行上看不出这一行是申诉中的"
    assert "disputed" in src, "`disputed` 根本没被读"


def test_the_confirm_button_is_gated_on_the_servers_pending_count() -> None:
    """★★「还有没有没处置的行」**只由服务端数**。

    前端自己 `rows.filter(r => r.resolution === 'pending').length` 数一遍的话，
    就有了第二份计数逻辑：分页、筛选、或者只回传了前 N 行的接口一变，
    前端就会**以为**可以确认了——那正是「未决的行被静默接受」。
    `POST /imports/{id}/confirm` 自己会 409 挡着，但让老师先点一下再吃一个
    回绝，是把把关的责任推给了老师。
    """
    src = _rating_src()

    assert "counts?.pending ?? 0" in src, (
        "「待处置」不是从服务端的计数来的——`pending` 有多处显示（筛选计数、"
        "横幅文案、确认门控），这里钉的是它的来源"
    )
    assert "disabled={!available || locked || pending > 0}" in src, (
        "「确认本批」的门控变了——重新确认一遍它是不是还在看服务端的 pending"
    )
    assert _line_that_is_only(RATING.read_text(encoding="utf-8"), "确认本批"), (
        "那个按钮的文字不是独占一行的写法——`_line_that_is_only` 就失效了"
    )


def test_the_rating_form_is_driven_by_the_servers_field_list() -> None:
    """★ 每个维度能填哪些字段，**服务端说**（`record_fields`，与 `RECORD_FIELDS`
    同源）。前端要是把四个维度的字段名再抄一份，契约加了字段而前端不知道，
    症状是「新字段怎么填都填不进去」——错误信息还指向别的字段。
    """
    assert "recordFields[kind]" in _rating_src(), (
        "补录表单没有从服务端的 `record_fields` 生成"
    )


def test_the_rating_page_is_wired_up_end_to_end() -> None:
    """★ 路由真的接上了，而且**没有顺手把 `Placeholder` 整个删掉**。

    `/grading`（批改）还在挂起中、还在用 `Placeholder`——删掉那个 import
    会让另一个页面白屏，而这一页的测试照样绿。
    """
    app = _without_comments(APP.read_text(encoding="utf-8"))

    assert "import Rating from './pages/Rating'" in app, "`Rating` 没有 import"
    assert '<Route path="/rating" element={<Rating />} />' in app, (
        "`/rating` 那条路由不是 `Rating` 页"
    )
    assert 'title="学生评级"' not in app, (
        "评级页还是那个 `Placeholder`——路由改了但这一条没删干净"
    )

    assert 'path="/grading"' in app and "'./pages/Placeholder'" in app, (
        "`Placeholder` 被顺手一起删了——`/grading` 还在用它，那个页面会白屏"
    )
    assert "'/rating'" in app, "侧边栏的「学生评级」入口不见了"


def test_the_bulk_action_is_only_the_two_unambiguous_ones() -> None:
    """★★ 批量处置**只能**是那两种「整类行共用一个答案」的。

    一份真名册几十上百行，行行都停在一个下拉框上——这是「教师核心操作
    ≤ 3 步」过不去的地方。但**省步骤不能靠放宽判断**：真正的错法是把
    「姓名不符」也做成「全部接受」，那正是 `edge/rating.py::_parse_rows`
    点名要防的静默接受（学号对得上、名字不一样，可能是改了名，
    也可能根本是另一个人）。

    所以这条钉两件**相反**的事：该批量的两种在，不该批量的那个**不在**。
    """
    span = _span_between(
        _rating_src(), "const bulk = useMemo(", "}, [rows, detail.batch.kind])",
    )
    assert "waiting('unmatched')" in span and "resolution: 'create' as Resolution" in span, (
        "名册批次的「名册外 → 全部建档」不见了——那一批每一行都是新生，"
        "这是最该有批量的一处"
    )
    assert "waiting('duplicate')" in span and "resolution: 'accept' as Resolution" in span, (
        "成绩批次的「重复 → 全部覆盖」不见了——老师主动重导同一门课，"
        "意思就是「以此为准」"
    )
    assert "name_mismatch" not in span, (
        "批量按钮碰到「姓名不符」了。两个名字是不是同一个人**只有人知道**；"
        "而只要给了「全部接受」，实际结果就是所有人都会去点它。"
    )


def test_the_bulk_request_is_sliced_by_the_servers_limit() -> None:
    """★ 批量按**服务端**的上限切片，不在前端写死一个数。

    名册上限 5000 行、单次处置上限 500——一份 600 人的名册一次塞过去会被
    400 挡回来，老师的观感是「点了一下批量就报错」，而这跟文件没关系。
    写死 500 则是第二份真相来源：服务端哪天调了，前端会安静地跟着错。
    """
    src = _rating_src()
    assert "max_row_decisions" in src, (
        "批量的上限不是从服务端 `/status` 来的——是不是写死了？"
    )
    assert "i += maxRowDecisions" in src, "批量没有按上限切片"


def test_the_suggested_student_is_named_where_the_teacher_decides() -> None:
    """★ 「姓名唯一命中的建议」必须**点到名字**，不能只说「有建议」。

    后端在 `_match` 里已经算出了 `suggested_student_id`（学号对不上、
    但姓名在名册里唯一命中的那个人），`api.ts` 里也有这个字段——
    但页面一直没画。老师看到的只有「学号不在名册里，但姓名唯一命中」，
    **不知道是谁**，还得自己在下拉框里翻一遍名册。

    钉两件：那个字段真的被读了；读到的人被**点名**显示出来。
    """
    src = _rating_src()
    assert "suggested_student_id" in src, (
        "响应里明明有「建议挂到谁」，页面一个字都没用"
    )
    assert "建议挂到：" in src, (
        "建议的学生没有姓名/学号落地到界面上——只印一句「姓名唯一命中」，"
        "老师仍然不知道该选谁"
    )
    # ★ 前两条都只证明「这个字段被读到了」，证明不了**人有没有被点出来**：
    #   `who ? `${who.name}…` : r.suggested_student_id` 里，把真分支换成
    #   直接印 `r.suggested_student_id`，字段照样在用、标签照样在印，
    #   上面两条**全绿**，而老师看到的只是又一个学号。
    #   老师在下拉框里认的是人名——所以单独钉住姓名的渲染。
    assert "who.name" in src and "who.student_id" in src, (
        "建议里没有把**姓名**点出来（只剩一个学号或一句泛指）——"
        "同名的学生看学号分不出来，老师认的偏偏是人名"
    )


def test_the_suggested_student_can_be_confirmed_in_one_click() -> None:
    """★ 「建议挂到：X」旁边要有一个**点了就是它**的动作。

    后端那句原话是「学号不在名册里，但姓名唯一命中——**请确认**是不是要挂到
    这个人名下」，可 `RESOLUTION_OPTIONS['unmatched']` 只有
    建档 / 改指到别的学生 / 跳过——**没有一个是「就是这个人」**。
    老师想采纳建议，只能绕道「改指到别的学生」，再在一个列着**全班**的下拉里
    把这个人重新搜一遍。上一版测试只钉了「建议被点名显示」，所以这一条
    全绿：名字是印出来了，可那句话承诺的确认**点不到**。

    钉两件：一键把**建议的那个学号**当 `remap` 目标发出去；处置列能
    **回看**这一行最终指到了谁——不然指对了和手滑指到隔壁班长一样，
    而确认入库之后这件事就没有回头路了。
    """
    src = _rating_src()
    assert "void decide(r, 'remap', suggestedId)" in src, (
        "「建议挂到」还是只能绕道「改指到别的学生」再自己搜一遍——"
        "文案许了「请确认」，界面上却没有一个点了就是它的动作"
    )
    # ★ 光有一键不够：点完得看得见**指到了谁**。
    assert "r.matched_student_id" in src, (
        "`remap` 的目标没渲染——改指完那一行只说「改指到别的学生」，"
        "指对了和手滑指到别人长得一模一样，要到确认入库才发现"
    )
    # ★ 再往下一层：`decide` 点了之后**不会重新拉详情**（`setRows` 是唯一的
    #   更新），所以本地那一行必须连指向一起改。只同步 `resolution` 的话，
    #   上面那条 `r.matched_student_id` 照样绿——渲染逻辑是通的，只是**手里
    #   的值是旧的**，刚点完的那一行永远显示不出指向。
    assert "studentId ?? r.matched_student_id" in src, (
        "处置完只把 `resolution` 同步进了本地那一行——`matched_student_id`"
        "没跟，刷新详情之前刚点的「改指到别的学生」看不出指到了谁"
    )


def test_the_roster_class_is_visible_before_the_teacher_confirms() -> None:
    """★ 名册读到的班级要在**确认之前**看得见。

    名册确认时班级是**覆盖**写回去的（`edge/store.py` 的确认段：文件里
    写了什么就以什么为准）。所以点「确认本批」之前，那是老师**唯一一次**
    能核对「读进来的是哪个班」的机会——不显示的话，「班级对不对」只能等
    导完再去名册里翻，而那时已经有人的班级被改掉了，且改错了不报错。

    钉两件：那个字段真的从响应里读了；读到的值被**带标签**印出来
    （一列裸字符串看不出它是班级还是专业）。
    """
    src = _rating_src()
    assert "r.class_name" in src, (
        "「班级」列压根没渲染——名册行读到的班级活在响应体里，老师看不见"
    )
    # ★ 钉**插值本身**，不钉「字段名出现过」：写成
    #   `{r.class_name && <Text>班级：—</Text>}` 时，字段名还在条件里
    #   出现，上面那条照样绿，而老师看到的永远是一个破折号。
    assert "班级：{r.class_name}" in src, (
        "班级是有个标签，但**值**没插进去（或者被换成了占位符）——"
        "老师核对不了「读进来的到底是不是这个班」，而确认时班级是**覆盖**写回去的"
    )
    # ★ 字段得先在 `api.ts` 的类型里存在，`r.class_name` 才不是一个
    #   TS 里不存在的属性（那样 `tsc --noEmit` 会红，而这条守卫不会）。
    assert "class_name" in _api_src(), (
        "`api.ts` 的 `ImportRow` 里没有 `class_name`——页面读的是一个不存在的字段"
    )


# ---------------------------------------------------------------------------
# 课中问答（2026-10-13 加）
#
# ★★ 这一页最容易犯、后果最实的错是把**三态压成两态**：
#    `is_correct` 有 `true` / `false` / **`null`** 三个值，
#    `null` 是「**没判**」——归不了（学生没说清楚）或者身份还没确认。
#    写成 `is_correct ? '对' : '错'` 的话，**归不了的会被显示成"答错"**，
#    老师据此以为「这个知识点学生没掌握」，而实际上只是学生没说清楚。
#    两件事的处置完全相反。同一条纪律在评级页那边是「零样本不是 0 分」。
# ---------------------------------------------------------------------------

QUIZ = ROOT / "web" / "frontend" / "src" / "pages" / "Quiz.tsx"


def _quiz_src() -> str:
    return _without_comments(QUIZ.read_text(encoding="utf-8"))


def test_quiz_judgement_keeps_the_third_state() -> None:
    """★★ `is_correct` 三态：页面必须把「未判」和「答错」**分开**。

    ★ 这是这一页最值钱的一条守卫。压成两态的后果不是"显示得不好看"，
    是**老师拿到一个错误的判断依据**：他会去讲那个"全班都没掌握"的知识点，
    而实际上学生只是没说清楚。
    """
    src = _quiz_src()
    assert "未判" in src, "页面里没有「未判」这一档"
    assert not re.search(r"is_correct\s*\?", src), (
        "`is_correct ?` 把三态压成了两态 —— 归不了的作答会被显示成「答错」"
    )
    assert "=== true" in src and "=== false" in src, (
        "三态要显式判 `=== true` / `=== false` / 其余，不能靠真值"
    )


def test_quiz_correct_rate_null_is_not_zero() -> None:
    """★ 「一条都没判出来」是 `null`，**不是 0%**。

    `?? 0` 会把它显示成 0%——老师以为"全答错了"，而实际上是**一条都没判**。
    同一条纪律：`StudentRating.rating === null` 不许兜成 0 分。
    """
    src = _quiz_src()
    assert "暂无" in src, "正确率为 null 时应当显示「暂无」"
    assert not re.search(r"correct_rate[^,\n]*\?\?\s*0", src), (
        "`correct_rate ?? 0` 会把「没判出来」显示成 0%"
    )


def test_quiz_page_shows_per_student_answers() -> None:
    """★★ 这个页面**存在的理由**：逐人明细不能走飞书。

    飞书那条链的终点是**厂商云 LLM**——姓名 + 对错一发过去就收不回来了。
    所以老师能在飞书里问到的只有**聚合数字**；
    「张三答的是 A 还是 B」**只能在这个页面上看**。

    ⟹ 这条守卫钉的是"这一页把逐人明细渲染出来了"。
       哪天有人为了"简化"把它删掉，老师就再也没有地方看了。
    """
    src = _quiz_src()
    assert "listQuizAnswers" in src, "页面没有拉逐人明细"
    assert "逐人明细" in src, "页面没有把逐人明细渲染出来"
    assert "raw_answer" in src, "逐人明细里没有「学生答的什么」"


def test_quiz_route_is_live_and_the_placeholder_survives() -> None:
    """`/quiz` 必须是真页面；同时 **`Placeholder` 不许被拆**。

    `Placeholder` 还在给 `/grading`（作业批改，挂起中）用。
    拆掉它会让那一页直接编译不过——而症状是**整个前端白屏**。
    """
    app = APP.read_text(encoding="utf-8")
    assert "import Quiz from './pages/Quiz'" in app
    assert '<Route path="/quiz" element={<Quiz />} />' in app
    assert "{ key: '/quiz'" in app, "侧边栏没挂上"
    assert "Placeholder" in app, "Placeholder 还在给 /grading 用，不许拆"


def test_quiz_api_calls_do_not_hand_write_content_type_or_parse_manually() -> None:
    """课中问答的请求必须走现成的封装（`getJSON` / `postJSON` / `delJSON`）。

    ★ 手写 `fetch` 的代价在前面几个模块上已经踩过：漏 `Content-Type`
    会让后端把 JSON 当表单、`res.text()` 接二进制会解坏文件。
    """
    src = API.read_text(encoding="utf-8")
    quiz_part = src[src.index("// 课中问答（2026-10-13）"):]
    assert "export const getQuizStatus" in quiz_part
    for fn in ("listQuizSessions", "getQuizStats", "askQuiz", "closeQuiz",
               "listQuizBindings", "confirmQuizBinding", "deleteQuizBinding",
               "listQuizAnswers"):
        assert f"export const {fn}" in quiz_part, f"api.ts 里没有 {fn}"
    assert "fetch(" not in quiz_part, "课中问答的请求不许手写 fetch"


def test_quiz_page_lets_the_teacher_pick_which_question() -> None:
    """★★ 老师必须能**选**在看哪一道题，不能只看最新那道。

    ★ 这条钉的是一次真事故（2026-10-13，实测踩到）：一个班同时最多一道
    活跃题，但**不同班可以各有一道**。第一版写的是 `sessions[0]`（最新那道），
    于是老师给小号确认完绑定、看「答题情况」里**什么都没有** ——
    因为页面显示的是**另一个班**的那道题，而小号答的是这一道。
    **两边都没报错，只是各看各的。**

    判据是"有个选择器 + 用 `closed_at` 区分状态"，不是某个具体表达式——
    将来换种写法学名也行，只要老师还能选。
    """
    src = _quiz_src()
    # ① 有个选择器，而且**接上了**（onChange 真的在改那个状态）
    assert "onChange={setSelectedId}" in src, "选择器改了状态但没接上"

    # ② ★★ **显示的那道题必须是由选择器算出来的。**
    #
    # ⚠️ 只断言"`setSelectedId` 存在"是**抓不住**这个 bug 的——
    #    突变测试验过：把计算式退回 `() => sessions[0] ?? null` 而留着
    #    选择器，断言照样全绿。**选择器还在，只是显示的不听它**，
    #    而那正是这次要防的形状。所以要钉"按 selectedId 去**找**"。
    assert re.search(r"find\([\s\S]{0,160}?selectedId", src), (
        "没有按 `selectedId` 去找要显示的那道题 —— 选择器只是个摆设，"
        "显示的还是写死的那一道。这正是 2026-10-13 那个"
        "「老师看的是另一个班的统计」事故的形状。"
    )

    # ③ 用 `closed_at` 区分「进行中 / 已关闭」，并提示还有别的班的题开着
    assert "closed_at" in src, (
        "没在用 `closed_at` 区分「进行中」和「已关闭」——"
        "那样页面分不出「另一道还开着」和「那是上节课的」"
    )
    assert "别的班" in src, "没有提示「还有别的班的题也开着」"


def test_answer_key_only_lives_in_the_ask_form() -> None:
    """★ `answer_key` 只许出现在**出题表单**里，不许进任何展示区。

    出题时它当然要发给后端（判分要用）；但它**不该出现在「答题情况」
    「逐人明细」「当前题目」任何一处** —— 那等于把标准答案印在老师屏幕上，
    而老师上课时**很可能正在投屏**。

    ⚠️ 第一版我写的是 `src.count("answer_key") <= 3` —— 那是个**拍脑袋的阈值**，
    不是不变量：多写一处合法引用它就会红，而真的把答案渲染进表格它可能还是绿的。
    **弱断言比没有断言更糟**，因为它看起来是在守。改成按**位置**判。
    """
    src = _quiz_src()
    reads = list(re.finditer(r"(\w+)\.answer_key", src))
    assert reads, "页面根本没读 answer_key？那这道题出不了"
    for m in reads:
        assert m.group(1) == "values", (
            "页面从 `%s` 上读了 `answer_key` —— 只该从**出题表单的 `values`** 上读。"
            "题目对象里根本没有这个字段（`QuizStudentQuestion` 结构上没有），"
            "从别处读到的就是**标准答案**，而老师上课时很可能正在投屏。"
            % m.group(1)
        )
