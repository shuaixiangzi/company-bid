"""Generate a realistic, fully synthetic 1:1 simulated company contract drive & archive dataset.

Mirrors the real corporate folder layout (2012年开始合同扫描件 / YYYY年合同扫描件 / HT-24-01,
23-103 nested subfolders with PDF + _页面_001.jpg exports, twin PDF+JPG files, clutter 备货单/
报价单/竣工文件分册, plus 合同统计 Excel ledger, plus 30 personnel & enterprise certs).

100% synthetic/desensitized, zero external calls, writes only to an isolated output directory
(default: `.local/archive-sim-drive`).
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
import random
import shutil
import xml.sax.saxutils as xml_escape
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw, ImageFont


CLIENTS = [
    "国家管网集团西北分公司",
    "国家管网集团东部原油储运有限公司",
    "国家管网集团西南管道有限责任公司",
    "中国石油天然气股份有限公司独山子输油气分公司",
    "中国石化管道储运有限公司潍坊输油处",
    "中国石油管道局工程有限公司",
    "中海石油气电集团有限责任公司",
    "山东省天然气管网有限公司",
    "浙江省天然气开发有限公司",
    "国家管网集团北方管道有限责任公司",
    "中石化天然气分公司青岛液化天然气有限责任公司",
    "国家管网集团西气东输分公司",
]

DISCIPLINE_TEMPLATES = [
    ("阴极保护", "长输管道阴极保护系统改造及恒电位仪更新项目", "阴极保护运维、深井阳极施工、智能恒电位仪调试"),
    ("管道检测", "埋地钢质管道外防腐层检测及杂散电流排流治理项目", "密间隔电位CIPS检测、DCVG破损点检测、交流干扰排流"),
    ("防腐施工", "站场工艺管道及储罐防腐保温修复工程", "表面喷砂除锈、3PE补口修复、重防腐涂装施工"),
    ("在线监测", "智能测试桩及阴极保护远程在线监测系统建设项目", "智能电位采集仪安装、物联网远程监控平台接入"),
    ("完整性评价", "在役高压天然气管道完整性评价与风险评估服务", "外腐蚀直接评价ECDA、高后果区风险评估、适用性评价"),
    ("储罐场站", "大型原油储罐罐底板阴极保护及阳极床改造工程", "罐底网状阳极安装、参比电极埋设、电位分布测试"),
    ("无损检测", "输气站场焊缝无损检测及管道壁厚排查服务", "超声UT检测、射线RT复检、磁粉探伤与壁厚评估"),
    ("阴极保护", "高压输电走廊并行段杂散电流影响评价及排流工程", "杂散电流测试、固态去耦合器安装、锌带接地极施工"),
]

PM_POOL = [
    "林志远", "周建明", "陈海涛", "赵文博", "孙启航",
    "吴明辉", "郑凯峰", "马俊杰", "徐国强", "胡晓东",
]

SURNAMES = ["张", "王", "李", "赵", "刘", "陈", "杨", "黄", "周", "吴", "徐", "孙", "马", "朱", "胡", "郭", "何", "林", "罗", "郑", "梁", "谢", "宋", "唐", "韩", "冯", "董", "程", "曹", "袁"]
GIVEN_NAMES = ["明辉", "志强", "建华", "文涛", "伟杰", "鹏飞", "海峰", "国平", "晓东", "俊杰", "启航", "立军", "春生", "振华", "德顺", "凯旋", "宏伟", "永刚", "佳明", "宇航", "浩然", "思远", "子轩", "博文", "家豪", "泽宇", "晨曦", "旭东", "天宇", "锦程"]


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_doc_image(
    title: str,
    lines: list[str],
    *,
    size: tuple[int, int] = (720, 980),
    red_seal: bool = False,
    footer: str = "",
) -> Image.Image:
    img = Image.new("RGB", size, (252, 252, 250))
    draw = ImageDraw.Draw(img)
    font_title = _load_font(26)
    font_body = _load_font(17)
    font_small = _load_font(13)

    draw.rectangle((36, 36, size[0] - 36, size[1] - 36), outline=(215, 220, 226), width=2)
    draw.text((64, 72), title, fill=(24, 34, 48), font=font_title)
    draw.line((64, 118, size[0] - 64, 118), fill=(180, 190, 202), width=2)

    y = 148
    for line in lines:
        draw.text((64, y), line, fill=(45, 55, 68), font=font_body)
        y += 34
        if y > size[1] - 160:
            break

    if red_seal:
        cx, cy, r = size[0] - 185, size[1] - 210, 68
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(204, 34, 34), width=4)
        draw.ellipse((cx - r + 7, cy - r + 7, cx + r - 7, cy + r - 7), outline=(204, 34, 34), width=1)
        draw.text((cx - 42, cy - 16), "合同专用章", fill=(204, 34, 34), font=_load_font(16))
        draw.text((cx - 32, cy + 12), "（仿真章）", fill=(204, 34, 34), font=_load_font(12))

    if footer:
        draw.text((64, size[1] - 74), footer, fill=(120, 130, 142), font=font_small)
    return img


def _save_visual_pdf(path: Path, pages_spec: list[tuple[str, list[str], bool]]) -> list[bytes]:
    """Save a crisp multi-page scanned-style PDF and also return individual JPEG bytes if needed."""
    images: list[Image.Image] = []
    jpeg_pages: list[bytes] = []
    total = len(pages_spec)
    for idx, (title, lines, seal) in enumerate(pages_spec, 1):
        img = _make_doc_image(title, lines, red_seal=seal, footer=f"仿真测试档案原件 · 第 {idx} / {total} 页")
        images.append(img)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=72)
        jpeg_pages.append(buf.getvalue())
    path.parent.mkdir(parents=True, exist_ok=True)
    images[0].save(path, format="PDF", save_all=True, append_images=images[1:], resolution=96.0)
    for img in images:
        img.close()
    return jpeg_pages


def _make_fast_text_pdf(pages_lines: list[list[str]]) -> bytes:
    """Create a tiny valid multi-page ASCII+text PDF (~1-2 KB) without slow rasterization."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    pages_placeholder_id = add_obj(b"")  # replaced after page_ids built

    for lines in pages_lines:
        commands = [b"BT", b"/F1 12 Tf", b"54 760 Td", b"18 TL"]
        for line in lines:
            safe = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in line)
            safe = safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.append(f"({safe}) Tj T*".encode("ascii"))
        commands.append(b"ET")
        stream = b"\n".join(commands)
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_placeholder_id} 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_placeholder_id - 1] = (
        f"<< /Type /Pages /Count {len(page_ids)} /Kids [ {kids} ] >>".encode("ascii")
    )
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder_id} 0 R >>".encode("ascii"))

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _col_letter(idx_1based: int) -> str:
    name = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        name = chr(65 + rem) + name
    return name


def write_simple_xlsx(path: Path, sheet_name: str, rows: list[list[object]]) -> None:
    """Write a clean standards-compliant .xlsx workbook with zero third-party dependencies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def intern(text: str) -> int:
        if text not in shared_idx:
            shared_idx[text] = len(shared)
            shared.append(text)
        return shared_idx[text]

    sheet_rows_xml: list[str] = []
    for r_idx, row in enumerate(rows, 1):
        cells_xml: list[str] = []
        for c_idx, val in enumerate(row, 1):
            if val is None or val == "":
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                si = intern(str(val))
                cells_xml.append(f'<c r="{ref}" t="s"><v>{si}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">'
        + "".join(f"<si><t>{xml_escape.escape(s)}</t></si>" for s in shared)
        + "</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        + "".join(sheet_rows_xml)
        + "</sheetData></worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{xml_escape.escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _create_showcase_23_103(year_dir: Path) -> dict:
    """1:1 replica of the real `23-103` complex nested contract directory from screenshots 1 & 2."""
    cdir = year_dir / "23-103"
    contract_sub = cdir / "合同"
    invoice_sub = cdir / "23-103发票¥1043400"
    accept_sub = cdir / "竣工验收单"
    dossier_1 = cdir / "独山子输油气分公司阴极保护整改及杂散电流治理整改项目竣工文件（第1册 共2册）"
    dossier_2 = cdir / "独山子输油气分公司阴极保护整改及杂散电流治理整改项目竣工文件（第2册 共2册）"
    settlement_sub = cdir / "HT-2303C0103 独山子输油气分公司阴极保护整改及杂散电流治理整改项目-财务结算资料"
    receipt_sub = cdir / "回签单"
    for d in (contract_sub, invoice_sub, accept_sub, dossier_1, dossier_2, settlement_sub, receipt_sub):
        d.mkdir(parents=True, exist_ok=True)

    pdf_pages = [
        ("技术服务合同（封面）", ["合同编号：HT-2303C0103（简码 23-103）", "项目名称：独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "甲方：中国石油天然气股份有限公司独山子输油气分公司", "乙方：示范防腐蚀工程有限公司", "签订日期：2023年03月28日"], False),
        ("目录", ["一、服务范围与技术要求 ........................ 第3页", "二、合同价款与支付方式 ........................ 第4页", "三、项目组织与人员配备 ........................ 第5页", "四、质量标准与验收条款 ........................ 第6页", "五、通用条款与违约责任 ........................ 第7-9页", "六、合同签署盖章页 ............................ 第10页"], False),
        ("一、服务范围与工作内容", ["1.1 埋地输油气管道阴极保护系统整改（含深井阳极地床 6 座、恒电位仪 4 台）；", "1.2 高压交流杂散电流排流治理（固态去耦合器 18 套、锌带接地极 1200 米）；", "1.3 密间隔电位（CIPS）及直流电压梯度（DCVG）外防腐层检测 85 公里。", "服务期限：2023-04-01 至 2023-11-30"], False),
        ("二、合同价款与计价方式", ["合同含税总价：人民币 1,043,400.00 元（大写：壹佰零肆万叁仟肆佰元整）", "折合万元：104.34 万元", "增值税税率：9%（工程服务）/ 6%（检测评价）", "付款节点：预付款30%、竣工验收合格后付至95%、质保金5%。"], False),
        ("三、项目组织与主要人员", ["项目经理：林志远（高级工程师 / CP3）", "技术负责人：陈海涛（中级工程师 / CPL2）", "安全环保负责人：周建明（安全员C证）"], False),
        ("四、质量保证与竣工验收", ["竣工验收须由甲方组织现场电位达标复测，并出具盖章竣工验收单及用户评价表。"], False),
        ("五、通用合同条款（1）", ["违约责任、保密义务与知识产权条款（仿真占位页）。"], False),
        ("五、通用合同条款（2）", ["不可抗力、争议解决与通知送达条款（仿真占位页）。"], False),
        ("五、安全环保协议摘要", ["HSE 管理要求、动火作业审批与应急预案（仿真占位页）。"], False),
        ("六、合同签署页（以下无正文）", ["甲方（盖章）：中国石油天然气股份有限公司独山子输油气分公司", "授权代表签字：__________  日期：2023年03月28日", "", "乙方（盖章）：示范防腐蚀工程有限公司", "授权代表签字：__________  日期：2023年03月28日"], True),
    ]
    jpegs = _save_visual_pdf(
        contract_sub / "23-103独山子输油气分公司阴极保护整改及杂散电流治理整改项目合同扫描件.pdf",
        pdf_pages,
    )
    # Duplicate exported page JPGs in the exact same folder (must be auto-deduped!)
    for idx, jpg_bytes in enumerate(jpegs, 1):
        (contract_sub / f"23-103合同扫描件_页面_{idx:03d}.jpg").write_bytes(jpg_bytes)

    # Invoice inside invoice folder
    _save_visual_pdf(
        invoice_sub / "23-103增值税专用发票-01.pdf",
        [("电子发票（增值税专用发票）", ["发票号码：24652000000182934103", "开票日期：2024年11月10日", "购买方：独山子输油气分公司", "项目：阴极保护整改及杂散电流治理整改项目", "价税合计：¥1,043,400.00"], True)],
    )
    # Acceptance folder
    _save_visual_pdf(
        accept_sub / "23-103竣工验收单.pdf",
        [("工程竣工验收单", ["合同编号：HT-2303C0103", "工程名称：独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "验收结论：阴保电位与排流效果均符合设计要求，验收合格。", "验收日期：2023年12月01日"], True)],
    )
    # Twin PDF + JPG files directly in root (must dedup twin JPG!)
    for stem, title, body in (
        ("(真实) 23-103用户评价表-独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "用户履约评价表", ["评价单位：独山子输油气分公司", "合同号：HT-2303C0103", "履约评价：优秀，按期完工。"]),
        ("成交通知书-独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "成交通知书", ["项目名称：独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "成交金额：1,043,400.00 元", "签发日期：2023-03-20"]),
        ("23-103结算书", "工程竣工结算书", ["合同编号：HT-2303C0103", "审定结算金额：1,043,400.00 元"]),
        ("23-103 竣工报告", "项目竣工报告", ["项目名称：独山子输油气分公司阴极保护整改及杂散电流治理整改项目", "实际开工：2023-04-01  实际竣工：2023-11-30"]),
    ):
        imgs = _save_visual_pdf(cdir / f"{stem}.pdf", [(title, body, True)])
        (cdir / f"{stem}.jpg").write_bytes(imgs[0])
    (cdir / "竣工报告_00.png").write_bytes(_make_doc_image("竣工报告_00", ["重复导出的 PNG 图像"], red_seal=True).tobytes()[:0] or b"")
    img_png = _make_doc_image("竣工报告（PNG副本）", ["与 23-103 竣工报告.pdf 重复的导出图"], red_seal=True)
    img_png.save(cdir / "竣工报告_00.png", format="PNG")
    img_png.close()

    # Clutter files that MUST be ignored
    for n in range(2, 6):
        write_simple_xlsx(
            cdir / f"HT-2303C0103 ({n}) 郑凯峰-2023.05.1{n}独山子阴极保护备货单{n}.xlsx",
            "备货单",
            [["序号", "物料名称", "数量"], [1, "恒电位仪", 4], [2, "固态去耦合器", 18]],
        )
    (cdir / "二次报价单-示范公司.pdf").write_bytes(_make_fast_text_pdf([["Secondary Quote Draft", "Should be skipped"]]))
    write_simple_xlsx(
        cdir / "独山子输油气分公司阴极保护整改及杂散电流治理整改项目合同清单导入.xlsx",
        "合同清单",
        [
            ["序号", "专业分项", "工作内容", "金额(万元)"],
            [1, "阴极保护", "深井阳极地床与恒电位仪整改", 52.34],
            [2, "管道检测", "85公里管道CIPS/DCVG检测及交流排流治理", 52.00],
        ],
    )
    (dossier_1 / "竣工文件第1册-施工图与记录.pdf").write_bytes(_make_fast_text_pdf([["Completion Dossier Vol 1"] * 3]))
    (dossier_2 / "竣工文件第2册-隐蔽工程记录.pdf").write_bytes(_make_fast_text_pdf([["Completion Dossier Vol 2"] * 3]))
    (settlement_sub / "财务对账明细.pdf").write_bytes(_make_fast_text_pdf([["Internal Finance Settlement"]]))
    (receipt_sub / "快递回签单.pdf").write_bytes(_make_fast_text_pdf([["Courier Receipt"]]))

    return {
        "contract_code": "HT-2303C0103",
        "short_code": "23-103",
        "title": "独山子输油气分公司阴极保护整改及杂散电流治理整改项目",
        "client": "中国石油天然气股份有限公司独山子输油气分公司",
        "amount_yuan": 1043400.0,
        "sign_date": "2023-03-28",
        "pm": "林志远",
        "scope": "阴极保护整改、杂散电流排流治理、CIPS/DCVG管道外检测",
    }


def _create_visual_contract(
    cdir: Path,
    *,
    code: str,
    title: str,
    client: str,
    amount_wan: float,
    sign_date: str,
    pm: str,
    scope: str,
    has_invoice: bool,
    has_acceptance: bool,
    has_award: bool,
    has_dup_pages: bool,
    has_clutter: bool,
) -> None:
    contract_sub = cdir / "合同"
    contract_sub.mkdir(parents=True, exist_ok=True)
    amount_yuan = round(amount_wan * 10000, 2)
    pages = [
        ("技术服务合同（封面）", [f"合同编号：{code}", f"项目名称：{title}", f"甲方：{client}", f"签订日期：{sign_date}"], False),
        ("一、合同范围与工作内容", [f"工作内容：{scope}", f"项目负责人：{pm}", f"签订年份：{sign_date[:4]} 年"], False),
        ("二、合同价款与支付", [f"合同含税总金额：人民币 {amount_yuan:,.2f} 元（{amount_wan:.2f} 万元）", "按节点完成验收并开具增值税专用发票后结算。"], False),
        ("三、技术标准与通用条款", ["执行国家及行业最新防腐蚀与阴极保护技术规范。"], False),
        ("四、合同双方签署盖章页", [f"甲方（盖章）：{client}", "乙方（盖章）：示范防腐蚀工程有限公司", f"签署日期：{sign_date}"], True),
    ]
    jpegs = _save_visual_pdf(contract_sub / f"{code}_{title[:22]}_合同扫描件.pdf", pages)
    if has_dup_pages:
        for idx, jb in enumerate(jpegs, 1):
            (contract_sub / f"{code}合同扫描件_页面_{idx:03d}.jpg").write_bytes(jb)
    if has_invoice:
        inv_dir = cdir / f"{code}发票¥{int(round(amount_yuan))}"
        inv_dir.mkdir(parents=True, exist_ok=True)
        _save_visual_pdf(
            inv_dir / f"{code}_增值税专用发票.pdf",
            [("增值税专用发票", [f"合同编号：{code}", f"购买方：{client}", f"价税合计：¥{amount_yuan:,.2f}"], True)],
        )
    if has_acceptance:
        acc_dir = cdir / "竣工验收单"
        acc_dir.mkdir(parents=True, exist_ok=True)
        imgs = _save_visual_pdf(
            acc_dir / f"{code}_竣工验收报告.pdf",
            [("竣工验收报告", [f"合同编号：{code}", f"项目名称：{title}", "验收结论：合格。"], True)],
        )
        (acc_dir / f"{code}_竣工验收报告.jpg").write_bytes(imgs[0])  # twin JPG
    if has_award:
        imgs = _save_visual_pdf(
            cdir / f"成交通知书-{code}.pdf",
            [("成交通知书", [f"项目名称：{title}", f"成交金额：{amount_wan:.2f} 万元"], True)],
        )
        (cdir / f"成交通知书-{code}.jpg").write_bytes(imgs[0])
    if has_clutter:
        write_simple_xlsx(cdir / f"{code}-备货单1.xlsx", "备货单", [["物料", "数量"], ["测试桩", 20]])
        (cdir / f"二次报价单-{code}.pdf").write_bytes(_make_fast_text_pdf([[f"Quote {code}"]]))
        d1 = cdir / f"{title[:16]}竣工文件（第1册 共2册）"
        d1.mkdir(parents=True, exist_ok=True)
        (d1 / "施工过程记录.pdf").write_bytes(_make_fast_text_pdf([[f"Dossier {code}"]]))


def _create_fast_contract(
    cdir: Path,
    *,
    code: str,
    title: str,
    client: str,
    amount_wan: float,
    sign_date: str,
    has_invoice: bool,
    has_acceptance: bool,
    has_award: bool,
    has_dup_pages: bool,
    has_clutter: bool,
    nested_contract_dir: bool,
) -> None:
    target = (cdir / "合同") if nested_contract_dir else cdir
    target.mkdir(parents=True, exist_ok=True)
    amount_yuan = int(round(amount_wan * 10000))
    pdf_bytes = _make_fast_text_pdf([
        [f"Contract Code: {code}", f"Date: {sign_date}", f"Amount WAN: {amount_wan:.2f}"],
        [f"Scope Page for {code}", "Cathodic protection and pipeline integrity service"],
        [f"Signature Page for {code}", "Party A and Party B Official Seal"],
    ])
    (target / f"{code}_合同扫描件.pdf").write_bytes(pdf_bytes)
    if has_dup_pages:
        tiny_jpg = BytesIO()
        Image.new("RGB", (60, 80), (245, 245, 240)).save(tiny_jpg, format="JPEG", quality=60)
        jb = tiny_jpg.getvalue()
        for p in range(1, 4):
            (target / f"{code}合同扫描件_页面_{p:03d}.jpg").write_bytes(jb)
    if has_invoice:
        inv_dir = cdir / f"{code}发票¥{amount_yuan}"
        inv_dir.mkdir(parents=True, exist_ok=True)
        (inv_dir / f"{code}_发票.pdf").write_bytes(_make_fast_text_pdf([[f"VAT Invoice {code}", f"CNY {amount_yuan}"]]))
    if has_acceptance:
        acc_pdf = _make_fast_text_pdf([[f"Acceptance Report {code}", "Passed"]])
        (cdir / f"{code}_竣工验收单.pdf").write_bytes(acc_pdf)
    if has_award:
        (cdir / f"中标通知书-{code}.pdf").write_bytes(_make_fast_text_pdf([[f"Award Notice {code}"]]))
    if has_clutter:
        write_simple_xlsx(cdir / f"{code}_备货单.xlsx", "备货单", [["编码", "数量"], [code, 10]])
        (cdir / f"回签单_{code}.pdf").write_bytes(_make_fast_text_pdf([[f"Receipt {code}"]]))


def _generate_personnel_and_certs(root: Path, rng: random.Random, today: date) -> dict:
    """Create 30 synthetic personnel packages + enterprise certs + 3-year audits."""
    p_root = root / "人员与资质测试包"
    pers_dir = p_root / "personnel"
    qual_dir = p_root / "qualifications"
    audit_dir = p_root / "financial_audits"
    for d in (pers_dir, qual_dir, audit_dir):
        d.mkdir(parents=True, exist_ok=True)

    roles = ["项目负责人", "技术负责人", "阴保工程师", "管道检测工程师", "专职安全员", "施工员", "资料员"]
    certs_pool = [
        ("AMPP NACE 阴极保护工程师", "CP3", "阴极保护"),
        ("CAP 阴极保护专业人员", "CPL2", "防腐蚀与阴极保护"),
        ("二级建造师", "二级", "机电工程"),
        ("安全生产考核合格证（C证）", "C证", "安全生产"),
        ("高级工程师职称证", "高级", "腐蚀与防护"),
        ("中级工程师职称证", "中级", "油气储运"),
    ]
    projects = ["酒泉输油站阴保改造", "潍坊输油处杂散电流治理", "青岛LNG站场防腐运维", "西气东输年度检测"]

    personnel_manifest = []
    for i in range(30):
        name = f"{SURNAMES[i % len(SURNAMES)]}{GIVEN_NAMES[i % len(GIVEN_NAMES)]}"
        pid = f"P{i + 1:03d}"
        folder = pers_dir / f"{pid}-{name}"
        folder.mkdir(parents=True, exist_ok=True)
        cert_name, cert_level, major = certs_pool[i % len(certs_pool)]
        role_title = roles[i % len(roles)]

        # Deliberate compliance scenarios
        emp_status = "active"
        disp_status = "available"
        current_project = None
        available_after = None
        if i in (28, 29):
            emp_status = "resigned"
            disp_status = "restricted"
        elif i in (26, 27):
            emp_status = "retired_rehire"
            disp_status = "available"
        elif i in (2, 7, 12, 17):
            disp_status = "assigned"
            current_project = projects[i % len(projects)]
            available_after = (today + timedelta(days=45 + i * 5)).isoformat()
        elif i == 22:
            disp_status = "restricted"

        if i in (0, 1, 2):
            valid_through = (today - timedelta(days=12 + i * 15)).isoformat()  # expired
        elif i in (3, 4):
            valid_through = (today + timedelta(days=18 + i * 3)).isoformat()  # expiring 30d
        elif i in (5, 6):
            valid_through = (today + timedelta(days=48 + i * 2)).isoformat()  # expiring 60d
        elif i in (7, 8):
            valid_through = (today + timedelta(days=75 + i)).isoformat()  # expiring 90d
        else:
            valid_through = (today + timedelta(days=365 + rng.randint(60, 720))).isoformat()

        # Social security scenarios: gap / stale / missing / up-to-date
        ss_periods: list[str] = []
        has_ss = True
        if i in (10, 11, 12):  # gap
            ss_periods = ["2026-01至2026-05", "2026-08至2026-11"]
        elif i in (13, 14, 15, 16):  # stale (>60 days ago)
            ss_periods = ["2026-01至2026-06"]
        elif i in (17, 18, 19):  # missing SS
            has_ss = False
        else:
            ss_periods = ["2026-06至2026-11"]

        has_labor = i not in (18, 23, 24)
        cert_no = f"SIM-{2021 + (i % 5)}-{i + 1:04d}"

        # Write crisp lightweight PNGs for first 6 people, fast tiny PNGs for rest
        def _write_card_png(target: Path, heading: str, body: list[str], seal: bool = False):
            if i < 6:
                im = _make_doc_image(heading, body, size=(560, 420), red_seal=seal)
            else:
                im = Image.new("RGB", (320, 220), (248, 250, 252))
                d = ImageDraw.Draw(im)
                d.rectangle((10, 10, 310, 210), outline=(180, 190, 200))
                d.text((22, 24), f"{pid} {cert_no}", fill=(30, 40, 55))
            im.save(target, format="PNG")
            im.close()

        cert_file = folder / f"01_{name}_{cert_name}.png"
        _write_card_png(cert_file, cert_name, [f"姓名：{name}", f"等级：{cert_level}", f"专业：{major}", f"证号：{cert_no}", f"有效期至：{valid_through}"], seal=True)

        items = [
            {
                "file": cert_file.relative_to(root).as_posix(),
                "name": f"{name}-{cert_name}",
                "page_role": "执业/专业证书",
                "valid_through": valid_through,
                "structured_facts": {
                    "person_name": name,
                    "role_title": role_title,
                    "employment_status": emp_status,
                    "dispatch_status": disp_status,
                    **({"current_project": current_project} if current_project else {}),
                    **({"available_after": available_after} if available_after else {}),
                    "certificate_name": cert_name,
                    "certificate_level": cert_level,
                    "registered_major": major,
                    "certificate_no": cert_no,
                    "page_role": "执业/专业证书",
                    "has_social_security": has_ss,
                    "has_labor_contract": has_labor,
                },
            }
        ]
        if has_labor:
            labor_file = folder / f"02_{name}_劳动合同.png"
            _write_card_png(labor_file, "劳动合同（签章页）", [f"员工姓名：{name}", "用人单位：示范防腐蚀工程有限公司", "合同期限：无固定期限"], seal=True)
            items.append({
                "file": labor_file.relative_to(root).as_posix(),
                "name": f"{name}-劳动合同",
                "page_role": "劳动合同",
                "structured_facts": {
                    "person_name": name,
                    "employment_status": emp_status,
                    "dispatch_status": disp_status,
                    **({"current_project": current_project} if current_project else {}),
                    **({"available_after": available_after} if available_after else {}),
                    "page_role": "劳动合同",
                    "has_labor_contract": True,
                },
            })
        for s_idx, period in enumerate(ss_periods, 1):
            ss_file = folder / f"03_{name}_社保证明_{period}.png"
            _write_card_png(ss_file, "社会保险参保缴费证明", [f"参保人：{name}", f"缴费时段：{period}", "缴费单位：示范防腐蚀工程有限公司"], seal=True)
            items.append({
                "file": ss_file.relative_to(root).as_posix(),
                "name": f"{name}-社保证明({period})",
                "page_role": "社保证明",
                "structured_facts": {
                    "person_name": name,
                    "employment_status": emp_status,
                    "dispatch_status": disp_status,
                    **({"current_project": current_project} if current_project else {}),
                    **({"available_after": available_after} if available_after else {}),
                    "social_security_period": period,
                    "page_role": "社保证明",
                    "has_social_security": True,
                },
            })

        personnel_manifest.append({
            "group_key": f"sim-person-{pid.lower()}",
            "group_title": f"{name} · 人员资质",
            "category": "personnel_social_security",
            "items": items,
        })

    # Enterprise certs & 3-year financial audits
    certs_manifest = []
    cert_specs = [
        ("business_license", "sim-biz-license", "营业执照副本", "营业执照副本", "91370200SIM000001X", (today + timedelta(days=3650)).isoformat(), "副本原件"),
        ("qualification_certificate", "sim-qual-safety", "安全生产许可证", "安全生产许可证", "（鲁）JZ安许证字[2023]009911", (today + timedelta(days=22)).isoformat(), "正本"),
        ("qualification_certificate", "sim-qual-anticorr", "防水防腐保温工程专业承包壹级", "防水防腐保温工程专业承包壹级", "D237008899", (today + timedelta(days=520)).isoformat(), "副本"),
        ("qualification_certificate", "sim-qual-iso9001", "ISO9001/14001/45001三体系认证", "管理体系认证证书", "00124Q30099R1M", (today + timedelta(days=410)).isoformat(), "认证证书"),
        ("qualification_certificate", "sim-qual-bank", "基本存款账户开户许可证", "基本存款账户信息", "J4520001998821", None, "开户许可"),
    ]
    for cat, gkey, gtitle, cname, cno, vthrough, prole in cert_specs:
        fpath = qual_dir / f"{gkey}.png"
        im = _make_doc_image(cname, [f"单位：示范防腐蚀工程有限公司", f"证号：{cno}", f"有效期至：{vthrough or '长期'}"], size=(600, 440), red_seal=True)
        im.save(fpath, format="PNG")
        im.close()
        certs_manifest.append({
            "group_key": gkey,
            "group_title": gtitle,
            "category": cat,
            "items": [{
                "file": fpath.relative_to(root).as_posix(),
                "name": gtitle,
                "valid_through": vthrough,
                "structured_facts": {"certificate_name": cname, "certificate_no": cno, "page_role": prole},
            }],
        })

    for yr in (2023, 2024, 2025):
        ap = audit_dir / f"{yr}年度财务审计报告.pdf"
        _save_visual_pdf(
            ap,
            [
                (f"{yr}年度财务审计报告", [f"被审计单位：示范防腐蚀工程有限公司", f"审计年度：{yr}", "审计意见：标准无保留意见"], True),
                ("资产负债表与利润表摘要", [f"报告年度：{yr} 年度", "资产总计、营业收入及净利润（仿真数据）。"], False),
            ],
        )
        certs_manifest.append({
            "group_key": f"sim-audit-{yr}",
            "group_title": f"{yr}年度财务审计报告",
            "category": "financial_audit",
            "items": [{
                "file": ap.relative_to(root).as_posix(),
                "name": f"{yr}年度财务审计报告.pdf",
                "structured_facts": {"audit_year": str(yr), "audit_firm": "示范致同会计师事务所", "page_role": "完整报告"},
            }],
        })

    return {"personnel": personnel_manifest, "enterprise": certs_manifest}


def generate_sim_drive(output_root: Path, *, contracts_per_year: dict[int, int] | None = None, seed: int = 20261209) -> dict:
    rng = random.Random(seed)
    today = date(2026, 12, 9)
    if output_root.exists():
        shutil.rmtree(output_root)
    output_root.mkdir(parents=True, exist_ok=True)

    counts = contracts_per_year or {
        2021: 60,
        2022: 80,
        2023: 110,
        2024: 130,
        2025: 130,
        2026: 75,
    }

    scan_root = output_root / "2012年开始合同扫描件"
    scan_root.mkdir(parents=True, exist_ok=True)

    # Top-level non-contract operational clutter folders (mirrors screenshot 4)
    for clutter_top in ("备货单", "发货单", "调账申请", "应收账款", "合同收寄登记表", "投标项目明细", "合同价格审核", "技术规格书"):
        d = output_root / clutter_top
        d.mkdir(parents=True, exist_ok=True)
        write_simple_xlsx(d / f"{clutter_top}-2026.xlsx", "登记", [["序号", "备注"], [1, "日常业务过程表"]])

    # Clutter subfolder inside 2012年开始合同扫描件 (mirrors screenshot 3)
    change_dir = scan_root / "变更申请单"
    change_dir.mkdir(parents=True, exist_ok=True)
    (change_dir / "变更申请-2026-01.pdf").write_bytes(_make_fast_text_pdf([["Change Request"]]))

    ledger_rows: list[list[object]] = [
        ["序号", "合同编号", "简码", "项目名称", "甲方/业主", "合同金额(元)", "签订日期", "项目经理", "专业范围"],
    ]
    ledger_seq = 0
    total_folders = 0
    visual_count = 0

    # 1. Pre-2012 cold legacy folder
    pre_dir = scan_root / "12年之前"
    for idx in range(1, 6):
        code = f"HT-11-{idx:02d}"
        _create_fast_contract(
            pre_dir / code,
            code=code,
            title=f"早期管道防腐历史合同{idx}",
            client=CLIENTS[idx % len(CLIENTS)],
            amount_wan=round(rng.uniform(18, 120), 2),
            sign_date=f"2011-{rng.randint(1, 12):02d}-15",
            has_invoice=False,
            has_acceptance=True,
            has_award=False,
            has_dup_pages=False,
            has_clutter=False,
            nested_contract_dir=False,
        )
        total_folders += 1

    # 2. Showcase 1:1 replica of 23-103 inside 2023年合同扫描件
    y2023 = scan_root / "2023年合同扫描件"
    sc = _create_showcase_23_103(y2023)
    ledger_seq += 1
    ledger_rows.append([
        ledger_seq, sc["contract_code"], sc["short_code"], sc["title"],
        sc["client"], sc["amount_yuan"], sc["sign_date"], sc["pm"], sc["scope"],
    ])
    total_folders += 1
    visual_count += 1

    # 3. Yearly folders 2021..2026 using HT-YY-NN style (matching user confirmation!)
    for year, count in sorted(counts.items()):
        year_dir = scan_root / f"{year}年合同扫描件"
        year_dir.mkdir(parents=True, exist_ok=True)
        yy = year % 100
        for idx in range(1, count + 1):
            code = f"HT-{yy:02d}-{idx:02d}"
            disc, tmpl_title, tmpl_scope = DISCIPLINE_TEMPLATES[(year * 7 + idx) % len(DISCIPLINE_TEMPLATES)]
            client = CLIENTS[(year * 3 + idx) % len(CLIENTS)]
            short_client = client.replace("中国石油天然气股份有限公司", "").replace("国家管网集团", "").replace("有限责任公司", "").replace("有限公司", "")
            title = f"{short_client}{year}年{tmpl_title}"
            amount_wan = round(rng.uniform(12.5, 480.0), 2)
            month = rng.randint(1, 11 if year == 2026 else 12)
            day = rng.randint(1, 28)
            sign_date = f"{year}-{month:02d}-{day:02d}"
            pm = PM_POOL[(idx + year) % len(PM_POOL)]

            has_invoice = rng.random() < (0.76 if year >= 2023 else 0.55)
            has_acceptance = rng.random() < (0.70 if year >= 2023 else 0.50)
            has_award = rng.random() < 0.35
            has_dup_pages = rng.random() < 0.25
            has_clutter = rng.random() < 0.35

            cdir = year_dir / code
            # Make first 4 contracts of 2024/2025/2026 rich visual scanned PDFs for live browser inspection
            if year >= 2024 and idx <= 4:
                _create_visual_contract(
                    cdir,
                    code=code,
                    title=title,
                    client=client,
                    amount_wan=amount_wan,
                    sign_date=sign_date,
                    pm=pm,
                    scope=tmpl_scope,
                    has_invoice=has_invoice or idx <= 2,
                    has_acceptance=has_acceptance or idx == 1,
                    has_award=has_award or idx == 1,
                    has_dup_pages=True,
                    has_clutter=True,
                )
                visual_count += 1
            else:
                _create_fast_contract(
                    cdir,
                    code=code,
                    title=title,
                    client=client,
                    amount_wan=amount_wan,
                    sign_date=sign_date,
                    has_invoice=has_invoice,
                    has_acceptance=has_acceptance,
                    has_award=has_award,
                    has_dup_pages=has_dup_pages,
                    has_clutter=has_clutter,
                    nested_contract_dir=(idx % 2 == 0),
                )
            total_folders += 1

            # Include ~94% in the Excel ledger, leave ~6% folder-only to exercise unmatched reporting
            if idx % 17 != 0:
                ledger_seq += 1
                ledger_rows.append([
                    ledger_seq, code, "", title, client,
                    round(amount_wan * 10000, 2), sign_date, pm, tmpl_scope,
                ])

    # 4. Special topic folder: 储罐合同 (mirrors screenshot 3)
    tank_dir = scan_root / "储罐合同"
    for idx in range(1, 11):
        code = f"HT-24-CG{idx:02d}"
        client = CLIENTS[(idx + 4) % len(CLIENTS)]
        title = f"{client[:8]}大型储罐罐底阴极保护专项合同{idx:02d}"
        amount_wan = round(rng.uniform(45.0, 260.0), 2)
        sign_date = f"2024-{rng.randint(1, 12):02d}-18"
        _create_fast_contract(
            tank_dir / code,
            code=code,
            title=title,
            client=client,
            amount_wan=amount_wan,
            sign_date=sign_date,
            has_invoice=(idx % 2 == 0),
            has_acceptance=(idx % 3 != 0),
            has_award=(idx <= 3),
            has_dup_pages=(idx <= 4),
            has_clutter=True,
            nested_contract_dir=True,
        )
        total_folders += 1
        ledger_seq += 1
        ledger_rows.append([
            ledger_seq, code, "", title, client,
            round(amount_wan * 10000, 2), sign_date, PM_POOL[idx % len(PM_POOL)], "储罐罐底网状阳极阴极保护施工",
        ])

    # 5. Add 12 ledger-only contracts (no scan folder yet) to verify reconciliation reporting
    for idx in range(81, 93):
        ledger_seq += 1
        ledger_rows.append([
            ledger_seq, f"HT-26-{idx:02d}", "", f"2026年待归档新签阴保服务合同{idx:02d}",
            CLIENTS[idx % len(CLIENTS)], round(rng.uniform(25, 180) * 10000, 2),
            "2026-12-05", PM_POOL[idx % len(PM_POOL)], "阴极保护维护（纸质件待扫描）",
        ])

    ledger_path = output_root / "合同统计" / "2021-2026合同台账汇总.xlsx"
    write_simple_xlsx(ledger_path, "合同统计", ledger_rows)

    # 6. Incremental delta pack (simulate new arrivals dropped into 2026年合同扫描件 later)
    delta_root = output_root / "增量测试包_暂未拷入"
    _create_visual_contract(
        delta_root / "HT-26-81",
        code="HT-26-81",
        title="2026年待归档新签阴保服务合同81",
        client=CLIENTS[81 % len(CLIENTS)],
        amount_wan=135.50,
        sign_date="2026-12-05",
        pm="林志远",
        scope="长输管道阴极保护与智能测试桩运维",
        has_invoice=True,
        has_acceptance=False,
        has_award=True,
        has_dup_pages=True,
        has_clutter=True,
    )

    # 7. Personnel (30) & Enterprise certs / 3-year audits
    non_contract = _generate_personnel_and_certs(output_root, rng, today)
    manifest = {
        "schema_version": "sim-archive-drive.v1",
        "generated_at": today.isoformat(),
        "contract_scan_root": scan_root.relative_to(output_root).as_posix(),
        "ledger_xlsx": ledger_path.relative_to(output_root).as_posix(),
        "total_contract_folders": total_folders,
        "visual_showcase_contracts": visual_count,
        "ledger_rows": ledger_seq,
        "personnel_groups": len(non_contract["personnel"]),
        "enterprise_groups": len(non_contract["enterprise"]),
        **non_contract,
    }
    (output_root / "sim-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parents[1] / ".local" / "archive-sim-drive",
    )
    parser.add_argument("--seed", type=int, default=20261209)
    args = parser.parse_args()
    summary = generate_sim_drive(args.out, seed=args.seed)
    print(json.dumps({k: v for k, v in summary.items() if k not in {"personnel", "enterprise"}}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
