---
name: meshkit-ai-operator
description: Direct operator manual for local MeshKit AI workbench (http://127.0.0.1:8765) covering all 38 MCP tools across ANSYS SpaceClaim, Mechanical, Fluent, Solve/Auto-Fix, Screenshots/Word Reports, and Mechanical connection diagnostics.
---

# MeshKit AI 全流程操作速查手册

当用户要求查询或操作本机 ANSYS SpaceClaim、Mechanical、Fluent、接触关系、网格划分、求解监控与报错修复、结果云图截图或 Word 仿真报告时，直接调用 `meshkit-ai` MCP 工具即可。

## 全站 40 个 MCP 工具按步骤路由

- **实时 3D 视口（MCP App）**：
  - `meshkit_open_3d_viewer`（在侧边栏/独立页打开 SpaceClaim & Mechanical 实时 3D 渲染视口，支持 360° 轨迹球、按方位拆解、点选零件定位 ANSYS 并附加给 AI）
  - `meshkit_3d_set_aside`（将指定零件或按关键词匹配的零件移到 3D 视口旁边暂存方便查看内部，或放回原位/全部归位，执行后用户打开的 3D 视口实时同步）
- **0. 全局与排查**：`meshkit_playbook`、`meshkit_status`、`mech_diagnose_connection`、`meshkit_set_mode`、`meshkit_ai_inbox`、`meshkit_ai_reply`
- **1. SpaceClaim 几何体检**：`scdm_get_status`、`scdm_get_feedback`、`scdm_save_step`、`scdm_toggle_suppress`
- **2. 材料库与重命名分组**：`mech_list_bodies`、`mech_list_materials`、`mech_add_material`、`mech_set_material`、`mech_auto_scan_groups`、`mech_apply_rename_group`、`mech_move_body_group`、`mech_refresh_geometry`、`mech_focus_entity`
- **3. 接触关系分析与补建**：`mech_analyze_contacts`、`mech_modify_contacts`、`mech_create_contact`
- **4. 网格化与质量检查**：`mech_get_mesh_status`、`mech_analyze_mesh_errors`、`mech_apply_mesh_config`、`mech_generate_mesh`、`mech_tank_fluid_quality`
- **5. 求解监控、排错与自动修复**：`solve_list_instances`、`solve_get_status`、`solve_diagnose_errors`、`solve_apply_fixes`
- **6. Fluent 流体配置与运行**：`fluent_get_config`、`fluent_apply_step`、`fluent_run_all`
- **7. 截图分析与 Word 报告**：`report_list_schemes`、`report_capture_screenshot`、`report_export_images`、`report_generate_word`

## 标准执行步骤

1. **不确定工具或参数时**：先调用 `meshkit_playbook` 拉取最新完整 7 步参数字典。
2. **Mechanical 识别不到时**：先调用 `mech_diagnose_connection`，查看已检出的 ANSYS 版本、ACT 插件状态、`%TEMP%\meshkit_mech_addin.log` 日志和单行手动连接命令。
3. **多窗口 Mechanical 防误操作**：涉及写操作前先调用 `solve_list_instances` 确认哪个进程在求解（`is_solving=true`），写操作必须传非求解窗口的 `pid`。
4. **先查后改**：删除/补建接触、修改材料、应用求解修复前，先调用对应只读工具确认精确 ID 或零件名再执行。
