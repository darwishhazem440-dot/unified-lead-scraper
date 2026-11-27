"""Daily lead workbook, rebuilt from its two CSV stores without dependencies."""

import csv
import os
import re
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from xml.etree import ElementTree as ET

COLUMNS = ("date", "niche", "lane", "source", "company", "score", "status", "phone", "website",
           "email", "rating", "reviews", "source_url", "reasons", "key")
_SHEETS = ("qualified", "unqualified")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_PHONE = re.compile(r"\+?[0-9][0-9 ()-]{5,}[0-9]")
_TRIGGERS = "=+-@\t\r\n"
_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _text(value):
    return "" if value is None else str(value)


def _csv_cell(value):
    text = _text(value)
    if text.startswith(tuple(_TRIGGERS)) and not (_NUMBER.fullmatch(text) or _PHONE.fullmatch(text)):
        return "'" + text
    return text


def _stored_cell(value):
    # Undo our CSV protection before writing value-only SpreadsheetML or protecting again.
    if value.startswith("'") and _csv_cell(value[1:]) == value:
        return value[1:]
    return value


@contextmanager
def _prepared(path, write, *, binary=False):
    temp = None
    try:
        options = {} if binary else {"encoding": "utf-8-sig", "newline": ""}
        with tempfile.NamedTemporaryFile(mode="w+b" if binary else "w", dir=path.parent,
                                         prefix="." + path.name + ".", suffix=".tmp", delete=False,
                                         **options) as handle:
            temp = Path(handle.name)
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        yield temp
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _worksheet(rows):
    root = ET.Element("worksheet", xmlns=_NS)
    data = ET.SubElement(root, "sheetData")
    for index, values in enumerate([dict(zip(COLUMNS, COLUMNS)), *rows], 1):
        row = ET.SubElement(data, "row", r=str(index))
        for col, name in enumerate(COLUMNS):
            value = _text(values.get(name))
            cell = ET.SubElement(row, "c", r=f"{chr(65 + col)}{index}")
            if index > 1 and name in ("score", "rating", "reviews") and _NUMBER.fullmatch(value):
                ET.SubElement(cell, "v").text = value.lstrip("+")
            else:
                cell.set("t", "inlineStr")
                text = ET.SubElement(ET.SubElement(cell, "is"), "t")
                text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                text.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", value)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _write_book(handle, sheets):
    content_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    package_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    content = ET.Element("Types", xmlns=content_ns)
    ET.SubElement(content, "Default", Extension="rels", ContentType="application/vnd.openxmlformats-package.relationships+xml")
    ET.SubElement(content, "Default", Extension="xml", ContentType="application/xml")
    for part, kind in (("workbook.xml", "sheet.main"), ("styles.xml", "styles"),
                       ("worksheets/sheet1.xml", "worksheet"), ("worksheets/sheet2.xml", "worksheet")):
        ET.SubElement(content, "Override", PartName="/xl/" + part,
                      ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml." + kind + "+xml")
    root_rels = ET.Element("Relationships", xmlns=package_ns)
    ET.SubElement(root_rels, "Relationship", Id="rId1", Type=_REL + "/officeDocument", Target="xl/workbook.xml")
    workbook = ET.Element("workbook", xmlns=_NS, **{"xmlns:r": _REL})
    sheet_list = ET.SubElement(workbook, "sheets")
    rels = ET.Element("Relationships", xmlns=package_ns)
    for index, name in enumerate(_SHEETS, 1):
        ET.SubElement(sheet_list, "sheet", name=name.title(), sheetId=str(index), **{"r:id": f"rId{index}"})
        ET.SubElement(rels, "Relationship", Id=f"rId{index}", Type=_REL + "/worksheet",
                      Target=f"worksheets/sheet{index}.xml")
    ET.SubElement(rels, "Relationship", Id="rId3", Type=_REL + "/styles", Target="styles.xml")
    styles = f'''<styleSheet xmlns="{_NS}"><fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
<borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
    with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as book:
        for name, root in (("[Content_Types].xml", content), ("_rels/.rels", root_rels),
                           ("xl/workbook.xml", workbook), ("xl/_rels/workbook.xml.rels", rels)):
            book.writestr(name, ET.tostring(root, encoding="utf-8", xml_declaration=True))
        book.writestr("xl/styles.xml", styles)
        for index, name in enumerate(_SHEETS, 1):
            book.writestr(f"xl/worksheets/sheet{index}.xml", _worksheet(sheets[name]))


def companion_csv_paths(xlsx_path: Path) -> dict[str, Path]:
    """Paths used for the workbook's persistent sheet data."""
    return {sheet: xlsx_path.parent / f"leads-{sheet}.csv" for sheet in _SHEETS}


def update(rows, xlsx_path, *, keep=None):
    """Merge and filter business keys, preserving moving leads during replacements."""
    path = Path(xlsx_path)
    companions = companion_csv_paths(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        merged = {}
        stored_keys = {sheet: set() for sheet in _SHEETS}
        for sheet in _SHEETS:
            twin = companions[sheet]
            if twin.exists():
                with twin.open(encoding="utf-8-sig", newline="") as handle:
                    for old in csv.DictReader(handle):
                        item = {col: _stored_cell(old.get(col) or "") for col in COLUMNS}
                        if not item["key"].strip():
                            raise OSError("Cannot write leads workbook: empty key")
                        stored_keys[sheet].add(item["key"])
                        previous = merged.get(item["key"])
                        if previous is None or item["date"] >= previous[1]["date"]:
                            merged[item["key"]] = (sheet, item)
        for sheet in _SHEETS:
            for new in rows.get(sheet, []):
                item = {col: _text(new.get(col)) for col in COLUMNS}
                if not item["key"].strip():
                    raise OSError("Cannot write leads workbook: empty key")
                previous = merged.get(item["key"])
                if previous is None or item["date"] >= previous[1]["date"]:
                    merged[item["key"]] = (sheet, item)
        if keep is not None:
            merged = {key: (sheet, item) for key, (sheet, item) in merged.items() if keep(item)}
        sheets = {sheet: [item for target, item in merged.values() if target == sheet] for sheet in _SHEETS}
        for sheet, items in sheets.items():
            items.sort(key=lambda item: (item["niche"], -float(item["score"] or 0)))
            items.sort(key=lambda item: item["date"], reverse=True)

        to_unqualified = [item for item in sheets["unqualified"] if item["key"] in stored_keys["qualified"]]
        to_qualified = [item for item in sheets["qualified"] if item["key"] in stored_keys["unqualified"]]
        order = list(_SHEETS)
        writes = []
        if to_unqualified:
            if to_qualified:
                # Both directions need a bridge: copy outgoing rows before removing either source.
                writes.append(("qualified", sheets["qualified"] + to_unqualified))
            order.reverse()
        writes.extend((sheet, sheets[sheet]) for sheet in order)

        with ExitStack() as temps:
            replacements = []
            for sheet, items in writes:
                def write_csv(handle, items=items):
                    writer = csv.DictWriter(handle, fieldnames=COLUMNS)
                    writer.writeheader()
                    writer.writerows({col: _csv_cell(item[col]) for col in COLUMNS} for item in items)

                target = companions[sheet]
                replacements.append((temps.enter_context(_prepared(target, write_csv)), target))
            book = temps.enter_context(_prepared(path, lambda handle: _write_book(handle, sheets), binary=True))
            replacements.append((book, path))
            for temp, target in replacements:
                os.replace(temp, target)
        return {sheet: len(items) for sheet, items in sheets.items()}
    except (ValueError, UnicodeError, csv.Error, zipfile.BadZipFile) as error:
        raise OSError("Cannot write leads workbook") from error
