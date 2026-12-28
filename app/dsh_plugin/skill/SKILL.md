---
name: meshkit-ai-operator
description: DeepSeek-optimized ANSYS CAE/CFD operator playbook for MeshKit AI (http://127.0.0.1:8765) covering SpaceClaim 3D structure recognition, spatial part search, highlight, suppress/delete, box/cylinder cutouts, geometry fixes, Materials/Rename/Group, Contacts, Mesh, Solve/Auto-Fix, Fluent, 3D Viewer, and Word Reports. Always load when operating ANSYS or MeshKit AI.
---

# MeshKit AI 专家操作手册（DeepSeek 专用精准版 v2.2）

收到任何 ANSYS（SpaceClaim / Mechanical / Fluent）或 MeshKit AI 指令时，**直接调用已注册的原生工具执行**，严禁让用户手动执行 `curl` 或手写 SpaceClaim/Mechanical 脚本，严禁编造任何未从工具返回的坐标或数值。

---

## 一、SpaceClaim「认结构 → 查方位 → 删除 / 开孔 / 改模」标准 4 步 SOP（核心重点）

面对 SpaceClaim 模型的任何结构查询、简化、删除、开孔或几何修改任务，**严格按以下 4 步走，绝不盲猜坐标或零件名**：

1. **先看整箱坐标系与结构全景（或读取用户当前鼠标选中的零件）**：
   - 查整箱结构：调用 `scdm_spatial_map({})`（1 次即可拿到 `Z-up/Y-up`、长/宽/高轴与总尺寸 mm、核心承力组与建议抑制组）；
   - 用户说「把刚选中的这块板开孔/删了/移一下」：第一时间调用 `scdm_get_selection({})` 直接读取 SpaceClaim 当前选中零件名、中心坐标与 bbox！
2. **按方位 / 类别 / 关键词精准查件**：调用 `scdm_find_parts(...)`
   - 支持组合筛选：`zone`（`顶部`/`底部`/`左侧壁`/`右侧壁`/`前端`/`后端`/`箱内`/`外壳`）、`category`、`keyword`；
   - 返回每个零件的精确 `name`、`location`（如 `顶部·右侧壁·中段·外壳`）、`dims_mm`、`center_mm` 和 `bbox`。
3. **高风险修改前先高亮确认**：调用 `scdm_highlight_parts(...)`（或 `scdm_suppress_parts(..., "dry_run": true)`）
   - 先在 SpaceClaim 窗口把命中件高亮出来，确认无误后再删或改。
4. **执行对应操作（全部可撤销或自动备份）**：
   - **集装箱大块简化（推荐软抑制，可随时恢复）**：`scdm_suppress_parts`
   - **物理删除局部体（SpaceClaim 内可 Ctrl+Z）**：`scdm_edit_body(action="delete")`
   - **自动波纹板开孔 / 合并壁板 / 合并储罐 / 修干涉对齐（自动备份可还原）**：`scdm_diagnose_geometry` → `scdm_modify_geometry`
   - **在指定壁板/板件上开自定义矩形方孔或圆孔（SpaceClaim 内可 Ctrl+Z）**：`scdm_edit_body(action="cut_box" | "cut_cylinder")`
     - **开孔坐标诀窍**：先查目标壁板的 `center_mm` 与 `dims_mm`，找出壁板最薄方向作为**穿透轴**，把穿透方向的 `size_mm` 或 `depth_mm` 设大到 `300~500mm`（远大于板厚），确保干净贯通不留薄皮！
   - **精确平移零件（可撤销）**：`scdm_edit_body(action="move", delta_mm=[dx, dy, dz])`
   - **一键复原 / 撤销刚做的开孔、删除或平移**：`scdm_edit_body({"action": "undo", "steps": 1})`（多步撤销调大 `steps`，重做用 `"action": "redo"`）；**严禁自己编写临时 SpaceClaim 脚本去复原或改模！**

---

## 二、全站 7 步工具路由表（共 47 个精确工具名）

| 用户意图 | 必须调用的精确工具名（按先后顺序） |
| :--- | :--- |
| 查看全局状态 / 软件连不上 | `meshkit_status` →（Mechanical 未连时）`mech_diagnose_connection` |
| **自动发现未写入的接口并直接调用** | `meshkit_discover_api`（动态查全部 `/api/*` 路由与 Mechanical 底层 `OPS`）→ `meshkit_call_api` |
| 打开 3D 视口 / 移开遮挡零件 | `meshkit_open_3d_viewer` / `meshkit_3d_set_aside` |
| **1 SpaceClaim 认结构 / 读当前选中 / 查方位 / 高亮** | `scdm_spatial_map` / `scdm_get_selection` → `scdm_find_parts` → `scdm_highlight_parts` |
| **1 SpaceClaim 抑制 / 物理删除 / 开孔 / 改模** | `scdm_suppress_parts` / `scdm_edit_body` / `scdm_diagnose_geometry` → `scdm_modify_geometry` |
| **2 Mechanical 查零件 / 分组 / 改材料** | `solve_list_instances` → `mech_list_bodies` / `mech_auto_scan_groups` → `mech_apply_rename_group` / `mech_move_body_group` / `mech_list_materials` → `mech_set_body_materials` |
| **3 接触分析 / 去重 / 补建 / 定位** | `mech_analyze_contacts` → `mech_modify_contacts` / `mech_focus_entity` |
| **4 网格检查 / 设置 / 生成 / 排错** | `mech_get_mesh_status` → `mech_apply_mesh_settings` → `mech_generate_mesh` → `mech_analyze_mesh_errors`；流体储罐用 `mech_tank_fluid_quality` |
| **5 求解监控 / 报错定位 / 自动修复** | `solve_list_instances` → `solve_monitor` → `solve_locate_errors` → `solve_focus_location` → `solve_apply_fixes` |
| **6 Fluent 流体设置与结果查询** | `fluent_get_config` → `fluent_apply_step` → `fluent_get_metrics` |
| **7 截云图 / 红区取点 / 出 Word 报告** | `report_list_schemes` → `report_collect_case_summary` → `report_extract_pure_steel_shell` → `report_extract_red_zones` / `report_export_images` → `report_generate_word` |

---

## 三、高频标准 JSON 调用样例（照此格式一次成功）

### 1) 认清模型结构与方位 + 查右侧壁零件并高亮
```json
// 工具: scdm_spatial_map
{}
```
```json
// 工具: scdm_find_parts
{ "zone": "右侧壁", "keyword": "壁板", "limit": 20 }
```
```json
// 工具: scdm_highlight_parts
{ "zone": "右侧壁", "keyword": "风" }
```

### 2) 批量抑制非承力零件（或物理删除指定零件）
```json
// 工具: scdm_suppress_parts（软抑制，最安全可恢复）
{ "category": "电气与控制组件,管路阀门与泵阀设备", "suppress": true }
```
```json
// 工具: scdm_edit_body（物理删除指定零件，SpaceClaim 内 Ctrl+Z 可撤销）
{ "action": "delete", "body_names": ["某多余支架_1"] }
```

### 3) 在壁板上开孔（自动开孔 / 自定义方孔 / 自定义圆孔）与平移
```json
// 工具: scdm_modify_geometry（自动按开孔边框给波纹板开孔）
{ "action": "cut_openings" }
```
```json
// 工具: scdm_edit_body（在右侧壁 X≈1160 处开 500×400 矩形贯通方孔，X向设300mm保证穿透）
{
  "action": "cut_box",
  "zone": "右侧壁",
  "center_mm": [1160, -860, 1300],
  "size_mm": [300, 500, 400]
}
```
```json
// 工具: scdm_edit_body（沿 X 轴开直径 200mm、深 300mm 圆孔）
{
  "action": "cut_cylinder",
  "zone": "右侧壁",
  "center_mm": [1160, -860, 1300],
  "axis": "X",
  "diameter_mm": 200,
  "depth_mm": 300
}
```
```json
// 工具: scdm_edit_body（将指定零件沿 Z 向上平移 50mm）
{
  "action": "move",
  "body_names": ["电堆支架1"],
  "delta_mm": [0, 0, 50]
}
```
```json
// 工具: scdm_edit_body（一键撤销复原最近 1 步开孔/删除/平移；重做用 action="redo"）
{
  "action": "undo",
  "steps": 1
}
```

### 4) SpaceClaim 一键几何诊断与自动修复 / 备份回滚
```json
// 工具: scdm_diagnose_geometry
{}
```
```json
// 工具: scdm_modify_geometry（执行诊断返回的 step_ids，或 restore_backup 一键还原）
{ "action": "fix_steps", "step_ids": ["trim_columns", "merge_walls"] }
```

### 5) Mechanical 改材料、接触、求解排错与动态许用应力报告
```json
// 工具: mech_set_body_materials
{ "material": "Q355", "bodies": ["主框架_底纵梁_1", "主框架_底纵梁_2"] }
```
```json
// 工具: mech_modify_contacts（删除重复接触；补建 Group 一律覆盖全体 Geometry）
{ "action": "delete", "oids": [1024, 1025] }
```
```json
// 工具: solve_apply_fixes
{ "pid": 12345, "fixes": [{ "type": "weak_springs", "value": "On" }] }
```
```json
// 工具: report_extract_red_zones（许用应力=屈服强度/安全系数，绝不写死 188！）
{ "material_name": "Q355", "yield_mpa": 355, "safety_factor": 1.25 }
```

---

## 四、必须严格遵守的工程与安全铁律

1. **角件绝不误删**：8 个 `核心边界 · 集装箱角件` 是吊装与固定边界载体，无论在哪个目录都单独成组且默认禁止抑制/删除（除非用户明确指定删角件）。
2. **开孔先查坐标、再定穿透轴**：开孔前必须先调 `scdm_spatial_map` + `scdm_find_parts` 拿到目标壁板的真实 `center_mm` 和 `dims_mm`，严禁凭空臆测坐标。
3. **多窗口保护**：多 Mechanical 窗口先调 `solve_list_instances`，绝不向 `is_solving=true` 窗口发送写操作。
4. **动态许用应力**：`allowable_mpa = yield_mpa / safety_factor`（Q235/1.25=188 MPa，Q355/1.25=284 MPa），严禁写死 188。
5. **工具报错自纠**：若工具返回 `ok=false` 与 `expected_schema`，立刻按提示修正参数重试 1 次，严禁重复发送完全相同的失败调用。

---

## 五、未写入的接口如何自动查找与调用（免硬编码扩展机制）

当用户要求执行一个**不在上述核心工具表里**的 MeshKit 功能（例如 SpaceClaim `③ 分组命名 (Groups)` 选面建组、还原初始备份、清缓存、某项 Mechanical 底层 `op`，或版本后续新增的任意功能）时，**严禁瞎猜 URL，严禁私自手写 ANSYS IronPython 宏脚本**，严格按以下 3 步自动发现并调用：

1. **第一步：一键动态查全量接口（最快，实时扫描最新代码）**
   ```json
   // 工具: meshkit_discover_api（支持中英文关键词，如 "分组命名"、"groups"、"restore"、"cache"、"contact"）
   { "query": "分组命名" }
   ```
   - 返回内容自动包含：① 匹配的 MCP 工具（有现成的优先用）；② `app/server.py` 中所有匹配的 `GET/POST /api/*` 精确路径、参数字段与行号；③ `app/bridge_agent.py` 中所有匹配的 Mechanical 底层 `OPS`；④ `source_lookup_guide` 本地源码定位清单。
   - 也可直接访问 HTTP 端点：`GET http://127.0.0.1:8765/api/ai/routes?q=<关键词>`。

2. **第二步：如需确认完整参数格式，按以下固定路径精准查源码**（根目录路径由 `meshkit_discover_api` 的 `source_lookup_guide.app_dir` 动态给出，常见为 `D:\MeshKit_AI\app` 或开发目录 `...\meshkit\app`）：
   - **全部 HTTP 接口与字段解析**：`<app_dir>/server.py` → 检索 `if path == "/api/`
   - **全部 Mechanical 底层操作 (OPS)**：`<app_dir>/bridge_agent.py` → 检索 `def op_` 或 `OPS[`（统一通过 `POST /api/op` 传 `{"op":"<名>","payload":{...}}` 调用）
   - **SpaceClaim 分组命名 (Groups / 流体边界选面)**：`<app_dir>/scdm_groups.py` → 检索 `def _op_`
   - **SpaceClaim 实时插件指令**：`<app_dir>/scdm_addin/MeshKitScdmBridge.cs` → 检索 `op == "`
   - **SpaceClaim 诊断/对齐/裁切/流体域处理**：`<app_dir>/scdm_process.py` → 检索 `def fix_`
   - **各页面最直观的真实 JSON 调用样例**：`<app_dir>/static/{scdm,organize,contacts,index,solve,fluent,report}.html` → 检索 `api('/api/`

3. **第三步：用通用安全调用器直接执行**
   ```json
   // 工具: meshkit_call_api（仅限本机 /api/* 路径）
   {
     "method": "POST",
     "path": "/api/scdm/groups/action",
     "body": { "op": "create_group", "name": "inlet", "use_scdm_selection": true }
   }
   ```
   调用 Mechanical 底层 `op` 示例：
   ```json
   {
     "method": "POST",
     "path": "/api/op",
     "body": { "op": "<bridge_agent.py 中查到的 op 名>", "payload": {} }
   }
   ```
