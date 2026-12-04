"""Запись .xlsx без сторонних библиотек (openpyxl на сервере тянет numpy, а он падает на старом процессоре)."""
import zipfile
from xml.sax.saxutils import escape

MAX_ROWS = 1048575   # строк данных на лист (плюс заголовок)


def _col(n):
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, v, style=None):
    st = ' s="%d"' % style if style else ""
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return '<c r="%s"%s><v>%d</v></c>' % (ref, st, int(v))
    if isinstance(v, (int, float)):
        if v != v or v in (float("inf"), float("-inf")):
            return ""
        return '<c r="%s"%s><v>%s</v></c>' % (ref, st, repr(v) if isinstance(v, float) else v)
    s = str(v)
    s = "".join(ch for ch in s if ch in "\t\n\r" or ord(ch) >= 32)[:32767]
    return '<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s</t></is></c>' % (ref, st, escape(s))


def _sheet_xml(header, rows_iter, limit):
    yield ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
           'state="frozen"/></sheetView></sheetViews><sheetData>')
    yield '<row r="1">' + "".join(_cell("%s1" % _col(i), h, 1) for i, h in enumerate(header)) + "</row>"
    n = 0
    for r in rows_iter:
        n += 1
        rn = n + 1
        yield '<row r="%d">' % rn + "".join(_cell("%s%d" % (_col(i), rn), v) for i, v in enumerate(r)) + "</row>"
        if n >= limit:
            break
    yield "</sheetData>"
    if header:
        yield '<autoFilter ref="A1:%s%d"/>' % (_col(len(header) - 1), n + 1)
    yield "</worksheet>"


def write(path, sheets):
    """sheets: [(имя листа, заголовок, итератор строк)]. Длинные таблицы делятся на листы по 1 048 575 строк."""
    names, total = [], 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        idx = 0
        for name, header, rows in sheets:
            it = iter(rows)
            part = 0
            while True:
                idx += 1
                part += 1
                sname = (name[:28] + ("_%d" % part if part > 1 else ""))[:31]
                counter = {"n": 0}

                def counted(src=it, c=counter):
                    for r in src:
                        c["n"] += 1
                        yield r

                with z.open("xl/worksheets/sheet%d.xml" % idx, "w") as f:
                    for chunk in _sheet_xml(header, counted(), MAX_ROWS):
                        f.write(chunk.encode("utf-8"))
                names.append(sname)
                total += counter["n"]
                if counter["n"] < MAX_ROWS:
                    break
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join('<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % (i + 1)
                             for i in range(len(names))) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   "</Relationships>")
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (escape(n), i + 1, i + 1)
                             for i, n in enumerate(names)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>' % (i + 1, i + 1)
                             for i in range(len(names)))
                   + '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' % (len(names) + 1)
                   + "</Relationships>")
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                   '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
                   '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
                   "</styleSheet>")
    return total
