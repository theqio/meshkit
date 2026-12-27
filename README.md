# MeshKit AI

> **ANSYS 全流程 CAE / CFD 智能自动化工作台 & AI 原生插件生态**
>
> 打通 **SpaceClaim → Mechanical（材料 / 分组 / 接触 / 网格 / 求解排错）→ Fluent → AI 截云图与 Word 报告** 七大核心环节，内置 **实时 3D WebGL 渲染视口（MCP App）** 与 **40 个标准 AI 工具接口**，支持一键单文件安装、零密钥直连 Antigravity / DeepSeek Harness / Codex 以及 GitHub 自动检查更新。

[![Latest Release](https://img.shields.io/github/v/release/theqio/meshkit?label=最新版本&color=007aff)](https://github.com/theqio/meshkit/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20x64-1e293b)](#快速安装)
[![ANSYS](https://img.shields.io/badge/ANSYS-SpaceClaim%20%7C%20Mechanical%20%7C%20Fluent-0f766e)](#七大核心工作流)
[![Protocol](https://img.shields.io/badge/AI%20Protocol-MCP%20%2B%20MCP%20App%20%2B%20OpenAPI%203.1-4f46e5)](#ai-插件与-40-个全站工具接口)

---

## 快速安装

### 方式一：单文件一键安装包（推荐，免配 Python 与 ANSYS 插件）

1. 前往 **[GitHub Releases 最新版本](https://github.com/theqio/meshkit/releases/latest)** 下载 **`MeshKit_AI_Setup.exe`**（内置精简便携版 Python 3.13 运行环境，体积约 16.5 MB）。
2. 双击安装，安装程序会自动完成：
   - 部署本地工作台与原生启动器 `MeshKit_Launcher.exe`（并创建桌面快捷方式与开始菜单项）；
   - 自动扫描本机已安装的 ANSYS 版本（支持环境变量 `AWP_ROOT*`、注册表与 `C~H` 盘），静默注册 **SpaceClaim AddIn**、**Mechanical ACT 扩展 (`MeshKitBridge`)** 与 **Fluent 自动桥接**；
   - 自动检测并安装 **Antigravity 标准插件 (`meshkit-ai`)**、**DeepSeek Harness 原生插件 (`dsh-plugin-meshkit-relay`)** 与 **Codex MCP**；
   - 内置 **12 份预置零件归类、材料库、网格尺寸与工艺规则记忆**，开箱即用；覆盖升级时自动无损合并本地新增经验。
3. 安装后**重启一次 ANSYS Workbench / Mechanical / SpaceClaim**，双击桌面 **MeshKit AI** 图标即可进入 `http://127.0.0.1:8765`。

### 方式二：自动检查更新与一键升级

已安装 `v2.2.0` 及以上版本的客户端会在启动后自动检查 `theqio/meshkit` 的最新 Release：
- 发现新版本时，页面顶栏自动显示 **「有新版 vX.Y.Z」**；
- 点击 **「AI 对接 → 软件更新 → 一键下载并静默升级」**，自动校验 SHA-256 完整性、内置国内加速镜像兜底、检测 Mechanical 正在求解时防打断，并无损合并个人规则库后自动重启；
- 支持在「软件更新」页配置公司局域网共享目录（如 `\\服务器\共享\latest.json`）作为内网更新源。

---

## 七大核心工作流

| 步骤 | 页面 | 核心能力 |
| :--- | :--- | :--- |
| **1. 模型体检** | `/scdm` | 直连 SpaceClaim，自动扫描整机零件类别与规格、识别建议抑制的小件、一键抑制/恢复、无加密导出 STEP、接收 Mechanical 改模建议反馈，内置高精度 3D 视口联动。 |
| **2. 重命名与分组** | `/organize` | 自动几何识别零件类别并按规范重命名建组；内置持久化工程材料库（支持 Q235 / Q355 / PE 等一键新增并同步到 Workbench Engineering Data），支持按分组批量赋材与拖拽调组。 |
| **3. 接触关系体检** | `/contacts` | 自动扫描失效接触、同体自接触、重复接触、隔空误粘连、残缺壳边接触、漏接触与壳厚未开问题；支持多选批量删改、应接触未接触一键补建、3D 点选零件过滤全部关联接触。 |
| **4. 网格化** | `/` | 按分组配置网格尺寸与扫掠/多区/曲率参数、网格体量预估、一键生成网格、失败体智能定位诊断与储罐流体域网格质量验收。 |
| **5. 求解与排错** | `/solve` | 多 Mechanical 窗口安全监控（绝不向正在求解中的实例发送写操作）、实时收敛曲线监控、12 类求解器报错定位（精确到节点/单元/零件与 3D 坐标），支持 AI 诊断并一键应用自动修复。 |
| **6. Fluent 流体配置** | `/fluent` | 同步边界区名、自动生成与下发重力/多相/组分/边界条件配置、实时读取压降/流速/组分指标。 |
| **7. 截图分析与报告** | `/report` | 支持 Mechanical 与 Fluent 工况方案记忆、按材料屈服与安全系数动态计算许用应力、自定义章节大纲与每章 AI 智能截云图/剖面图、红区自动 3D 取点标注，一键导出规范 Word 仿真报告。 |

---

## 实时 3D 模型渲染插件视口（MCP App）

面向 **SpaceClaim** 与 **Mechanical** 打造的轻量、独立实时 3D 渲染视口（支持在 Antigravity 右侧边栏 / 左侧全局栏作为原生 MCP App 打开，也可直接访问 `http://127.0.0.1:8765/viewer3d`）：

- **双引擎同屏与记忆**：顶部一键切换 SpaceClaim（支持多窗口下拉选择）与 Mechanical，自动记住上次使用的软件与渲染模式；SpaceClaim 模式默认严格对齐结构树勾选可见性（`同 SCDM / 仅仿真件 / 全部显示` 三态切换）。
- **专业 CAD 操控与 60 FPS 合批渲染**：自由 360° 四元数轨迹球（无极点卡死、无万向节锁）、鼠标光标中心缩放、GPU 顶点色合批着色器（2,300+ 零件 / 210 万面片装配流畅拖动）。
- **GPU 按方位由内向外拆解**：顶部滑条 `0% ~ 100%` 零卡顿实时展开，支持 **「六向方位」**（上下左右前后逐层拉开）与 **「球面放射」** 双模式，拆解状态下照样支持精确点选与聚焦。
- **高对比画布与实心选件**：一键切换 **深色画布 / 浅色画布**；选中零件亮橙高亮且其余零件保持清晰不透明实体，主动切「透视」或「孤立」才半透明/隐藏。
- **手动 + AI 双控「移到旁边」**：点击零件按 **`M`** 或点 **「移到旁边」** 即可将遮挡件整齐移至侧边暂存（支持随时单件放回或「全部归位」）；也可直接让 AI 通过 `meshkit_3d_set_aside` 按零件名或关键词批量移开，画面 1~2 秒实时同步。
- **双向联动 ANSYS 与 AI**：选中任意零件可一键 **定位到 ANSYS** 高亮，或点 **附加给 AI** 将该零件信息直接挂到下一条对话上下文。

---

## AI 插件与 40 个全站工具接口

MeshKit AI 通过统一网关（`POST /mcp`、`GET /openapi.json`、`POST /api/v1/tools/<工具名>`、`GET /api/ai/playbook`）对外开放覆盖全站 7 步流程的 **40 个标准工具**，并内置悬浮式 AI 助手（零 API Key 互通本机已登录 AI）：

- **Antigravity 官方标准插件**（`app/agy_plugin/`）：内置 `plugin.json`、`mcp_config.json`、7 步操作技能 `SKILL.md`、多窗口安全守则 `rules/AGENTS.md` 与 3D 视口 MCP App，可在 Antigravity 插件管理页一键查看与开关。
- **DeepSeek Harness 原生插件**（`app/dsh_plugin/` `dsh-plugin-meshkit-relay`）：已注册至 DSH 插件页支持热启停，启动后自动动态注册全部工具与通用执行器 `meshkit_exec`，支持在网页悬浮窗中由 DeepSeek 自主多轮调用本地接口并回传真实结果。
- **通用接入**：支持 Codex、Cursor、Windsurf、Claude Desktop、Dify、Coze、n8n 及自定义 OpenAI 兼容模型（DeepSeek / Qwen / GLM / Kimi / Ollama 等）。

---

## 仓库目录结构

```text
meshkit/
├─ README.md                       项目总览与使用指南
├─ mesh_requirements.json          默认网格质量与尺寸标准
├─ 新机开发环境一键配置.bat         开发机迁移一键环境配置
├─ docs/                           工程规范与设计文档
├─ app/
│  ├─ server.py                    本地 HTTP + MCP + 桥接调度后端（端口 8765）
│  ├─ ai_gateway.py                MCP / MCP App / OpenAPI 3.1 统一 AI 网关（40 工具）
│  ├─ updater.py                   GitHub Releases / 共享盘自动检查更新与静默升级
│  ├─ version.json                 当前版本号、更新源与更新日志
│  ├─ bridge_agent.py              ANSYS Mechanical 进程内桥接代理（兼容 Py2/Py3/中文路径）
│  ├─ scdm_mesh_preview.py         SpaceClaim 高精度/轻量 B-Rep 3D 网格导出器
│  ├─ solve_monitor.py             多 Mechanical 窗口监控、收敛分析与 12 类报错定位
│  ├─ report_generator.py          Word 仿真报告生成与红区取点标注引擎
│  ├─ setup_ansys_plugins.py       ANSYS 三端插件自动安装与 Mechanical 连接诊断
│  ├─ setup_ai_integrations.py     Antigravity / DeepSeek Harness / Codex 插件自动部署
│  ├─ agy_plugin/                  Antigravity 官方标准插件包源码
│  ├─ dsh_plugin/                  DeepSeek Harness 原生可开关插件源码
│  ├─ mech_addin/                  Mechanical ACT 扩展（MeshKitBridge）
│  ├─ scdm_addin/                  SpaceClaim C# 实时联动插件
│  └─ static/                      7 个工作台网页 + mcp_viewer3d.html 实时 3D 视口
└─ tools/
   ├─ build_installer.ps1          一键编译单文件 MeshKit_AI_Setup.exe + latest.json
   ├─ build_dev_migration.ps1      一键打包跨机完整开发迁移包
   ├─ publish_github.ps1           纯 PowerShell 零加密 GitHub 源码覆盖 + Release 发布脚本
   ├─ verify_no_encrypted.ps1      打包/发布前透明加密硬门禁校验脚本
   ├─ installer_src.cs             原生 Windows GUI 安装与零残留卸载器源码
   └─ launcher_src.cs              原生无黑窗单文件启动器源码
```

---

## 常见问题排查

- **Mechanical 识别不到**：与 ANSYS 是否为中文界面无关（底层 API 语言无关），常见原因是安装后未重启 Mechanical、Workbench 中未启用 `MeshKitBridge` 扩展，或旧版在中文用户名路径下编码失败（新版已彻底修复）。点击任意页面顶栏 **「AI 对接 → Mechanical 连接诊断」**，即可一键查看所有 ANSYS 版本插件状态、启动日志、重新自动安装插件，或复制应急单行命令到 Mechanical 的「自动化 → 脚本」立连。
- **卸载干净无残留**：在 Windows「设置 → 应用」中卸载 MeshKit AI，会自动清理安装目录、桌面/开始菜单快捷方式、注册表项以及各端插件注册配置。
- **隐私与数据安全**：所有模型、网格、接触与报告数据均严格保留在本机；`app/config.json` 中的个人密钥与 `reports/` 报告文件均在 `.gitignore` 与打包排除列表中，绝不会上传至仓库。
