# MeshKit 第 5 步：求解与后处理页面（`solve.html`）开发交接规范

> **交接来源**：10ft 钢筋储罐海运多工况（`+X / -X / +Y / -Y 1.5g` + `垂直 0.75g`）完整实战求解对话  
> **目标承接对话**：`ansys自动化程序`（`conversation://94fd7daf-6816-487b-94cf-7f16a6de1f88`）  
> **页面位置**：新增 `app/static/solve.html`，挂在全站顶部导航栏 **`4 网格化`（`index.html`）之后**，命名为 **`5 求解与后处理`**（沿用 `meshkit-theme.css`、`mk-icons.js` 与现有多实例 PID 桥接机制）。

---

## 一、核心设计目标

把原本依赖人工盯日志、手动写脚本排查的 Mechanical 求解全流程，沉淀为 MeshKit 第 5 个独立工作台页面，覆盖用户明确要求的 4 大能力：
1. **求解前验证校准**（接触/阻尼/底板/载荷完整性一键体检与修复）
2. **求解参数与多工况修改**（分析设置 + 海运加速度/静液压力体积守恒一键切换 + 可选侧壁 `1.5 mg` 均布力等效校验模式）
3. **求解过程实时监控与收敛诊断**（`solve.out` + `file0.stat` + `file.cnd` 实时解析与智能报警）
4. **后处理特定面域结果提取**（按几何包络/法向/坐标自动筛面，如“纯钢壳不含外部钢筋，必含四斜角 578 面”等效应力一键生成）
5. **标准化自动截云图、红区取点与精简报告导出**（详见专项规范：[REPORT_AND_SCREENSHOT_RULES.md](./REPORT_AND_SCREENSHOT_RULES.md)）

> **多实例安全铁律**：用户常同时打开多个 Mechanical 窗口（例如一个正在跑 `X+`，另一个在查 `Y+`）。本页所有读写操作**必须显式绑定并展示目标实例的 `PID` + `WorkingDir`（工程名）**，禁止默认盲打第一个进程！

---

## 二、页面四大功能模块详细规格

### 模块 1：求解前验证与校准（Pre-Solve Audit & Calibration）

提供「一键体检」按钮 + 逐项「一键修复」按钮，调用 `bridge_agent.py` 新增只读/修复 op：

1. **非线性接触（`Contacts 2` / 所有 `Frictionless` & `Frictional`）双面/背面面元体检**
   - **背景教训**：薄壁挡板、侧支架、槽轨的目标面若同时选中正反两面，背面法向朝外且落在 `Pinball` 探测球内时，求解器会在 Iter 1 误判深度穿透并砸出数百 kN 虚假力（实战中 `WB 8463` 曾砸出 `-743.8 kN` 把挡板踹飞至 `36.56 mm`）。
   - **检测算法**：对每个非抑制非线性接触的 `SourceLocation` 和 `TargetLocation`，计算各面中心法向 `f.NormalAtParam(0.5, 0.5)`，若同一侧存在两面点积 `< -0.9`，标红为 **`[双面选错]`**。
   - **一键修复**：以 Source 平均法向 `s_n` 为基准，仅保留 Target 中满足 `dot(s_n, t_n) < -0.5` 的真正迎向面（安全保护：若过滤后为 0 面则跳过并报错）。
2. **大间隙非线性接触阻尼体检（`StabilizationDampingFactor`）**
   - **背景教训**：对已被 `Bonded` 约束的储罐，在大间隙（`Pinball >= 10 mm`）张开面上开 `StabilizationDampingFactor = 0.1` 会在空隙区凭空制造 ~40 kN 虚假粘性阻力，导致 `Line Search` 塌缩至 `0.05` 无法收敛。
   - **检测与修复**：列出所有 `StabilizationDampingFactor > 0` 的非线性接触，提供「一键清零」按钮。
3. **大面 `Bonded` 接触竖直侧面/圆角残留体检**
   - **背景教训**：储罐钢壳 ↔ 集装箱底板（`Contact Region 365/370`）误带 34 个竖直侧面时，某个竖直面边缘在 Iter 2 触发 `no-contact -> contact` 突变，最终拉出 `-6,687 MPa` 虚假应力尖峰。
   - **检测与修复**：扫描主承力平贴 `Bonded` 接触，统计非水平/非共面面数（如 `abs(n_z) < 0.9`），支持一键清理为纯共面平贴面。
4. **模型完整度与材料核对**
   - 扫描全树 `UnderDefined` 对象（目标必须为 `0`）。
   - 汇总各材料零件数与质量（调用已有 `list_materials` / `add_wb_materials`），支持在本页快捷替换指定分组材料（如 `Q355 ↔ Q235`）。

---

### 模块 2：参数修改与多工况一键切换（Parameters & Load Cases）

1. **Analysis Settings 快捷面板**
   - 读取并可编辑：`SolverType`（`Direct` / `Iterative`）、`LargeDeflection`（`On/Off`）、`AutomaticTimeStepping`、`Initial / Minimum / Maximum Substeps`、`WeakSprings`、`NewtonRaphsonResiduals`（建议默认 `3` 便于定位残差）。
2. **加速度 & 体积守恒静液压力一键配置器（海运/自定义工况）**
   - **ANSYS 2022 R1 `ACEL` 符号铁律（必须在 UI 上明确提示防错）**：
     - `EarthGravity (NegativeZAxis)` 对结构施加 `-Z` 重力；
     - `Acceleration` 与 `HydrostaticPressure` **同用 `ACEL` 参考系加速度符号**：
       - 惯性力推向 **`+X`** → 填 `X = -a`；推向 **`-X`** → 填 `X = +a`；
       - 惯性力推向 **`+Y`** → 填 `Y = -a`；推向 **`-Y`** → 填 `Y = +a`；
       - 惯性力向下 **`-Z`** → 填 `Z = +a`（例如 `1g` 重力填 `+9806.65`，叠加 `0.75g` 垂直海运填 `+17161.6375`）。
   - **输入项**：
     - 快捷预设按钮：`+X 1.5g`、` -X 1.5g`、`+Y 1.5g`、`-Y 1.5g`、`垂直 0.75g (+1g)` 及自定义 `(ax, ay, az)`；
     - 液体密度 `ρ`（默认 `1350 kg/m³`）；
     - 静止液位高度 `H_static`（mm，如 `1840 mm`）或充装百分比（如 `90%`）。
   - **自动体积守恒自由液面计算**：
     - 自动读取各 `HydrostaticPressure` 作用域面的精确包围盒 `[Xmin, Xmax, Ymin, Ymax, Zmin, Zmax]`（内腔净高 `H = Zmax - Zmin`，顶部气隙 `h_air = H - H_static`）；
     - 纯垂直工况：自由液面 `Z0 = Zmin + H_static`，`X0/Y0` 取内腔中心；
     - 水平 `a_h` + 垂直 `a_z` 倾斜工况（斜率 `k = a_h / a_z`）：
       - 当顶部气隙在后上角形成直角三角形时，气隙顶边宽 $w = \sqrt{\frac{2 \cdot h_{\text{air}} \cdot L}{k}}$（若 $w > L$ 或 $k w > H$ 则自动按梯形/斜切全高公式求解）；
       - 自由液面交点落在顶面 `Z0 = Zmax`、距后壁内缩 `w` 处，确保倾斜前后空气截面积与液体质量 100% 守恒！
   - **IronPython 写表注意**：`HydrostaticPressure` 在恒定斜坡模式下第 0 行为只读 `0`，**只能修改末行** `idx = comp.Output.DiscreteValueCount - 1`。
3. **求解后物理校准（Post-Solve Sanity Check）**
   - 自动读取 `Force Reaction (X, Y, Z)`，与理论总质量 × 目标加速度对比（如 `1.75g` 垂直反力应约等于 `1.75 × W_total`，`1.5g` 水平反力应约等于 `1.5 × W_total`），偏差 > 5% 自动标黄预警。

---

### 模块 3：求解过程实时监控与收敛分析（Live Solve Monitor）

后端在 `server.py` 增加轻量级轮询接口（如 `GET /api/solve/status?pid=...`），直接读取磁盘日志文件（**不阻塞 Mechanical UI**）：

1. **日志源自动锁定**
   - 优先扫描工程对应 `_ProjectScratch\Scr*\solve.out`（最新修改且 `ANSYS.exe` 存活），同时读取同目录 `file0.stat`、`file0.err`、`file.cnd`；
   - 求解结束（`Scr*` 移回）后自动无缝切换到 `<WorkingDir>\solve.out` 与 `<WorkingDir>\file.cnd`。
2. **顶部状态卡片**
   - 求解器状态（运行中 / 已收敛 / 报错 / 已停止）、`ANSYS.exe` 进程数与总 RAM 占用（GB）；
   - 当前 `Load Step / Substep / Equil Iter`、实时矩阵分解进度 `Factor Done %` 与速率 `GFlops`（来自 `file0.stat`）、已用时间与单步耗时估算。
3. **收敛曲线可视化（折线图）**
   - 解析 `solve.out` 每一轮迭代：
     - `FORCE CONVERGENCE VALUE` vs `CRITERION`（对数坐标）
     - `DISP CONVERGENCE VALUE` vs `CRITERION`
     - `LINE SEARCH PARAMETER`（`< 0.15` 标红线预警）
     - `MAX DOF INC`
4. **`file.cnd` 接触诊断表（核心亮点，直接定位不收敛元凶）**
   - 解析 `<COLDATA>` 块，对比**初始块（Block 0）**、**上一迭代块**与**最新迭代块**：
     - 展示全部非线性接触对：`WB ObjectId`、名称、初始间隙 `initGap`、当前间隙/穿透 `pen`、闭合点数 `n_in`、最大接触压力 `pMax`、接触力 `(Fx, Fy, Fz, |F|)`、阻尼耗散能 `dampE`；
     - **Top 5 异常/剧变排行榜**：按 `|F_curr - F_prev|` 排序，自动标出：
       - **单点微抖（Chatter）**：如总载荷 202 kN、力残差仅剩几百 N 且仅 1 对接触 `n_in` 在 `19↔18` 跳变 → 提示“接近收敛，建议继续跑”；
       - **虚假阻尼**：`n_in == 0` 但 `dampE > 10` → 提示“关掉 Stabilization Damping”；
       - **异常拉压发散**：`Bonded` 接触出现 `|pMax| > 1000 MPa` 或 `solve.out` 出现 `status changes abruptly` → 提示“建议停止并清理该接触对”。
5. **智能报警条**
   - 实时监测 `*** ERROR ***`、`BISECT / CUTBACK`、`LINE SEARCH < 0.15`（Iter ≥ 2）、单子步迭代 ≥ 9、以及 `SOLUTION IS DONE`（收敛完成通知）。

---

### 模块 4：后处理特定面域结果提取（Targeted Face Result Extractor）

针对多体合并后的复杂零件（例如含 764 个面的储罐钢壳 = 269 个纯壳体面 + 495 个外部加强筋面），允许用户无需手动点选几百个面即可精准提取局部结果：

1. **选择目标体**
   - 下拉/多选模型中的几何体（支持按分组一键选，如 `01D_储罐外层包钢壳体` 下的两罐钢壳），或「读取 Mechanical 当前选中体」。
2. **多种智能筛面规则（可组合预览）**
   - **规则 A：外包络内缩 + 斜角/主壳板保留（剔除外部凸起钢筋/耳板 — 纯壳体模式）**
     - 自动分析目标体各方向（`X / Y / Z`）面积最大的主平面坐标（自动识别壁板内外表面），推荐壳体外包络 `[Xlo..Xhi, Ylo..Yhi, Zlo..Zhi]`（允许用户微调 mm 数值）；
     - **重要改进（避免漏掉斜角和大平壳板）**：筛面时采用三项并集，仅剔除凸出包络外的竖直/水平钢筋条：
       1. 包围盒完全落在壳体包络内的面；
       2. **全部 45° 斜角壁板面**（`|nx| > 0.2 且 |ny| > 0.2 且 |nz| < 0.2`，防止四角斜角板因边缘与钢筋平齐被误剔）；
       3. **底/中/顶大面积水平主壳板面**（`|nz| > 0.95 且 面积 > 3000 cm²`，防止与筋条共面的底板/中隔板/顶板外表面被误剔）。
   - **规则 B：按法向 / 坐标区间筛面**
     - 例如仅选顶面（`n_z > 0.9`）、底面（`n_z < -0.9`）、某高度区间 `Z ∈ [z1, z2]`。
   - **规则 C：按接触对关联面筛面**
     - 例如“仅选与 `TankN/P_PE` 接触的内壁面”。
   - **规则 D：反选 / 手动加减（结合 Mechanical 当前选中）**
3. **两步操作：先预览高亮 → 再生成并计算**
   - **「在 Mechanical 中高亮预览」**：把筛出的面 ID 推给 `ExtAPI.SelectionManager` 选中高亮，显示“已选中 `N` 个面 / 已剔除 `M` 个面”，让用户肉眼确认没选漏、没多选；
   - **「生成并计算结果」**：支持一键创建 `Equivalent Stress`、`Total Deformation`、`Directional Deformation (X/Y/Z)`（可自定义名称，支持覆盖同名旧结果），自动执行 `EvaluateAllResults()` 并返回 **`Max / Min` 数值 + 与完整实体（含钢筋）结果对比表**。

---

## 三、建议新增的 `bridge_agent.py` & `server.py` 接口清单

### `bridge_agent.py` 新增 IPC op（全部遵循现有 `cmd_<pid>.json` / `result_<pid>.json` + `seq` 协议）
1. `op_solve_audit(payload)`：返回 `working_dir`、`sol_state`、`analysis_settings`、`loads`、`contacts2`（含双面检测与阻尼值）、底板 `Bonded` 检查、`under_defined`、`force_reaction`。
2. `op_solve_fix_contacts(payload)`：按指令执行清理 `Contacts 2` 双面目标面、清零阻尼、或清理指定 `Bonded` 的非水平侧面。
3. `op_solve_set_params(payload)`：更新 `AnalysisSettings`、`Acceleration` 与 `HydrostaticPressure`（含自动体积守恒自由液面计算与重命名）。
4. `op_result_preview_faces(payload)`：按目标体 + 筛面规则（包络/法向/坐标/接触关联）返回匹配面 ID 与统计，并在 Mechanical 视口中选中高亮。
5. `op_result_extract_faces(payload)`：用筛出的面 ID 创建/覆盖 `EquivalentStress` / `TotalDeformation` / `DirectionalDeformation` 并执行 `EvaluateAllResults()`，返回 `max / min` 与整体验证对比。

### `server.py` 新增 HTTP API
- `GET /api/solve/instances`：列出当前存活的 `AnsysWBU` 实例（`pid`、`working_dir`、`sol_state`、`is_solving`）
- `POST /api/solve/audit` / `POST /api/solve/fix_contacts` / `POST /api/solve/set_params`
- `GET /api/solve/monitor?pid=<pid>`：解析 `solve.out`、`file0.stat`、`file0.err`、`file.cnd`（含历史迭代数组与 Top 接触诊断）
- `POST /api/solve/preview_faces` / `POST /api/solve/extract_result`

---

## 四、验收标准
1. 全站导航栏（`scdm.html` / `organize.html` / `contacts.html` / `index.html` / `solve.html`）均出现 **`5 求解与后处理`** 且高亮切换正常。
2. 多 Mechanical 窗口并存时，切换 PID 不会误操作正在求解的窗口。
3. 在 `1.5G Y+ Q235` 或 `1.5G X+` 工程上实测：
   - 体检能准确检出 `Contacts 2` 双面/阻尼、底板多面与 `UnderDefined`；
   - 切换 `+X/-X/+Y/-Y/垂直0.75g` 时自由液面坐标与加速度符号 100% 匹配上述公式；
   - 监控面板能正确画出 `solve.out` 收敛曲线并列出 `file.cnd` 接触力与穿透；
   - 纯钢壳筛面在 `TankN/P_SteelJacket` 上能准确筛出含四斜角面的全部纯钢壳面（`578` 面）并一键算出等效应力；
   - 截云图、红区 NMS 自动取点标号与领导审阅版精简 Word 报告生成完全符合 [REPORT_AND_SCREENSHOT_RULES.md](./REPORT_AND_SCREENSHOT_RULES.md)。
