from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from helpers import write_png

from app.detail_info import _media_path, read_detail_info


def make_xlsx(path: Path, image: bytes | None = None) -> None:
    image = image or b"\x89PNG\r\n\x1a\n"
    shared = ["详情页参数", "内容", "产品文案", "产品信息图", "尺寸图_1（截图）"]
    sheet = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheetData>
<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>
<row r="2"><c r="A2" t="s"><v>2</v></c>
<c r="B2" t="inlineStr"><is><t>测试产品文案</t></is></c></row>
<row r="3"><c r="A3" t="s"><v>3</v></c>
<c r="B3" t="inlineStr"><is><t>【 颜色 】: 红色&#10;【 尺码选择 】: M L XL</t></is></c></row>
<row r="4"><c r="A4" t="s"><v>4</v></c>
<c r="B4" t="str"><f>_xlfn.DISPIMG("ID_TEST",1)</f><v>=DISPIMG("ID_TEST",1)</v></c></row>
</sheetData></worksheet>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>"""
    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{x}</t></si>" for x in shared)
        + "</sst>"
    )
    cellimages = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<etc:cellImages xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
 xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
 xmlns:etc="http://www.wps.cn/officeDocument/2017/etCustomData">
<etc:cellImage><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="2" name="ID_TEST"/></xdr:nvPicPr>
<xdr:blipFill><a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic></etc:cellImage>
</etc:cellImages>"""
    cell_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>
</Relationships>"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", shared_xml)
        z.writestr("xl/cellimages.xml", cellimages)
        z.writestr("xl/_rels/cellimages.xml.rels", cell_rels)
        z.writestr("xl/media/image1.png", image)


class DetailInfoTest(unittest.TestCase):
    def test_reads_text_and_wps_image(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            png = base / "src.png"
            write_png(png, 20, 20)
            xlsx = base / "详情页信息.xlsx"
            make_xlsx(xlsx, png.read_bytes())

            info = read_detail_info(xlsx)
            self.assertEqual(info.copy_text, "测试产品文案")
            self.assertEqual(info.info_text, "【 颜色 】: 红色\n【 尺码选择 】: M L XL")
            self.assertEqual(len(info.size_images), 1)
            self.assertEqual(info.size_images[0][1], "png")
            self.assertEqual(info.size_labels, ["尺寸图_1（截图）"])
            self.assertFalse(info.warnings)

    def test_media_path_normalizes_relative_target(self):
        self.assertEqual(
            _media_path("xl/drawings", "../media/image1.png"),
            "xl/media/image1.png",
        )
        self.assertEqual(
            _media_path("xl", "media/image1.png"),
            "xl/media/image1.png",
        )

    def test_missing_file_is_empty(self):
        info = read_detail_info("/no/such/详情页信息.xlsx")
        self.assertEqual(info.copy_text, "")
        self.assertEqual(info.size_images, [])


if __name__ == "__main__":
    unittest.main()
