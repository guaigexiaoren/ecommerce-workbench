"""读取货号 `衣服图/详情页信息.xlsx`。

兼容 WPS 的 `DISPIMG("ID_...",1)` 嵌入图（尺寸图截图），以及普通文本单元格。
约定（各项目可按需覆写）：
- A 列是参数名，B 列是内容；
- `产品文案` -> 文案文字；
- `产品信息图` -> 颜色/尺码等文字；
- `尺寸图...` -> 截图，可有多行；
- 空单元格表示保持 PSD 默认，不填。
"""
from __future__ import annotations

import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .util import detect_mime

M_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
ETC_NS = "http://www.wps.cn/officeDocument/2017/etCustomData"

NS = {"m": M_NS, "r": R_NS, "pr": PR_NS, "xdr": XDR_NS, "a": A_NS, "etc": ETC_NS}
DISPIMG_RE = re.compile(r'DISPIMG\(\s*"([^"]+)"', re.I)


@dataclass
class DetailInfo:
    copy_text: str = ""
    info_text: str = ""
    size_images: list[tuple[bytes, str]] = field(default_factory=list)
    size_labels: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _clean_text(text: str) -> str:
    text = text.replace("_x000D_", "").replace("_x000A_", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _shared_strings(z: zipfile.ZipFile) -> list[str]:
    name = "xl/sharedStrings.xml"
    if name not in z.namelist():
        return []
    root = ET.fromstring(z.read(name))
    out = []
    for si in root.findall("m:si", NS):
        out.append(_clean_text("".join(t.text or "" for t in si.iter(f"{{{M_NS}}}t"))))
    return out


def _first_sheet(z: zipfile.ZipFile) -> str:
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    relmap = {r.get("Id"): r.get("Target") for r in rels.findall("pr:Relationship", NS)}
    sheets = wb.find("m:sheets", NS)
    if sheets is None or not len(sheets):
        return "xl/worksheets/sheet1.xml"
    rid = sheets[0].get(f"{{{R_NS}}}id")
    target = relmap.get(rid, "worksheets/sheet1.xml").lstrip("/")
    return target if target.startswith("xl/") else f"xl/{target}"


def _cell_text(cell, shared: list[str]) -> str:
    t = cell.get("t")
    if t == "s":
        v = cell.find("m:v", NS)
        try:
            return shared[int(v.text)] if v is not None and v.text else ""
        except (ValueError, IndexError):
            return ""
    if t == "inlineStr":
        isel = cell.find("m:is", NS)
        if isel is not None:
            return _clean_text("".join(x.text or "" for x in isel.iter(f"{{{M_NS}}}t")))
        return ""
    v = cell.find("m:v", NS)
    return _clean_text(v.text or "") if v is not None else ""


def _media_path(base: str, target: str) -> str:
    """把 rels 里的相对 Target 归一化成 zip 内的绝对路径。"""
    target = target.lstrip("/")
    path = target if target.startswith("xl/") else f"{base}/{target}"
    return posixpath.normpath(path)


def _dispimg_id(cell) -> str:
    for node in (cell.find("m:f", NS), cell.find("m:v", NS)):
        if node is not None and node.text:
            match = DISPIMG_RE.search(node.text)
            if match:
                return match.group(1)
    return ""


def _wps_images(z: zipfile.ZipFile) -> dict[str, tuple[bytes, str]]:
    """WPS cellimages.xml: ID -> (bytes, ext)。"""
    candidates = [n for n in z.namelist() if n.endswith("cellimages.xml")]
    if not candidates:
        return {}
    name = candidates[0]
    root = ET.fromstring(z.read(name))
    rel_name = name.rsplit("/", 1)[0] + "/_rels/" + name.rsplit("/", 1)[-1] + ".rels"
    relmap: dict[str, str] = {}
    if rel_name in z.namelist():
        rels = ET.fromstring(z.read(rel_name))
        relmap = {r.get("Id"): r.get("Target") for r in rels.findall("pr:Relationship", NS)}

    base = name.rsplit("/", 1)[0]
    out: dict[str, tuple[bytes, str]] = {}
    for pic in root.iter(f"{{{XDR_NS}}}pic"):
        cnv = pic.find(".//xdr:cNvPr", NS)
        blip = pic.find(".//a:blip", NS)
        if cnv is None or blip is None:
            continue
        image_id = cnv.get("name") or ""
        rid = blip.get(f"{{{R_NS}}}embed") or ""
        target = relmap.get(rid, "")
        if not target:
            continue
        media = _media_path(base, target)
        if media not in z.namelist():
            continue
        data = z.read(media)
        _, ext = detect_mime(data)
        out[image_id] = (data, ext)
    return out


def _drawing_images(z: zipfile.ZipFile, sheet_name: str) -> dict[str, list[tuple[bytes, str]]]:
    """普通 Excel 图片：只做最小支持，按 drawing rels 读取媒体。"""
    out: dict[str, list[tuple[bytes, str]]] = {}
    rels_name = sheet_name.rsplit("/", 1)[0] + "/_rels/" + sheet_name.rsplit("/", 1)[-1] + ".rels"
    if rels_name not in z.namelist():
        return out
    rels = ET.fromstring(z.read(rels_name))
    drawings = [
        r.get("Target") for r in rels.findall("pr:Relationship", NS)
        if (r.get("Type") or "").endswith("/drawing")
    ]
    for target in drawings:
        if not target:
            continue
        target = target.lstrip("/")
        drawing = target if target.startswith("xl/") else f"xl/{target}"
        if drawing not in z.namelist():
            continue
        droot = ET.fromstring(z.read(drawing))
        drels_name = drawing.rsplit("/", 1)[0] + "/_rels/" + drawing.rsplit("/", 1)[-1] + ".rels"
        drelmap: dict[str, str] = {}
        if drels_name in z.namelist():
            drels = ET.fromstring(z.read(drels_name))
            drelmap = {r.get("Id"): r.get("Target") for r in drels.findall("pr:Relationship", NS)}
        for anchor in droot:
            # oneCellAnchor / twoCellAnchor / absoluteAnchor
            frm = anchor.find(".//xdr:from", NS)
            pic = anchor.find(".//xdr:pic", NS)
            if frm is None or pic is None:
                continue
            col = frm.find("xdr:col", NS)
            row = frm.find("xdr:row", NS)
            if col is None or row is None:
                continue
            blip = pic.find(".//a:blip", NS)
            if blip is None:
                continue
            target = drelmap.get(blip.get(f"{{{R_NS}}}embed") or "", "")
            if not target:
                continue
            media = _media_path("xl/drawings", target)
            if media not in z.namelist():
                continue
            data = z.read(media)
            _, ext = detect_mime(data)
            cell = f"{_col_name(int(col.text) + 1)}{int(row.text) + 1}"
            out.setdefault(cell, []).append((data, ext))
    return out


def _col_name(index: int) -> str:
    name = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def read_detail_info(path: str | Path) -> DetailInfo:
    """读取详情页参数；文件不存在或解析失败时返回空信息（保持 PSD 默认）。"""
    path = Path(path)
    info = DetailInfo()
    if not path.is_file():
        return info
    try:
        with zipfile.ZipFile(path) as z:
            shared = _shared_strings(z)
            sheet_name = _first_sheet(z)
            root = ET.fromstring(z.read(sheet_name))
            wps_images = _wps_images(z)
            drawing_images = _drawing_images(z, sheet_name)
    except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError) as exc:
        info.warnings.append(f"xlsx 无法解析: {exc}")
        return info

    for row in root.findall(".//m:sheetData/m:row", NS):
        cells = {c.get("r", ""): c for c in row.findall("m:c", NS)}
        a_ref = f"A{row.get('r')}"
        b_ref = f"B{row.get('r')}"
        label_cell = cells.get(a_ref)
        value_cell = cells.get(b_ref)
        if label_cell is None:
            continue
        label = _cell_text(label_cell, shared)
        if not label:
            continue

        if label.startswith("产品文案"):
            info.copy_text = _cell_text(value_cell, shared) if value_cell is not None else ""
            continue
        if label.startswith("产品信息"):
            if value_cell is not None:
                text = _cell_text(value_cell, shared)
                if text:
                    info.info_text = text
                elif _dispimg_id(value_cell):
                    info.warnings.append(f"{label}: 是图片，已忽略")
            continue
        if label.startswith("尺寸图"):
            image = None
            if value_cell is not None:
                image_id = _dispimg_id(value_cell)
                if image_id:
                    image = wps_images.get(image_id)
                elif b_ref in drawing_images:
                    image = drawing_images[b_ref][0]
            if image:
                info.size_images.append(image)
                info.size_labels.append(label)
            elif value_cell is not None:
                text = _cell_text(value_cell, shared)
                if text:
                    info.warnings.append(f"{label}: 是文字，已忽略")
            continue

    return info
