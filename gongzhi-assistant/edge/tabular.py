"""把 `.csv` / `.xlsx` 读成一张表 —— **只用标准库**。

## 为什么不用现成的库

`pyproject.toml` 里没有 openpyxl / pandas，也不打算加。这与 `edge/parse.py`
那条「一个 Python 包都不装」是同一个理由：盒子只有 8GB，两个模型常驻就
1.4GB，多压一份依赖就多一分风险。而我们要读的东西窄得可怜——**表头和一片
文本单元格**，不需要公式引擎、不需要图表、不需要样式。

## ★ 为什么**不**走 soffice 转 CSV

`edge/parse.py` 已经在用 `soffice` 转 pptx/word，看起来复用一下很自然。
三条理由否掉它：

1. **soffice 必须全局串行**（`parse.py` 顶部那段）。那个串行目前只由
   「入库只有一个 worker 线程」这个拓扑保证。导入发生在 **Web 进程**里，
   另起一次转换就会和入库 worker 抢同一份 `lo-profile`，**互相锁死**。
2. `soffice --convert-to csv` 只导出**第一个 sheet**，而且默认走
   `--infilter` 那串怪选项才能控制编码——我们要的信息它给不全。
3. 全仓唯一的 `INFERENCE_LOCK`（`edge/_runtime.py`）是给**模型推理**用的，
   不是给 soffice 的。拿它当锁是把两件不相干的事绑在一起。

## ★ `None` 与 `""` 分开：空单元格**不是 0**

单元格的值类型是 `str | None`，`None` 表示**这个格子里什么都没有**。

这条不是洁癖。成绩表里空着的分数格，如果读成 `0`，那个学生就会凭空
多一条 0 分的成绩记录——而 0 分是要影响评级的。同 `contracts` 那条
「分母为 0 给 `None`、绝不给 `0.0`」，这里是它在**解析层**的同一条纪律。

## ★ 报错只说坐标，不说内容

`TabularError` 只带**行号与列名**，绝不带单元格里的值。原因见
`contracts/student.py` 那三个异常的注释：异常消息进 traceback，
traceback 进 `journalctl`，而单元格里坐着的可能是学生的姓名和学号。
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .textio import decode_text_with_encoding

# ⚠️ 这三个上限与扩展名白名单**定义在 `contracts/student.py` 里**，
#    路由层用的是**同一份**（见那边的 ★★）。这里只做转发，
#    **不另写一遍**：两处各写一遍的话，某天这里放行了一种新格式，
#    路由层还在按旧白名单拒——文件根本进不来，且报的是「格式不支持」。
#
# ⚠️ 这条 import 是 `edge/ → contracts/` 方向，与 `edge/store.py` 同向，
#    **不构成环**（`contracts/` 从不反向依赖 `edge/`）。
from contracts.student import (
    IMPORT_SUFFIX_HINT,
    IMPORT_SUFFIXES,
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ROWS,
)

#: CSV 的分隔符候选。中文 Excel 按区域设置另存 CSV 时会吐 `;` 而不是 `,`，
#: WPS 复制粘贴出来的又常是 `\t`。
CSV_DELIMITERS: tuple[str, ...] = (",", ";", "\t")

#: Excel 的 `sep=,` 首行。
_SEP_LINE = re.compile(r"^sep=(.)\s*$", re.IGNORECASE)

#: xlsx 里可以出现的错误值（`#N/A` 之类）。原样交给老师看，
#: 比当成空值好——空值会被解读成「这一格没填」，而 `#N/A` 是「公式没算出来」。
_ERROR_VALUES = frozenset({"#N/A", "#VALUE!", "#REF!", "#DIV/0!", "#NAME?", "#NULL!", "#NUM!"})


class TabularError(Exception):
    """读表失败 —— 消息里**只许出现坐标，不许出现单元格内容**。

    `row` 是**原文件里的行号**（含表头），老师照着它能在 Excel 里直接定位。
    """

    def __init__(
        self,
        message: str,
        *,
        row: int | None = None,
        column: str | None = None,
    ) -> None:
        self.row = row
        self.column = column
        where = ""
        if row is not None:
            where = f"（第 {row} 行"
            where += f"、「{column}」列）" if column else "）"
        super().__init__(message + where)


@dataclass(frozen=True)
class TableRow:
    """一行。`number` 是**原文件里的行号**，报错要指得到。"""

    number: int
    cells: list[str | None]


@dataclass(frozen=True)
class Table:
    """一张读好的表。**原样**交出表头与单元格，不做列名识别。**

    列名识别（哪列是学号、哪列是姓名）属于导入管线，不属于这里——
    这一层只管「把文件变成格子」，那一层才管「这些格子是什么意思」。
    """

    headers: list[str]
    rows: list[TableRow]
    encoding: str | None = None
    """CSV 解出来用的编码。xlsx 是 XML，没有这回事，为 `None`。
    留痕用：老师问「怎么名字是乱码」时要答得上来。"""

    sheet_count: int = 1
    """xlsx 里有几个 sheet。★ **只读了第一个**，多于 1 时要提醒老师，
    否则症状是「导进去少了一半人」而没有任何报错。"""

    blank_rows_skipped: int = 0
    """中间跳过的全空行。★ 跳可以，**但要说出来**——静默跳过就是
    「导进去少了几个人」而没人报错。"""

    @property
    def column_count(self) -> int:
        return len(self.headers)


def read_table(path: Path | str) -> Table:
    """按扩展名分发。读不了就抛 `TabularError`，消息可直接给老师看。"""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".xls":
        raise TabularError(f"不支持 .xls 老格式。{IMPORT_SUFFIX_HINT}")
    if suffix not in IMPORT_SUFFIXES:
        raise TabularError(
            f"不支持的文件类型「{suffix or path.name}」。"
            "只能导入 .csv 或 .xlsx。" + IMPORT_SUFFIX_HINT
        )

    size = path.stat().st_size
    if size > MAX_IMPORT_BYTES:
        raise TabularError(
            f"文件 {size / 1024 / 1024:.1f}MB，超过 {MAX_IMPORT_BYTES // 1024 // 1024}MB 上限。"
            "请拆分后再上传。"
        )
    if size == 0:
        raise TabularError("文件是空的。")

    table = _read_csv(path) if suffix == ".csv" else _read_xlsx(path)
    if not table.headers:
        raise TabularError("表格里没有任何内容——第一行应该是表头。")
    if len(table.rows) > MAX_IMPORT_ROWS:
        raise TabularError(
            f"这张表有 {len(table.rows)} 行，超过单批 {MAX_IMPORT_ROWS} 行上限。"
            "请按班级拆分后再上传。"
        )
    return table


def _finish(
    header_cells: list[str | None],
    data_rows: list[TableRow],
) -> tuple[list[str], list[TableRow], int]:
    """表头去空白、配对行、数出跳过的空行——两条路径共用的收尾。"""
    headers = [(c or "").strip() for c in header_cells]
    # 数据行**可以**比表头长（表头漏了一格），也**可以**短。都补齐/截断到
    # 表头宽度，让后面按下标取格子的人不必到处判长度。
    width = len(headers)
    rows: list[TableRow] = []
    blank = 0
    for row in data_rows:
        cells = list(row.cells) + [None] * (width - len(row.cells))
        if all(c is None or c == "" for c in cells[:width]):
            blank += 1
            continue
        rows.append(TableRow(number=row.number, cells=cells[:width]))
    return headers, rows, blank


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------


def _read_csv(path: Path) -> Table:
    decoded = decode_text_with_encoding(path.read_bytes())
    if not decoded.trustworthy:
        # ★ 这里**必须**拒绝，不能宽容。课件解出满屏 `�` 还能凑合看，
        #   名册解出 `�` 就是四十个名叫「�」的学生被静默建进库里。
        raise TabularError(
            "这个文件解不出可读的文字（编码识别失败或内容已损坏）。"
            "请用 Excel 打开确认内容正常后，另存为「CSV UTF-8」再上传。"
        )

    text = decoded.text
    lines = text.splitlines(keepends=True)
    delimiter = None
    dropped = 0
    # Excel 导出时会自己写一行 `sep=;` 声明分隔符——有这个就听它的。
    if lines and (m := _SEP_LINE.match(lines[0].strip())):
        delimiter = m.group(1)
        lines = lines[1:]
        dropped = 1
    body = "".join(lines)
    if delimiter is None:
        delimiter = _sniff_delimiter(body)

    reader = csv.reader(io.StringIO(body), delimiter=delimiter)
    header: list[str | None] | None = None
    data: list[TableRow] = []
    for cells in reader:
        cells = [c if c != "" else None for c in cells]
        # ★ 行号用 `reader.line_num`（物理行）而不是数到第几行：引号里带换行
        #   的格子会让「第几行」和老师在 Excel 里看到的差一行以上。
        number = reader.line_num + dropped
        if header is None:
            if not _non_empty(cells):
                continue          # 跳过表头上面可能存在的空行
            header = cells
            continue
        data.append(TableRow(number=number, cells=cells))

    if header is None:
        return Table(headers=[], rows=[], encoding=decoded.encoding)

    headers, rows, blank = _finish(header, data)
    return Table(
        headers=headers,
        rows=rows,
        encoding=decoded.encoding,
        blank_rows_skipped=blank,
    )


def _non_empty(cells: list[str | None]) -> bool:
    return any(c is not None and c != "" for c in cells)


def _sniff_delimiter(text: str) -> str:
    """按**表头行**的列数投票。

    ★ 用表头行而不是「整份文件出现次数最多的字符」：数据里本来就可能有
    逗号（备注、地址），按次数投票会被它们带偏。表头里出现引号包住的
    分隔符是极罕见的，所以它是这份文件里最干净的一行。
    """
    sample = "".join(text.splitlines(keepends=True)[:5])
    best, best_columns = ",", 1
    for candidate in CSV_DELIMITERS:
        try:
            rows = list(csv.reader(io.StringIO(sample), delimiter=candidate))
        except csv.Error:            # pragma: no cover - 极难构造
            continue
        for cells in rows:
            if _non_empty(cells):
                if len(cells) > best_columns:
                    best, best_columns = candidate, len(cells)
                break
    return best


# --------------------------------------------------------------------------
# xlsx
# --------------------------------------------------------------------------


def _read_xlsx(path: Path) -> Table:
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            shared = _read_shared_strings(archive, names)
            sheet_path, sheet_count = _first_sheet(archive, names)
            rows_xml = _strip_namespace(
                ElementTree.fromstring(archive.read(sheet_path))
            )
    except TabularError:
        raise
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise TabularError(
            "这个 .xlsx 文件读不开（可能已损坏，或其实是改了扩展名的别的格式）。"
            "请用 Excel 打开另存一次再上传。"
        ) from exc

    raw_rows = _sheet_rows(rows_xml, shared)
    if not raw_rows:
        return Table(headers=[], rows=[], sheet_count=sheet_count)

    header: list[str | None] | None = None
    data: list[TableRow] = []
    for number, cells in raw_rows:
        if header is None:
            if not _non_empty(cells):
                continue
            header = cells
            continue
        data.append(TableRow(number=number, cells=cells))

    if header is None:
        return Table(headers=[], rows=[], sheet_count=sheet_count)

    headers, rows, blank = _finish(header, data)
    return Table(
        headers=headers,
        rows=rows,
        sheet_count=sheet_count,
        blank_rows_skipped=blank,
    )


def _read_shared_strings(archive: zipfile.ZipFile, names: set[str]) -> list[str]:
    """`xl/sharedStrings.xml` —— 字符串不直接写在格子里，写在这里，格子存下标。

    没有这个文件是**正常的**（全是数字的表就没有），返回空表即可。

    ★ 一个 `<si>` 里可能有多个 `<t>`（富文本：半个单元格加粗）。要把它们
      **拼起来**，只取第一个的话，「张**三**」会变成「张」。
    """
    if "xl/sharedStrings.xml" not in names:
        return []
    try:
        root = _strip_namespace(
            ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        )
    except ElementTree.ParseError as exc:
        raise TabularError("文件里的共享字符串表损坏，读不了。") from exc
    return [
        "".join(node.text or "" for node in si.iter("t"))
        for si in root.iter("si")
    ]


def _first_sheet(archive: zipfile.ZipFile, names: set[str]) -> tuple[str, int]:
    """找出第一个 sheet 的 XML 路径，并数出总共有几个 sheet。

    ★ 只读第一个 sheet——这是**明确不做**的那一列（见计划 §八）。
      但要把「有几个」报出去，否则老师把三个班的表放进一个文件里，
      症状是「只导进来一个班」而没有任何提示。
    """
    order: list[str] = []
    try:
        workbook = _strip_namespace(
            ElementTree.fromstring(archive.read("xl/workbook.xml"))
        )
        rels = _strip_namespace(
            ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        )
        targets = {
            rel.get("Id"): rel.get("Target", "")
            for rel in rels.iter("Relationship")
        }
        for sheet in workbook.iter("sheet"):
            # ★ 属性名也要剥命名空间：XML 里写的是 `r:id`，ElementTree 解出来是
            #   `{http://…/relationships}id`。不剥，这里永远取到 None，
            #   于是多 sheet 的文件会被当成「只有一个 sheet」——正好把
            #   「导进去少了一个班」造出来。剥命名空间在 `_strip_namespace`。
            target = targets.get(sheet.get("id") or "", "")
            order.append(_resolve_target(target))
    except (KeyError, ElementTree.ParseError):
        order = []

    order = [p for p in order if p in names]
    if order:
        return order[0], len(order)

    # 关系表缺失（有些非 Excel 的生成器不写）——退回约定的文件名。
    for candidate in ("xl/worksheets/sheet1.xml", "xl/worksheets/sheet.xml"):
        if candidate in names:
            return candidate, 1
    raise TabularError("这个 .xlsx 里找不到工作表。")


def _resolve_target(target: str) -> str:
    """把关系里的 Target 变成 zip 里的路径。

    `Target` 可能是 `worksheets/sheet1.xml`（相对 `xl/`），
    也可能是 `/xl/worksheets/sheet1.xml`（绝对）。两种都见过。
    """
    if target.startswith("/"):
        return target.lstrip("/")
    return f"xl/{target}"


def _sheet_rows(
    root: ElementTree.Element, shared: list[str]
) -> list[tuple[int, list[str | None]]]:
    """把 sheet XML 摊成 `(原文件行号, 格子)`。

    ★ 最要紧的一件事：**空格子是不出现的**。

    Excel 写出来的 `<row>` 里只有非空的 `<c>`，每个带一个 `r="C5"` 坐标。
    要是按出现顺序往后排（A、B、C…），一行里少了一个格，后面所有列
    **整体左移**——成绩会算到相邻那一列的人头上，而且看起来完全正常。
    所以每个 `<c>` 一律按它自己的 `r` 属性定位。

    行号同理取自 `<row r="7">`，**不靠数数**：表头上面可能空着几行，
    数出来的号会和老师在 Excel 里看到的对不上，而报错要指得到。
    """
    out: list[tuple[int, list[str | None]]] = []
    fallback = 0
    for row in root.iter("row"):
        fallback += 1
        try:
            number = int(row.get("r") or fallback)
        except ValueError:               # pragma: no cover - 生成器写坏了
            number = fallback
        cells: list[str | None] = []
        for cell in row.iter("c"):
            index = _column_index(cell.get("r") or "")
            value = _cell_text(cell, shared)
            if index < len(cells):
                cells[index] = value
            else:
                cells.extend([None] * (index + 1 - len(cells)))
                cells[index] = value
        out.append((number, cells))
    return out


def _column_index(ref: str) -> int:
    """`"C5"` → `2`（0 基）。`"AA1"` → `26`。没有坐标就当第 0 列。"""
    index = 0
    for char in ref:
        if not char.isalpha():
            break
        index = index * 26 + (ord(char.upper()) - ord("A") + 1)
    return max(index - 1, 0)


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str | None:
    """一个 `<c>` 的文本。**空返回 `None`，不返回 `""`**（见模块文档）。"""
    kind = cell.get("t")

    if kind == "inlineStr":
        inline = cell.find("is")
        if inline is None:
            return None
        return "".join(node.text or "" for node in inline.iter("t")) or None

    value = cell.find("v")
    if value is None:
        return None                      # 格子存在但没有值
    raw = value.text or ""

    if kind == "s":
        try:
            text = shared[int(raw)]
        except (ValueError, IndexError):
            # 下标指向不存在的字符串。给 `None` 而不是抛——一行坏了不该让
            # 整份文件读不了，而这一格会自然地落到「待确认」等老师处置。
            return None
        return text or None

    if kind in ("str", "e"):
        # `str` 是公式算出来的字符串；`e` 是 `#N/A` 这类错误值。
        # 错误值原样交出，老师一眼看得出是公式没算，而不是「这格没填」。
        return raw if raw in _ERROR_VALUES else (raw or None)

    if kind == "b":
        return "是" if raw.strip() == "1" else "否"

    # 没有 `t` 就是数字。★ **原样返回 XML 里的字符串**，不做 float 转换——
    # 这正是「学号 2023001 变成 2023001.0」的源头。Excel 自己写的就是
    # 规范形式，我们照抄就对了。
    return raw or None


def _strip_namespace(root: ElementTree.Element) -> ElementTree.Element:
    """把 `{http://…}tag` 剥成 `tag` —— **元素名和属性名都要**。

    这样后面所有代码都不必背着那串命名空间做匹配，也顺带兼容了
    不写命名空间的文件（少数生成器不写）。

    ★ 属性名容易被漏掉，而漏掉的后果是静默的：`r:id` 在 ElementTree 里
      是 `{…/relationships}id`，`element.get("r:id")` 只会默默回 `None`。
      这里剥干净，那边就只管写 `get("id")`。
    """
    for element in root.iter():
        if isinstance(element.tag, str) and element.tag.startswith("{"):
            element.tag = element.tag.split("}", 1)[1]
        for key in [k for k in element.attrib if k.startswith("{")]:
            element.attrib[key.split("}", 1)[1]] = element.attrib.pop(key)
    return root
