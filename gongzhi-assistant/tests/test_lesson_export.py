"""教案导出（`edge/export.py`）。

## ★ 这份测试的全部价值在于「**用同一个库读回来**」

断言"字节数 > 0"对真实故障（导出的 ppt 打不开 / 里面是空的）**完全无感**——
一个坏掉的 zip 也能有几万字节。所以 docx/pptx 一律渲染后用**同一个库打开**，
数张数、段落数，并把关键文字读回来比对。

代价是 `dev` extra 里多了三个包（见 `pyproject.toml` 里那段"明知故犯"的说明）。

## markdown 是唯一零依赖的

它跑在**子进程**里测（拦截 pptx / docx / lxml），因为"零依赖"这个性质
根本没法在主进程里验证——主进程里那几个库都装着。
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from contracts.homework import QACitation
from contracts.lesson import LearningOutcome, LessonPlan, SlideOutline
from edge.export import (
    CJK_FONT,
    content_disposition,
    render,
    render_docx,
    render_markdown,
    render_pptx,
    suggest_filename,
)

ROOT = Path(__file__).resolve().parent.parent


def _plan(**over) -> LessonPlan:
    base = dict(
        lesson_id="C-1:W3",
        course_id="C-1",
        week=3,
        title="词法分析",
        outcomes=[
            LearningOutcome(outcome_id="O-1",
                            statement="能写出正规式到 NFA 的转换",
                            verb_level="apply"),
            LearningOutcome(outcome_id="O-2",
                            statement="能把 NFA 确定化", verb_level="apply"),
        ],
        knowledge_points=["记号", "正规式"],
        key_points=["NFA 到 DFA 的确定化"],
        difficult_points=["子集构造法"],
        activities=["讲解", "随堂练习"],
        slides_outline=[
            SlideOutline(title="什么是词法分析", bullets=["字符流", "记号流"],
                         notes="举编译器的例子"),
            SlideOutline(title="正规式", bullets=["连接", "闭包"]),
        ],
        homework="用正规式描述标识符。",
        citations=[
            QACitation(source_doc_id="d1", source_title="编译原理",
                       locator="p.12", snippet="词法分析把字符流转换成记号流。"),
        ],
    )
    base.update(over)
    return LessonPlan(**base)


# ── markdown ───────────────────────────────────────────────────

def test_markdown_contains_every_section() -> None:
    md = render_markdown(_plan())
    for frag in (
        "# 词法分析", "第 3 周", "90 分钟",
        "## 学习目标", "## 知识点", "## 重点", "## 难点", "## 教学活动",
        "## 课件大纲", "### 1. 什么是词法分析", "### 2. 正规式",
        "备注：举编译器的例子", "## 作业", "## 参考资料",
        "《编译原理》p.12", "词法分析把字符流转换成记号流。",
    ):
        assert frag in md, f"markdown 里少了 {frag!r}"


def test_markdown_omits_empty_sections_instead_of_printing_bare_headings() -> None:
    """没有内容的段**整段不出现**——一排空标题看着像导出坏了。"""
    md = render_markdown(_plan(
        key_points=[], difficult_points=[], activities=[],
        slides_outline=[], homework=None,
    ))
    assert "## 重点" not in md
    assert "## 作业" not in md
    assert "## 课件大纲" not in md
    assert "## 知识点" in md


def _unmeasurable_plan() -> LessonPlan:
    return _plan(outcomes=[
        LearningOutcome(outcome_id="O-1", statement="能写出正规式到 NFA 的转换",
                        verb_level="apply"),
        LearningOutcome(outcome_id="O-2", statement="了解词法分析",
                        verb_level="understand", measurable=False),
    ])


def test_markdown_flags_unmeasurable_outcomes() -> None:
    """★ `measurable=False` 要**在正文里看得见**。

    它是质量门的输出，只存在 JSON 里就等于没人知道。
    """
    from edge.export import _NOT_MEASURABLE_NOTE

    md = render_markdown(_unmeasurable_plan())
    assert "能写出正规式到 NFA 的转换（应用）" in md
    assert f"了解词法分析（理解）  {_NOT_MEASURABLE_NOTE}" in md


@pytest.mark.parametrize("fmt", ["markdown", "docx", "pptx"])
def test_export_never_prints_a_warning_symbol(fmt: str) -> None:
    """★★ 导出物是**要发给学生的**，正文里不许出现 `⚠️`。

    这条钉的是一个真实存在的缺陷：三个渲染器原先都往讲义正文里写
    `⚠️ 不可测量`——屏幕上那个符号被原样印进了发出去的 ppt 和 docx。
    课堂上出现警告符号不合适。

    ⚠️ 但**不能**由此推出"干脆别标"：`measurable` 是质量门的输出，
    藏着它老师就拿着一份自己不知道有问题的讲义去上课了。
    所以这条测试只禁符号、不禁那句话——下面那条守着"那句话还在"。
    """
    from edge.export import _NOT_MEASURABLE_NOTE
    import edge.export as export

    plan = _unmeasurable_plan()
    blob = (
        export.render_markdown(plan) if fmt == "markdown"
        else _all_text(getattr(export, f"render_{fmt}")(plan))
    )

    assert "⚠" not in blob, f"{fmt} 里印出了警告符号"
    assert "不可测量" not in blob, f"{fmt} 里还在用教学法术语「不可测量」"
    assert _NOT_MEASURABLE_NOTE.strip("（）") in blob, f"{fmt} 里没标出不可测量的目标"


def _all_text(blob: bytes) -> str:
    """把 docx / pptx 的字节里所有可见文字抠成一个字符串。

    ⚠️ 不走 `python-docx` / `python-pptx` 的解析器：两边都要重新打开文件，
    而且 pptx 的文字散在形状里、用高层 API 抠不全。直接在 XML 层按标签扫——
    **两种格式用的是同一套 OOXML**（docx 是 `<w:t>`，pptx 是 `<a:t>`），
    一个函数够用。
    """
    import re
    import zipfile

    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            if not name.endswith(".xml"):
                continue
            xml = z.read(name).decode("utf-8")
            for m in re.finditer(r"<(?:w|a):t[^>]*>(.*?)</(?:w|a):t>", xml, re.S):
                parts.append(m.group(1))
    return "\n".join(parts)


# ── docx ───────────────────────────────────────────────────────

def test_docx_reopens_with_the_expected_text() -> None:
    from docx import Document

    doc = Document(io.BytesIO(render_docx(_plan())))
    texts = [p.text for p in doc.paragraphs]

    assert "词法分析" in texts
    assert "记号" in texts and "正规式" in texts
    assert "能写出正规式到 NFA 的转换（应用）" in texts
    #: 课件大纲的每页是 level-2 标题，python-docx 把编号一起写进 `text`
    assert any("什么是词法分析" in t for t in texts)
    assert any("正规式" in t for t in texts)
    assert "备注：举编译器的例子" in texts
    assert "用正规式描述标识符。" in texts
    assert "《编译原理》p.12：词法分析把字符流转换成记号流。" in texts
    assert len(texts) >= 15


def test_docx_sets_the_east_asian_font() -> None:
    """★ 中文字体必须写进 `w:eastAsia`。

    只设 `font.name` 的话设的是**西文**字体，Word 打开后中文仍旧走默认字体——
    而这是**看不见的**：在本机用 LibreOffice 预览可能看不出差别。
    """
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(render_docx(_plan())))
    rFonts = doc.styles["Normal"].element.rPr.rFonts
    assert rFonts.get(qn("w:eastAsia")) == CJK_FONT


# ── pptx ───────────────────────────────────────────────────────

def _slide_texts(prs) -> list[list[str]]:
    return [[sh.text_frame.text for sh in s.shapes if sh.has_text_frame]
            for s in prs.slides]


def test_pptx_slide_count_is_cover_plus_each_outline_plus_extras() -> None:
    """张数要对得上：封面 1 + 目标 1 + 每页大纲 1 + 作业 1 + 出处 1。

    ⚠️ 少一页在 PowerPoint 里**看不出来是 bug**（少的那页就是不显示），
    所以只能靠数。
    """
    prs = __import__("pptx").Presentation(io.BytesIO(render_pptx(_plan())))
    assert len(prs.slides) == 6


def test_pptx_uses_real_title_placeholders_not_textboxes() -> None:
    """★ 每页的标题要进**标题占位符**。

    老师翻页找东西靠的是大纲视图和导航窗格，那里只认占位符；
    标题做成文本框的话，一份 40 页的课件在大纲里就是 40 个空白页。
    """
    from pptx import Presentation

    prs = Presentation(io.BytesIO(render_pptx(_plan())))
    titles = [s.shapes.title.text if s.shapes.title is not None else None
              for s in prs.slides]
    assert titles == [
        "词法分析",            # 封面
        "学习目标",
        "什么是词法分析",
        "正规式",
        "作业",
        "参考资料",
    ]


def test_pptx_carries_bullets_and_notes_separately() -> None:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(render_pptx(_plan())))
    body = "\n".join(_slide_texts(prs)[2])

    assert "字符流" in body and "记号流" in body
    # ★ 备注**不进正文**——它是老师试讲时看的，投影出去就尴尬了
    assert "举编译器的例子" not in body
    assert prs.slides[2].notes_slide.notes_text_frame.text == "举编译器的例子"


def test_pptx_has_a_citations_slide() -> None:
    """★ 出处页不是装饰：教案每一条都该能指回老师的资料。"""
    from pptx import Presentation

    prs = Presentation(io.BytesIO(render_pptx(_plan())))
    last = "\n".join(_slide_texts(prs)[-1])
    assert "参考资料" in last
    assert "《编译原理》p.12" in last


def test_pptx_sets_the_east_asian_typeface() -> None:
    """同 docx：`<a:latin>` 只管西文，中文要 `<a:ea>`。"""
    from pptx import Presentation
    from pptx.oxml.ns import qn

    prs = Presentation(io.BytesIO(render_pptx(_plan())))
    run = prs.slides[0].shapes.title.text_frame.paragraphs[0].runs[0]
    ea = run.font._rPr.find(qn("a:ea"))
    assert ea is not None, "没有 a:ea —— 中文会走字体回退"
    assert ea.get("typeface") == CJK_FONT


def test_pptx_reopens_without_media_or_masters_being_broken() -> None:
    """能打开 ≠ 没坏。zip 里少了 theme / master，PowerPoint 会报"需要修复"。"""
    import zipfile

    raw = render_pptx(_plan())
    names = set(zipfile.ZipFile(io.BytesIO(raw)).namelist())
    assert "ppt/presentation.xml" in names
    assert "ppt/slideMasters/slideMaster1.xml" in names
    assert "ppt/theme/theme1.xml" in names
    assert sum(n.startswith("ppt/slides/slide") for n in names) == 6


def test_pptx_slide_size_declaration_matches_its_dimensions() -> None:
    """`<p:sldSz>` 的 `type` 必须与 `cx`/`cy` 一致。

    ★ 这条钉的是一次**真实故障**（2026-10-12）：`python-pptx` 的
    `slide_width/height` setter **只写 `cx`/`cy`，不动 `type`**，而模板默认的
    `type` 是 `screen4x3`。上一版用 `Inches(13.333)` 把尺寸改成 16:9，于是文件里
    变成「**16:9 的尺寸 + 4:3 的声明**」——一个自相矛盾的 `sldSz`。

    ⚠️ **为什么它能活很久**：LibreOffice、python-pptx 都容忍这种矛盾，
    zip 完整、XML 合法、能转 PDF，所有"常规检查"都是绿的；
    而**桌面版 PowerPoint 更严**，症状是「下载下来打不开」，从代码上看不出问题。

    所以这里断言的是**外部契约**（标准 16:9 的精确 EMU + 与之匹配的 `type`），
    不是我们自己的常量——常量改了它也该红。
    """
    import zipfile
    from xml.etree import ElementTree as ET

    raw = render_pptx(_plan())
    xml = zipfile.ZipFile(io.BytesIO(raw)).read("ppt/presentation.xml")
    sld_sz = ET.fromstring(xml).find(
        "{http://schemas.openxmlformats.org/presentationml/2006/main}sldSz"
    )
    assert sld_sz is not None, "presentation.xml 里没有 sldSz"

    cx, cy = int(sld_sz.get("cx")), int(sld_sz.get("cy"))
    declared = sld_sz.get("type")

    # 1) 必须是标准 16:9 的**精确** EMU（`Inches(13.333)` 会少 305）
    assert (cx, cy) == (12192000, 6858000), (
        "幻灯片尺寸不是标准 16:9：cx=%d cy=%d" % (cx, cy)
    )
    # 2) 声明必须与尺寸一致，不许留着模板的 screen4x3
    assert declared == "screen16x9", (
        "sldSz 声明与尺寸不符：尺寸是 16:9 而 type=%r。"
        "python-pptx 改尺寸时不会更新 type，必须显式设置。" % declared
    )


# ── 分发 ───────────────────────────────────────────────────────

def test_render_returns_bytes_and_a_sane_filename_for_every_format() -> None:
    plan = _plan()
    # markdown 是**纯文本**，几百字节就对了；docx/pptx 是 zip，
    # 光空的骨架就有几 KB。所以门槛分开定——用一个数字卡两者，
    # 要么放过坏掉的 pptx，要么天天在 markdown 上误报。
    floors = {"markdown": 200, "docx": 5000, "pptx": 5000}
    for key, floor in floors.items():
        out = render(plan, key)
        assert isinstance(out.data, bytes) and len(out.data) > floor, key
        assert out.media_type
        assert out.filename.endswith((".md", ".docx", ".pptx"))


def test_render_accepts_the_names_teachers_would_type() -> None:
    plan = _plan()
    assert render(plan, ".PPTX").filename.endswith(".pptx")
    assert render(plan, "md").filename.endswith(".md")
    assert render(plan, "markdown").filename.endswith(".md")


def test_unknown_format_raises_instead_of_falling_back_to_markdown() -> None:
    """★ 老师点了「导出 ppt」却拿到一份 `.md`，比明确报错糟糕得多。"""
    with pytest.raises(ValueError, match="不支持的导出格式"):
        render(_plan(), "pdf")


# ── 文件名 ─────────────────────────────────────────────────────

def test_suggest_filename_sanitizes_illegal_characters() -> None:
    """标题里出现 `/` 的话，浏览器会把它当路径分隔符。"""
    name = suggest_filename(_plan(title='第 3 章：词法/语法 <分析>'), "pptx")
    assert name == "第3周-第 3 章：词法_语法 _分析_.pptx"


def test_suggest_filename_truncates_a_very_long_title() -> None:
    name = suggest_filename(_plan(title="长" * 200), "docx")
    assert name.startswith("第3周-长")
    assert len(name) < 60, "文件名太长会被某些系统截断到认不出来"


def test_content_disposition_encodes_chinese_with_rfc_5987() -> None:
    """★ 只写 `filename="第3周.pptx"` 的话浏览器拿到的是乱码文件名。

    HTTP 头是 latin-1 的，中文**必须**走 `filename*=UTF-8''...`。
    """
    header = content_disposition("第3周-词法分析.pptx")

    assert "filename*=UTF-8''" in header
    assert "%E7%AC%AC3%E5%91%A8" in header          # "第3周" 的 UTF-8 百分号编码
    # ASCII 退路要给，且**不能**含非 latin-1 字符，否则 Starlette 编码响应头时就炸
    fallback = header.split('filename="')[1].split('"')[0]
    assert fallback.isascii(), fallback
    assert fallback.endswith(".pptx")


def test_content_disposition_keeps_a_usable_name_when_fully_chinese() -> None:
    """全中文标题也要有个非空的 ASCII 退路，不能变成 `""`。"""
    fallback = content_disposition("教案.pptx").split('filename="')[1].split('"')[0]
    assert fallback == "__.pptx"


# ── 「零依赖」是 markdown 的性质，只能在子进程里验 ────────────────

_PROBE = r'''
import sys, json
BLOCKED = ("pptx", "docx", "lxml", "PIL", "onnxruntime", "numpy")

class Blocker:
    def find_module(self, name, path=None):
        return self.find_spec(name, path)
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"blocked by test: {name}")
        return None

sys.meta_path.insert(0, Blocker())

from contracts.lesson import LessonPlan
from contracts.homework import QACitation
from edge.export import render_markdown, render_pptx, EXPORTS

plan = LessonPlan(
    lesson_id="C-1:W1", course_id="C-1", week=1, title="引论",
    citations=[QACitation(source_doc_id="d", source_title="教材",
                          locator="p.1", snippet="s")],
)
out = {"markdown_len": len(render_markdown(plan)), "pptx_error": None}
try:
    render_pptx(plan)
except ImportError as exc:
    out["pptx_error"] = str(exc)
out["exports"] = sorted(EXPORTS)
print(json.dumps(out, ensure_ascii=False))
'''


@pytest.fixture(scope="module")
def bare_result() -> dict:
    env = {
        "PYTHONPATH": str(ROOT),
        "PYTHONIOENCODING": "utf-8",
        "GONGZHI_DATA_DIR": str(ROOT / ".pytest-data-export"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE], capture_output=True, text=True,
        encoding="utf-8", env=env, cwd=str(ROOT), timeout=120,
    )
    if proc.returncode != 0:
        pytest.fail(f"探针失败（多半是顶层 import 了渲染库）:\n{proc.stderr}")
    return json.loads(proc.stdout)


def test_markdown_works_without_any_rendering_library(bare_result) -> None:
    """★ 渲染库没装时，**页面预览照样有得看**。"""
    assert bare_result["markdown_len"] > 20


def test_rendering_libraries_are_imported_inside_functions(bare_result) -> None:
    """★ 顶层 `import pptx` 会让「没有模型栈的机器上应用照常起」这条约定失效。

    正确行为是**调用到才炸**（而且炸出来的是可捕获的 `ImportError`，
    路由层据此回 503），不是 import `edge.export` 的时候就炸。
    """
    assert bare_result["pptx_error"] is not None, "pptx 居然渲染成功了？"
    assert "pptx" in bare_result["pptx_error"]
    # 分发表本身不依赖渲染库，所以永远能列出来给前端做下拉框
    assert bare_result["exports"] == ["docx", "markdown", "pptx"]
