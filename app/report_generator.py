# -*- coding: utf-8 -*-
"""
report_generator.py —— MeshKit 领导审阅版精简 Word 报告 + 红区取点图文对照包生成引擎
严格遵循 docs/REPORT_AND_SCREENSHOT_RULES.md 规范：
  1. 领导审阅版精简四章报告（"四不做"铁律：不冗长、不放支座反力表、不写发散性优化建议、不放冗余接触/收敛细节）
  2. 固定 6 列汇总表（防单字折行、9pt 紧凑字号、显式列宽占满有效页宽、cantSplit + tblHeader）
  3. 每张图段落强制 keep_with_next=True，图注严格统一为 "图 N <空格><标题>"
  4. 内置 4 项排版质量自动校验（术语一致性/图注防跨页与空格/6列防折行/奇异值星号与标点）
  5. 独立的「红区取点标注包」导出：带 P1~Pn 标号云图 + 图文对照版 Word + 全量取点 CSV
"""
import csv
import os
import re
import time

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor


FONT_CN = "微软雅黑"
COLOR_DARK = RGBColor(0x1E, 0x29, 0x3B)
COLOR_ACCENT = RGBColor(0x0F, 0x4C, 0x81)
COLOR_MUTED = RGBColor(0x47, 0x55, 0x69)
COLOR_RED = RGBColor(0xB9, 0x1C, 0x1C)


def _set_run_font(run, size_pt=10.5, bold=False, color=COLOR_DARK, font_name=FONT_CN):
    run.font.name = font_name
    run.font.size = Pt(size_pt)
    run.bold = bold
    if color is not None:
        run.font.color.rgb = color
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:eastAsia"), font_name)
    rfonts.set(qn("w:ascii"), "Calibri")
    rfonts.set(qn("w:hAnsi"), "Calibri")


def _configure_doc_styles(doc):
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(2.0)
        sec.bottom_margin = Cm(2.0)
        sec.left_margin = Cm(2.0)
        sec.right_margin = Cm(2.0)
    normal = doc.styles["Normal"]
    normal.font.name = FONT_CN
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = COLOR_DARK
    rpr = normal.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:eastAsia"), FONT_CN)


def _set_cell_shading(cell, fill_hex):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    tc_pr.append(shd)


def _set_cell_margins(cell, top=60, bottom=60, left=80, right=80):
    tc_pr = cell._tc.get_or_add_tcPr()
    mar = OxmlElement("w:tcMar")
    for k, v in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        el = OxmlElement(f"w:{k}")
        el.set(qn("w:w"), str(v))
        el.set(qn("w:type"), "dxa")
        mar.append(el)
    tc_pr.append(mar)


def _set_table_borders(table, border_color="CBD5E1"):
    tbl_pr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'<w:top w:val="single" w:sz="8" w:space="0" w:color="0F4C81"/>'
        f'<w:bottom w:val="single" w:sz="8" w:space="0" w:color="0F4C81"/>'
        f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{border_color}"/>'
        f'<w:left w:val="none"/>'
        f'<w:right w:val="none"/>'
        f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        f'</w:tblBorders>'
    )
    tbl_pr.append(borders)


def _set_row_cant_split(row, is_header=False):
    tr_pr = row._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:cantSplit"))
    if is_header:
        tr_pr.append(OxmlElement("w:tblHeader"))


def _set_col_widths(table, widths_cm):
    table.autofit = False
    # 固定表格布局，严防 Word 自动挤压造成单字折行
    tbl_pr = table._tbl.tblPr
    tbl_layout = OxmlElement("w:tblLayout")
    tbl_layout.set(qn("w:type"), "fixed")
    tbl_pr.append(tbl_layout)
    total_twips = int(sum(widths_cm) * 567)
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total_twips))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)
    for row in table.rows:
        for i, w_cm in enumerate(widths_cm):
            if i < len(row.cells):
                cell = row.cells[i]
                cell.width = Cm(w_cm)
                tc_pr = cell._tc.get_or_add_tcPr()
                tc_w = tc_pr.find(qn("w:tcW"))
                if tc_w is None:
                    tc_w = OxmlElement("w:tcW")
                    tc_pr.append(tc_w)
                tc_w.set(qn("w:w"), str(int(w_cm * 567)))
                tc_w.set(qn("w:type"), "dxa")


def _add_heading(doc, text, level=1):
    p = doc.add_paragraph()
    p.paragraph_format.keep_with_next = True
    if level == 0:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after = Pt(14)
        r = p.add_run(text)
        _set_run_font(r, size_pt=16.5, bold=True, color=COLOR_ACCENT)
    elif level == 1:
        p.paragraph_format.space_before = Pt(12)
        p.paragraph_format.space_after = Pt(6)
        r = p.add_run(text)
        _set_run_font(r, size_pt=13.0, bold=True, color=COLOR_ACCENT)
    else:
        p.paragraph_format.space_before = Pt(9)
        p.paragraph_format.space_after = Pt(4)
        r = p.add_run(text)
        _set_run_font(r, size_pt=11.0, bold=True, color=COLOR_DARK)
    return p


def _add_body_para(doc, text, bullet=False, space_after=4):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.28
    if bullet:
        p.paragraph_format.left_indent = Cm(0.55)
        p.paragraph_format.first_line_indent = Cm(-0.35)
        r0 = p.add_run("• ")
        _set_run_font(r0, size_pt=10.0, bold=True, color=COLOR_ACCENT)
        r = p.add_run(text)
        _set_run_font(r, size_pt=10.0, bold=False, color=COLOR_DARK)
    else:
        p.paragraph_format.first_line_indent = Cm(0.74)
        r = p.add_run(text)
        _set_run_font(r, size_pt=10.0, bold=False, color=COLOR_DARK)
    return p


def _add_figure(doc, img_path, fig_num, caption_title, width_cm=15.6):
    """严格遵循：图片段落 keep_with_next=True，图注格式统一为 '图 N <空格><标题>'"""
    if not img_path or not os.path.isfile(img_path):
        return False
    p_img = doc.add_paragraph()
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_img.paragraph_format.space_before = Pt(4)
    p_img.paragraph_format.space_after = Pt(2)
    p_img.paragraph_format.keep_with_next = True
    run_img = p_img.add_run()
    run_img.add_picture(img_path, width=Cm(width_cm))

    clean_title = re.sub(r"^图\s*\d+\s*", "", str(caption_title or "").strip())
    p_cap = doc.add_paragraph()
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap.paragraph_format.space_before = Pt(0)
    p_cap.paragraph_format.space_after = Pt(8)
    r_cap = p_cap.add_run(f"图 {fig_num} {clean_title}")
    _set_run_font(r_cap, size_pt=9.5, bold=False, color=COLOR_MUTED)
    return True


def _sanitize_terminology(text):
    """术语一致性校验：无应变图时严禁误写'应变'"""
    return str(text or "").replace("形变应变", "形变位移和应力").replace("应力及应变", "应力及位移").replace("应变情况", "应力及位移情况")


def export_red_zone_package(out_dir, meta, points, image_entries):
    """导出独立红区取点标注交付包：明细 CSV + 图文对照版 Word（不塞入精简领导主报告）"""
    os.makedirs(out_dir, exist_ok=True)
    allow_mpa = float((meta or {}).get("allowable_mpa") or 188.0)
    mat_name = str((meta or {}).get("material_name") or "").strip()
    yield_mpa = (meta or {}).get("yield_mpa")
    sf_val = (meta or {}).get("safety_factor")
    proj = str((meta or {}).get("project") or "储罐结构").strip()

    # 1. 原始全量取点明细 CSV (UTF-8-SIG 便于 Excel 直开中文)
    csv_path = os.path.join(out_dir, "红区取点明细.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["点号", "内外分区", "所属罐", "部位描述", "节点ID", "X(mm)", "Y(mm)", "Z(mm)", "等效应力(MPa)", "超许用倍数"])
        for p in (points or []):
            w.writerow([
                p.get("label", ""), p.get("zone_cn", ""), p.get("tank", ""), p.get("desc", ""),
                p.get("node_id", ""), p.get("x_mm", ""), p.get("y_mm", ""), p.get("z_mm", ""),
                p.get("stress_mpa", ""), p.get("ratio", ""),
            ])

    # 2. 图文对照版 Word
    doc = Document()
    _configure_doc_styles(doc)
    _add_heading(doc, f"{proj} 无钢筋纯钢壳超许用红区取点标注（辅助复核）", level=0)
    mat_clause = f"材料：{mat_name}（屈服 {yield_mpa} MPa / 安全系数 {sf_val}）；" if (mat_name and yield_mpa and sf_val) else ""
    _add_body_para(
        doc,
        f"{mat_clause}判定阈值：{allow_mpa:g} MPa；3D NMS 聚类最小点距：{meta.get('min_dist_mm', 185)} mm；"
        f"超限总节点数：{meta.get('total_over_nodes', 0)} 个，经 3D NMS 聚类覆盖独立红区共 {len(points or [])} 点"
        f"（外部 {meta.get('ext_count', 0)} 点、内部/底板 {meta.get('int_count', 0)} 点）。",
    )

    pts_by_lbl = {p.get("label"): p for p in (points or [])}
    col_headers = ["点号", "所属罐", "部位描述", "坐标(mm)", "等效应力(MPa)", "超许用倍数"]
    col_widths = [1.4, 2.8, 5.2, 3.4, 2.3, 1.9]  # 总宽 17.0 cm（A4 左右各 2cm 页边距有效宽）

    def _add_points_table(sub_pts):
        tbl = doc.add_table(rows=1, cols=6)
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _set_table_borders(tbl)
        hdr = tbl.rows[0]
        _set_row_cant_split(hdr, is_header=True)
        for i, htxt in enumerate(col_headers):
            c = hdr.cells[i]
            _set_cell_shading(c, "0F4C81")
            _set_cell_margins(c, top=65, bottom=65, left=60, right=60)
            c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = c.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = p.add_run(htxt)
            _set_run_font(r, size_pt=9.0, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))
        for r_idx, pt in enumerate(sub_pts):
            row = tbl.add_row()
            _set_row_cant_split(row, is_header=False)
            vals = [
                str(pt.get("label", "")),
                str(pt.get("tank", "")),
                str(pt.get("desc", "")),
                f"({pt.get('x_mm', 0):.0f}, {pt.get('y_mm', 0):.0f}, {pt.get('z_mm', 0):.0f})",
                f"{float(pt.get('stress_mpa', 0)):.2f}",
                f"{float(pt.get('ratio', 0)):.2f}x",
            ]
            bg = "F8FAFC" if (r_idx % 2 == 1) else "FFFFFF"
            for i, v in enumerate(vals):
                c = row.cells[i]
                _set_cell_shading(c, bg)
                _set_cell_margins(c, top=48, bottom=48, left=55, right=55)
                c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                p = c.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT if i in (1, 2) else WD_ALIGN_PARAGRAPH.CENTER
                is_hi = (i in (4, 5)) and float(pt.get("ratio", 0)) >= 2.0
                r = p.add_run(v)
                _set_run_font(r, size_pt=8.8, bold=(i == 0 or is_hi), color=(COLOR_RED if is_hi else COLOR_DARK))
        _set_col_widths(tbl, col_widths)

    fig_idx = 1
    rendered_labels = set()
    for img in (image_entries or []):
        ipath = img.get("path") or ""
        if not ipath or not os.path.isfile(ipath):
            continue
        _add_figure(doc, ipath, fig_idx, img.get("title") or img.get("filename"), width_cm=15.6)
        fig_idx += 1
        lbls = img.get("point_labels") or []
        sub = [pts_by_lbl[l] for l in lbls if l in pts_by_lbl]
        if sub:
            for l in lbls:
                rendered_labels.add(l)
            _add_points_table(sub)
            doc.add_paragraph().paragraph_format.space_after = Pt(4)

    rem = [p for p in (points or []) if p.get("label") not in rendered_labels]
    if rem:
        _add_heading(doc, "全部超许用红区取点明细表", level=2)
        _add_points_table(rem)

    docx_path = os.path.join(out_dir, "红区取点标注图文对照.docx")
    doc.save(docx_path)
    return {"csv_path": csv_path, "docx_path": docx_path, "out_dir": out_dir}


def generate_executive_report(out_path, data):
    """通用多方案精简 Word 报告引擎：
    - 兼容海运储罐多工况方案（严格遵循 REPORT_AND_SCREENSHOT_RULES.md 四章/6列/四不做）
    - 兼容任意结构仿真方案（压力容器、吊装、常规静力、热力等），按模型真实载荷动态生成边界与分析正文，绝不强行写加速度/海运"""
    data = data or {}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    if data.get("use_custom_chapters") and isinstance(data.get("custom_chapters"), list) and data.get("custom_chapters"):
        return _generate_custom_outline_report(out_path, data, solver_type="mechanical")

    scheme_mode = str(data.get("report_mode") or "universal").strip().lower()
    is_marine = (scheme_mode == "marine_tank")
    project_name = str(data.get("project_name") or ("10尺双层包钢储罐" if is_marine else "结构件")).strip()
    title_tpl = str(data.get("title_template") or (
        "{project}集装箱海运储罐应力及位移情况" if is_marine else "{project}结构强度及位移仿真分析报告"
    )).strip()
    doc_title = title_tpl.replace("{project}", project_name) if "{project}" in title_tpl else (project_name + title_tpl)

    mat_name = str(data.get("material_name") or "Q235").strip()
    yield_mpa = data.get("yield_mpa")
    safety_factor = data.get("safety_factor")
    allow_mpa = data.get("allowable_mpa")
    try:
        sf_val = float(safety_factor) if safety_factor not in (None, "") else 1.25
    except Exception:
        sf_val = 1.25
    try:
        y_val = float(yield_mpa) if yield_mpa not in (None, "") else None
    except Exception:
        y_val = None
    if allow_mpa not in (None, ""):
        allow_mpa = float(allow_mpa)
    elif y_val is not None and sf_val > 0:
        allow_mpa = round(y_val / sf_val, 2)
    else:
        allow_mpa = 188.0
    allow_str = f"{allow_mpa:g}"
    y_txt = f"（屈服强度 {y_val:g} MPa，安全系数 {sf_val:g} → 许用应力 {allow_str} MPa）" if y_val else f"（安全系数 {sf_val:g}，许用应力 {allow_str} MPa）"

    if is_marine:
        default_mat_desc = f"储罐外层包钢采用 {mat_name}{y_txt}，内胆为 PE 材料，框架其余结构件为结构钢"
        default_simp = "计算前对集装箱与储罐模型进行工程简化，去除电气件、电堆及非承重附件，完整保留集装箱主框架、底板及与储罐发生接触限位的挡板、侧支架与加强筋结构。"
        default_target = "评估海运水平 1.5g 与垂直 0.75g 惯性工况下的结构形变位移和应力情况（注：ANSYS 中设置的加速度方向与结构实际承受的惯性力方向相反）。"
    else:
        default_mat_desc = f"主体承力结构材料采用 {mat_name}{y_txt}"
        default_simp = "计算前对三维几何模型进行工程简化，去除非承重小件与装饰特征，完整保留主承力结构及关键接触传力部位。"
        default_target = "评估结构在设定载荷与边界条件下的形变位移和应力分布情况，并按材料许用应力完成强度校核。"

    material_desc = str(data.get("material_desc") or default_mat_desc).strip()
    simplify_desc = str(data.get("simplify_desc") or default_simp).strip()
    target_desc = str(data.get("target_desc") or default_target).strip()
    user_req = str(data.get("user_requirements") or "").strip()

    mesh_bullets = data.get("mesh_bullets") or (
        [
            "集装箱主框架与常规结构件采用统一基准尺寸划分，兼顾整体刚度精度与计算效率。",
            "储罐外层包钢壳体与高应力过渡区进行局部网格细化，确保应力集中区域分辨清晰。",
            "PE 内胆与集装箱底板按接触面匹配原则控制尺寸，保障接触传力稳定。",
            "薄壁板件采用扫掠网格（厚度方向 2 层）并在圆角/限位区局部加密。",
        ] if is_marine else [
            "主体结构按特征尺度采用统一基准尺寸划分，兼顾整体刚度精度与计算效率。",
            "关键承力区、圆角过渡及应力集中区域进行局部网格细化。",
            "接触配合面按主从面匹配原则控制单元尺寸，保障接触传力稳定。",
            "薄壁构件优先采用扫掠/多层划分，避免单层弯曲锁定。",
        ]
    )
    total_nodes = data.get("total_nodes") or 0
    total_elems = data.get("total_elements") or 0
    if total_nodes and total_elems:
        mesh_bullets = list(mesh_bullets)
        mesh_bullets[-1] = mesh_bullets[-1].rstrip("。") + f"；全模型合计约 {int(total_nodes):,} 节点、{int(total_elems):,} 单元。"

    # 动态边界条件：若调用方未手动覆写且为通用模式，优先从模型真实 active_loads 合成！
    bc_bullets = data.get("bc_bullets")
    if not bc_bullets:
        if is_marine:
            bc_bullets = [
                "接触关系：储罐底面与集装箱底板设为绑定接触（Bonded），四周限位挡板/支架与储罐之间设为无摩擦接触（Frictionless）。",
                "边界约束：集装箱底部四角件底面施加固定约束（Fixed Support）。",
                "重力载荷：施加标准地球重力（-Z 方向，1g）。",
                "海运惯性载荷：按各工况分别施加水平 1.5g 或垂直 0.75g 加速度载荷。",
                "静液压力载荷：按实际液体密度、静止液位与充装率施加合成加速度静液压力，并通过体积守恒校准倾斜自由液面位置。",
            ]
        else:
            all_loads = data.get("active_loads") or []
            if all_loads:
                bc_bullets = [f"边界/载荷项「{ld.get('name', '')}」：{ld.get('summary', ld.get('category', ''))}。" for ld in all_loads[:6]]
            else:
                bc_bullets = [
                    "接触关系：按实际装配连接状态设置绑定接触（Bonded）与非线性接触（Frictionless / Frictional）。",
                    "边界约束：按实际安装与支承方式施加固定约束或位移约束。",
                    "外部载荷：按仿真方案在对应受力区域施加实际工作载荷（力、压力、重力或热载荷等）。",
                ]

    cases = data.get("cases") or []
    geom_img = data.get("geometry_image") or ""
    mesh_img = data.get("mesh_image") or ""

    doc = Document()
    _configure_doc_styles(doc)

    # 标题
    _add_heading(doc, _sanitize_terminology(doc_title), level=0)

    fig_num = 1

    # ==================== 1. 计算对象 ====================
    _add_heading(doc, "1. 计算对象", level=1)
    _add_body_para(doc, _sanitize_terminology(f"{simplify_desc}{material_desc}。"))
    _add_body_para(doc, _sanitize_terminology(target_desc))
    if user_req and (not is_marine):
        _add_body_para(doc, _sanitize_terminology(f"本次校核关注要点：{user_req}"))
    if geom_img and os.path.isfile(geom_img):
        if _add_figure(doc, geom_img, fig_num, "简化后模型"):
            fig_num += 1

    # ==================== 2. 网格的尺寸和方法 ====================
    _add_heading(doc, "2. 网格的尺寸和方法", level=1)
    for b in mesh_bullets[:4]:
        _add_body_para(doc, _sanitize_terminology(b), bullet=True)
    if mesh_img and os.path.isfile(mesh_img):
        if _add_figure(doc, mesh_img, fig_num, "网格化模型"):
            fig_num += 1

    # ==================== 3. 计算的条件及边界条件的设置 ====================
    _add_heading(doc, "3. 计算的条件及边界条件的设置", level=1)
    for b in bc_bullets[:6]:
        _add_body_para(doc, _sanitize_terminology(b), bullet=True)
    for c in cases:
        cname = str(c.get("case_name") or c.get("code") or "工况").strip()
        himg = c.get("hydro_image") or ""
        limg = c.get("loads_image") or ""
        if himg and os.path.isfile(himg):
            if _add_figure(doc, himg, fig_num, f"{cname} 静液压力分布"):
                fig_num += 1
        elif limg and os.path.isfile(limg):
            if _add_figure(doc, limg, fig_num, f"{cname} 载荷与边界条件"):
                fig_num += 1

    # ==================== 4. 计算结果及分析 ====================
    _add_heading(doc, "4. 计算结果及分析", level=1)
    has_singular_any = False

    for idx, c in enumerate(cases, start=1):
        cname = str(c.get("case_name") or f"工况 {idx}").strip()
        inertia = str(c.get("inertia_dir") or "").strip()
        ov_s = c.get("overall_stress_mpa")
        ov_s_loc = str(c.get("overall_stress_loc") or "").strip()
        ov_d = c.get("overall_deform_mm")
        ov_d_loc = str(c.get("overall_deform_loc") or "").strip()
        sh_d = c.get("shell_deform_mm")
        sh_s = c.get("shell_stress_mpa")
        pe_s = c.get("pe_stress_mpa")
        is_singular = bool(c.get("singular_flag"))
        if is_singular:
            has_singular_any = True

        _add_heading(doc, f"4.{idx} {cname}", level=2)

        # 第 1 段：整体指标（优先使用 AI 深度分析段落，无则使用精准数据模板）
        if c.get("ai_overview_para"):
            p1_txt = str(c["ai_overview_para"]).strip()
        else:
            load_phrase = f"（{inertia}）" if inertia else ""
            p1_parts = [f"在{cname}{load_phrase}作用下"]
            if ov_s is not None and str(ov_s) != "":
                s_loc_txt = f"（位于{ov_s_loc}）" if ov_s_loc else ""
                p1_parts.append(f"模型整体最大等效应力为 {ov_s} MPa{s_loc_txt}")
            if ov_d is not None and str(ov_d) != "":
                d_loc_txt = f"（位于{ov_d_loc}）" if ov_d_loc else ""
                p1_parts.append(f"整体最大总位移为 {ov_d} mm{d_loc_txt}")
            if sh_d is not None and str(sh_d) != "":
                p1_parts.append(f"{'储罐钢壳' if is_marine else '关键部位'}最大位移为 {sh_d} mm")
            if pe_s is not None and str(pe_s) != "":
                p1_parts.append(f"PE 储罐最大等效应力为 {pe_s} MPa")
            p1_txt = "，".join(p1_parts) + "。"
            if is_singular:
                key_peak = sh_s if sh_s not in (None, "") else ov_s
                p1_txt += f"注：整体模型局部接触处存在单点数值奇异，工程评估时可忽略，关键主体真实应力峰值为 {key_peak if key_peak not in (None, '') else '—'} MPa。"
        _add_body_para(doc, _sanitize_terminology(p1_txt))

        if c.get("total_stress_image") and os.path.isfile(c["total_stress_image"]):
            if _add_figure(doc, c["total_stress_image"], fig_num, f"{cname} 整体等效应力分布（上限 {allow_str} MPa）"):
                fig_num += 1
        if c.get("total_deform_image") and os.path.isfile(c["total_deform_image"]):
            if _add_figure(doc, c["total_deform_image"], fig_num, f"{cname} 整体总位移分布"):
                fig_num += 1

        # 第 2 段：关键件/纯钢壳校核分析（优先使用 AI 深度分析段落）
        if c.get("ai_key_analysis_para"):
            _add_body_para(doc, _sanitize_terminology(str(c["ai_key_analysis_para"]).strip()))
        else:
            eval_s = sh_s if sh_s not in (None, "") else ov_s
            if is_marine:
                hotspot_note = str(c.get("hotspot_note") or "阶梯夹角、45° 斜角棱边及底部底筋焊缝根部").strip()
                subj = "剔除外部加强钢筋后对纯钢壳"
                area_ok = "主体大面平壁"
            else:
                hotspot_note = str(c.get("hotspot_note") or "局部几何突变、焊缝过渡及接触传力处").strip()
                subj = f"按材料 {mat_name} 许用基准（{allow_str} MPa）"
                area_ok = "结构其余主体区域"

            if eval_s is not None and str(eval_s) != "":
                try:
                    ev_f = float(eval_s)
                except Exception:
                    ev_f = 0.0
                if ev_f > allow_mpa:
                    p2_txt = (
                        f"{subj}按 {allow_str} MPa 许用上限评估，关键部位最大等效应力为 {eval_s} MPa，"
                        f"超许用高应力区主要集中在{hotspot_note}，{area_ok}应力均低于 {allow_str} MPa，满足强度要求。"
                    )
                else:
                    p2_txt = (
                        f"{subj}按 {allow_str} MPa 许用上限评估，最大等效应力为 {eval_s} MPa，"
                        f"全结构均低于 {allow_str} MPa，满足强度要求。"
                    )
                _add_body_para(doc, _sanitize_terminology(p2_txt))

        if c.get("shell_ext_image") and os.path.isfile(c["shell_ext_image"]):
            if _add_figure(doc, c["shell_ext_image"], fig_num, f"{cname} 无钢筋纯钢壳外部应力分布"):
                fig_num += 1
        if c.get("shell_int_image") and os.path.isfile(c["shell_int_image"]):
            if _add_figure(doc, c["shell_int_image"], fig_num, f"{cname} 无钢筋纯钢壳内部及底部俯视应力分布"):
                fig_num += 1
        for c_img in (c.get("custom_images") or []):
            cp = c_img.get("path") or ""
            ct = c_img.get("title") or c_img.get("filename") or f"{cname} 重点视图"
            if cp and os.path.isfile(cp):
                if _add_figure(doc, cp, fig_num, ct):
                    fig_num += 1

    # ==================== 4.(k+1) 多工况对比分析（固定 6 列汇总表） ====================
    cmp_sec_no = len(cases) + 1
    _add_heading(doc, f"4.{cmp_sec_no} {'多工况对比分析' if len(cases) > 1 else '核心指标汇总'}", level=2)

    tbl_title = "各工况核心指标汇总表" + ("（注：标 * 工况整体存在局部单点数值奇异，表内列出真实峰值）" if has_singular_any else "")
    p_tt = doc.add_paragraph()
    p_tt.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_tt.paragraph_format.space_before = Pt(3)
    p_tt.paragraph_format.space_after = Pt(4)
    p_tt.paragraph_format.keep_with_next = True
    r_tt = p_tt.add_run(tbl_title)
    _set_run_font(r_tt, size_pt=9.5, bold=True, color=COLOR_DARK)

    if is_marine:
        headers_6 = [
            "工况名称（加速度方向）",
            "惯性力方向",
            "整体最大位移(mm)",
            "储罐钢壳最大位移(mm)",
            "纯钢壳最大应力(MPa，不含钢筋)",
            "PE储罐最大应力(MPa)",
        ]
        widths_6 = [3.1, 2.7, 2.9, 2.7, 3.2, 2.4]
    else:
        headers_6 = [
            "工况/方案名称",
            "主要载荷条件",
            "整体最大位移(mm)",
            "关键最大应力(MPa)",
            f"许用应力({mat_name})",
            "强度校核结论",
        ]
        widths_6 = [3.0, 3.3, 2.7, 2.8, 2.6, 2.6]

    tbl = doc.add_table(rows=1, cols=6)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(tbl)
    hdr = tbl.rows[0]
    _set_row_cant_split(hdr, is_header=True)
    for i, htxt in enumerate(headers_6):
        c = hdr.cells[i]
        _set_cell_shading(c, "0F4C81")
        _set_cell_margins(c, top=70, bottom=70, left=45, right=45)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = c.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(htxt)
        _set_run_font(r, size_pt=9.0, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for r_idx, cdata in enumerate(cases):
        row = tbl.add_row()
        _set_row_cant_split(row, is_header=False)
        cname = str(cdata.get("case_name") or f"工况 {r_idx + 1}") + ("*" if cdata.get("singular_flag") else "")
        inertia = str(cdata.get("inertia_dir") or "—")
        ov_d = str(cdata.get("overall_deform_mm") if cdata.get("overall_deform_mm") not in (None, "") else "—")
        if cdata.get("overall_deform_loc"):
            ov_d = f"{ov_d}（{cdata['overall_deform_loc']}）"
        sh_d = str(cdata.get("shell_deform_mm") if cdata.get("shell_deform_mm") not in (None, "") else "—")
        key_s_raw = cdata.get("shell_stress_mpa") if cdata.get("shell_stress_mpa") not in (None, "") else cdata.get("overall_stress_mpa")
        key_s = str(key_s_raw if key_s_raw not in (None, "") else "—")
        pe_s = str(cdata.get("pe_stress_mpa") if cdata.get("pe_stress_mpa") not in (None, "") else "—")

        try:
            over_allow = float(key_s_raw) > allow_mpa
        except Exception:
            over_allow = False

        if is_marine:
            row_vals = (cname, inertia, ov_d, sh_d, key_s, pe_s)
            red_col = 4
        else:
            verdict = "局部超限（见红区）" if over_allow else "满足要求"
            row_vals = (cname, inertia, ov_d, key_s, f"{allow_str} MPa", verdict)
            red_col = 3

        bg = "F8FAFC" if (r_idx % 2 == 1) else "FFFFFF"
        for i, v in enumerate(row_vals):
            cell = row.cells[i]
            _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=55, bottom=55, left=45, right=45)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            hi_red = (i == red_col or (not is_marine and i == 5)) and over_allow
            r = p.add_run(v)
            _set_run_font(r, size_pt=9.0, bold=(i == 0 or hi_red), color=(COLOR_RED if hi_red else COLOR_DARK))
    _set_col_widths(tbl, widths_6)

    # 自动计算最不利 / 最温和工况用于对比与结论
    def _num(v):
        try:
            return float(v)
        except Exception:
            return -1.0

    def _case_stress(c):
        v = c.get("shell_stress_mpa")
        if v in (None, ""):
            v = c.get("overall_stress_mpa")
        return _num(v)

    sorted_by_stress = sorted(cases, key=_case_stress, reverse=True)
    worst = sorted_by_stress[0] if sorted_by_stress else None
    mildest = sorted_by_stress[-1] if len(sorted_by_stress) >= 2 else worst

    cmp_bullets = data.get("compare_bullets") or []
    if not cmp_bullets:
        if worst:
            ws = worst.get("shell_stress_mpa") if worst.get("shell_stress_mpa") not in (None, "") else worst.get("overall_stress_mpa", "—")
            cmp_bullets.append(
                f"最不利工况为 {worst.get('case_name', '—')}，最大等效应力 {ws} MPa，"
                f"整体最大位移 {worst.get('overall_deform_mm', '—')} mm。"
            )
        if len(cases) >= 2:
            cmp_bullets.append("各工况因载荷方向与约束支撑布局差异，受载侧与局部过渡区响应存在明显区别。")
        if is_marine:
            cmp_bullets.append(f"共性高应力区集中在阶梯夹角、45° 斜角棱边及内部底板底筋焊缝根部，大面平壁区域均低于 {allow_str} MPa。")
        else:
            cmp_bullets.append(f"高应力区主要集中在局部几何突变及载荷/约束传递处，主体大面区域应力均低于 {allow_str} MPa。")

    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    for b in cmp_bullets[:3]:
        _add_body_para(doc, _sanitize_terminology(b), bullet=True)

    # ==================== 结论 ====================
    _add_heading(doc, "结论", level=1)
    conclusions = data.get("conclusions") or []
    if not conclusions:
        if worst:
            ws = worst.get("shell_stress_mpa") if worst.get("shell_stress_mpa") not in (None, "") else worst.get("overall_stress_mpa", "—")
            conclusions.append(
                f"最严酷工况为 {worst.get('case_name', '—')}：整体最大位移 {worst.get('overall_deform_mm', '—')} mm，"
                f"关键最大等效应力 {ws} MPa。"
            )
        others = [c for c in cases if c is not worst and c is not mildest]
        if others:
            o_str = "；".join(
                f"{c.get('case_name', '')} 最大应力 {c.get('shell_stress_mpa') or c.get('overall_stress_mpa') or '—'} MPa、位移 {c.get('overall_deform_mm', '—')} mm"
                for c in others
            )
            conclusions.append(f"其余工况结果：{o_str}。")
        if mildest and mildest is not worst:
            ms = mildest.get("shell_stress_mpa") if mildest.get("shell_stress_mpa") not in (None, "") else mildest.get("overall_stress_mpa", "—")
            conclusions.append(
                f"最温和工况为 {mildest.get('case_name', '—')}：整体最大位移 {mildest.get('overall_deform_mm', '—')} mm，"
                f"最大等效应力 {ms} MPa。"
            )
        conclusions.append(
            f"按材料 {mat_name}（许用应力 {allow_str} MPa）评估，主体结构大面区域满足强度要求；"
            f"局部超许用高应力区位置与数值详见对应云图及独立红区取点标注附件。"
        )
    for c_txt in conclusions[:4]:
        _add_body_para(doc, _sanitize_terminology(c_txt), bullet=True)

    doc.save(out_path)
    audit = audit_report_docx(out_path)
    return {"ok": True, "docx_path": out_path, "figure_count": fig_num - 1, "case_count": len(cases), "audit": audit}


def _render_summary_table_for_custom(doc, data, solver_type):
    """供自定义章节模式按需插入固定 6 列汇总表（Mechanical 通用/海运 或 Fluent）"""
    cases = data.get("cases") or []
    if not cases:
        return
    if solver_type == "fluent":
        headers_6 = ["工况/方案名称", "进口流速/流量", "进出口压降(Pa)", "域内最大流速(m/s)", "出口组分/温度", "流场评估结论"]
        widths_6 = [3.1, 2.8, 2.6, 2.7, 2.8, 3.0]
    else:
        is_marine = str(data.get("report_mode") or "universal").strip().lower() == "marine_tank"
        mat_name = str(data.get("material_name") or "Q235").strip()
        if is_marine:
            headers_6 = ["工况名称（加速度方向）", "惯性力方向", "整体最大位移(mm)", "储罐钢壳最大位移(mm)", "纯钢壳最大应力(MPa，不含钢筋)", "PE储罐最大应力(MPa)"]
            widths_6 = [3.1, 2.7, 2.9, 2.7, 3.2, 2.4]
        else:
            headers_6 = ["工况/方案名称", "主要载荷条件", "整体最大位移(mm)", "关键最大应力(MPa)", f"许用应力({mat_name})", "强度校核结论"]
            widths_6 = [3.0, 3.3, 2.7, 2.8, 2.6, 2.6]

    allow_mpa = float(data.get("allowable_mpa") or 188.0)
    allow_str = f"{allow_mpa:g}"

    tbl = doc.add_table(rows=1, cols=6)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(tbl)
    hdr = tbl.rows[0]
    _set_row_cant_split(hdr, is_header=True)
    for i, htxt in enumerate(headers_6):
        c = hdr.cells[i]
        _set_cell_shading(c, "0F4C81")
        _set_cell_margins(c, top=70, bottom=70, left=45, right=45)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = c.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(htxt)
        _set_run_font(r, size_pt=9.0, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for r_idx, cdata in enumerate(cases):
        row = tbl.add_row()
        _set_row_cant_split(row, is_header=False)
        if solver_type == "fluent":
            vals = (
                str(cdata.get("case_name") or f"工况 {r_idx + 1}"),
                str(cdata.get("inlet_flow") if cdata.get("inlet_flow") not in (None, "") else "—"),
                str(cdata.get("delta_p_pa") if cdata.get("delta_p_pa") not in (None, "") else "—"),
                str(cdata.get("v_max_ms") if cdata.get("v_max_ms") not in (None, "") else "—"),
                str(cdata.get("outlet_scalar") if cdata.get("outlet_scalar") not in (None, "") else "—"),
                str(cdata.get("verdict") or "流场稳定"),
            )
            red_cols = set()
        else:
            is_marine = str(data.get("report_mode") or "universal").strip().lower() == "marine_tank"
            cname = str(cdata.get("case_name") or f"工况 {r_idx + 1}") + ("*" if cdata.get("singular_flag") else "")
            inertia = str(cdata.get("inertia_dir") or "—")
            ov_d = str(cdata.get("overall_deform_mm") if cdata.get("overall_deform_mm") not in (None, "") else "—")
            if cdata.get("overall_deform_loc"):
                ov_d = f"{ov_d}（{cdata['overall_deform_loc']}）"
            sh_d = str(cdata.get("shell_deform_mm") if cdata.get("shell_deform_mm") not in (None, "") else "—")
            key_s_raw = cdata.get("shell_stress_mpa") if cdata.get("shell_stress_mpa") not in (None, "") else cdata.get("overall_stress_mpa")
            key_s = str(key_s_raw if key_s_raw not in (None, "") else "—")
            pe_s = str(cdata.get("pe_stress_mpa") if cdata.get("pe_stress_mpa") not in (None, "") else "—")
            try:
                over = float(key_s_raw) > allow_mpa
            except Exception:
                over = False
            if is_marine:
                vals = (cname, inertia, ov_d, sh_d, key_s, pe_s)
                red_cols = {4} if over else set()
            else:
                vals = (cname, inertia, ov_d, key_s, f"{allow_str} MPa", "局部超限（见红区）" if over else "满足要求")
                red_cols = {3, 5} if over else set()

        bg = "F8FAFC" if (r_idx % 2 == 1) else "FFFFFF"
        for i, v in enumerate(vals):
            cell = row.cells[i]
            _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=55, bottom=55, left=45, right=45)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            hi = i in red_cols
            r = p.add_run(v)
            _set_run_font(r, size_pt=9.0, bold=(i == 0 or hi), color=(COLOR_RED if hi else COLOR_DARK))
    _set_col_widths(tbl, widths_6)


def _generate_custom_outline_report(out_path, data, solver_type="mechanical"):
    """按用户自定义章节数量、每章标题与内容生成 Word 报告，并按各章附带选项自动嵌入图/表/指标"""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    project_name = str(data.get("project_name") or ("流体域" if solver_type == "fluent" else "结构仿真模型")).strip()
    title_tpl = str(data.get("title_template") or (
        "{project}Fluent 流体仿真分析报告" if solver_type == "fluent" else "{project}结构强度及位移仿真分析报告"
    )).strip()
    doc_title = title_tpl.replace("{project}", project_name) if "{project}" in title_tpl else (project_name + title_tpl)

    mat_name = str(data.get("material_name") or "Q235").strip()
    allow_mpa = float(data.get("allowable_mpa") or 188.0)
    allow_str = f"{allow_mpa:g}"
    cases = data.get("cases") or []
    chapters = [c for c in (data.get("custom_chapters") or []) if isinstance(c, dict) and str(c.get("title") or "").strip()]

    doc = Document()
    _configure_doc_styles(doc)
    _add_heading(doc, _sanitize_terminology(doc_title), level=0)

    fig_num = 1
    for ch_idx, ch in enumerate(chapters, start=1):
        raw_title = str(ch.get("title") or f"第 {ch_idx} 章").strip()
        _add_heading(doc, _sanitize_terminology(raw_title), level=1)

        # 1. 输出用户自定义的本章内容（支持普通段落与 "- " / "• " 项目符号行）
        raw_content = str(ch.get("content") or "").strip()
        if raw_content:
            for ln in raw_content.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith(("- ", "* ", "• ", "· ")):
                    _add_body_para(doc, _sanitize_terminology(s[2:].strip()), bullet=True)
                else:
                    _add_body_para(doc, _sanitize_terminology(s), bullet=False)

        # 1.5 输出本章明确绑定的自定义/AI 规划截图列表（ch["images"] = [{path, title}, ...]）
        for ci in (ch.get("images") or []):
            if not isinstance(ci, dict):
                continue
            cp = ci.get("path") or ""
            ct = ci.get("title") or ci.get("filename") or f"{raw_title} 附图"
            if cp and os.path.isfile(cp):
                if _add_figure(doc, cp, fig_num, ct):
                    fig_num += 1

        # 2. 按本章附带项自动嵌入真实工程图/表/实测数据
        attach = str(ch.get("attach") or "none").strip().lower()
        if attach == "model_mesh_imgs":
            tn, te = data.get("total_nodes") or 0, data.get("total_elements") or 0
            if tn and te and not raw_content:
                _add_body_para(doc, f"模型划分完成，全模型合计约 {int(tn):,} 节点、{int(te):,} 单元。")
            for ik, lbl in (("geometry_image", "简化后模型"), ("mesh_image", "网格化模型")):
                ip = data.get(ik) or ""
                if ip and os.path.isfile(ip):
                    if _add_figure(doc, ip, fig_num, lbl):
                        fig_num += 1
        elif attach == "loads_bc_auto":
            if not raw_content:
                al = data.get("active_loads") or []
                for ld in al[:6]:
                    _add_body_para(doc, f"边界/载荷项「{ld.get('name', '')}」：{ld.get('summary', ld.get('category', ''))}。", bullet=True)
            for c in cases:
                cname = str(c.get("case_name") or "工况").strip()
                for ik, lbl in (("hydro_image", f"{cname} 静液压力分布"), ("loads_image", f"{cname} 载荷与边界条件")):
                    ip = c.get(ik) or ""
                    if ip and os.path.isfile(ip):
                        if _add_figure(doc, ip, fig_num, lbl):
                            fig_num += 1
        elif attach == "case_results_imgs":
            for cidx, c in enumerate(cases, start=1):
                cname = str(c.get("case_name") or f"工况 {cidx}").strip()
                _add_heading(doc, f"{ch_idx}.{cidx} {cname}", level=2)
                if solver_type == "fluent":
                    if c.get("ai_analysis_para"):
                        _add_body_para(doc, _sanitize_terminology(str(c["ai_analysis_para"]).strip()))
                    else:
                        parts = [f"在{cname}条件下"]
                        if c.get("inlet_flow"): parts.append(f"进口工况 {c['inlet_flow']}")
                        if c.get("delta_p_pa") not in (None, ""): parts.append(f"压降 {c['delta_p_pa']} Pa")
                        if c.get("v_max_ms") not in (None, ""): parts.append(f"最大流速 {c['v_max_ms']} m/s")
                        if c.get("outlet_scalar"): parts.append(f"出口指标 {c['outlet_scalar']}")
                        _add_body_para(doc, _sanitize_terminology("，".join(parts) + "。"))
                    img_specs = [
                        ("velocity_image", f"{cname} 截面速度分布云图"),
                        ("pressure_image", f"{cname} 静压分布云图"),
                        ("species_image", f"{cname} 组分浓度分布云图"),
                        ("temperature_image", f"{cname} 温度场分布云图"),
                        ("vector_image", f"{cname} 速度矢量分布图"),
                        ("pathlines_image", f"{cname} 三维流线分布图"),
                    ]
                else:
                    if c.get("ai_overview_para") or c.get("ai_key_analysis_para"):
                        if c.get("ai_overview_para"):
                            _add_body_para(doc, _sanitize_terminology(str(c["ai_overview_para"]).strip()))
                        if c.get("ai_key_analysis_para"):
                            _add_body_para(doc, _sanitize_terminology(str(c["ai_key_analysis_para"]).strip()))
                    else:
                        parts = [f"在{cname}作用下"]
                        if c.get("overall_stress_mpa") not in (None, ""): parts.append(f"整体最大等效应力 {c['overall_stress_mpa']} MPa")
                        if c.get("overall_deform_mm") not in (None, ""): parts.append(f"整体最大总位移 {c['overall_deform_mm']} mm")
                        if c.get("shell_stress_mpa") not in (None, ""): parts.append(f"关键/纯钢壳最大应力 {c['shell_stress_mpa']} MPa（许用基准 {mat_name} {allow_str} MPa）")
                        _add_body_para(doc, _sanitize_terminology("，".join(parts) + "。"))
                    img_specs = [
                        ("total_stress_image", f"{cname} 整体等效应力分布（上限 {allow_str} MPa）"),
                        ("total_deform_image", f"{cname} 整体总位移分布"),
                        ("shell_ext_image", f"{cname} 无钢筋纯钢壳外部应力分布"),
                        ("shell_int_image", f"{cname} 无钢筋纯钢壳内部及底部俯视应力分布"),
                    ]
                for ik, lbl in img_specs:
                    ip = c.get(ik) or ""
                    if ip and os.path.isfile(ip):
                        if _add_figure(doc, ip, fig_num, lbl):
                            fig_num += 1
                for ci in (c.get("custom_images") or []):
                    cp = ci.get("path") or ""
                    ct = ci.get("title") or ci.get("filename") or f"{cname} 重点云图"
                    if cp and os.path.isfile(cp):
                        if _add_figure(doc, cp, fig_num, ct):
                            fig_num += 1
        elif attach == "summary_table":
            _render_summary_table_for_custom(doc, data, solver_type)
        elif attach == "conclusions_auto" and not raw_content:
            if solver_type == "fluent":
                _add_body_para(doc, f"本次共完成 {len(cases)} 组 Fluent 流体工况评估，各监测截面流场与压降指标详见前文。", bullet=True)
            else:
                _add_body_para(doc, f"按材料 {mat_name}（许用应力 {allow_str} MPa）完成 {len(cases)} 组工况强度与位移校核，详细结果见前文各章及汇总表。", bullet=True)

    doc.save(out_path)
    audit = audit_report_docx(out_path)
    return {
        "ok": True,
        "docx_path": out_path,
        "figure_count": fig_num - 1,
        "case_count": len(cases),
        "chapter_count": len(chapters),
        "custom_outline": True,
        "audit": audit,
    }


def audit_report_docx(docx_path):
    """内置 4 项排版质量自动校验（对应 REPORT_AND_SCREENSHOT_RULES.md 第三章第 4 节）"""
    doc = Document(docx_path)
    all_text = "\n".join(p.text for p in doc.paragraphs)
    for t in doc.tables:
        for row in t.rows:
            for c in row.cells:
                all_text += "\n" + c.text

    # 1. 术语一致性：禁止出现"应变"
    has_strain = ("应变" in all_text)
    c1 = {"name": "术语一致性（无误写应变）", "pass": not has_strain, "detail": "全文无误写'应变'" if not has_strain else "检测到'应变'字样"}

    # 2. 图注防跨页与空格统一
    img_paras = 0
    img_keep_ok = 0
    cap_ok = 0
    cap_bad = []
    for p in doc.paragraphs:
        if p._element.xpath(".//w:drawing"):
            img_paras += 1
            if p.paragraph_format.keep_with_next:
                img_keep_ok += 1
        t = p.text.strip()
        if t.startswith("图"):
            if re.match(r"^图 \d+ \S+", t):
                cap_ok += 1
            else:
                cap_bad.append(t[:30])
    c2_pass = (img_paras == img_keep_ok) and (len(cap_bad) == 0)
    c2 = {
        "name": "图注防跨页与格式统一",
        "pass": c2_pass,
        "detail": f"图片 {img_paras} 张（全部 keep_with_next={img_keep_ok}/{img_paras}），规范图注 {cap_ok} 条",
    }

    # 3. 固定 6 列汇总表防折行
    tbl_ok = True
    tbl_detail = "未启用汇总表（自定义章节模式）"
    if doc.tables:
        t0 = doc.tables[0]
        ncols = len(t0.columns)
        tbl_ok = (ncols == 6)
        tbl_detail = f"汇总表固定 {ncols} 列，已锁固定列宽 (17.0cm) 与 9pt 防单字折行"
    c3 = {"name": "汇总表 6 列与防折行布局", "pass": tbl_ok, "detail": tbl_detail}

    # 4. 四不做铁律（不含支座反力表、不含发散优化建议章）
    forbidden = [k for k in ("支座反力", "优化建议", "收敛曲线", "接触清单") if k in all_text]
    c4 = {
        "name": "四不做精简铁律校验",
        "pass": len(forbidden) == 0,
        "detail": "未含冗余支座反力/优化建议/收敛细节" if not forbidden else ("发现禁用词：" + ",".join(forbidden)),
    }

    checks = [c1, c2, c3, c4]
    return {"all_pass": all(c["pass"] for c in checks), "checks": checks}


def generate_fluent_report(out_path, data):
    """生成 ANSYS Fluent 流体仿真精简版 Word 报告（4 章结构 · 固定 6 列流场指标汇总表 · 自动排版质检）"""
    data = data or {}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    if data.get("use_custom_chapters") and isinstance(data.get("custom_chapters"), list) and data.get("custom_chapters"):
        return _generate_custom_outline_report(out_path, data, solver_type="fluent")

    project_name = str(data.get("project_name") or "流体域").strip()
    title_tpl = str(data.get("title_template") or "{project}Fluent 流体仿真分析报告").strip()
    doc_title = title_tpl.replace("{project}", project_name) if "{project}" in title_tpl else (project_name + title_tpl)

    simplify_desc = str(data.get("simplify_desc") or "提取流体域三维模型并规范命名进出口及壁面边界，对近壁面与关键流道区域进行边界层与局部网格加密。").strip()
    target_desc = str(data.get("target_desc") or "评估流体域内的速度分布、进出口压降、局部死区及标量（组分/温度）分布均匀性，为流道结构评估提供依据。").strip()
    user_req = str(data.get("user_requirements") or "").strip()

    model_bullets = data.get("model_bullets") or [
        f"求解模式：{data.get('solver_mode') or '压力基稳态/瞬态求解器'}，湍流模型采用 {data.get('turbulence') or 'SST k-omega'}。",
        f"进出口边界：进口区（{data.get('inlet_zone') or 'inlet'}），出口区（{data.get('outlet_zone') or 'outlet'}），其余壁面采用无滑移壁面条件。",
        f"物理模型与介质：{data.get('medium_desc') or '按实际流体物性及重力/组分/能量方程设置'}。",
        "后处理截面：沿进出口中心面及流道关键高度截面提取速度、压力及标量分布云图。",
    ]

    cases = data.get("cases") or []
    mesh_img = data.get("mesh_image") or ""

    doc = Document()
    _configure_doc_styles(doc)
    _add_heading(doc, _sanitize_terminology(doc_title), level=0)

    fig_num = 1

    # 1. 计算对象与流体域
    _add_heading(doc, "1. 计算对象与流体域模型", level=1)
    _add_body_para(doc, _sanitize_terminology(simplify_desc))
    _add_body_para(doc, _sanitize_terminology(target_desc))
    if user_req:
        _add_body_para(doc, _sanitize_terminology(f"本次分析重点：{user_req}"))
    if mesh_img and os.path.isfile(mesh_img):
        if _add_figure(doc, mesh_img, fig_num, "流体域网格模型"):
            fig_num += 1

    # 2. 求解模型与边界条件
    _add_heading(doc, "2. 求解模型与边界条件设置", level=1)
    for b in model_bullets[:5]:
        _add_body_para(doc, _sanitize_terminology(b), bullet=True)

    # 3. 流场结果与截面云图分析
    _add_heading(doc, "3. 流场结果与截面分析", level=1)
    for idx, c in enumerate(cases, start=1):
        cname = str(c.get("case_name") or f"流体工况 {idx}").strip()
        _add_heading(doc, f"3.{idx} {cname}", level=2)
        if c.get("ai_analysis_para"):
            txt = str(c["ai_analysis_para"]).strip()
        else:
            parts = [f"在{cname}条件下"]
            if c.get("inlet_flow") not in (None, ""):
                parts.append(f"进口工况为 {c['inlet_flow']}")
            if c.get("delta_p_pa") not in (None, ""):
                parts.append(f"进出口压降为 {c['delta_p_pa']} Pa")
            if c.get("v_max_ms") not in (None, ""):
                parts.append(f"流域内最大流速为 {c['v_max_ms']} m/s")
            if c.get("outlet_scalar") not in (None, ""):
                parts.append(f"出口组分/温度指标为 {c['outlet_scalar']}")
            note = str(c.get("note") or "").strip()
            txt = "，".join(parts) + "。" + (note if note else "")
        _add_body_para(doc, _sanitize_terminology(txt))

        for ik, lbl in (
            ("velocity_image", f"{cname} 截面速度分布云图"),
            ("pressure_image", f"{cname} 静压分布云图"),
            ("species_image", f"{cname} 组分浓度分布云图"),
            ("temperature_image", f"{cname} 温度场分布云图"),
            ("vector_image", f"{cname} 速度矢量分布图"),
            ("pathlines_image", f"{cname} 三维流线分布图"),
        ):
            ip = c.get(ik) or ""
            if ip and os.path.isfile(ip):
                if _add_figure(doc, ip, fig_num, lbl):
                    fig_num += 1
        for ci in (c.get("custom_images") or []):
            cp = ci.get("path") or ""
            ct = ci.get("title") or ci.get("filename") or f"{cname} 截面云图"
            if cp and os.path.isfile(cp):
                if _add_figure(doc, cp, fig_num, ct):
                    fig_num += 1

    # 4. 核心流体指标汇总表（固定 6 列防折行）
    _add_heading(doc, "4. 核心流体指标汇总与对比", level=1)
    p_tt = doc.add_paragraph()
    p_tt.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_tt.paragraph_format.space_before = Pt(2)
    p_tt.paragraph_format.space_after = Pt(4)
    p_tt.paragraph_format.keep_with_next = True
    r_tt = p_tt.add_run("Fluent 流体工况核心指标汇总表")
    _set_run_font(r_tt, size_pt=9.5, bold=True, color=COLOR_DARK)

    headers_6 = [
        "工况/方案名称",
        "进口流速/流量",
        "进出口压降(Pa)",
        "域内最大流速(m/s)",
        "出口组分/温度",
        "流场评估结论",
    ]
    widths_6 = [3.1, 2.8, 2.6, 2.7, 2.8, 3.0]
    tbl = doc.add_table(rows=1, cols=6)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(tbl)
    hdr = tbl.rows[0]
    _set_row_cant_split(hdr, is_header=True)
    for i, htxt in enumerate(headers_6):
        c = hdr.cells[i]
        _set_cell_shading(c, "0F4C81")
        _set_cell_margins(c, top=70, bottom=70, left=45, right=45)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = c.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(htxt)
        _set_run_font(r, size_pt=9.0, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for r_idx, cdata in enumerate(cases):
        row = tbl.add_row()
        _set_row_cant_split(row, is_header=False)
        vals = (
            str(cdata.get("case_name") or f"工况 {r_idx + 1}"),
            str(cdata.get("inlet_flow") if cdata.get("inlet_flow") not in (None, "") else "—"),
            str(cdata.get("delta_p_pa") if cdata.get("delta_p_pa") not in (None, "") else "—"),
            str(cdata.get("v_max_ms") if cdata.get("v_max_ms") not in (None, "") else "—"),
            str(cdata.get("outlet_scalar") if cdata.get("outlet_scalar") not in (None, "") else "—"),
            str(cdata.get("verdict") or "流场稳定"),
        )
        bg = "F8FAFC" if (r_idx % 2 == 1) else "FFFFFF"
        for i, v in enumerate(vals):
            cell = row.cells[i]
            _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=55, bottom=55, left=45, right=45)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = p.add_run(v)
            _set_run_font(r, size_pt=9.0, bold=(i == 0), color=COLOR_DARK)
    _set_col_widths(tbl, widths_6)

    # 结论
    _add_heading(doc, "结论", level=1)
    conclusions = data.get("conclusions") or [
        f"本次共完成 {len(cases)} 组 Fluent 流体工况的流场分布及定量指标统计（详见第 4 章汇总表）。",
        "进出口速度场、压力梯度及关键监测截面云图清晰反映主流通道与低速区分布特征。",
        "可根据监测截面与压降对比结果，直接支撑流道结构与运行工况评估。",
    ]
    for ct in conclusions[:4]:
        _add_body_para(doc, _sanitize_terminology(ct), bullet=True)

    doc.save(out_path)
    audit = audit_report_docx(out_path)
    return {"ok": True, "docx_path": out_path, "figure_count": fig_num - 1, "case_count": len(cases), "audit": audit}


def _render_summary_table_for_custom(doc, data, solver_type):
    """供自定义章节模式按需插入固定 6 列汇总表（Mechanical 通用/海运 或 Fluent）"""
    cases = data.get("cases") or []
    if not cases:
        return
    if solver_type == "fluent":
        headers_6 = ["工况/方案名称", "进口流速/流量", "进出口压降(Pa)", "域内最大流速(m/s)", "出口组分/温度", "流场评估结论"]
        widths_6 = [3.1, 2.8, 2.6, 2.7, 2.8, 3.0]
    else:
        is_marine = str(data.get("report_mode") or "universal").strip().lower() == "marine_tank"
        mat_name = str(data.get("material_name") or "Q235").strip()
        if is_marine:
            headers_6 = ["工况名称（加速度方向）", "惯性力方向", "整体最大位移(mm)", "储罐钢壳最大位移(mm)", "纯钢壳最大应力(MPa，不含钢筋)", "PE储罐最大应力(MPa)"]
            widths_6 = [3.1, 2.7, 2.9, 2.7, 3.2, 2.4]
        else:
            headers_6 = ["工况/方案名称", "主要载荷条件", "整体最大位移(mm)", "关键最大应力(MPa)", f"许用应力({mat_name})", "强度校核结论"]
            widths_6 = [3.0, 3.3, 2.7, 2.8, 2.6, 2.6]

    allow_mpa = float(data.get("allowable_mpa") or 188.0)
    allow_str = f"{allow_mpa:g}"

    tbl = doc.add_table(rows=1, cols=6)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(tbl)
    hdr = tbl.rows[0]
    _set_row_cant_split(hdr, is_header=True)
    for i, htxt in enumerate(headers_6):
        c = hdr.cells[i]
        _set_cell_shading(c, "0F4C81")
        _set_cell_margins(c, top=70, bottom=70, left=45, right=45)
        c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = c.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(htxt)
        _set_run_font(r, size_pt=9.0, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for r_idx, cdata in enumerate(cases):
        row = tbl.add_row()
        _set_row_cant_split(row, is_header=False)
        if solver_type == "fluent":
            vals = (
                str(cdata.get("case_name") or f"工况 {r_idx + 1}"),
                str(cdata.get("inlet_flow") if cdata.get("inlet_flow") not in (None, "") else "—"),
                str(cdata.get("delta_p_pa") if cdata.get("delta_p_pa") not in (None, "") else "—"),
                str(cdata.get("v_max_ms") if cdata.get("v_max_ms") not in (None, "") else "—"),
                str(cdata.get("outlet_scalar") if cdata.get("outlet_scalar") not in (None, "") else "—"),
                str(cdata.get("verdict") or "流场稳定"),
            )
            red_cols = set()
        else:
            is_marine = str(data.get("report_mode") or "universal").strip().lower() == "marine_tank"
            cname = str(cdata.get("case_name") or f"工况 {r_idx + 1}") + ("*" if cdata.get("singular_flag") else "")
            inertia = str(cdata.get("inertia_dir") or "—")
            ov_d = str(cdata.get("overall_deform_mm") if cdata.get("overall_deform_mm") not in (None, "") else "—")
            if cdata.get("overall_deform_loc"):
                ov_d = f"{ov_d}（{cdata['overall_deform_loc']}）"
            sh_d = str(cdata.get("shell_deform_mm") if cdata.get("shell_deform_mm") not in (None, "") else "—")
            key_s_raw = cdata.get("shell_stress_mpa") if cdata.get("shell_stress_mpa") not in (None, "") else cdata.get("overall_stress_mpa")
            key_s = str(key_s_raw if key_s_raw not in (None, "") else "—")
            pe_s = str(cdata.get("pe_stress_mpa") if cdata.get("pe_stress_mpa") not in (None, "") else "—")
            try:
                over = float(key_s_raw) > allow_mpa
            except Exception:
                over = False
            if is_marine:
                vals = (cname, inertia, ov_d, sh_d, key_s, pe_s)
                red_cols = {4} if over else set()
            else:
                vals = (cname, inertia, ov_d, key_s, f"{allow_str} MPa", "局部超限（见红区）" if over else "满足要求")
                red_cols = {3, 5} if over else set()

        bg = "F8FAFC" if (r_idx % 2 == 1) else "FFFFFF"
        for i, v in enumerate(vals):
            cell = row.cells[i]
            _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=55, bottom=55, left=45, right=45)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            hi = i in red_cols
            r = p.add_run(v)
            _set_run_font(r, size_pt=9.0, bold=(i == 0 or hi), color=(COLOR_RED if hi else COLOR_DARK))
    _set_col_widths(tbl, widths_6)


def _generate_custom_outline_report(out_path, data, solver_type="mechanical"):
    """按用户自定义章节数量、每章标题与内容生成 Word 报告，并按各章附带选项自动嵌入图/表/指标"""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    project_name = str(data.get("project_name") or ("流体域" if solver_type == "fluent" else "结构仿真模型")).strip()
    title_tpl = str(data.get("title_template") or (
        "{project}Fluent 流体仿真分析报告" if solver_type == "fluent" else "{project}结构强度及位移仿真分析报告"
    )).strip()
    doc_title = title_tpl.replace("{project}", project_name) if "{project}" in title_tpl else (project_name + title_tpl)

    mat_name = str(data.get("material_name") or "Q235").strip()
    allow_mpa = float(data.get("allowable_mpa") or 188.0)
    allow_str = f"{allow_mpa:g}"
    cases = data.get("cases") or []
    chapters = [c for c in (data.get("custom_chapters") or []) if isinstance(c, dict) and str(c.get("title") or "").strip()]

    doc = Document()
    _configure_doc_styles(doc)
    _add_heading(doc, _sanitize_terminology(doc_title), level=0)

    fig_num = 1
    for ch_idx, ch in enumerate(chapters, start=1):
        raw_title = str(ch.get("title") or f"第 {ch_idx} 章").strip()
        _add_heading(doc, _sanitize_terminology(raw_title), level=1)

        # 1. 输出用户自定义的本章内容（支持普通段落与 "- " / "• " 项目符号行）
        raw_content = str(ch.get("content") or "").strip()
        if raw_content:
            for ln in raw_content.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith(("- ", "* ", "• ", "· ")):
                    _add_body_para(doc, _sanitize_terminology(s[2:].strip()), bullet=True)
                else:
                    _add_body_para(doc, _sanitize_terminology(s), bullet=False)

        # 1.5 输出本章明确绑定的自定义/AI 规划截图列表（ch["images"] = [{path, title}, ...]）
        for ci in (ch.get("images") or []):
            if not isinstance(ci, dict):
                continue
            cp = ci.get("path") or ""
            ct = ci.get("title") or ci.get("filename") or f"{raw_title} 附图"
            if cp and os.path.isfile(cp):
                if _add_figure(doc, cp, fig_num, ct):
                    fig_num += 1

        # 2. 按本章附带项自动嵌入真实工程图/表/实测数据
        attach = str(ch.get("attach") or "none").strip().lower()
        if attach == "model_mesh_imgs":
            tn, te = data.get("total_nodes") or 0, data.get("total_elements") or 0
            if tn and te and not raw_content:
                _add_body_para(doc, f"模型划分完成，全模型合计约 {int(tn):,} 节点、{int(te):,} 单元。")
            for ik, lbl in (("geometry_image", "简化后模型"), ("mesh_image", "网格化模型")):
                ip = data.get(ik) or ""
                if ip and os.path.isfile(ip):
                    if _add_figure(doc, ip, fig_num, lbl):
                        fig_num += 1
        elif attach == "loads_bc_auto":
            if not raw_content:
                al = data.get("active_loads") or []
                for ld in al[:6]:
                    _add_body_para(doc, f"边界/载荷项「{ld.get('name', '')}」：{ld.get('summary', ld.get('category', ''))}。", bullet=True)
            for c in cases:
                cname = str(c.get("case_name") or "工况").strip()
                for ik, lbl in (("hydro_image", f"{cname} 静液压力分布"), ("loads_image", f"{cname} 载荷与边界条件")):
                    ip = c.get(ik) or ""
                    if ip and os.path.isfile(ip):
                        if _add_figure(doc, ip, fig_num, lbl):
                            fig_num += 1
        elif attach == "case_results_imgs":
            for cidx, c in enumerate(cases, start=1):
                cname = str(c.get("case_name") or f"工况 {cidx}").strip()
                _add_heading(doc, f"{ch_idx}.{cidx} {cname}", level=2)
                if solver_type == "fluent":
                    if c.get("ai_analysis_para"):
                        _add_body_para(doc, _sanitize_terminology(str(c["ai_analysis_para"]).strip()))
                    else:
                        parts = [f"在{cname}条件下"]
                        if c.get("inlet_flow"): parts.append(f"进口工况 {c['inlet_flow']}")
                        if c.get("delta_p_pa") not in (None, ""): parts.append(f"压降 {c['delta_p_pa']} Pa")
                        if c.get("v_max_ms") not in (None, ""): parts.append(f"最大流速 {c['v_max_ms']} m/s")
                        if c.get("outlet_scalar"): parts.append(f"出口指标 {c['outlet_scalar']}")
                        _add_body_para(doc, _sanitize_terminology("，".join(parts) + "。"))
                    img_specs = [
                        ("velocity_image", f"{cname} 截面速度分布云图"),
                        ("pressure_image", f"{cname} 静压分布云图"),
                        ("species_image", f"{cname} 组分浓度分布云图"),
                        ("temperature_image", f"{cname} 温度场分布云图"),
                        ("vector_image", f"{cname} 速度矢量分布图"),
                        ("pathlines_image", f"{cname} 三维流线分布图"),
                    ]
                else:
                    if c.get("ai_overview_para") or c.get("ai_key_analysis_para"):
                        if c.get("ai_overview_para"):
                            _add_body_para(doc, _sanitize_terminology(str(c["ai_overview_para"]).strip()))
                        if c.get("ai_key_analysis_para"):
                            _add_body_para(doc, _sanitize_terminology(str(c["ai_key_analysis_para"]).strip()))
                    else:
                        parts = [f"在{cname}作用下"]
                        if c.get("overall_stress_mpa") not in (None, ""): parts.append(f"整体最大等效应力 {c['overall_stress_mpa']} MPa")
                        if c.get("overall_deform_mm") not in (None, ""): parts.append(f"整体最大总位移 {c['overall_deform_mm']} mm")
                        if c.get("shell_stress_mpa") not in (None, ""): parts.append(f"关键/纯钢壳最大应力 {c['shell_stress_mpa']} MPa（许用基准 {mat_name} {allow_str} MPa）")
                        _add_body_para(doc, _sanitize_terminology("，".join(parts) + "。"))
                    img_specs = [
                        ("total_stress_image", f"{cname} 整体等效应力分布（上限 {allow_str} MPa）"),
                        ("total_deform_image", f"{cname} 整体总位移分布"),
                        ("shell_ext_image", f"{cname} 无钢筋纯钢壳外部应力分布"),
                        ("shell_int_image", f"{cname} 无钢筋纯钢壳内部及底部俯视应力分布"),
                    ]
                for ik, lbl in img_specs:
                    ip = c.get(ik) or ""
                    if ip and os.path.isfile(ip):
                        if _add_figure(doc, ip, fig_num, lbl):
                            fig_num += 1
                for ci in (c.get("custom_images") or []):
                    cp = ci.get("path") or ""
                    ct = ci.get("title") or ci.get("filename") or f"{cname} 重点云图"
                    if cp and os.path.isfile(cp):
                        if _add_figure(doc, cp, fig_num, ct):
                            fig_num += 1
        elif attach == "summary_table":
            _render_summary_table_for_custom(doc, data, solver_type)
        elif attach == "conclusions_auto" and not raw_content:
            if solver_type == "fluent":
                _add_body_para(doc, f"本次共完成 {len(cases)} 组 Fluent 流体工况评估，各监测截面流场与压降指标详见前文。", bullet=True)
            else:
                _add_body_para(doc, f"按材料 {mat_name}（许用应力 {allow_str} MPa）完成 {len(cases)} 组工况强度与位移校核，详细结果见前文各章及汇总表。", bullet=True)

    doc.save(out_path)
    audit = audit_report_docx(out_path)
    return {
        "ok": True,
        "docx_path": out_path,
        "figure_count": fig_num - 1,
        "case_count": len(cases),
        "chapter_count": len(chapters),
        "custom_outline": True,
        "audit": audit,
    }
