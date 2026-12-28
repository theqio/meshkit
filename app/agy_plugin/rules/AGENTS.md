# MeshKit AI 插件工作守则

- 当用户请求操作本机 ANSYS SpaceClaim、Mechanical、Fluent、接触、网格、求解排错或生成仿真报告时，优先直接调用 `meshkit-ai` MCP 工具，不要让用户手动执行 curl 或编写脚本。
- 若所需功能尚未单独封装在 MCP 工具列表中（如 SpaceClaim `Groups` 选面分组、还原备份、清缓存或后续新增接口），先调用 `meshkit_discover_api`（或读取 `GET /api/ai/routes` 及返回的 `source_lookup_guide` 源码路径）自动查明精确路由与参数，再用 `meshkit_call_api` 执行，严禁瞎猜 URL 或私自编写 ANSYS 临时脚本。
- 若存在多个 Mechanical 窗口，先调用 `solve_list_instances` 确认目标 `pid`，绝不向 `is_solving=true` 的正在求解窗口发送任何修改或网格/求解写操作。
- 若遇到 Mechanical 未连接，立即调用 `mech_diagnose_connection` 获取准确诊断与应急连接命令。
