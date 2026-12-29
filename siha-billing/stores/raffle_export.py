"""Ticket exports contain only integer IDs, E.164 digits and controlled status text."""
import csv
from io import BytesIO, StringIO
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZIP_DEFLATED

from stores.pricing import Invalid


def table(rows,header):
    if header:
        yield ("Билет","ID клиента","Телефон","Статус")
    for pos,row in enumerate(rows,1):
        if row["number"]!=pos:
            raise Invalid("Нарушена последовательность номеров. Выгрузка остановлена.")
        yield (pos,row["user_id"],row["phone"] or "","Аннулирован" if row["void_at"] else "Участвует")


def build(rows,header,fmt):
    if fmt=="csv":
        result=StringIO(newline="")
        writer=csv.writer(result,delimiter=";")
        writer.writerows(table(rows,header))
        return result.getvalue().encode("utf-8-sig")
    if len(rows)+int(header)>1048576:
        raise Invalid("Слишком много строк для одного листа Excel. Выберите CSV.")
    buf=BytesIO()
    rel="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    main="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    package="http://schemas.openxmlformats.org/package/2006"
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml"
    with ZipFile(buf,"w",compression=ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",f'<Types xmlns="{package}/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>'
                   f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}.worksheet+xml"/></Types>')
        for path,kind,target in [("_rels/.rels","officeDocument","xl/workbook.xml"),
                                 ("xl/_rels/workbook.xml.rels","worksheet","worksheets/sheet1.xml")]:
            z.writestr(path,f'<Relationships xmlns="{package}/relationships"><Relationship Id="rId1" '
                       f'Type="{rel}/{kind}" Target="{target}"/></Relationships>')
        z.writestr("xl/workbook.xml",f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                   '<sheet name="Билеты" sheetId="1" r:id="rId1"/></sheets></workbook>')
        with z.open("xl/worksheets/sheet1.xml","w") as sheet:
            sheet.write(f'<worksheet xmlns="{main}"><sheetData>'.encode())
            for i,values in enumerate(table(rows,header),1):
                cells="".join(f'<c t="inlineStr"><is><t>{escape(str(v))}</t></is></c>' for v in values)
                sheet.write(f'<row r="{i}">{cells}</row>'.encode())
            sheet.write(b"</sheetData></worksheet>")
    return buf.getvalue()
