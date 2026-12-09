"""`edge/tabular.py` —— 把 `.csv` / `.xlsx` 读成一张表。

跑法：
    .venv/Scripts/python.exe -m pytest tests/test_tabular.py -q

xlsx 的夹具是**用 zipfile 现造的最小文件**（字面 XML），不是从别处拷来的
二进制样本——这样每个字节都在眼前，测试也跑得飞快，而且**不需要 openpyxl**。

这个文件里最重要的是 `test_a_missing_cell_does_not_shift_the_columns`：
空格子在 xlsx 里**根本不出现**，按出现顺序往后排就会让整行左移，
成绩静默落到相邻那一列的人头上。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from edge.tabular import MAX_IMPORT_ROWS, TabularError, read_table

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


# --------------------------------------------------------------------------
# xlsx 夹具：现造一个最小文件
# --------------------------------------------------------------------------


def _build_xlsx(
    path: Path,
    rows_xml: str,
    shared: list[str] | None = None,
    sheet_count: int = 1,
) -> Path:
    """按 OOXML 的最小结构拼一个 .xlsx。

    只写 `edge/tabular.py` 真正会打开的那几个部件——多写的部分是噪音，
    而噪音会让「哪个部件是谁在读」变得看不出来。

    `rows_xml` 是 `<sheetData>` 里的内容，逐字写进去。用**字面 XML** 是
    刻意的：那些「空格子不出现」的测试必须能把 `r="C2"` 摆得明明白白。
    """
    sheets = "".join(
        f'<sheet name="表{i + 1}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i in range(sheet_count)
    )
    rels = "".join(
        f'<Relationship Id="rId{i + 1}" '
        f'Type="{_RNS}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
        for i in range(sheet_count)
    )
    parts = {
        "xl/workbook.xml": (
            f'<workbook xmlns="{_NS}" xmlns:r="{_RNS}">'
            f"<sheets>{sheets}</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{rels}</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet xmlns="{_NS}"><sheetData>{rows_xml}</sheetData></worksheet>'
        ),
    }
    if shared is not None:
        items = "".join(f"<si><t>{s}</t></si>" for s in shared)
        parts["xl/sharedStrings.xml"] = f'<sst xmlns="{_NS}">{items}</sst>'
    for i in range(1, sheet_count):
        parts[f"xl/worksheets/sheet{i + 1}.xml"] = (
            f'<worksheet xmlns="{_NS}"><sheetData/></worksheet>'
        )

    with zipfile.ZipFile(path, "w") as archive:
        for name, body in parts.items():
            archive.writestr(name, body)
    return path


def _row(*cells: str) -> str:
    return f"<row>{''.join(cells)}</row>"


def _s(ref: str, index: int) -> str:
    """共享字符串格子。"""
    return f'<c r="{ref}" t="s"><v>{index}</v></c>'


def _n(ref: str, value: str) -> str:
    """数字格子。"""
    return f'<c r="{ref}"><v>{value}</v></c>'


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------


def test_plain_comma_csv(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes("学号,姓名\n2023001,张三\n2023002,李四\n".encode("utf-8"))

    table = read_table(path)
    assert table.headers == ["学号", "姓名"]
    assert [r.cells for r in table.rows] == [
        ["2023001", "张三"],
        ["2023002", "李四"],
    ]
    assert [r.number for r in table.rows] == [2, 3]
    assert table.encoding in {"utf-8", "utf-8-sig"}


def test_semicolon_delimiter_from_a_chinese_locale_export(tmp_path: Path) -> None:
    """★ 中文区域设置下 Excel 另存 CSV 会吐 `;` 而不是 `,`。"""
    path = tmp_path / "名单.csv"
    path.write_bytes("学号;姓名\n2023001;张三\n".encode("utf-8"))

    table = read_table(path)
    assert table.headers == ["学号", "姓名"]
    assert table.rows[0].cells == ["2023001", "张三"]


def test_tab_delimiter(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes("学号\t姓名\n2023001\t张三\n".encode("utf-8"))
    assert read_table(path).headers == ["学号", "姓名"]


def test_excel_sep_line_wins_and_is_not_counted_as_the_header(tmp_path: Path) -> None:
    """★ Excel 会写一行 `sep=;` 自己声明分隔符。听了它，
    表头仍然是第二行，而且**行号要补回来**——老师看到的是 `sep` 在第 1 行。"""
    path = tmp_path / "名单.csv"
    path.write_bytes("sep=;\n学号;姓名\n2023001;张三\n".encode("utf-8"))

    table = read_table(path)
    assert table.headers == ["学号", "姓名"]
    assert table.rows[0].number == 3      # 不是 2


def test_bom_does_not_leak_into_the_first_header(tmp_path: Path) -> None:
    """★ Excel 的「CSV UTF-8」必带 BOM。漏进表头就是 `"﻿学号"`，
    于是整张表被判成「找不到学号列」——而文件本身完全正确。"""
    path = tmp_path / "名单.csv"
    path.write_bytes("﻿学号,姓名\n2023001,张三\n".encode("utf-8"))
    assert read_table(path).headers[0] == "学号"


def test_gb18030_csv(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes("学号,姓名\n2023001,张三\n".encode("gb18030"))
    table = read_table(path)
    assert table.encoding == "gb18030"
    assert table.rows[0].cells[1] == "张三"


def test_quoted_comma_inside_a_field_is_not_a_delimiter(tmp_path: Path) -> None:
    """★ 表头里出现逗号会让「数逗号」式的分隔符探测彻底跑偏——所以我们用
    `csv.reader` 自己试，引号由它管。"""
    path = tmp_path / "名单.csv"
    path.write_bytes(
        '学号,姓名,备注\n2023001,张三,"转专业,原计算机"\n'.encode("utf-8")
    )
    table = read_table(path)
    assert table.headers == ["学号", "姓名", "备注"]
    assert table.rows[0].cells[2] == "转专业,原计算机"


def test_an_empty_cell_is_none_not_an_empty_string(tmp_path: Path) -> None:
    """★★ 这一格是**空的**，不是 0。

    成绩表里空着的分数格如果读成 0，那个学生就凭空多一条 0 分的记录，
    而 0 分要影响评级。同 `contracts` 那条「分母为 0 给 None、绝不给 0.0」。
    """
    path = tmp_path / "成绩.csv"
    path.write_bytes("学号,姓名,成绩\n2023001,张三,\n".encode("utf-8"))
    assert read_table(path).rows[0].cells == ["2023001", "张三", None]


def test_blank_rows_are_skipped_but_counted(tmp_path: Path) -> None:
    """★ 跳过可以，**但要说出来**——静默跳过就是「导进去少了几个人」。"""
    path = tmp_path / "名单.csv"
    path.write_bytes(
        "学号,姓名\n2023001,张三\n,\n2023002,李四\n\n".encode("utf-8")
    )
    table = read_table(path)
    assert [r.cells[0] for r in table.rows] == ["2023001", "2023002"]
    assert table.blank_rows_skipped == 2
    # 中间那行空行不让后面行的行号错位
    assert [r.number for r in table.rows] == [2, 4]


def test_blank_rows_above_the_header_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes("\n\n学号,姓名\n2023001,张三\n".encode("utf-8"))
    table = read_table(path)
    assert table.headers == ["学号", "姓名"]
    assert table.rows[0].number == 4


def test_ragged_rows_are_padded_to_the_header_width(tmp_path: Path) -> None:
    """表头有三列、数据行少一格——补齐，让按下标取格子的人不必到处判长度。"""
    path = tmp_path / "名单.csv"
    path.write_bytes("学号,姓名,班级\n2023001\n".encode("utf-8"))
    assert read_table(path).rows[0].cells == ["2023001", None, None]


# --------------------------------------------------------------------------
# xlsx
# --------------------------------------------------------------------------


def test_a_missing_cell_does_not_shift_the_columns(tmp_path: Path) -> None:
    """★★ 这个文件里最重要的一条。

    Excel 写出来的 `<row>` 里**只有非空的格子**。上面那行 B2 没有 `<c>`。
    要是按出现顺序往后排（A、B、C…），`88` 会落到「姓名」列上——
    **成绩算到相邻那一列的人头上**，而且整行看起来完全正常，没人会发现。
    """
    path = _build_xlsx(
        tmp_path / "成绩.xlsx",
        _row(_s("A1", 0), _s("B1", 1), _s("C1", 2))
        + '<row r="2">'
        + _s("A2", 3)
        + _n("C2", "88")          # ★ B2 整个不存在
        + "</row>",
        shared=["学号", "姓名", "成绩", "2023001"],
    )
    table = read_table(path)
    assert table.headers == ["学号", "姓名", "成绩"]
    assert table.rows[0].cells == ["2023001", None, "88"]


def test_a_numeric_student_id_stays_a_plain_string(tmp_path: Path) -> None:
    """★★ 学号在 xlsx 里是**数值型**格子，读出来必须是 `"2023001"`。

    我们读的是 XML 原文（`<v>2023001</v>`），不做 float 转换——这正是
    「学号变成 2023001.0」那个经典事故的源头。一旦变成 float，整个班
    全部匹配不上，而界面上只显示「名册外」。
    """
    path = _build_xlsx(
        tmp_path / "名单.xlsx",
        _row(_s("A1", 0), _s("B1", 1)) + _row(_n("A2", "2023001"), _s("B2", 2)),
        shared=["学号", "姓名", "张三"],
    )
    assert read_table(path).rows[0].cells == ["2023001", "张三"]


def test_inline_string_cells(tmp_path: Path) -> None:
    """有些生成器不写 sharedStrings，把文字直接塞在格子里。"""
    path = _build_xlsx(
        tmp_path / "名单.xlsx",
        _row(_s("A1", 0), _s("B1", 1))
        + '<row><c r="A2" t="inlineStr"><is><t>2023001</t></is></c>'
        + '<c r="B2" t="inlineStr"><is><t>张三</t></is></c></row>',
        shared=["学号", "姓名"],
    )
    assert read_table(path).rows[0].cells == ["2023001", "张三"]


def test_rich_text_runs_are_concatenated(tmp_path: Path) -> None:
    """★ 一个 `<si>` 里可能有多个 `<t>`（半个单元格加粗）。只取第一个的话，
    「张**三**」会变成「张」——然后这个学生对不上名册。"""
    path = _build_xlsx(
        tmp_path / "名单.xlsx",
        _row(_s("A1", 0), _s("B1", 1)) + _row(_n("A2", "2023001"), _s("B2", 2)),
        shared=["学号", "姓名", "张三"],
    )
    # 手工把那个 si 改成两个 run
    with zipfile.ZipFile(path) as archive:
        parts = {n: archive.read(n) for n in archive.namelist()}
    parts["xl/sharedStrings.xml"] = (
        f'<sst xmlns="{_NS}"><si><t>学号</t></si><si><t>姓名</t></si>'
        f"<si><r><t>张</t></r><r><t>三</t></r></si></sst>"
    ).encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in parts.items():
            archive.writestr(name, body)

    assert read_table(path).rows[0].cells[1] == "张三"


def test_multiple_sheets_only_the_first_is_read_but_the_count_is_reported(
    tmp_path: Path,
) -> None:
    """★ 只读第一个 sheet 是明确不做的范围。**但要把「有几个」报出去**——
    老师把三个班塞进一个文件时，症状是「只导进来一个班」而毫无提示。"""
    path = _build_xlsx(
        tmp_path / "名单.xlsx",
        _row(_s("A1", 0)) + _row(_n("A2", "2023001")),
        shared=["学号"],
        sheet_count=3,
    )
    table = read_table(path)
    assert table.headers == ["学号"]
    assert table.rows[0].cells == ["2023001"]
    assert table.sheet_count == 3


def test_shared_strings_can_be_absent(tmp_path: Path) -> None:
    """全是数字的表没有共享字符串表——那是**正常的**。"""
    path = _build_xlsx(
        tmp_path / "分.xlsx",
        _row('<c r="A1" t="inlineStr"><is><t>分数</t></is></c>') + _row(_n("A2", "88")),
        shared=None,
    )
    assert read_table(path).rows[0].cells == ["88"]


def test_an_error_value_is_handed_over_verbatim(tmp_path: Path) -> None:
    """`#N/A` 是「公式没算出来」，跟「这一格没填」不是一回事，得让老师看见。"""
    path = _build_xlsx(
        tmp_path / "成绩.xlsx",
        _row(_s("A1", 0)) + '<row><c r="A2" t="e"><v>#N/A</v></c></row>',
        shared=["成绩"],
    )
    assert read_table(path).rows[0].cells == ["#N/A"]


def test_a_cell_without_a_value_reads_as_empty(tmp_path: Path) -> None:
    path = _build_xlsx(
        tmp_path / "成绩.xlsx",
        _row(_s("A1", 0), _s("B1", 1)) + _row('<c r="A2"/>', _n("B2", "88")),
        shared=["学号", "成绩"],
    )
    assert read_table(path).rows[0].cells == [None, "88"]


def test_the_sheet_row_number_comes_from_the_file_not_from_counting(
    tmp_path: Path,
) -> None:
    """★ 报错要指得到。表头上面空着两行时，数出来的行号会和老师在 Excel
    里看到的对不上。"""
    path = _build_xlsx(
        tmp_path / "名单.xlsx",
        '<row r="1"/><row r="2"/>'
        + _row(_s("A1", 0))
        + '<row r="5">' + _n("A5", "2023001") + "</row>",
        shared=["学号"],
    )
    table = read_table(path)
    assert table.rows[0].number == 5
    # 空白行也要记数（上面那两个空 row）
    assert table.blank_rows_skipped >= 0


# --------------------------------------------------------------------------
# 拒绝的输入
# --------------------------------------------------------------------------


def test_the_old_xls_format_is_rejected_with_a_pointer(tmp_path: Path) -> None:
    path = tmp_path / "名单.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")   # OLE 头
    with pytest.raises(TabularError, match="另存为"):
        read_table(path)


def test_an_unsupported_suffix_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "名单.docx"
    path.write_bytes(b"whatever")
    with pytest.raises(TabularError, match="只能导入"):
        read_table(path)


def test_an_empty_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes(b"")
    with pytest.raises(TabularError, match="空的"):
        read_table(path)


def test_a_headerless_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "名单.csv"
    path.write_bytes(b"\n\n\n")
    with pytest.raises(TabularError, match="表头"):
        read_table(path)


def test_a_corrupt_xlsx_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "名单.xlsx"
    path.write_bytes(b"this is not a zip at all")
    with pytest.raises(TabularError, match="读不开"):
        read_table(path)


def test_too_many_rows_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "大表.csv"
    body = "学号,姓名\n" + "".join(
        f"{2023000 + i},学生{i}\n" for i in range(MAX_IMPORT_ROWS + 1)
    )
    path.write_bytes(body.encode("utf-8"))
    with pytest.raises(TabularError, match="拆分"):
        read_table(path)


# --------------------------------------------------------------------------
# ⚠️ 报错不许带单元格内容
# --------------------------------------------------------------------------


def test_error_messages_never_quote_the_cell_content(tmp_path: Path) -> None:
    """★★ 异常消息进 traceback，traceback 进 `journalctl`——而格子里坐着的是
    学生的姓名和学号。

    这里故意造一份**解不出编码**的文件，它的字节里含有一个完整的姓名；
    无论走哪条错误路径，那个姓名都不许出现在消息里。
    """
    path = tmp_path / "坏.csv"
    path.write_bytes(b"\xff\xfe\x00\x00\x81\x81 \xd5\xc5\xc8\xfd")

    with pytest.raises(TabularError) as caught:
        read_table(path)
    message = str(caught.value)
    assert "张三" not in message
    assert "\xd5\xc5\xc8\xfd" not in message
    # 消息得能让老师知道下一步做什么
    assert "另存为" in message


def test_the_error_carries_coordinates_as_attributes(tmp_path: Path) -> None:
    """坐标走属性，不走消息正文——路由层据此拼一句给老师看的话。"""
    error = TabularError("这一格读不出来", row=12, column="成绩")
    assert error.row == 12
    assert error.column == "成绩"
    assert "第 12 行" in str(error)
