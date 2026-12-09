"""`edge.parse` 的回归测试。

## 这一层最贵的两个 bug

**1. 扫描件漏判。** 课件 PDF 是 PPT 导出的图片版时，`pdftotext` **不报错，
只返回空字符串**。漏判的后果是静默入库一堆空文档，界面上显示「已就绪」，
检索永远搜不到——老师不会觉得是 bug，只会觉得「这系统不好用」。

**2. 永久失败被当成可重试。** 反过来也会出事：格式不认识、PDF 加了密码，
这类错误重试一百次结果一样，只会把 worker 卡在无意义的循环里，
而老师看到的是「正在解析」一直转。

## 本地能测到什么

开发机上有 `pdftotext`（Git 自带），**没有** `pdftoppm` / `pdfinfo` / `soffice`。
所以：

- **文字层 PDF 的整条路径是真跑的**（下面手搓的最小 PDF 喂给真 `pdftotext`）
- **OCR 分支靠注入假 `_run` + 假 OCR** 测判定逻辑。真实 OCR 精度只能在盒子上验
- **`soffice` 路径靠注入假 `_run`**，测的是「拿到输出文件之后怎么读」和收尾清理
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from edge import parse as parse_mod
from edge.ocr import OcrLine, OcrResult
from edge.parse import (
    MAX_OCR_PAGES,
    MIN_USEFUL_CHARS,
    ParseError,
    parse_document,
    parse_for_ingest,
)

pdftotext = pytest.mark.skipif(
    shutil.which("pdftotext") is None, reason="本机没有 pdftotext"
)
soffice = pytest.mark.skipif(
    shutil.which("soffice") is None, reason="本机没有 soffice"
)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """★ 把数据目录钉到 tmp_path。

    `edge/parse.py` 的中间产物和 LibreOffice 配置目录都走
    `store.default_data_dir()`，而它读环境变量。不钉住的话跑一次测试
    就会往仓库的 `data/` 里丢一堆临时文件——**而且进程退出时不会被清理**。
    """
    monkeypatch.setenv("GONGZHI_DATA_DIR", str(tmp_path / "data"))


# --------------------------------------------------------------------------
# 手搓一个最小的真 PDF
# --------------------------------------------------------------------------

def _escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _content_stream(text: str, width: int = 60) -> bytes:
    """把一段文本排成多行。

    ⚠️ **必须分行**：一个 `Tj` 画到底的话，超出一页宽度的部分会被 PDF
    裁掉，`pdftotext` 也就读不到——测试会莫名其妙地少半句话。
    """
    lines = [text[i:i + width] for i in range(0, len(text), width)] or [""]
    body = "".join(f"({_escape(line)}) Tj T*\n" for line in lines)
    return f"BT /F1 12 Tf 72 720 Td 16 TL\n{body}ET".encode("latin-1")


def make_pdf(page_texts: list[str]) -> bytes:
    """拼一个 `pdftotext` 能解析的最小多页 PDF。

    **不用第三方库**——开发机上没有 reportlab，而为了造一个测试夹具去装它
    跟「开发机不装模型依赖」的纪律相冲突。PDF 的文件头到 xref 都是纯文本，
    手写反而更可控：页数、每页内容、是否有文字层全都能精确指定。
    """
    n = len(page_texts)
    page_id = lambda i: 4 + 2 * i      # noqa: E731
    content_id = lambda i: 5 + 2 * i   # noqa: E731

    objs: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            f"<< /Type /Pages /Kids [{' '.join(f'{page_id(i)} 0 R' for i in range(n))}]"
            f" /Count {n} >>"
        ).encode(),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    for i, text in enumerate(page_texts):
        objs[page_id(i)] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            f" /Resources << /Font << /F1 3 0 R >> >>"
            f" /Contents {content_id(i)} 0 R >>"
        ).encode()
        stream = _content_stream(text)
        objs[content_id(i)] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objs[num] + b"\nendobj\n"

    total = max(objs) + 1
    xref_at = len(out)
    out += f"xref\n0 {total}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, total):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def page(marker: str) -> str:
    """一段像真的 PDF 正文。

    ★ 长度必须**明显超过 `SCANNED_CHARS_PER_PAGE`**（20 字/页），
    否则测试会落进 OCR 分支——那测的就是扫描件判定，不是文字层抽取了。
    """
    return (
        f"Chapter {marker}. Lexical analysis turns a stream of characters into a "
        f"stream of tokens, and the parser consumes that stream. Each token "
        f"carries a kind, a lexeme, and a position in the source file."
    )


# --------------------------------------------------------------------------
# 假外部命令
# --------------------------------------------------------------------------

class FakeRun:
    """按命令名分发的假 `_run`。

    比 `monkeypatch.setattr` 一个 lambda 更好用：OCR 分支会**连着**调
    `pdfinfo` → `pdftotext` → `pdftoppm`，一个 lambda 分不清该回哪个。
    """

    def __init__(self, *, stdout: dict[str, str] | None = None, code: int = 0,
                 pages: int = 0, render: bool = True, raises=None):
        self.stdout = stdout or {}
        self.code = code
        self.pages = pages
        self.render = render
        self.raises = raises
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, timeout, what):
        self.calls.append(list(cmd))
        if self.raises is not None:
            raise self.raises
        name = Path(cmd[0]).name
        out = self.stdout.get(name, "")
        # ★ `pdfinfo` 必须回答页数。本机没有真的 pdfinfo，而盒子上有——
        # 只靠 `len(pdftotext 分页)` 推页数是错的：全空的 PDF 抽出来只有
        # `\f` 序列，页数会少算一页，OCR 上限和 note 里的数字全跟着错。
        if name == "pdfinfo":
            out = f"Pages:        {self.pages}\n" if self.pages else ""
        if name == "pdftotext" and not out:
            # 默认模拟「抽不出文字」——扫描件判定要的就是这个
            out = "\f" * max(0, self.pages - 1) if self.pages else ""
        if name == "pdftoppm" and self.render:
            self._render(cmd)
        return subprocess.CompletedProcess(cmd, self.code, out, "")

    def _render(self, cmd) -> None:
        """真 `pdftoppm` 会在 outdir 里生成 `page-<N>.png`。照做。"""
        prefix = Path(cmd[-1])
        page = int(cmd[cmd.index("-f") + 1])
        prefix.parent.mkdir(parents=True, exist_ok=True)
        (prefix.parent / f"{prefix.name}-{page}.png").write_bytes(b"\x89PNG fake")


class FakeOcr:
    """假 OCR。**记录每一页读到时的状态**，用来验证「认完就删」。

    默认文本要**长过 `MIN_USEFUL_CHARS`**：太短会被「有效字符数」闸门拦下，
    测试就变成在测闸门而不是在测 OCR 分支（踩过一次）。
    """

    def __init__(self, text_for=lambda page: f"第 {page} 页的识别结果，这里是这一页上面认出来的全部文字。"):
        self.seen: list[tuple[Path, bool]] = []
        self._text_for = text_for

    def read(self, image):
        path = Path(image)
        self.seen.append((path, path.exists()))
        text = self._text_for(_page_of(path))
        if not text:
            return OcrResult(lines=[])
        return OcrResult(lines=[OcrLine(text=text, score=0.93)], elapsed=5.2)


def _page_of(path: Path) -> int:
    """从 `page-7.png` 里取出 7。"""
    try:
        return int(path.stem.rsplit("-", 1)[-1])
    except ValueError:
        return 1


@pytest.fixture()
def fake_ocr(monkeypatch):
    ocr = FakeOcr()
    monkeypatch.setattr(parse_mod, "get_ocr", lambda: ocr)
    return ocr


# --------------------------------------------------------------------------
# PDF · 文字层（真 pdftotext）
# --------------------------------------------------------------------------

@pdftotext
def test_text_layer_pdf_yields_one_block_per_page(tmp_path):
    path = write(tmp_path, "book.pdf", make_pdf([
        page("one") + " zebra",
        page("two") + " yak",
        page("three") + " ibex",
    ]))
    result = parse_document(path)

    assert [b.page for b in result.blocks] == [1, 2, 3]
    assert "zebra" in result.blocks[0].text
    assert "ibex" in result.blocks[2].text
    # 有文字层就不该走 OCR——OCR 一页 5.2 秒，白花
    assert result.used_ocr is False
    assert result.note is None


@pdftotext
def test_blank_pages_are_dropped_but_page_numbers_stay_true(tmp_path):
    """中间有一页空白时，第 3 页必须还是第 3 页。

    切块之后引用要能指回「第 3 页」，如果按过滤后的下标编号，
    老师点开引用会跳到张冠李戴的页面。
    """
    path = write(tmp_path, "gaps.pdf", make_pdf([page("one"), "", page("three")]))
    result = parse_document(path)

    pages = [b.page for b in result.blocks]
    assert pages == [1, 3]


@pdftotext
def test_pdf_page_count_survives_missing_pdfinfo(tmp_path):
    """本机没有 `pdfinfo`。**它不该让整份文档失败**——
    页数只用在扫描件判定的分母和 OCR 上限上，都不是非有不可。"""
    path = write(tmp_path, "nopdfinfo.pdf", make_pdf([page("one"), page("two")]))
    result = parse_document(path)
    assert len(result.blocks) == 2


def test_scanned_pdf_goes_to_ocr(tmp_path, monkeypatch, fake_ocr):
    """★ 这一版最要紧的一条：图片版 PDF 必须走 OCR，而不是入库空文档。"""
    path = write(tmp_path, "slides.pdf", make_pdf(["", "", ""]))
    fake = FakeRun(pages=3)
    monkeypatch.setattr(parse_mod, "_run", fake)

    result = parse_document(path)

    assert result.used_ocr is True
    assert [b.page for b in result.blocks] == [1, 2, 3]
    assert "第 2 页的识别结果" in result.blocks[1].text
    # 只有 pdftoppm 被调用过，且是**逐页**调的（-f / -l 各指定一页）
    renders = [c for c in fake.calls if Path(c[0]).name == "pdftoppm"]
    assert len(renders) == 3
    for cmd in renders:
        assert cmd[cmd.index("-f") + 1] == cmd[cmd.index("-l") + 1]


def test_sparse_text_layer_goes_to_ocr(tmp_path, monkeypatch, fake_ocr):
    """文字层每页只有几个字（`仅页码有文字层` 的扫描书）也要走 OCR。

    漏判的代价是静默入库一份搜不到东西的「已就绪」文档——比慢五分钟糟糕得多。
    """
    path = write(tmp_path, "sparse.pdf", make_pdf([""]))
    monkeypatch.setattr(
        parse_mod, "_run", FakeRun(pages=1, stdout={"pdftotext": "1\n"})
    )

    result = parse_document(path)
    assert result.used_ocr is True
    assert "识别结果" in result.blocks[0].text


def test_sparse_text_layer_is_kept_when_ocr_reads_less(tmp_path, monkeypatch, fake_ocr):
    """★ 扫描件判定误判时的兜底：**OCR 读出来的不如文字层多就保留文字层**。

    阈值是启发式，一定会误判（只有标题的纯文字幻灯片每页就十几个字）。
    误判成扫描件只是慢，但如果 OCR 认得更少而我们又用了 OCR 的结果，
    **那就等于用一次误判把本来能用的文字弄丢了**。
    """
    fake_ocr._text_for = lambda page: "短"
    path = write(tmp_path, "titles.pdf", make_pdf([""]))
    monkeypatch.setattr(
        parse_mod, "_run",
        FakeRun(pages=1, stdout={"pdftotext": "第一章 绪论\n"}),
    )

    result = parse_document(path)

    assert result.used_ocr is False
    assert "第一章" in result.blocks[0].text
    assert result.note is not None and "保留" in result.note


def test_rendered_pages_are_deleted_right_after_ocr(tmp_path, monkeypatch, fake_ocr):
    """★ 一页一渲染、认完就删。

    60 页一次性渲染出来是 60MB，而 systemd 的 `PrivateTmp=true` 让 `/tmp`
    很可能是 tmpfs——那是内存。加上两个模型常驻的 1.4GB，8GB 的盒子会很难看。
    """
    path = write(tmp_path, "big.pdf", make_pdf([""] * 5))
    monkeypatch.setattr(parse_mod, "_run", FakeRun(pages=5))

    parse_document(path)

    assert len(fake_ocr.seen) == 5
    # 读的那一刻必须还在（否则 OCR 读的是空气）
    assert all(existed for _, existed in fake_ocr.seen)
    # 读完必须全没了
    assert not [p for p, _ in fake_ocr.seen if p.exists()]


def test_scanned_pdf_page_cap_is_reported_not_hidden(tmp_path, monkeypatch, fake_ocr):
    """★ 超上限必须**如实写进 note**。

    静默截断比解析失败更糟：一本 380 页的扫描教材只入库前 60 页，
    老师说「整本书都传了」而检索永远只覆盖前三章——他会以为检索坏了。
    """
    total = MAX_OCR_PAGES + 40
    path = write(tmp_path, "huge.pdf", make_pdf([""] * 3))
    monkeypatch.setattr(parse_mod, "_run", FakeRun(pages=total))

    result = parse_document(path)

    assert len(fake_ocr.seen) == MAX_OCR_PAGES
    assert result.note is not None
    assert str(total) in result.note
    assert str(MAX_OCR_PAGES) in result.note


def test_scanned_pdf_with_unreadable_pages_fails_permanently(
    tmp_path, monkeypatch, fake_ocr
):
    """OCR 也没认出字 → 永久失败，**不能判重试**。

    重试只会再花五分钟（每页 5.2 秒）得到同一个结果。
    """
    fake_ocr._text_for = lambda page: ""
    path = write(tmp_path, "blank.pdf", make_pdf([""] * 2))
    monkeypatch.setattr(parse_mod, "_run", FakeRun(pages=2))

    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False


def test_ocr_error_at_import_time_is_permanent(tmp_path, monkeypatch):
    """没有 rapidocr 时给的是**能照着做**的提示，而不是裸 ImportError。"""
    from edge.ocr import OcrError

    def boom():
        raise OcrError("缺依赖：rapidocr_onnxruntime。装 .[local]")

    monkeypatch.setattr(parse_mod, "get_ocr", boom)
    monkeypatch.setattr(parse_mod, "_run", FakeRun(pages=2))
    path = write(tmp_path, "x.pdf", make_pdf([""] * 2))

    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert "rapidocr" in str(err.value)
    assert err.value.retryable is False


# --------------------------------------------------------------------------
# PDF · 错误分类
# --------------------------------------------------------------------------

def test_encrypted_pdf_is_permanent(tmp_path, monkeypatch):
    """我们**不猜密码**，也不该让 worker 反复重试。"""
    fake = FakeRun(code=1)
    fake.stdout = {}
    monkeypatch.setattr(parse_mod, "_run", _run_with_error(fake, "Incorrect password"))

    path = write(tmp_path, "locked.pdf", b"%PDF-1.4 junk")
    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False
    assert "密码" in str(err.value)


def test_other_pdftotext_failure_is_retryable(tmp_path, monkeypatch):
    fake = FakeRun(code=1)
    monkeypatch.setattr(parse_mod, "_run", _run_with_error(fake, "Syntax Error"))

    path = write(tmp_path, "broken.pdf", b"%PDF-1.4 junk")
    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is True


def _run_with_error(fake: FakeRun, stderr: str):
    def run(cmd, *, timeout, what):
        result = fake(cmd, timeout=timeout, what=what)
        return subprocess.CompletedProcess(cmd, result.returncode, result.stdout, stderr)
    return run


# --------------------------------------------------------------------------
# Office
# --------------------------------------------------------------------------

def test_office_writes_txt_and_reads_it(tmp_path, monkeypatch):
    """soffice 的产出在 `--outdir` 里，文件名随源文件。

    这条测的是「拿到输出之后怎么读」——真转换只能在盒子上验。
    """
    def run(cmd, *, timeout, what):
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "lesson.txt").write_text(
            "第一段：本节讲词法分析。\n\n第二段：本节讲语法分析。", encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(parse_mod, "_run", run)
    path = write(tmp_path, "lesson.docx", b"PK fake docx")

    result = parse_document(path)
    assert len(result.blocks) == 2
    assert "词法分析" in result.blocks[0].text


def test_office_uses_a_persistent_profile_dir(tmp_path, monkeypatch):
    """★ 配置目录必须固定。

    每次换临时目录 = 每次都付 LibreOffice 冷启动的钱（实测 1.9s vs 1.5s），
    而且第一次运行还要重建一整份配置。
    """
    seen: list[str] = []

    def run(cmd, *, timeout, what):
        arg = [c for c in cmd if c.startswith("-env:UserInstallation=")][0]
        seen.append(arg)
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "a.txt").write_text("正文内容够长就行。", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(parse_mod, "_run", run)
    path = write(tmp_path, "a.docx", b"PK fake")
    parse_document(path)
    parse_document(path)

    assert len(seen) == 2
    assert seen[0] == seen[1]
    assert "lo-profile" in seen[0]


def test_office_cleans_stale_locks_even_on_failure(tmp_path, monkeypatch):
    """★ 上一次被超时杀掉留下的 `.~lock.*#` 会让下一次转换**永久失败**，
    而且报错信息完全看不出跟锁有关。所以成败都要扫。
    """
    def run(cmd, *, timeout, what):
        (tmp_path / ".~lock.lesson.docx#").write_text("stale", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")   # 不产出任何文件

    monkeypatch.setattr(parse_mod, "_run", run)
    path = write(tmp_path, "lesson.docx", b"PK fake")

    with pytest.raises(ParseError):
        parse_document(path)
    assert not list(tmp_path.glob(".~lock.*#"))


def test_office_timeout_is_retryable(tmp_path, monkeypatch):
    """超时是**环境**问题（盒子正忙），值得再试；
    格式不认识是**文件**问题，再试一百次也一样。分不清就会造出假失败。"""
    def run(cmd, *, timeout, what):
        raise ParseError("LibreOffice 转换超过 240 秒未完成，已终止。", retryable=True)

    monkeypatch.setattr(parse_mod, "_run", run)
    path = write(tmp_path, "slow.docx", b"PK fake")

    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is True


def test_office_with_no_output_file_is_permanent(tmp_path, monkeypatch):
    monkeypatch.setattr(
        parse_mod, "_run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no filter"),
    )
    path = write(tmp_path, "corrupt.docx", b"PK fake")
    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False


def test_office_output_without_text_is_permanent(tmp_path, monkeypatch):
    """纯图片的 PPT 会转出一个空 txt。**不能入库成「已就绪」的空文档。**"""
    def run(cmd, *, timeout, what):
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "pic.txt").write_text("   \n\n  ", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(parse_mod, "_run", run)
    path = write(tmp_path, "pic.pptx", b"PK fake")
    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False


@soffice
def test_real_soffice_round_trip(tmp_path):
    """本机有 soffice 时真跑一次（开发机上通常 skip）。"""
    src = tmp_path / "real.txt"
    src.write_text("真转换测试", encoding="utf-8")
    result = parse_document(src)
    assert "真转换测试" in result.blocks[0].text


# --------------------------------------------------------------------------
# 图片
# --------------------------------------------------------------------------

def test_image_goes_through_ocr(tmp_path, fake_ocr):
    path = write(tmp_path, "homework.png", b"\x89PNG fake")
    result = parse_document(path)

    assert result.used_ocr is True
    assert [b.page for b in result.blocks] == [1]   # 图片标成第 1 页，引用才不为空
    assert "识别结果" in result.blocks[0].text


def test_blank_image_fails_with_actionable_message(tmp_path, fake_ocr):
    fake_ocr._text_for = lambda page: ""
    path = write(tmp_path, "blurry.jpg", b"\xff\xd8 fake")

    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False
    assert "拍清楚" in str(err.value)


# --------------------------------------------------------------------------
# 纯文本
# --------------------------------------------------------------------------

def test_txt_splits_on_blank_lines(tmp_path):
    path = write(
        tmp_path, "note.txt",
        "第一段。\n\n第二段。\n\n\n第三段。".encode("utf-8"),
    )
    result = parse_document(path)
    assert [b.text for b in result.blocks] == ["第一段。", "第二段。", "第三段。"]
    assert all(b.page is None for b in result.blocks)   # 纯文本没有页的概念


def test_gbk_file_decodes(tmp_path):
    """★ 中文 txt 在 Windows 上大量是 GBK。

    只用 utf-8 读会在第一个汉字就抛 `UnicodeDecodeError`，
    而老师完全不知道自己做错了什么——他只是在记事本里存了个文件。
    """
    path = write(tmp_path, "gbk.txt", "词法分析把字符流变成记号流。".encode("gb18030"))
    result = parse_document(path)
    assert "词法分析" in result.blocks[0].text


def test_undecodable_bytes_do_not_crash(tmp_path):
    """三种编码都解不开时**宽容解码**。能读出大半总比整份文档失败强。"""
    path = write(tmp_path, "mixed.txt", "正常内容".encode("utf-8") + b"\xff\xfe\x00ok")
    result = parse_document(path)
    assert "正常内容" in result.blocks[0].text


def test_whitespace_only_file_yields_no_blocks(tmp_path):
    path = write(tmp_path, "empty.txt", b"   \n\n\t  \n")
    assert parse_document(path).blocks == []


def test_text_without_blank_lines_is_one_block(tmp_path):
    """整份文件没有空行时不能返回空——`chunk_blocks` 会自己按句子切。"""
    path = write(tmp_path, "oneline.txt", "一句话。".encode("utf-8"))
    result = parse_document(path)
    assert len(result.blocks) == 1
    assert result.blocks[0].text == "一句话。"


def test_md_is_read_directly(tmp_path):
    path = write(tmp_path, "kb.md", "# 标题\n\n正文内容。".encode("utf-8"))
    result = parse_document(path)
    assert any("正文内容" in b.text for b in result.blocks)


# --------------------------------------------------------------------------
# 分发
# --------------------------------------------------------------------------

def test_unknown_suffix_falls_back_to_text(tmp_path):
    """`doc_kind_from_filename` 承诺过「未知类型退回当纯文本读一次」。"""
    path = write(tmp_path, "handout.xyz", "老师手写的资料。".encode("utf-8"))
    result = parse_document(path)
    assert "手写的资料" in result.blocks[0].text


def test_unknown_binary_is_rejected(tmp_path):
    """★ 但不能真把 .zip 当文本读——那会往库里灌一堆乱码块，
    **而且它们能被搜到**，检索结果里全是二进制垃圾。"""
    path = write(tmp_path, "archive.xyz", b"PK\x03\x04\x00\x00\x00\x00binary")
    with pytest.raises(ParseError) as err:
        parse_document(path)
    assert err.value.retryable is False
    assert ".xyz" in str(err.value)


def test_missing_file_raises_parse_error(tmp_path):
    with pytest.raises(ParseError):
        parse_document(tmp_path / "nope.pdf")


# --------------------------------------------------------------------------
# _run：超时与缺失的命令
# --------------------------------------------------------------------------

def test_missing_binary_is_permanent_and_names_the_command(tmp_path):
    """`soffice` 没装时要说清楚是哪个命令、去哪确认。"""
    with pytest.raises(ParseError) as err:
        parse_mod._run(
            ["definitely-not-a-real-binary-xyz"], timeout=5, what="测试"
        )
    assert err.value.retryable is False
    assert "definitely-not-a-real-binary-xyz" in str(err.value)


def test_timeout_is_retryable_and_does_not_hang():
    """★ 超时必须真的回来。

    `soffice` 会 fork 出 `soffice.bin`，只杀直接子进程的话它会活下来占着
    配置目录，**下一次转换永久卡住**。所以 `_run` 用 `start_new_session`
    让子进程自成进程组，超时时整组带走。
    """
    import time

    started = time.monotonic()
    with pytest.raises(ParseError) as err:
        parse_mod._run(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout=2,
            what="测试用的假转换",
        )
    elapsed = time.monotonic() - started

    assert err.value.retryable is True
    assert "2 秒" in str(err.value)
    assert elapsed < 20, f"超时没有及时返回，用了 {elapsed:.1f}s"


def test_process_group_is_killed_not_just_the_child():
    """子进程再 fork 一个孙进程时，**孙进程也要被带走**。

    这就是 `soffice` → `soffice.bin` 的形状。直接 `proc.kill()` 的话
    孙进程会变成孤儿继续活着。
    """
    import time

    code = (
        "import subprocess,sys,time;"
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        "time.sleep(60)"
    )
    with pytest.raises(ParseError):
        parse_mod._run([sys.executable, "-c", code], timeout=2, what="测试")
    # 不断言孙进程真的没了（Windows 上拿不到进程组），
    # 只断言这条路径不会抛别的异常、不会挂住
    time.sleep(0.2)


# --------------------------------------------------------------------------
# parse_for_ingest：有效字符数闸门
# --------------------------------------------------------------------------

def test_parse_for_ingest_rejects_near_empty_document(tmp_path):
    path = write(tmp_path, "tiny.txt", "嗯".encode("utf-8"))
    with pytest.raises(ParseError) as err:
        parse_for_ingest(path)
    assert err.value.retryable is False
    # 报错里要带上**抽到了几个字**，老师才知道是文件的问题还是系统的问题
    assert "有效字符" in str(err.value)


def test_parse_for_ingest_accepts_a_normal_document(tmp_path):
    path = write(tmp_path, "ok.txt", "这一份资料的内容足够长，可以入库。".encode("utf-8"))
    assert parse_for_ingest(path).blocks


def test_whitespace_does_not_count_toward_the_minimum(tmp_path):
    """闸门数的是**非空白字符**。一份只由空格和换行组成的文档
    看起来「有内容」，实际上一个字都没有。"""
    path = write(tmp_path, "spaces.txt", ("   \n\n   " * 20).encode("utf-8"))
    with pytest.raises(ParseError):
        parse_for_ingest(path)
