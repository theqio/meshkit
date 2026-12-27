# -*- coding: utf-8 -*-
"""
scdm_memory.py —— SpaceClaim 模型处理「学习记忆库 + AI 工艺助手 + 外部 AI 通用协同打包」(Python 3)

三层持久化记忆（保存在 app/scdm_memory.json）：
  1) preferences : 规则引擎可直接读取的开关/策略（如主梁纯平面阶梯裁切、角柱完整保护、储罐12mm空心简化）
  2) rules       : 按模型类型（container/tank/common）隔离沉淀的工艺原则与纠错教训
  3) overrides   : 零件尺寸 -> 结构类别纠偏表
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.request
import uuid

DEFAULT_MEMORY = {
    "version": 4,
    "preferences": {
        "keep_corner_posts_intact": True,
        "main_beam_cut_mode": "flat_step_contact",
        "tank_simplify_mode": "hollow_12mm",
        "zup_pe_wall_mm": 18.0,
        "zup_pe_bottom_fillet_outer_mm": 50.0,
        "zup_pe_bottom_fillet_inner_mm": 32.0,
        "zup_steel_wall_mm": 5.0,
        "zup_steel_flange_mm": 12.0,
        "zup_steel_bottom_fillet_inner_mm": 50.0,
        "zup_steel_bottom_fillet_outer_mm": 55.0,
        "zup_vertical_rib_foot_bevel_deg": 60.0,
        "zup_active_body_target": 164,
        "forbid_white_or_pale_colors": True,
        "auto_color_after_fix": True,
        "single_initial_backup_only": True,
        "duplicate_overlap_ratio": 0.80,
        "interference_vol_mm3": 50.0,
        "partial_cut_max_ratio": 0.35,
    },
    "rules": [
        {
            "id": "r_55ce6103",
            "category": "模型简化",
            "title": "壁面背衬/连接块：有承力梁连接保留，无梁连接抑制",
            "content": "【适用对象】贴附在侧/端波纹板壁面上的小尺寸背衬/连接块（最大边≤300 mm）。【判定规则】若同时接触侧壁间承力横梁及端连接片则归入保留组；无承力梁连接结构则直接归入壁面杂件抑制。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_inner_columns",
            "category": "阶段一·立柱",
            "title": "四角内立柱与中段内立柱分层独立对齐及顶面齐平",
            "content": "【分层隔离】4 根角部内立柱（align_corner_columns）与中段内立柱（trim_inner_columns）严格分项独立处理、互不交叉。【参照基准】角部内立柱：X 向贴合前后端横梁内侧面、Z 向贴合左右主纵梁内侧面、顶面与顶角板底面 0.0 mm 齐平；中段内立柱：Z 向贴合左右主纵梁内侧面、顶面与对应中段角板底面 0.0 mm 齐平。【幂等公差】偏差≤0.5 mm 判定达标不再移动/缩高，修改顶面前必须先解耦共享 Master 并按实时坐标重定位。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_gussets",
            "category": "阶段一·角板",
            "title": "四角顶角板统一规格（刚体旋转替换）与中段角板贴合",
            "content": "【四角顶角板（unify_top_gussets）】自动取数量最多（同数量取体积大者）的规格为标准模板；尺寸超 1.0 mm 不一致时，先解耦共享 Master，再将标准模板绕 Y 轴做 0°/90°/180°/270° 刚体旋转，选取与原体 3D 重叠最大方位原地替换并 0.0 mm 贴合端横梁/主纵梁内侧面（仅校验尺寸与位置，不因后续除干涉微切角导致体积略减而误报）。【中段水平角板（align_mid_gussets）】适配 1/2、1/3、2/3 跨中段立柱，Z 向外边缘 0.0 mm 贴合主纵梁内侧面（公差≤0.5 mm）。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_side_ribs",
            "category": "阶段一·侧封板",
            "title": "侧封板直接对中同侧波纹墙波谷中心与内表面贴合",
            "content": "【分类边界】侧封板需与侧波纹墙明确区分（波纹墙要求宽度/跨度≥250 mm、面数≥24、波深 15~95 mm、填充率≤0.35，避免约 200 mm 宽的侧封板误入波纹墙）。【对齐基准】直接提取同侧波纹墙波谷平底面标准中心 X 与贴合内表面 Z，每根侧封板独立平移至 0.0 mm 对中贴合（完整覆盖单侧无配对件，公差≤0.4 mm 幂等）。【除干涉】阶段二对侧封板原地布尔减去相邻侧波纹墙并清除碎渣。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_b1071e15",
            "category": "阶段一·连接梁",
            "title": "梁端延长与端连接片是一体的，所有位移修复基于绝对基准面严格幂等",
            "content": "【绝对基准幂等】任何位移/对齐修复（角柱、角板、侧封板、储罐、顶部连接片）必须以明确基准件的内/外表面为绝对目标，达到公差内差值为 0，重复点击绝不再偏移。【一体贴合】顶部连接片（公差≤0.3 mm）与关联顶横梁（跨度≥0.45*W_z）及单端悬空短梁（gap>5 mm）均与端连接片作为一体同步平移/延长至 0.0 mm 贴合；若顶横梁端面已贴紧达标的顶部连接片（间隙≤0.8 mm）即判定合格，不因连接片板厚而误报；延长端面前必须先解耦共享 Master。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_corner_post",
            "category": "阶段二·主框架",
            "title": "外角柱与角件必须保持 100% 完整",
            "content": "【保护边界】4 根最外侧外角柱（按四象限各取最外 1 根，高度>0.72*H_y）与 8 个角件（100~320 mm 立方区）在全流程中保持 100% 完整无损，绝不切割、不缩尺寸、不倒角；所有干涉一律只修剪主梁、端墙或地板。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_beam_planar",
            "category": "阶段二·主框架",
            "title": "8 根主梁圆角处不做曲面贴合，分层按角件/角柱平面接触面纯平面阶梯裁切",
            "content": "【核心原则】严禁直接把主梁整体缩短消干涉，也严禁在角柱圆角处留曲面印迹，必须采用纯平面阶梯裁切（利于六面体扫掠网格）：1) 角件高度层（yc0..yc1）：主梁保持全长 0.0 mm 贴合角件；2) 角柱高度层（y0..y1）：按角柱宽度比例自动提取外角柱纯平面接触面（X_F_FLAT/X_B_FLAT、Z_L_FLAT/Z_R_FLAT）做纯平面贴合，并在内侧按最小零干涉平阶（自适配 4.5~16.0 mm，标准集装箱取 4.5 mm）做阶梯避让；3) 端横梁若原始左右不对称或短缺，按另一端完整边界自动对称补齐减少空隙；主纵梁保留原有槽口特征绝不做平移合并；4) 同步布尔裁切端波纹墙与地板四角干涉，达标后严格幂等（rem_vol≤200 mm³ 不重复替换）。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_wall_window",
            "category": "阶段二·波纹墙",
            "title": "四面波纹墙全量快照合并、缺段自动补全与全壁面开孔框外轮廓开孔",
            "content": "【合并防误删】四面分段波纹板（含窄端板）必须先对四面全部快照并完成 Unite，再统一原地替换（keep_all=True）并清理多余体，防止先删前墙共享 Master 连带删掉后墙。【缺段自动补全】若前后两面端波纹墙宽度差>20 mm，自动以完整对侧整板做 0°/180° 旋转匹配波纹相位（重叠率>85%）原地补全。【全壁面开孔】自动聚类四面全部贴壁开孔框（不限于单个窗框），先解耦共享 Master 再按外轮廓干净开孔。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_remaining_interf",
            "category": "阶段二·除干涉",
            "title": "全模型剩余 3D 干涉按结构优先级通用布尔清除",
            "content": "【结构优先级】外角柱/角件(100) > 主纵梁/端横梁(90) > 内立柱/地板(80) > 窗框/顶角板/中段角板/顶部连接板(70) > 侧/端波纹墙(60) > 侧封板(50) > 其他次级构件(40)；同级保留体积较大者。【安全边界】仅对真实 3D 布尔重叠 > 50 mm³ 且单对重叠率 < 35%、总被切率 < 45% 的局部干涉执行自动布尔修剪，避免误切整体重合件。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_duplicate_bodies",
            "category": "阶段二·去重",
            "title": "重合/重复建模件自动去重抑制（重叠率 ≥ 80%）",
            "content": "【识别标准】复用全模型 3D 真实布尔干涉结果（零额外扫描耗时），当两有效实体重叠体积 ≥ 较小实体体积的 80%（可由 preferences.duplicate_overlap_ratio 调整）时判定为重合/重复建模件。【去重策略】按结构优先级与体积保留主体，对重复件先统计全文档 Master 共享数并逐层解耦，独立后执行「抑制物理（SetSuppressForPhysics + IsSuppressed）+ 隐藏」；若仍存在共享则仅隐藏单实例，绝不误伤同型件且不物理删树节点。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_tank_hollow",
            "category": "阶段二·储罐",
            "title": "储罐落底贴合与 12mm 等壁厚光滑空心化简（按需启用）",
            "content": "【按需显示】仅当模型中存在大型储罐（三向均 > 1500 mm）时显示储罐卡片。【处理标准】阶段一将悬空/穿透储罐沿 Y 轴 0.000 mm 坐实于地板顶面（公差≤0.25 mm）；阶段二可选替换为 12 mm 等壁厚纯平面空心八边形体，保留四角 45° 避让倒角与顶部凹槽，消除加强筋/人孔碎面。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_global_verify",
            "category": "阶段三·验证",
            "title": "全局 3D 干涉复检仅针对有效（未抑制且可见）实体",
            "content": "【过滤规则】扫描与全局 3D 布尔求交复检必须逐级检查实体本身及向上 12 层父级 Component/Part 的 IsSuppressed、SuppressHelper.GetIsSuppressed、IsVisible(ActiveContext/None) 与 DefaultVisibility，彻底排除已抑制或已隐藏零部件。【界面约定】阶段三仅保留唯一全局复检入口，复用阶段二缓存结果，目标为有效实体间真实 3D 干涉（>50 mm³）严格归零。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_shared_master",
            "category": "通用安全",
            "title": "多层级共享 Master 安全解耦原则（平移/替换/抑制绝不误伤同型件）",
            "content": "【强制规范】在 SpaceClaim 装配体中，任何涉及几何替换、端面推拉延长或物理抑制的操作前，必须统计全文档（含隐藏/抑制件）对该 Master 的共享实例数：若 > 1，先向上逐层（最多 6 层）调用 ComponentHelper.MakeIndependent 解耦并按「名称优先 + 尺寸 + 质心」重定位最新句柄；若解耦后仍共享，替换类操作回退至 MainPart 新建独立体并隐藏原实例，抑制类操作仅隐藏单实例，绝不直接删除或抑制共享 Master。",
            "created_at": "2026-12-03 14:20",
            "source": "builtin",
        },
        {
            "id": "r_23286af4",
            "model_type": "common",
            "category": "通用规范",
            "title": "严禁白色/发白浅色/留空默认色 + 多规格集装箱隔离约定",
            "content": "【严禁白色】自动或手工按结构分组配色严禁使用白色、近白色（R/G/B均≥220）、发白浅蓝（如 RGB(145,185,220)）或留空默认色（None）；新建、替换或修复后的实体必须显式赋予高饱和、高对比度工程色（如深钢蓝 40,110,185、深紫蓝 125,95,185、翠绿 30,185,110、青色 0,185,235、冷灰蓝 115,145,175 等）。【模型类型严格隔离】区分三类独立模型：1) container（40尺波纹墙集装箱，Y-up，长>6000mm）；2) tank（单体储罐流体域模型）；3) zup_rebar_tank（10尺双层包钢钢筋储罐集装箱，Z-up），各类型专属规则严格隔离、绝不混跑。",
            "created_at": "2026-12-15 10:10",
            "source": "builtin",
        },
        {
            "id": "r_zup_isolation",
            "model_type": "zup_rebar_tank",
            "category": "模型识别与隔离",
            "title": "10尺双层包钢储罐集装箱(Z-up)专属指纹识别与隐藏件必查原则",
            "content": "【专属指纹】Z轴为高度方向（Z_max>2500mm，X/Y跨度约2400×2900mm），包含双储罐模块（Tank-P/N_Module、TankP/N_PE、TankP/N_SteelJacket）或10ft框架件（10 ft frame、电堆支架支撑件、侧端盖1/2/4、罐限位、罐固定板1）时，自动进入 zup_rebar_tank 专属流水线，完全禁用旧版 Y-up 40尺集装箱规则（如 align_corner_columns、extend_short_beams、trim_main_beams_planar），杜绝把水平腰梁误判为角立柱。【隐藏件必查】工程师常临时隐藏底板（Bottom plate.STEP）或侧端盖查看内部，故物理诊断与3D干涉/悬空扫描必须采用 _is_body_suppressed_only（只过滤物理抑制件，绝不跳过仅视图隐藏件）。",
            "created_at": "2026-12-15 10:10",
            "source": "builtin",
        },
        {
            "id": "r_zup_simplify",
            "model_type": "zup_rebar_tank",
            "category": "阶段零·简化分组与结构树",
            "title": "10尺储罐集装箱16组件扁平结构树、细粒度分组与去留规则（164有效/2157抑制）",
            "content": "【结构树扁平化标准】主装（10尺钢筋储罐集装箱_FEA模型）统一整理为 16 个顶级扁平 Component（8有效 + 8抑制），彻底清理空组件（0空组），解码 _X2_65b97ba1_X0_ 为 方管_，并保持 Named Selections（00_总览_全部有效结构 + 各功能组）同步更新。【8个有效结构组（共164体）】01A 储罐内层PE壳体(2)、01D 储罐外层包钢壳体(18，含双罐一体包钢壳+8组限位耳板+8块三角筋)、02 储罐限位与承托件(42，含罐限位/罐固定板/侧限位支架/上限位板/密封板；4个限位底座_1~4移入10组抑制)、03A 主骨架梁柱(56，含5根矩形管100x100x6与底板)、03B 侧壁板(20)、04 电堆主支撑架(12)、05A 顶部横撑(9，支梁与端板合并体)、05B 门框与承力罩(5，含门1/2框与去把手线束罩)。【8个抑制归档组（共2157体）】01C 储罐接口与管口附件、03C 顶板、03D 顶板框（顶板与顶板框强制拆分）、06 紧固件、07 薄门板与锁具、08 管路阀门、09 装饰护角与非承力板、10 次级支架密封垫与杂件（含限位底座_1~4）。同规格对称件独立统计不误合并；任何手动抑制后必须同步迁入对应抑制组并刷新双层抑制标志。",
            "created_at": "2026-12-15 14:20",
            "source": "builtin",
        },
        {
            "id": "r_zup_double_tank",
            "model_type": "zup_rebar_tank",
            "category": "阶段一·双层储罐v2",
            "title": "新版圆底双层包钢储罐标准（R50/R32/R55圆角、32底角筋合体、4中层耳片、52竖筋60°切面、4孔同心）",
            "content": "【双层壁厚与底部同心圆角】内层 PE 储罐（TankP_PE / TankN_PE）统一等壁厚 18.0 mm，底部及叉车槽边全部做同心圆角（外 R50.0 mm / 内 R32.0 mm，保持 18 mm 等厚，若源模型 PE 在原点须平移(+5,+5,+5)mm 与钢壳内腔 0.00 mm 贴合、0.0 mm³ 干涉）；外层包钢壳体（TankP_SteelJacket / TankN_SteelJacket）上/中法兰 12.0 mm、其余壁厚 5.0 mm，底部同步同心圆角包覆（内 R50.0 mm / 外 R55.0 mm），并将底部四周 32 块弧形三角支撑筋（32.09×50×10 mm）与全部纵/横加强筋布尔合并为单一闭合实体，顶部及侧面 4 处突出接管法兰沿外壁切平（顶面 Z=1897 mm）。【原地替换兼容性四必检（严禁挪动其余原件）】仅替换双罐 PE 与钢壳 4 个实体，不动原有耳板与框架件：1) 中层 12 mm 法兰 4 处承托耳片（Z=1255..1267，X=±1050→±1097，含45°倒角与 R8.5×50 腰形螺栓孔）必须完整保留并合并入钢壳，确保 4 处罐上限位板维持 103.0 mm 全宽承托；2) 两侧原有 4 个限位耳板背后竖筋必须齐平修止于 Z=1111.0 mm，消除 11,520 mm³ 重叠且不留碎渣；3) 双罐四面全部 52 条外层竖向加强筋（各26条）底脚必须统一修整为 60° 标准斜切面（外挑 6.0 mm × 高 10.39 mm，底边齐平 Z=-8.0 mm 底座外沿，1.20 cm²），修复漏切直角脚、30°反切及 R10 圆弧缺口；4) 全部 4 处孔口（尤其上部人孔大孔 R263 PE vs R276 钢壳）必须校验内外孔心 0.00 mm 严格同心；两罐 8 处 <罐体本体限位> 全部配齐 46×64×5 mm 三角加强筋。",
            "created_at": "2026-12-15 14:20",
            "source": "builtin",
        },
        {
            "id": "r_zup_missing_gaps",
            "model_type": "zup_rebar_tank",
            "category": "阶段一·补缺与贴合",
            "title": "缺失侧横梁补齐、顶部支梁3mm端板贴合与梁板一体合并",
            "content": "【缺失侧横梁】核查两侧 4 处侧端盖1上下板间隙（Z=883.5..983.5，宽 973.5 mm）：以旁边矩形管100x100x6（18面空心方管）截面拉长至 973.5 mm 补齐 4 根侧横梁，与侧端盖1、角/中立柱及罐固定板鞍座均 0.00 mm 严密贴合零干涉。【顶部支梁间隙】必须用「端板到外部主梁」的真实 3D 距离检测（不能只查体与任意邻件的最小距离，否则端板紧贴本组件支梁会掩盖外部 3 mm 间隙）；发现留缝时，端板平移 0.00 mm 贴合外部主梁 + 空心方管端面 OffsetFaces 同距无损延展，最后将每根顶部支梁与其两端连接片合并为单一实体（27→9 件），大幅减少接触对。",
            "created_at": "2026-12-15 10:10",
            "source": "builtin",
        },
        {
            "id": "r_zup_smart_interf",
            "model_type": "zup_rebar_tank",
            "category": "阶段二·无损除干涉",
            "title": "优先结构改型与特征清理消干涉（严禁啃缺口、严禁丢分体、严禁切圆角碎面）",
            "content": "【四项黄金除干涉原则】1) 电堆支架下立柱(Solid2/3/4) vs 底板方孔与中底横梁：严禁直接用底板布尔啃出立柱侧面 0.64 mm 缺口！应将底板 3 个 103×83 mm 方孔沿 X 平移对中立柱（两侧各留 1.50 mm 间隙），仅把立柱底部平切至中底横梁顶面 Z=-18.0（保持 22 面完整截面）；2) 侧端盖1/Solid2 vs 罐固定板1：先用 Fill 齐平切除侧端盖1/Solid2 内侧 8 个凸出 8 mm 的焊接六角螺母（4 块共 32 个），既简化小特征又自动消除全部 4 处 363 mm³ 干涉；3) 门1框/镜向门1框 vs 角立柱：严禁直接对带 R18 圆角的角立柱做布尔切除（会切出弧形细碎面），应对门框 2 mm 折弯端边 4 个面整体 Move 内缩 0.5 mm（570→569.5 mm），保持 47 面均匀壁厚；4) 侧端盖2 被矩形管100x100x6 贯通切割时必须启用 keep_all=True 保留上下两段完整体（严禁仅取最大块丢掉上半部窗框段），仅剔除管腔内被困废片。",
            "created_at": "2026-12-15 10:10",
            "source": "builtin",
        },
        {
            "id": "r_zup_feature_cleanup",
            "model_type": "zup_rebar_tank",
            "category": "阶段二·小特征清理",
            "title": "非承力小特征一键清理规范（六角焊母、Ø8 焊钉、拉手）",
            "content": "【清理清单】面向结构位移/刚度 FEA 前处理，使用 SpaceClaim Fill（面填充删除）无痕切除以下无力学贡献、严重拖慢网格的小特征：1) 侧端盖1/Solid2（4 块共享原型）内侧全部 32 个焊接六角螺母（每块 8 个、56 个面，保留板身大窗与圆孔）；2) 角立柱（1/2/4）与腰梁上的全部 Ø8 mm 圆柱焊接螺柱/突起（共 6 处，切除后方管截面回归标准 100×100 mm）；3) 线束罩内侧的上下两个 Ø10 mm U 型小把手（10 个圆柱/圆环面，切除后 26→16 纯平面且焊点平面愈合为单环 4 边无印记）。",
            "created_at": "2026-12-15 10:10",
            "source": "builtin",
        },
        {
            "id": "r_common_scdm_pitfalls",
            "model_type": "common",
            "category": "通用防坑红线",
            "title": "SpaceClaim V22 七大工程防坑红线（抑制同步、单层解耦、事务保存、PID路由、原生跨文档导入、禁嵌套Move、Workbench备份防丢）",
            "content": "【红线1·抑制双向同步】SpaceClaim「隐藏所有已抑制的」只认实例标志 b.IsSuppressed，而 MeshKit 同时检查 b.Master.IsSuppressed；任何解耦或抑制操作后必须调用 _re_suppress_hidden 同步 ViewHelper.SetSuppressForPhysics(..., True) + SetVisibility(False)；手工取消抑制后须同步置 Master.IsSuppressed=False。【红线2·单层解耦】_make_rec_independent 必须跳过 PartGeneral 仅解耦最内层 Component 后立即 break，严禁递归向上克隆顶层大装配。【红线3·事务内保存】底层几何变更与 doc.Save() 须包在 WriteBlock.ExecuteTask 内并紧跟 RefreshRendering()，防止视口拉伸/白屏。【红线4·多窗口 PID 与单标签核验】多开 SpaceClaim 时指令强制携带 target_pid，执行 DocumentInsert 前先关闭无关残留标签确保目标文档为唯一活动窗；临时脚本/JSON 放于 %TEMP%。【红线5·跨文档迁移必用原生 DocumentInsert】严禁 Document.Open(tmp)→Shape.Copy()→DesignBody.Create(target)→Close(tmp)（关闭源文档会使 ACIS 句柄失效报 The object is deleted）；必须用目标文档原生 DocumentInsert.Execute 导入并在本模型内执行 Mirror.Execute，且替换后独立脚本复查 Shape.Volume/IsClosed。【红线6·严禁在 WriteBlock 内嵌套 UI 级脚本命令】Move.Translate 等 Scripting.Commands 自带 UI 事务栈，嵌套进 WriteBlock 会导致 Session.NestingLevel 报 Stack empty 并将工具栏卡死在 Move 无法切换；须在 WriteBlock 外调用或改用底层 Modeler.Body API。【红线7·Workbench 备份保护】在 Workbench 关联 SpaceClaim 异常关闭选“否”时，Workbench 会将 DM\\SYS.scdoc 移入 .1_files.backup\\dp0\\SYS\\DM\\SYS.scdoc 致 DM 变空报错，直接从 .1_files.backup 复制恢复并在 Workbench 主界面 Ctrl+S 提交工程即可。",
            "created_at": "2026-12-15 14:20",
            "source": "builtin",
        },
    ],
    "overrides": {},
    "history": [],
}


def memory_path(app_dir: str) -> str:
    return os.path.join(app_dir, "scdm_memory.json")


def load_memory(app_dir: str) -> dict:
    p = memory_path(app_dir)
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("version", 1)
                prefs = dict(DEFAULT_MEMORY["preferences"])
                prefs.update(data.get("preferences") or {})
                data["preferences"] = prefs
                data.setdefault("rules", list(DEFAULT_MEMORY["rules"]))
                data.setdefault("overrides", {})
                data.setdefault("history", [])
                return data
        except Exception:
            pass
    data = json.loads(json.dumps(DEFAULT_MEMORY))
    save_memory(app_dir, data)
    return data


def save_memory(app_dir: str, data: dict) -> dict:
    p = memory_path(app_dir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return data


def add_rule(app_dir: str, title: str, content: str, category: str = "自定义工艺", source: str = "user", model_type: str = "common") -> dict:
    mem = load_memory(app_dir)
    mt = (model_type or "common").strip().lower()
    if mt not in ("container", "tank", "zup_rebar_tank", "common"):
        mt = "common"
    rule = {
        "id": "r_" + uuid.uuid4().hex[:8],
        "model_type": mt,
        "category": (category or "自定义工艺").strip(),
        "title": (title or content[:28]).strip(),
        "content": (content or "").strip(),
        "created_at": time.strftime("%Y-%m-%d %H:%M"),
        "source": source,
    }
    if not rule["content"]:
        return {"ok": False, "error": "规则内容不能为空"}
    mem["rules"].insert(0, rule)
    save_memory(app_dir, mem)
    return {"ok": True, "rule": rule, "memory": mem}


def delete_rule(app_dir: str, rule_id: str) -> dict:
    mem = load_memory(app_dir)
    before = len(mem["rules"])
    mem["rules"] = [r for r in mem["rules"] if r.get("id") != rule_id]
    save_memory(app_dir, mem)
    return {"ok": True, "deleted": before - len(mem["rules"]), "memory": mem}


def update_preference(app_dir: str, key: str, value) -> dict:
    mem = load_memory(app_dir)
    mem["preferences"][key] = value
    save_memory(app_dir, mem)
    return {"ok": True, "preferences": mem["preferences"], "memory": mem}


def _load_llm_cfg(app_dir: str) -> dict:
    cfg_path = os.path.join(app_dir, "config.json")
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    llm = cfg.get("llm") or {}
    return {
        "api_key": (llm.get("api_key") or os.environ.get("DEEPSEEK_API_KEY", "")).strip(),
        "model": (llm.get("model") or os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")).strip(),
        "base_url": (llm.get("base_url") or "https://api.deepseek.com").strip(),
    }


def _call_llm_messages(messages: list, llm_cfg: dict) -> str:
    body = json.dumps({
        "model": llm_cfg["model"],
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 1200,
    }).encode("utf-8")
    _u = (llm_cfg.get("base_url") or "https://api.deepseek.com").strip().rstrip("/")
    if not _u.endswith("/chat/completions"):
        _u = _u + "/chat/completions"
    _k = (llm_cfg.get("api_key") or "").strip() or ("ollama" if ("127.0.0.1" in _u or "localhost" in _u) else "")
    req = urllib.request.Request(
        _u,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + _k,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def _extract_json_block(text: str):
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def ai_chat(
    app_dir: str,
    user_msg: str,
    model_path: str = "",
    selected_issue: dict = None,
    scdm_selection: list = None,
    diagnose_summary: dict = None,
    chat_history: list = None,
    model_type: str = "auto",
) -> dict:
    """
    网页内嵌「AI 工艺助手」对话接口：
      - 若配置了大模型 API Key：结合「当前模型类型 + 诊断 + 选中零件 + 对应类型记忆库」给出精准工程方案
      - 若未配置 API Key：走本地规则理解（支持按模型类型存记忆、触发已有修复、生成 Antigravity 协同包）
    """
    user_msg = (user_msg or "").strip()
    if not user_msg:
        return {"ok": False, "error": "请输入您的想法或修改意见"}

    mem = load_memory(app_dir)
    llm_cfg = _load_llm_cfg(app_dir)
    eff_mt = (model_type or (diagnose_summary or {}).get("model_type") or "container").strip().lower()
    if (diagnose_summary or {}).get("is_zup_rebar_tank") and eff_mt in ("auto", "container", ""):
        eff_mt = "zup_rebar_tank"
    if eff_mt not in ("container", "tank", "zup_rebar_tank"):
        eff_mt = "container"
    mt_label = (
        "10尺钢筋储罐集装箱(Z-up)" if eff_mt == "zup_rebar_tank"
        else ("单独储罐" if eff_mt == "tank" else "集装箱")
    )

    # 快速本地意图识别：用户明确要求“记住 / 以后都按...”
    proposed = None
    if any(k in user_msg for k in ("记住", "以后都", "规则：", "原则：", "默认按")):
        cat = (selected_issue or {}).get("title") or ("储罐·自定义" if eff_mt == "tank" else "自定义工艺")
        proposed = {
            "type": "add_rule",
            "label": "存入「%s」工艺记忆库" % mt_label,
            "model_type": eff_mt,
            "category": cat[:16],
            "title": user_msg[:26],
            "content": user_msg,
        }

    # 若未配置大模型 API Key，提供清晰可用的本地智能响应 + 外部 AI 编程助手通用协同入口
    if not llm_cfg["api_key"]:
        lines = []
        if proposed and proposed["type"] == "add_rule":
            lines.append("已识别到您希望沉淀为长期工艺规则，点击下方按钮即可写入本地「工艺记忆库」，后续新模型扫描和 AI 分析都会自动遵守：")
            lines.append("• 规则内容：" + user_msg)
        else:
            lines.append("已收到您的修改想法！当前未在 `app/config.json` 中配置在线大模型 API Key，您可以：")
            lines.append("1. 点击下方 **「🚀 打包发给 AI」**，我已自动附上当前选中零件坐标、问题项和记忆库，直接粘贴给任意 AI 编程助手（Codex / DeepSeek Harness / Claude Code 等）即可原地改模型并升级底层通用算法；")
            lines.append("2. 或点击 **「🧠 存为工艺记忆」**，把这条经验永久记住；")
            lines.append("3. 若希望网页内直接由大模型实时分析，只需在 `app/config.json` 的 `llm.api_key` 填入 DeepSeek / 通义千问等兼容 Key。")
            proposed = {
                "type": "handoff_ai",
                "label": "打包发给 AI 深度处理",
                "brief": user_msg,
            }
        return {
            "ok": True,
            "mode": "local",
            "reply": "\n".join(lines),
            "proposed_action": proposed,
            "has_llm": False,
        }

    # 已配置大模型 API Key：仅注入当前模型类型（container/tank）+ common 通用规则，严禁跨类型混淆
    scoped_rules = [
        r for r in mem.get("rules", [])
        if (r.get("model_type") or "common") in (eff_mt, "common")
    ]
    rules_txt = "\n".join(
        "- [%s/%s] %s：%s" % (r.get("model_type", "common"), r.get("category", ""), r.get("title", ""), r.get("content", ""))
        for r in scoped_rules[:30]
    )
    sys_prompt = (
        "你是 MeshKit SpaceClaim 结构前处理 AI 工艺助手（当前模型类型：%s / %s）。\n"
        "请严格遵守当前模型类型的专属规则与通用规则，绝不将集装箱规则误套到单独储罐（反之亦然）。\n"
        "你的职责：根据工程师的反馈，结合「当前模型状态 + 选中零件 + 对应类型历史工艺记忆库」，\n"
        "1) 用简洁中文给出明确的修改方案；\n"
        "2) 若该想法适合沉淀为通用工艺规则，或可直接调用已有修复步骤，或需要升级底层几何算法（打包发给外部 AI 编程助手），"
        "请在回复末尾附一个 ```json ... ``` 动作块（仅选最合适的一个）：\n"
        '  - 存入记忆库：{"type":"add_rule","label":"存入工艺记忆库","model_type":"%s","category":"简短分类","title":"简短标题","content":"完整规则"}\n'
        '  - 执行已有修复：{"type":"run_fix","label":"执行修复","step_ids":["resolve_remaining_interferences"]}\n'
        '    可用 step_ids: align_corner_columns, unify_top_gussets, trim_inner_columns, align_mid_gussets, align_side_ribs, fix_top_plates, extend_short_beams, seat_tanks, merge_and_cut_walls, cut_side_ribs, trim_main_beams_planar, resolve_remaining_interferences, remove_duplicate_bodies, tank_check_missing, tank_simplify_shell, tank_extract_fluid, tank_named_selections, verify_and_color\n'
        '  - 升级底层算法：{"type":"handoff_ai","label":"打包发给 AI 深度修改并升级算法","brief":"给外部AI编程助手的一句话技术指令"}\n\n'
        "## 当前工艺偏好\n"
    ) % (mt_label, eff_mt, eff_mt) + json.dumps(mem.get("preferences") or {}, ensure_ascii=False) + (
        "\n\n## 当前适用工艺记忆库（%s + 通用）\n" % mt_label
    ) + (rules_txt or "（暂无）")

    ctx_parts = []
    if model_path:
        ctx_parts.append("当前模型：%s" % model_path)
    if selected_issue:
        ctx_parts.append("当前选中问题项：%s" % json.dumps({
            "id": selected_issue.get("id"),
            "title": selected_issue.get("title"),
            "status": selected_issue.get("status"),
            "summary": selected_issue.get("summary"),
            "advice": selected_issue.get("advice"),
        }, ensure_ascii=False))
    if scdm_selection:
        ctx_parts.append("SpaceClaim 当前选中实体：%s" % json.dumps(scdm_selection[:10], ensure_ascii=False))
    if diagnose_summary:
        ctx_parts.append("全模型扫描概览：%s" % json.dumps(diagnose_summary, ensure_ascii=False))

    messages = [{"role": "system", "content": sys_prompt}]
    for h in (chat_history or [])[-6:]:
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": str(content)[:1200]})
    full_user = user_msg
    if ctx_parts:
        full_user = "【当前上下文】\n" + "\n".join(ctx_parts) + "\n\n【工程师反馈】\n" + user_msg
    messages.append({"role": "user", "content": full_user})

    try:
        raw = _call_llm_messages(messages, llm_cfg)
        act = _extract_json_block(raw) or proposed
        clean_reply = re.sub(r"```json\s*\{.*?\}\s*```", "", raw, flags=re.S).strip()
        return {
            "ok": True,
            "mode": "llm",
            "model": llm_cfg["model"],
            "reply": clean_reply or raw,
            "proposed_action": act,
            "has_llm": True,
        }
    except Exception as e:
        return {
            "ok": True,
            "mode": "fallback",
            "reply": "调用大模型接口失败（%s）。您仍可直接点击下方按钮打包发给外部 AI 编程助手处理，或将本条经验存入工艺记忆库。" % str(e)[:120],
            "proposed_action": proposed or {
                "type": "handoff_ai",
                "label": "打包发给 AI 深度处理",
                "brief": user_msg,
            },
            "has_llm": False,
        }


def build_ai_handoff(
    app_dir: str,
    user_idea: str,
    model_path: str = "",
    selected_issue: dict = None,
    scdm_selection: list = None,
    diagnose_summary: dict = None,
) -> dict:
    """
    生成「通用 AI 编程助手协同上下文包」（兼容 Codex / DeepSeek Harness / Claude Code / Cursor 等）：
      1) 写入 %TEMP%\\meshkit_ai_handoff.json（外部 AI 可直接读取）
      2) 生成一段结构化、精简、可直接粘贴到任意 AI 对话里的指令文本
    """
    mem = load_memory(app_dir)
    mt = (diagnose_summary or {}).get("model_type") or "auto"
    pkg = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": model_path,
        "model_type": mt,
        "user_idea": user_idea,
        "selected_issue": selected_issue,
        "scdm_selection": scdm_selection or [],
        "diagnose_summary": diagnose_summary or {},
        "preferences": mem.get("preferences") or {},
        "rules_count": len(mem.get("rules") or []),
    }
    handoff_file = os.path.join(tempfile.gettempdir(), "meshkit_ai_handoff.json")
    try:
        with open(handoff_file, "w", encoding="utf-8") as f:
            json.dump(pkg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    mt_lbl = "单独储罐 (tank)" if mt == "tank" else ("集装箱 (container)" if mt == "container" else "自动识别")
    lines = [
        "【MeshKit 网页 AI 协同修改请求】",
        "- 模型：`%s`（类型：%s）" % (model_path or "当前打开的 SpaceClaim 模型", mt_lbl),
    ]
    if selected_issue:
        lines.append("- 关联检查项：`%s`（%s）— %s" % (
            selected_issue.get("title", ""),
            selected_issue.get("id", ""),
            selected_issue.get("summary", ""),
        ))
    if scdm_selection:
        sels = []
        for it in scdm_selection[:8]:
            sels.append("%s（尺寸 %s mm，中心 %s）" % (
                it.get("name", "?"),
                "×".join(str(x) for x in (it.get("dims") or [])),
                ",".join(str(x) for x in (it.get("center") or [])),
            ))
        lines.append("- SpaceClaim 当前选中（%d 件）：%s" % (len(scdm_selection), "；".join(sels)))
    lines.append("- 我的修改想法：%s" % (user_idea or "请结合当前选中零件和上下文帮我分析并修正"))
    lines.append("- 要求：先原地修正当前模型并复检，确认无误后把这条通用规则同步沉淀到 `scdm_process.py` 与 `scdm_memory.json`。（完整上下文已写入 `%s`）" % handoff_file)

    return {
        "ok": True,
        "handoff_file": handoff_file,
        "prompt_text": "\n".join(lines),
    }


build_antigravity_handoff = build_ai_handoff
