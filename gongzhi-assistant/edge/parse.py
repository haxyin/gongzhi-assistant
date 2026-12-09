"""文档解析 —— 把上传的原始文件变成一串 `TextBlock`。

## 一个 Python 包都不装

盒子上一开始就有 `pdftotext` / `pdftoppm` / `pdfinfo`（poppler）和
`libreoffice`（`soffice`，实测冷启 1.9s / 热启 1.5s）。解析全部走这两个外部工具，
**不引入任何 Python 解析库**——pypdf / python-docx / pdfplumber 每一个都会
在 8GB 的盒子上多压一份内存，而它们能做的事这两个工具都能做。

## ★ 扫描件判定是这一层最要紧的一件事

课件 PDF 经常是 PPT 导出的**图片版**：每一页都是一张截图。`pdftotext` 对这种
文件**不报错，只是返回空字符串**。不判这一步，老师传的课件会静默入库成
一堆空文档——检索永远搜不到，而界面上显示「已就绪」。

判定方式见 `SCANNED_CHARS_PER_PAGE`：抽出来的**非空白字符数**低于
「页数 × 20」就改走 OCR。

## ★ 中间产物绝不落 `/tmp`

systemd 单元里开了 `PrivateTmp=true`，`/tmp` 很可能是 tmpfs——**那是内存**。
`pdftoppm` 一页 200 DPI 的 PNG 约 1MB，60 页就是 60MB 内存，加上两个模型
常驻的 1.4GB，8GB 的盒子会很难看。

所以渲染页图落在数据目录下的 `tmp/`（磁盘，234GB 随便用），
而且**一页一渲染、认完就删**，峰值磁盘占用是一页而不是一本。

## 超时与进程组

`soffice` 会 fork 出 `soffice.bin`。`subprocess.run(timeout=)` 只杀直接子进程，
`soffice.bin` 会活下来占着用户配置目录，**下一次转换就永久卡住**。
所以 `_run()` 用 `start_new_session=True` 让子进程自成进程组，
超时时 `os.killpg` 整组带走。这不是洁癖，是不这么做就会需要人上盒子手杀进程。
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .chunk import TextBlock
from .ocr import OcrError, get_ocr
from .store import default_data_dir
from .textio import decode_text

# ── 外部命令的超时。**每一个都必须有** ───────────────────────────────
# 解析跑在后台 worker 里，卡住不会影响老师用界面，但会永久占住那个 worker，
# 后面的文档全部排队。宁可判失败让老师重传。
PDFINFO_TIMEOUT = 20
PDFTOTEXT_TIMEOUT = 180
PDFTOPPM_TIMEOUT = 120        # 单页渲染，正常 50ms 左右
SOFFICE_TIMEOUT = 240         # 大 pptx 转换可能要一两分钟

# ── 扫描件判定 ──────────────────────────────────────────────────────
# 每页非空白字符数低于这个值就认为「抽不出文字」。真正的文本版 PDF
# 每页至少几百字；PPT 导出的图片版是 0。20 这个值留了很大余量，
# 因为**误判成扫描件的代价（慢）远小于漏判的代价（静默入库空文档）**——
# 一个「只有页码有文字层」的扫描书，每页正好几个字符，阈值低了就漏判。
#
# 代价是真会误判（只有标题的纯文字幻灯片每页就十几个字）。误判的兜底
# 在 `_ocr_pdf` 末尾：识别结果不如文字层多就保留文字层。
# **所以这里可以放心取保守值，不必反复调。**
SCANNED_CHARS_PER_PAGE = 20

# 整份文档抽到的有效字符低于这个数就判失败。
# 与其入库一个搜不到任何东西的「已就绪」文档，不如如实告诉老师没抽出文字。
MIN_USEFUL_CHARS = 10

# ── OCR 分支的上限 ──────────────────────────────────────────────────
# 实测 5.2 秒/页。60 页 = 5 分钟，后台跑可以接受；
# 再往上（一本 300 页的扫描教材 = 26 分钟）就该让老师知道「只解析了前 N 页」，
# 而不是默默跑半小时然后入库一本不完整的书。
MAX_OCR_PAGES = 60
OCR_DPI = 200

# 能直读的纯文本
_TEXT_SUFFIXES = frozenset({".txt", ".md"})
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp"})
# 交给 soffice 的。★ 必须串行：LibreOffice 共用一份用户配置
_OFFICE_SUFFIXES = frozenset({".doc", ".docx", ".ppt", ".pptx", ".odt", ".rtf"})


class ParseError(RuntimeError):
    """解析失败。

    `retryable` 决定 worker 判不判重试：`soffice` 超时、磁盘临时写不进去
    值得再试一次；格式不认识、PDF 加密了、抽不出文字，再试一百次也一样。
    **分不清这两类就会造出「重试到 attempts 上限」的假失败**，
    老师看着一份完全健康的文档被判 FAILED。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class ParseResult:
    """解析结果 + **要如实告诉老师的备注**。

    `note` 不是调试信息，是界面要显示的东西：「这份是扫描件，走了 OCR」
    「超过 60 页，只解析了前 60 页」。**静默截断比解析失败更糟**——
    老师会以为整本书都能搜到。
    """

    blocks: list[TextBlock] = field(default_factory=list)
    note: str | None = None
    used_ocr: bool = False


# --------------------------------------------------------------------------
# 外部命令
# --------------------------------------------------------------------------

def _kill_group(proc: subprocess.Popen) -> None:
    """把整个进程组带走。见模块 docstring 里 `soffice.bin` 那段。

    ⚠️ `os.killpg` 是 **POSIX 专有**的，Windows 上根本没有这个属性。
    不加判断的话开发机上跑一次超时用例就是 `AttributeError`——
    而报错信息完全看不出跟「超时」有关。生产只在 Linux，但测试在 Windows 跑。
    """
    if hasattr(os, "killpg") and hasattr(os, "getpgid"):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
    else:  # pragma: no cover - 只在开发机上走到
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
        pass


def _run(cmd: list[str], *, timeout: float, what: str) -> subprocess.CompletedProcess:
    """跑一个外部命令。**每个调用都必须给 timeout**。

    `text=True` 配 `errors="replace"`：`pdftotext` 遇到编码坏掉的 PDF 会吐
    非法字节，默认的严格解码会在这里抛 `UnicodeDecodeError`——
    那个异常看不出跟 PDF 有任何关系，排查起来很费劲。
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            # ★ 自成进程组，超时才能整组杀掉
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise ParseError(
            f"系统里找不到 `{cmd[0]}`。盒子上本该自带（poppler-utils / libreoffice），"
            f"用 `which {cmd[0]}` 确认一下。",
            retryable=False,
        ) from exc

    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise ParseError(
            f"{what}超过 {int(timeout)} 秒未完成，已终止。", retryable=True
        ) from None

    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _scratch_dir() -> Path:
    """中间产物目录。**在数据目录下，不在 `/tmp`**——见模块 docstring。"""
    root = default_data_dir() / "tmp"
    root.mkdir(parents=True, exist_ok=True)
    return root


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def parse_document(path: Path | str) -> ParseResult:
    """按扩展名分发。**这是解析层唯一的入口。**

    未知扩展名会退回「当纯文本读一次」（`doc_kind_from_filename` 的 docstring
    承诺过这件事）。但**二进制文件要先拦掉**——把 .zip 当文本读会往库里灌
    一堆乱码块，而且它们能被搜索到。
    """
    path = Path(path)
    if not path.is_file():
        raise ParseError(f"文件不存在：{path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _parse_pdf(path)
    if suffix in _IMAGE_SUFFIXES:
        return _parse_image(path)
    if suffix in _OFFICE_SUFFIXES:
        return _parse_office(path)
    if suffix in _TEXT_SUFFIXES:
        return ParseResult(blocks=_read_text_blocks(path))

    if _looks_binary(path):
        raise ParseError(
            f"不认识的格式 `{suffix or '（无扩展名）'}`，而且不是纯文本。"
            f"目前支持 PDF / Word / PPT / ODT / RTF / 图片 / txt / md。",
            retryable=False,
        )
    return ParseResult(blocks=_read_text_blocks(path))


def _looks_binary(path: Path, probe: int = 8192) -> bool:
    """靠前 8KB 里有没有 NUL 判断。**只读文件头**，不把整个文件读进内存。"""
    with path.open("rb") as fh:
        return b"\x00" in fh.read(probe)


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

_PAGES_RE = re.compile(r"^Pages:\s+(\d+)\s*$", re.MULTILINE)


def _pdf_page_count(path: Path) -> int | None:
    """`pdfinfo` 问页数。**单独设短超时**——它只是元数据，不该拖慢主流程。

    拿不到就返回 `None`：页数只用于两个地方（扫描件判定的分母、OCR 页数上限），
    都不是非有不可。为它失败整份文档不值得。
    """
    try:
        result = _run(
            ["pdfinfo", str(path)], timeout=PDFINFO_TIMEOUT, what="读取 PDF 信息"
        )
    except ParseError:
        return None
    if result.returncode != 0:
        return None
    match = _PAGES_RE.search(result.stdout or "")
    return int(match.group(1)) if match else None


def _parse_pdf(path: Path) -> ParseResult:
    """先试抽文字层，抽不出来才 OCR。**顺序不能反**：
    OCR 一页 5.2 秒，而 `pdftotext` 一本书不到一秒。"""
    result = _run(
        ["pdftotext", "-layout", str(path), "-"],
        timeout=PDFTOTEXT_TIMEOUT,
        what="抽取 PDF 文字层",
    )

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        # 加密 PDF 是永久失败：我们没有密码，也不该猜
        if "password" in err.lower():
            raise ParseError("这份 PDF 加了密码，无法读取。", retryable=False)
        raise ParseError(
            f"pdftotext 读取失败（退出码 {result.returncode}）：{err[:200]}",
            retryable=True,
        )

    pages = (result.stdout or "").split("\f")
    # pdftotext 每页之间放一个 \f；末尾那一个是多余的
    if pages and not pages[-1].strip():
        pages.pop()

    blocks = [
        TextBlock(text=text, page=i + 1)
        for i, text in enumerate(pages)
        if text.strip()
    ]

    known_pages = _pdf_page_count(path)
    total = known_pages or len(pages) or 1
    content_chars = sum(len(re.sub(r"\s", "", b.text)) for b in blocks)

    if blocks and content_chars >= SCANNED_CHARS_PER_PAGE * total:
        return ParseResult(blocks=blocks)

    # 抽不出有意义的文字 → 当成扫描件走 OCR
    return _ocr_pdf(path, total, content_chars, blocks)


# 文字层稀疏的判定是**启发式**，一定有误判。真误判时的兜底见 `_ocr_pdf`。
_SPARSE_NOTE = (
    "这份 PDF 的文字层很稀疏，已按扫描件做了识别，"
    "但识别结果反而比原有文字层更少，所以保留了原来的文字。"
)


def _ocr_pdf(
    path: Path, total_pages: int, content_chars: int,
    text_blocks: list[TextBlock],
) -> ParseResult:
    """扫描件分支：逐页渲染 → OCR。**一页一删**，见模块 docstring。

    ★ `text_blocks` 不是给 OCR 用的，是**兜底**：`SCANNED_CHARS_PER_PAGE`
    是启发式阈值，一定会误判（比如只有标题的纯文字幻灯片，每页十几个字）。
    误判成扫描件只是慢，但如果 OCR 认出来的还不如文字层多，
    **那就等于用一次误判把本来能用的文字弄丢了**。
    所以最后比一下字符数，取多的那个。
    """
    limit = min(total_pages, MAX_OCR_PAGES)
    note = None
    if total_pages > MAX_OCR_PAGES:
        note = (
            f"这份 PDF 是扫描件，共 {total_pages} 页，"
            f"本版只解析了前 {MAX_OCR_PAGES} 页。"
        )

    try:
        ocr = get_ocr()
    except OcrError as exc:
        raise ParseError(str(exc), retryable=False) from exc

    blocks: list[TextBlock] = []
    scratch = Path(tempfile.mkdtemp(prefix="ocr-", dir=str(_scratch_dir())))
    try:
        for page in range(1, limit + 1):
            # ★ 逐页渲染：峰值磁盘占用是一页，不是整本
            out = _run(
                [
                    "pdftoppm", "-r", str(OCR_DPI), "-png",
                    "-f", str(page), "-l", str(page),
                    str(path), str(scratch / "page"),
                ],
                timeout=PDFTOPPM_TIMEOUT,
                what=f"渲染第 {page} 页",
            )
            rendered = sorted(scratch.glob("page*.png"))
            if not rendered:
                # 单页渲染失败不该带走整份文档——跳过这页，继续下一页
                if out.returncode != 0 and page == 1:
                    raise ParseError(
                        f"pdftoppm 无法渲染这份 PDF：{(out.stderr or '').strip()[:200]}",
                        retryable=False,
                    )
                continue

            for png in rendered:
                try:
                    text = ocr.read(png).text
                finally:
                    png.unlink(missing_ok=True)   # ★ 认完就删
                if text.strip():
                    blocks.append(TextBlock(text=text, page=page))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    ocr_chars = sum(len(re.sub(r"\s", "", b.text)) for b in blocks)
    if ocr_chars < content_chars:
        # 走到这里说明文字层**其实是有内容的**（content_chars > 0），
        # 是扫描件判定误判了。保留文字层——OCR 读少了的那些内容找不回来。
        return ParseResult(blocks=text_blocks, note=_SPARSE_NOTE)

    if not blocks:
        raise ParseError(
            f"这是一份扫描件（文字层只有 {content_chars} 个字符），"
            f"OCR 也没能识别出文字。可能是分辨率太低或整页空白。",
            retryable=False,
        )
    return ParseResult(blocks=blocks, note=note, used_ocr=True)


# --------------------------------------------------------------------------
# Office（doc/docx/ppt/pptx/odt/rtf）—— 交给 soffice
# --------------------------------------------------------------------------

def lo_profile_dir() -> Path:
    """LibreOffice 的私有用户配置目录。

    ★ **必须固定，不能每次用临时目录**：soffice 首次运行要建一份配置
    （实测冷启 1.9s vs 热启 1.5s），每次新建等于每次都付冷启的钱。

    也正因为它是**共享的**，同一时刻只能有一个 soffice 在跑——
    并发转换会去抢同一份配置并互相锁死。worker 是单线程的，天然满足；
    但**不要在别处再起第二个转换**。
    """
    path = default_data_dir() / "lo-profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sweep_locks(directory: Path) -> None:
    """清掉 LibreOffice 留下来的 `.~lock.<名字>#`。

    上一次转换被超时杀掉时，锁文件会留在**源文件所在目录**。
    不清的话下一次转换这份文档会直接失败，而且报错信息完全看不出跟锁有关。
    """
    for lock in directory.glob(".~lock.*#"):
        try:
            lock.unlink()
        except OSError:
            pass


def _parse_office(path: Path) -> ParseResult:
    """用 soffice 转成纯文本。**装不下内存的地方在于它是唯一路径**——
    盒子上没有 python-docx，也没必要有。"""
    _sweep_locks(path.parent)
    scratch = Path(tempfile.mkdtemp(prefix="lo-", dir=str(_scratch_dir())))
    try:
        result = _run(
            [
                "soffice",
                "--headless", "--norestore", "--nologo", "--nolockcheck",
                f"-env:UserInstallation=file://{lo_profile_dir()}",
                "--convert-to", "txt:Text",
                "--outdir", str(scratch),
                str(path),
            ],
            timeout=SOFFICE_TIMEOUT,
            what="LibreOffice 转换",
        )

        produced = sorted(scratch.glob("*.txt"))
        if not produced:
            raise ParseError(
                f"LibreOffice 没能转换这份文档（退出码 {result.returncode}）："
                f"{(result.stderr or '').strip()[:200] or '没有输出文件'}。"
                f"文件可能已损坏，或用了本机不支持的格式。",
                retryable=False,
            )

        blocks = _read_text_blocks(produced[0])
        if not blocks:
            raise ParseError(
                "这份文档能打开，但里面没有可提取的文字"
                "（可能是纯图片的 PPT，或全部内容都在文本框/公式里）。",
                retryable=False,
            )
        return ParseResult(blocks=blocks)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        # ★ 无论成败都扫一遍：超时被杀的那次一定留了锁
        _sweep_locks(path.parent)


# --------------------------------------------------------------------------
# 图片与纯文本
# --------------------------------------------------------------------------

def _parse_image(path: Path) -> ParseResult:
    try:
        ocr = get_ocr()
    except OcrError as exc:
        raise ParseError(str(exc), retryable=False) from exc
    text = ocr.read(path).text
    if len(re.sub(r"\s", "", text)) < MIN_USEFUL_CHARS:
        raise ParseError(
            "这张图里没能识别出文字。如果是拍的作业，请拍清楚一些、"
            "让纸面占满画面；如果是截图，确认字没有糊。",
            retryable=False,
        )
    # 图片没有页码的概念，但标 page=1 让引用显示成「第 1 页」而不是空 locator
    return ParseResult(blocks=[TextBlock(text=text, page=1)], used_ocr=True)


def _read_text_blocks(path: Path) -> list[TextBlock]:
    """读纯文本。**按段落切 block**，段间空行当分页无关的天然边界。

    编码依次试 utf-8 / gb18030。★ 中文 txt 在 Windows 上大量是 GBK，
    只用 utf-8 读会在第一个汉字就抛异常——而老师完全不知道自己做错了什么。
    """
    raw = path.read_bytes()
    if not raw.strip():
        return []
    text = _decode(raw)
    blocks = [
        TextBlock(text=para, page=None)
        for para in re.split(r"\n\s*\n", text)
        if para.strip()
    ]
    if blocks:
        return blocks
    # 整份文件没有任何空行 → 当成一段。`chunk_blocks` 会自己按句子切
    stripped = text.strip()
    return [TextBlock(text=stripped, page=None)] if stripped else []


def _decode(raw: bytes) -> str:
    """猜编码。实现已搬到 `edge/textio.py`，这里只是**委托**。

    搬家的原因见那个模块的文档：名册/成绩导入要解同样的谜，但不能让
    导入去 import 这个文件——会把 soffice 那套全局串行纪律一起拖进来。

    ★ 这里（以及导入那边）要的是**两种不同的容忍度**：课件解出满屏 `�`
    也好过整份失败，所以这条路径**忽略** `replaced` 标志。导入管线必须
    看那个标志，见 `textio.DecodedText.trustworthy`。
    """
    return decode_text(raw)


# --------------------------------------------------------------------------
# 给 worker 用的一步到位
# --------------------------------------------------------------------------

def parse_for_ingest(path: Path) -> ParseResult:
    """`parse_document` + 有效字符数校验。

    单独一个函数是为了让 worker 不必重复这段检查，也为了让「没抽出文字」
    这条规则只有一处定义。
    """
    result = parse_document(path)
    content_chars = sum(
        len(re.sub(r"\s", "", b.text)) for b in result.blocks
    )
    if content_chars < MIN_USEFUL_CHARS:
        raise ParseError(
            f"这份文档里只抽到 {content_chars} 个有效字符，没有可检索的内容。"
            f"如果它确实是扫描件或图片版课件，请确认页面清晰度。",
            retryable=False,
        )
    return result
