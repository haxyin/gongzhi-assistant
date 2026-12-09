"""教案导出：一份 `LessonPlan` → markdown / docx / pptx。

## 为什么是「JSON 为唯一中间形态，按需渲染」

`LessonPlan` 就是那份中间形态（老师改的也是它），导出是**纯函数、不重调模型**。
所以导出的东西永远和页面上看到的一致，导出失败也不会产生一次云端调用。

## ★ 三个渲染器都是纯函数，**直接返回字节，绝不落盘**

落盘有个真坑：`store.sweep_orphan_files()` 会删掉 `data/files/` 下所有文件名
前缀不是已登记 `doc_id` 的文件（60 秒后）。导出写到那儿会**在下次重启后被静默删掉**，
而且不报错——老师只会发现"上周导出的文件不见了"。
（将来若真要缓存导出文件，必须放 `data/lessons/`，**不能放 `data/files/`**。）

## ★ 依赖全部写在函数体内

顶层 `import pptx` 会让「没有模型栈的机器上应用照常起」这条约定失效——
`tests/test_kb_imports.py` 的子进程探针会在 import 阶段就炸，
而现象是**概览页 500**，跟导出看起来毫无关系。

`render_markdown` 是唯一零依赖的，页面预览也用它：**任何时候都有得看**，
渲染库没装只影响 docx/pptx 两种下载。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple
from urllib.parse import quote

from contracts.lesson import LessonPlan, level_cn

# 中文字体。⚠️ 盒子上**不需要**有这个字体——文件是在老师的电脑上打开的。
# 不设的话 pptx 用的是模板里那套西文字体，中文会走字体回退，
# 同一份课件在不同机器上排版不一样。写"微软雅黑"是因为教师机基本都是 Windows。
CJK_FONT = "微软雅黑"
CJK_FONT_LATIN = "Microsoft YaHei"

#: 16:9 幻灯片尺寸。★ **必须用精确 EMU，不能用 `Inches(13.333)`** ——
#: `Inches(13.333)` 得到 12191695，比标准 16:9（12192000）**少 305 EMU**。
#: 而且 python-pptx 改尺寸时**只写 cx/cy，不动 `<p:sldSz type>`**，
#: 于是文件里会变成「16:9 的尺寸 + `screen4x3` 的声明」，自相矛盾。
#: LibreOffice / python-pptx 都容忍这种矛盾，**桌面版 PowerPoint 更严**。
_SLIDE_W_EMU = 12192000      # 13.333 in
_SLIDE_H_EMU = 6858000       # 7.5 in

# ★ 不可测量的目标**必须标出来**——它是质量门的输出，藏在 JSON 里没人看得见。
#
# ⚠️ 但这里的措辞**故意和页面上的不一样**（页面是「⚠️ 这个说法没法直接考」）：
#   导出物是老师**要发给学生**的讲义和课件，课堂上出现一个警告符号不合适；
#   而且这句话是写给老师的建议，不该出现在学生的讲义正文里。
#   所以：不带符号、语气放平、但**仍然要说**——不标的话老师就拿着一份
#   自己不知道有问题的讲义去上课了。
#
# ★ 三处渲染器（markdown / docx / pptx）共用这一个常量。分开写的话，
#   改了一处另两处照旧——而"哪个格式没改"是**看不出来**的。
_NOT_MEASURABLE_NOTE = "（这个说法没法直接出题考，建议改成「能分析…」这样的说法）"


class RenderedExport(NamedTuple):
    """渲染结果。`media_type` / `filename` 给路由层拼响应头用。"""

    data: bytes
    media_type: str
    filename: str


# ── markdown（零依赖） ──────────────────────────────────────────

def render_markdown(plan: LessonPlan) -> str:
    """教案的 markdown 全文。**不依赖任何第三方库**，永远可用。

    ⚠️ 它**不是**给老师下载用的（老师要的是 ppt/docx），
    是页面预览和排障用的——渲染库没装时至少还有一份能看的。
    """
    out: list[str] = [
        f"# {plan.title}",
        "",
        f"- 课程：`{plan.course_id}`",
        f"- 周次：第 {plan.week} 周",
        f"- 课时：{plan.duration_min} 分钟",
        "",
    ]

    if plan.outcomes:
        out += ["## 学习目标", ""]
        for o in plan.outcomes:
            # 不可测量的目标要**显式标出来**——它是质量门的输出，
            # 藏在 JSON 里没人看得见（措辞与理由见 `_NOT_MEASURABLE_NOTE`）
            mark = "" if o.measurable else f"  {_NOT_MEASURABLE_NOTE}"
            out.append(
                f"- `{o.outcome_id}` {o.statement}"
                f"（{level_cn(o.verb_level)}）{mark}"
            )
        out.append("")

    out += _bullets("知识点", plan.knowledge_points)
    out += _bullets("重点", plan.key_points)
    out += _bullets("难点", plan.difficult_points)
    out += _bullets("教学活动", plan.activities)

    if plan.slides_outline:
        out += ["## 课件大纲", ""]
        for i, s in enumerate(plan.slides_outline, start=1):
            out.append(f"### {i}. {s.title}")
            out.append("")
            out += [f"- {b}" for b in s.bullets]
            if s.notes:
                out += ["", f"> 备注：{s.notes}"]
            out.append("")

    if plan.homework:
        out += ["## 作业", "", plan.homework, ""]

    if plan.citations:
        out += ["## 参考资料", ""]
        for c in plan.citations:
            out.append(f"- 《{c.source_title}》{c.locator}：{c.snippet}")
        out.append("")

    return "\n".join(out).rstrip() + "\n"


def _bullets(title: str, items: list[str]) -> list[str]:
    if not items:
        return []
    return [f"## {title}", "", *[f"- {x}" for x in items], ""]


# ── docx ───────────────────────────────────────────────────────

def render_docx(plan: LessonPlan) -> bytes:
    """讲义（Word）。依赖 `python-docx`，**在函数内 import**。"""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    doc = Document()

    # 中文字体要**同时**设西文和 eastAsia 两处：只设 `font.name` 的话
    # Word 里中文仍走默认字体，西文才是我们设的那个。
    normal = doc.styles["Normal"]
    normal.font.name = CJK_FONT_LATIN
    normal.font.size = Pt(11)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), CJK_FONT)

    doc.add_heading(plan.title, level=0)
    info = doc.add_paragraph(
        f"课程：{plan.course_id}    第 {plan.week} 周    {plan.duration_min} 分钟"
    )
    info.runs[0].italic = True

    if plan.outcomes:
        doc.add_heading("学习目标", level=1)
        for o in plan.outcomes:
            text = f"{o.statement}（{level_cn(o.verb_level)}）"
            if not o.measurable:
                text += f"  {_NOT_MEASURABLE_NOTE}"
            doc.add_paragraph(text, style="List Bullet")

    for title, items in (
        ("知识点", plan.knowledge_points),
        ("重点", plan.key_points),
        ("难点", plan.difficult_points),
        ("教学活动", plan.activities),
    ):
        if not items:
            continue
        doc.add_heading(title, level=1)
        for x in items:
            doc.add_paragraph(x, style="List Bullet")

    if plan.slides_outline:
        doc.add_heading("课件大纲", level=1)
        for i, s in enumerate(plan.slides_outline, start=1):
            doc.add_heading(f"{i}. {s.title}", level=2)
            for b in s.bullets:
                doc.add_paragraph(b, style="List Bullet")
            if s.notes:
                note = doc.add_paragraph(f"备注：{s.notes}")
                note.runs[0].italic = True

    if plan.homework:
        doc.add_heading("作业", level=1)
        doc.add_paragraph(plan.homework)

    if plan.citations:
        doc.add_heading("参考资料", level=1)
        for c in plan.citations:
            doc.add_paragraph(
                f"《{c.source_title}》{c.locator}：{c.snippet}", style="List Bullet"
            )

    # ⚠️ 用 BytesIO：不落盘（见模块 docstring）
    import io

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ── pptx ───────────────────────────────────────────────────────

def render_pptx(plan: LessonPlan) -> bytes:
    """课件（PowerPoint）。依赖 `python-pptx`，**在函数内 import**。

    ★ 老师实际用得最多的是 ppt，所以这一份是**主产出**，比 docx 多花了心思：
    一页课件 = `SlideOutline` 一项，标题进**标题占位符**（不是文本框）——
    这样大纲视图和导航窗格里能看到每页标题，老师翻页找东西靠它。
    """
    import io

    from pptx import Presentation
    from pptx.util import Emu

    prs = Presentation()
    prs.slide_width = Emu(_SLIDE_W_EMU)     # 16:9，投影仪基本都是这个
    prs.slide_height = Emu(_SLIDE_H_EMU)
    _declare_widescreen(prs)

    # ── 封面 ──
    cover = prs.slides.add_slide(prs.slide_layouts[0])
    _set_text(cover.shapes.title, plan.title, size=40)
    if len(cover.placeholders) > 1:
        _set_text(
            cover.placeholders[1],
            f"第 {plan.week} 周    {plan.duration_min} 分钟",
            size=20,
        )

    # ── 目标页 ──
    if plan.outcomes:
        slide = prs.slides.add_slide(prs.slide_layouts[5])   # Title Only
        _set_text(slide.shapes.title, "学习目标")
        _add_bullets(slide, [
            o.statement + ("" if o.measurable else _NOT_MEASURABLE_NOTE)
            for o in plan.outcomes
        ])

    # ── 一页课件一项 ──
    for s in plan.slides_outline:
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        _set_text(slide.shapes.title, s.title)
        if s.bullets:
            _add_bullets(slide, s.bullets)
        if s.notes:
            # 备注页：老师试讲时要看的，**不进正文**
            slide.notes_slide.notes_text_frame.text = s.notes

    if plan.homework:
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        _set_text(slide.shapes.title, "作业")
        _add_bullets(slide, [plan.homework])

    # ── 出处页 ──
    # ★ 这一页不是装饰：教案的每一条都该能指回老师的资料（`citations` 必填的用意）。
    #   放在最后一页，老师一眼能看出"这不是模型编的"。
    if plan.citations:
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        _set_text(slide.shapes.title, "参考资料")
        _add_bullets(slide, [
            f"《{c.source_title}》{c.locator}" for c in plan.citations
        ])

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _declare_widescreen(prs) -> None:
    """把 `<p:sldSz type>` 从模板默认的 `screen4x3` 改成 `screen16x9`。

    ⚠️ **python-pptx 不会替你做这件事。** `slide_width/height` 的 setter
    只写 `cx`/`cy`，`type` 保持模板原样（默认 `screen4x3`）。不改的话文件里
    就是「16:9 的尺寸 + 4:3 的声明」—— 一个**自相矛盾**的 `sldSz`。

    为什么值得单独一个函数：它和 `_SLIDE_W_EMU` 的注释是同一条纪律的两半
    （**尺寸要对、声明也要对**），拆开放会让人只改一半。
    """
    from pptx.oxml.ns import qn

    sld_sz = prs._element.find(qn("p:sldSz"))
    if sld_sz is not None:
        sld_sz.set("type", "screen16x9")


def _set_text(shape, text: str, *, size: int | None = None) -> None:
    """写占位符/文本框的文字，并挂上中文字体。"""
    frame = shape.text_frame
    frame.text = text
    for para in frame.paragraphs:
        for run in para.runs:
            _apply_font(run, size)


def _add_bullets(slide, items: list[str], *, size: int = 20) -> None:
    """在标题下方放一个正文文本框，每条一个项目符号。

    ⚠️ **故意不用版式自带的正文占位符**：它没内容时会在放映外显示
    "单击此处添加文本"，而且位置随版式变。显式文本框的位置是可控的。
    """
    from pptx.enum.text import MSO_ANCHOR
    from pptx.util import Inches

    box = slide.shapes.add_textbox(
        Inches(0.8), Inches(2.0), Inches(11.7), Inches(5.0)
    )
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = MSO_ANCHOR.TOP

    for i, item in enumerate(items):
        para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        para.text = item
        para.level = 0
        for run in para.runs:
            _apply_font(run, size)


def _apply_font(run, size: int | None = None) -> None:
    """西文 + 中文两处字体都设上（见 `CJK_FONT` 的注释）。"""
    from pptx.oxml.ns import qn
    from pptx.util import Pt

    run.font.name = CJK_FONT_LATIN
    if size is not None:
        run.font.size = Pt(size)

    # `run.font.name` 只管 `<a:latin>`，中文走 `<a:ea>`。python-pptx 没有
    # 对应的属性，只能自己往 rPr 里塞一个元素。
    rPr = run.font._rPr
    for tag in ("a:ea", "a:cs"):
        if rPr.find(qn(tag)) is None:
            rPr.append(rPr.makeelement(qn(tag), {"typeface": CJK_FONT}))


# ── 文件名与响应头 ──────────────────────────────────────────────

#: 文件名里不许出现的字符（Windows 比 POSIX 更严，按 Windows 来）
_ILLEGAL = str.maketrans({c: "_" for c in '\\/:*?"<>|\r\n\t'})


def suggest_filename(plan: LessonPlan, ext: str) -> str:
    """给老师看到的文件名，如 `第3周-词法分析.pptx`。"""
    title = plan.title.translate(_ILLEGAL).strip() or f"第{plan.week}周"
    # 太长的标题会把某些系统的文件名截断到认不出来，留个头
    return f"第{plan.week}周-{title[:40]}.{ext}"


def content_disposition(filename: str) -> str:
    """`Content-Disposition` 头。★ **中文文件名必须 RFC 5987 编码**。

    只写 `filename="第3周.pptx"` 的话，HTTP 头是 latin-1 的，
    浏览器拿到的是乱码文件名（或者直接不认、退化成路由最后一段）。

    两段都给：`filename` 是给上古客户端的 ASCII 退路（非 ASCII 换成 `_`），
    `filename*` 才是现代浏览器真正用的那个。
    """
    fallback = "".join(
        c if (c.isascii() and c not in '"\\') else "_" for c in filename
    ) or "lesson"
    return (
        f"attachment; filename=\"{fallback}\"; "
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


# ── 分发 ───────────────────────────────────────────────────────

_MARKDOWN_TYPE = "text/markdown; charset=utf-8"
_DOCX_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_PPTX_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation"
)


def _wrap(fn: Callable[[LessonPlan], str | bytes], ext: str, media_type: str):
    def render(plan: LessonPlan) -> RenderedExport:
        data = fn(plan)
        if isinstance(data, str):
            data = data.encode("utf-8")
        return RenderedExport(data, media_type, suggest_filename(plan, ext))

    return render


#: 格式 → 渲染函数。路由层只认这三把钥匙，别处不许再写一份 if/elif。
EXPORTS: dict[str, Callable[[LessonPlan], RenderedExport]] = {
    "markdown": _wrap(render_markdown, "md", _MARKDOWN_TYPE),
    # `md` 也收：老师看到的是后缀，不该逼他记住我们内部叫什么
    "docx": _wrap(render_docx, "docx", _DOCX_TYPE),
    "pptx": _wrap(render_pptx, "pptx", _PPTX_TYPE),
}


def normalize_format(fmt: str) -> str:
    """归一格式名（`md` / `.pptx` 这类写法都收）。**不认识的抛 `ValueError`**。

    ★ 单独提出来，是为了让调用方能**在查库之前**先验格式。
    真实症状（2026-09-28 盒子上实测）：`export_lesson` 先查「这一周在不在」、
    再验格式，于是

    - 第 2 周存在 + `fmt=xlsx` → **400**（格式不对）
    - 第 1 周不存在 + `fmt=xlsx` → **404**（听起来像「这周没生成」，其实是格式写错了）

    同一个错误在不同周次上回不同的码，调用方没法照着办；
    而这两种情况的处置完全不同（改参数 vs 去生成那一周）。
    `preview` 那条路由本来就是最前面验的（`web/backend/lesson.py`），
    导出这边跟着对齐。
    """
    key = fmt.strip().lower().lstrip(".")
    if key in ("md", "markdown"):
        key = "markdown"
    if key not in EXPORTS:
        raise ValueError(
            f"不支持的导出格式：{fmt!r}（可用：{', '.join(sorted(EXPORTS))}）"
        )
    return key


def render(plan: LessonPlan, fmt: str) -> RenderedExport:
    """按格式渲染。**不认识的格式直接抛 `ValueError`**。

    不兜底成 markdown：老师点了"导出 ppt"却拿到一份 `.md`，
    比明确报错糟糕得多。
    """
    return EXPORTS[normalize_format(fmt)](plan)


__all__ = [
    "CJK_FONT", "CJK_FONT_LATIN", "EXPORTS", "RenderedExport",
    "content_disposition", "normalize_format", "render", "render_docx",
    "render_markdown", "render_pptx", "suggest_filename",
]
