"""Two files from one immutable list of awards in issuance order."""
import csv
from dataclasses import dataclass
from io import BytesIO, StringIO
import re
from zipfile import ZIP_DEFLATED, ZipFile

EXCEL_ROWS = 1_048_576


@dataclass(frozen=True)
class Batch:
    award_id: int
    count: int
    phone: str

    def __post_init__(self):
        # The only free-form cell is strictly a phone. No formulas or markup.
        if not re.fullmatch(r"\+?[0-9]{7,15}", self.phone):
            raise ValueError("Invalid phone")
        if self.count <= 0:
            raise ValueError("Invalid award")


def tickets(batches: tuple[Batch, ...]):
    number = 0
    for batch in batches:
        for index in range(1, batch.count + 1):
            number += 1
            yield number, (batch.award_id, index), batch.phone


def export_pair(batches: tuple[Batch, ...]) -> tuple[bytes, bytes]:
    """Minimal single-sheet OOXML. Stream rows into the ZIP, without a temporary PII file."""
    if sum(b.count for b in batches) > EXCEL_ROWS:
        raise ValueError("Too many tickets for one worksheet")
    csv_file = StringIO(newline="")
    writer = csv.writer(csv_file, delimiter=";")
    workbook = BytesIO()
    ns = "http://schemas.openxmlformats.org"
    rel = f"{ns}/officeDocument/2006/relationships"
    sheet = f"{ns}/spreadsheetml/2006/main"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    with ZipFile(workbook, "w", ZIP_DEFLATED) as book:
        book.writestr("[Content_Types].xml",
                      f'<Types xmlns="{ns}/package/2006/content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>'
                      f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}.worksheet+xml"/>'
                      '</Types>')
        for path, kind, target in (("_rels/.rels", "officeDocument", "xl/workbook.xml"),
                                   ("xl/_rels/workbook.xml.rels", "worksheet", "worksheets/sheet1.xml")):
            book.writestr(path, f'<Relationships xmlns="{ns}/package/2006/relationships">'
                          f'<Relationship Id="rId1" Type="{rel}/{kind}" Target="{target}"/>'
                          '</Relationships>')
        book.writestr("xl/workbook.xml", f'<workbook xmlns="{sheet}" xmlns:r="{rel}">'
                      '<sheets><sheet name="Эфир" sheetId="1" r:id="rId1"/></sheets></workbook>')
        with book.open("xl/worksheets/sheet1.xml", "w") as xml:
            xml.write((f'<worksheet xmlns="{sheet}"><cols><col min="2" max="2" width="22" '
                       'customWidth="1"/></cols><sheetData>').encode())
            for n, _, phone in tickets(batches):
                writer.writerow((n, phone))
                xml.write((f'<row r="{n}"><c r="A{n}"><v>{n}</v></c>'
                           f'<c r="B{n}" t="inlineStr"><is><t>{phone}</t></is></c></row>').encode())
            xml.write(b'</sheetData></worksheet>')
    return csv_file.getvalue().encode("utf-8-sig"), workbook.getvalue()
