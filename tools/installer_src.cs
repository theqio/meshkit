using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

namespace MeshKitSetup
{
    static class Program
    {
        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        [STAThread]
        static void Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }
            // Support silent install for automated testing or IT rollout: /S /D="C:\Path" [/SKIP_PLUGINS]
            string silentDir = null;
            bool isSilent = false;
            bool skipPlugins = false;
            foreach (string a in args)
            {
                if (a.Equals("/S", StringComparison.OrdinalIgnoreCase) || a.Equals("--silent", StringComparison.OrdinalIgnoreCase))
                    isSilent = true;
                else if (a.Equals("/SKIP_PLUGINS", StringComparison.OrdinalIgnoreCase))
                    skipPlugins = true;
                else if (a.StartsWith("/D=", StringComparison.OrdinalIgnoreCase))
                    silentDir = a.Substring(3).Trim('"');
            }
            if (isSilent)
            {
                string target = string.IsNullOrEmpty(silentDir)
                    ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MeshKit AI")
                    : silentDir;
                InstallerEngine.Install(target, true, true, !skipPlugins, !skipPlugins, null);
                return;
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new SetupForm());
        }
    }

    static class InstallerEngine
    {
        public static string Install(string installDir, bool createDesktop, bool createStartMenu, bool autoConfigAnsys, bool autoConfigAi, Action<int, string> onProgress)
        {
            Action<int, string> report = (pct, msg) => { if (onProgress != null) onProgress(pct, msg); };
            report(5, "准备安装目录…");
            Directory.CreateDirectory(installDir);

            // Stop any running MeshKit server inside the same installDir before overwriting
            report(10, "检查是否有旧版本正在运行…");
            try
            {
                foreach (var p in Process.GetProcessesByName("pythonw"))
                {
                    try
                    {
                        if (p.MainModule != null && p.MainModule.FileName.StartsWith(installDir, StringComparison.OrdinalIgnoreCase))
                            p.Kill();
                    }
                    catch { }
                }
            }
            catch { }

            // 升级安装保护：若目标目录已有旧版经验/归类记忆，先备份，解压后再与新版预置规则智能无损合并
            string kbBackupDir = Path.Combine(Path.GetTempPath(), "meshkit_kb_bak_" + Guid.NewGuid().ToString("N").Substring(0, 8));
            bool hasExistingKb = false;
            string[] kbFiles = new string[] {
                "part_rules.json", "geo_model.json", "model_memory.json", "presets_kb.json",
                "experience.json", "scdm_memory.json", "model_config__default.json",
                "model_config__tank__default.json", "material_library.json",
                "fluent_tank_config.json", "report_schemes.json"
            };
            try
            {
                string existingApp = Path.Combine(installDir, "app");
                if (Directory.Exists(existingApp))
                {
                    foreach (string kf in kbFiles)
                    {
                        string src = Path.Combine(existingApp, kf);
                        if (File.Exists(src))
                        {
                            if (!hasExistingKb) { Directory.CreateDirectory(kbBackupDir); hasExistingKb = true; }
                            File.Copy(src, Path.Combine(kbBackupDir, kf), true);
                        }
                    }
                }
            }
            catch { }

            report(15, "正在解压 MeshKit AI、内置运行环境与模型经验归类库…");
            var asm = Assembly.GetExecutingAssembly();
            using (Stream resStream = asm.GetManifestResourceStream("meshkit_payload.zip"))
            {
                if (resStream == null)
                    throw new InvalidOperationException("安装包内嵌资源损坏（缺少 meshkit_payload.zip）。");

                using (var archive = new ZipArchive(resStream, ZipArchiveMode.Read))
                {
                    int total = Math.Max(1, archive.Entries.Count);
                    int done = 0;
                    foreach (var entry in archive.Entries)
                    {
                        string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                        string destPath = Path.Combine(installDir, rel);
                        if (string.IsNullOrEmpty(entry.Name))
                        {
                            Directory.CreateDirectory(destPath);
                        }
                        else
                        {
                            string parent = Path.GetDirectoryName(destPath);
                            if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                            entry.ExtractToFile(destPath, true);
                        }
                        done++;
                        if (done % 40 == 0 || done == total)
                        {
                            int pct = 15 + (int)(done * 65.0 / total);
                            report(pct, string.Format("正在解压文件 ({0}/{1})…", done, total));
                        }
                    }
                }
            }

            report(80, "正在校验并合并预置模型经验与归类规则库…");
            if (hasExistingKb)
            {
                try
                {
                    RunSetupScript(
                        installDir,
                        "merge_knowledge.py",
                        "--app-dir \"" + Path.Combine(installDir, "app") + "\" --seed-dir \"" + Path.Combine(installDir, "app", "knowledge_seed") + "\" --backup-dir \"" + kbBackupDir + "\"",
                        15000);
                }
                catch { }
                try { if (Directory.Exists(kbBackupDir)) Directory.Delete(kbBackupDir, true); } catch { }
            }

            report(82, "正在生成本机桥接说明与卸载脚本…");
            WriteHelperFiles(installDir);

            string ansysSummary = "";
            if (autoConfigAnsys)
            {
                report(84, "正在自动安装 ANSYS 三端插件（SpaceClaim / Mechanical / Fluent）…");
                ansysSummary = RunSetupScript(
                    installDir,
                    "setup_ansys_plugins.py",
                    "--root-dir \"" + installDir + "\" --app-dir \"" + Path.Combine(installDir, "app") + "\"",
                    35000);
            }

            string aiSummary = "";
            if (autoConfigAi)
            {
                report(89, "正在自动配置本机 AI 客户端直连（Antigravity / DeepSeek Harness / Codex）…");
                aiSummary = RunSetupScript(
                    installDir,
                    "setup_ai_integrations.py",
                    "--app-dir \"" + Path.Combine(installDir, "app") + "\"",
                    15000);
            }

            string launcherExe = Path.Combine(installDir, "MeshKit_Launcher.exe");
            string icoPath = Path.Combine(installDir, "app", "static", "meshkit.ico");

            if (createDesktop)
            {
                report(93, "正在创建桌面快捷方式…");
                string deskLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "MeshKit AI.lnk");
                CreateShortcut(deskLnk, launcherExe, "", installDir, icoPath + ",0", "MeshKit AI — ANSYS 仿真自动化工作台");
            }

            if (createStartMenu)
            {
                report(96, "正在创建开始菜单快捷方式…");
                string smDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "MeshKit AI");
                Directory.CreateDirectory(smDir);
                CreateShortcut(Path.Combine(smDir, "MeshKit AI.lnk"), launcherExe, "", installDir, icoPath + ",0", "启动 MeshKit AI");
                CreateShortcut(Path.Combine(smDir, "卸载 MeshKit AI.lnk"), Path.Combine(installDir, "卸载_MeshKit_AI.bat"), "", Path.GetTempPath(), "shell32.dll,131", "彻底卸载 MeshKit AI");
            }

            report(98, "正在注册 Windows 应用卸载入口…");
            RegisterUninstallEntry(installDir, icoPath);

            report(100, "安装完成！");
            if (!string.IsNullOrEmpty(ansysSummary) && !string.IsNullOrEmpty(aiSummary))
                return ansysSummary + "\r\n" + aiSummary;
            return !string.IsNullOrEmpty(ansysSummary) ? ansysSummary : aiSummary;
        }

        private static string RunSetupScript(string installDir, string scriptName, string extraArgs, int timeoutMs)
        {
            try
            {
                string pyExe = Path.Combine(installDir, "python", "python.exe");
                string scriptPath = Path.Combine(installDir, "app", scriptName);
                string appDir = Path.Combine(installDir, "app");
                if (!File.Exists(pyExe) || !File.Exists(scriptPath)) return "";

                var psi = new ProcessStartInfo
                {
                    FileName = pyExe,
                    Arguments = "\"" + scriptPath + "\" " + extraArgs,
                    WorkingDirectory = appDir,
                    UseShellExecute = false,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    CreateNoWindow = true,
                    WindowStyle = ProcessWindowStyle.Hidden,
                    StandardOutputEncoding = Encoding.UTF8
                };
                psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                using (var proc = Process.Start(psi))
                {
                    if (proc == null) return "";
                    string stdout = proc.StandardOutput.ReadToEnd();
                    proc.WaitForExit(timeoutMs);
                    string marker = "\"summary\": \"";
                    int idx = stdout.IndexOf(marker, StringComparison.Ordinal);
                    if (idx >= 0)
                    {
                        int start = idx + marker.Length;
                        int end = stdout.IndexOf("\"", start, StringComparison.Ordinal);
                        if (end > start) return stdout.Substring(start, end - start);
                    }
                }
            }
            catch { }
            return "";
        }

        private static void WriteHelperFiles(string installDir)
        {
            string fwd = installDir.Replace('\\', '/');
            string guide =
                "============================================================\r\n" +
                "  MeshKit AI — ANSYS 仿真自动化工作台（快速上手说明）\r\n" +
                "============================================================\r\n\r\n" +
                "【1. 启动软件】\r\n" +
                "  双击桌面快捷方式「MeshKit AI」即可自动拉起本地服务并打开浏览器。\r\n" +
                "  访问地址：http://127.0.0.1:8765/scdm\r\n\r\n" +
                "【2. 连接 ANSYS SpaceClaim（已随安装包自动安装插件）】\r\n" +
                "  安装程序已自动将 MeshKitScdmBridge 插件安装到 %APPDATA%\\SpaceClaim\\AddIns\\。\r\n" +
                "  直接打开 SpaceClaim 即可自动连接「1 模型体检」（若安装前已打开，请重启一次 SpaceClaim）。\r\n\r\n" +
                "【3. 连接 ANSYS Mechanical（已随安装包自动安装 ACT 扩展）】\r\n" +
                "  安装程序已自动将 MeshKitBridge 写入本机全部 ANSYS 版本的默认加载扩展；\r\n" +
                "  打开 Mechanical 约 2 秒后自动连接（兜底手动命令：execfile(\"" + fwd + "/app/bridge_agent.py\")）。\r\n\r\n" +
                "【4. 连接 ANSYS Fluent（已随安装包自动配置启动桥接）】\r\n" +
                "  安装程序已自动配置 %USERPROFILE%\\.fluent，启动 Fluent 自动连接；\r\n" +
                "  （若 Fluent 已提前打开，可在控制台输入：(load \"" + fwd + "/app/fluent_bridge.scm\")）\r\n\r\n" +
                "【5. 免 Key 三端 AI 悬浮助手（已随安装包自动配置）】\r\n" +
                "  全站页面右下角内置悬浮 AI 助手，默认免配 API Key 直接与本机已安装的\r\n" +
                "  Antigravity / DeepSeek Harness（已自动装入原生插件）/ Codex 双向互通；\r\n" +
                "  若后续新装了 AI 客户端，也可在悬浮窗里一键补装或点右上角「AI 对接」查看 MCP 配置。\r\n\r\n" +
                "【6. 已内置预训练模型经验与零件归类规则（开箱即用）】\r\n" +
                "  安装包已内置全部沉淀好的归类规则与工艺经验，安装后无需重新记忆即可直接按规则自动分类：\r\n" +
                "  · 25 类零件手工校准归类规则（part_rules.json）+ 155 样本几何分类模型（geo_model.json）\r\n" +
                "  · 整机模型档案与规则知识包（model_memory.json / presets_kb.json）\r\n" +
                "  · 24 条 SpaceClaim 工艺简化规则与 18 项参数（scdm_memory.json）\r\n" +
                "  · 11 套网格划分案例经验与默认尺寸模板（experience.json / model_config__*.json）\r\n" +
                "  · 自定义材料库（Q355 / PE）、Fluent 电解液模板与多工况报告方案记忆\r\n\r\n" +
                "安装目录：" + installDir + "\r\n";
            File.WriteAllText(Path.Combine(installDir, "快速上手说明.txt"), guide, new UTF8Encoding(true));

            string ps1Path = Path.Combine(installDir, "uninstall_meshkit.ps1");
            string uninstallPs1 =
                "param([string]$InstallDir, [switch]$Silent, [switch]$KeepPlugins, [string]$SelfScript = '')\r\n" +
                "$ErrorActionPreference = 'SilentlyContinue'\r\n" +
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\r\n" +
                "$InstallDir = $InstallDir.TrimEnd('\\', '/')\r\n" +
                "Set-Location $env:TEMP\r\n" +
                "Write-Host '============================================================'\r\n" +
                "Write-Host '  MeshKit AI 彻底卸载程序'\r\n" +
                "Write-Host '============================================================'\r\n" +
                "Write-Host ('目标目录: ' + $InstallDir)\r\n\r\n" +
                "# 1. 强制结束所有占用安装目录的进程（含 pythonw / python / MeshKit_Launcher / 8765 端口）\r\n" +
                "Write-Host '[1/6] 正在停止全部 MeshKit 后台进程并释放文件锁...'\r\n" +
                "$myPid = $PID\r\n" +
                "$dirLow = $InstallDir.ToLower()\r\n" +
                "Get-CimInstance Win32_Process | ForEach-Object {\r\n" +
                "    if ($_.ProcessId -eq $myPid) { return }\r\n" +
                "    $ep = [string]$_.ExecutablePath\r\n" +
                "    $cl = [string]$_.CommandLine\r\n" +
                "    if (($ep -and $ep.ToLower().StartsWith($dirLow)) -or ($cl -and $cl.ToLower().Contains($dirLow) -and $_.Name -in @('python.exe','pythonw.exe','MeshKit_Launcher.exe','wscript.exe','cscript.exe'))) {\r\n" +
                "        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue\r\n" +
                "    }\r\n" +
                "}\r\n" +
                "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object {\r\n" +
                "    $p = Get-CimInstance Win32_Process -Filter \"ProcessId=$($_.OwningProcess)\" -ErrorAction SilentlyContinue\r\n" +
                "    if ($p -and (([string]$p.ExecutablePath).ToLower().StartsWith($dirLow) -or ([string]$p.CommandLine).ToLower().Contains($dirLow))) {\r\n" +
                "        Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue\r\n" +
                "    }\r\n" +
                "}\r\n" +
                "Start-Sleep -Milliseconds 600\r\n\r\n" +
                "# 2. 卸载 ANSYS 三端插件与 AI 三端直连配置（含全部 .meshkit.bak 备份）\r\n" +
                "if (-not $KeepPlugins) {\r\n" +
                "    Write-Host '[2/6] 正在卸载 ANSYS 三端插件（SpaceClaim / Mechanical / Fluent）与 AI 直连插件...'\r\n" +
                "    $py = Join-Path $InstallDir 'python\\python.exe'\r\n" +
                "    $sAnsys = Join-Path $InstallDir 'app\\setup_ansys_plugins.py'\r\n" +
                "    $sAi = Join-Path $InstallDir 'app\\setup_ai_integrations.py'\r\n" +
                "    if ((Test-Path $py) -and (Test-Path $sAnsys)) { & $py $sAnsys --root-dir $InstallDir --app-dir (Join-Path $InstallDir 'app') --uninstall | Out-Null }\r\n" +
                "    if ((Test-Path $py) -and (Test-Path $sAi)) { & $py $sAi --app-dir (Join-Path $InstallDir 'app') --uninstall | Out-Null }\r\n" +
                "    Start-Sleep -Milliseconds 400\r\n" +
                "} else {\r\n" +
                "    Write-Host '[2/6] 已按参数保留外部插件配置...'\r\n" +
                "}\r\n\r\n" +
                "# 3. 清理桌面（含 OneDrive 重定向桌面）与开始菜单快捷方式\r\n" +
                "Write-Host '[3/6] 正在移除桌面与开始菜单快捷方式...'\r\n" +
                "$deskDirs = @([Environment]::GetFolderPath('Desktop'), (Join-Path $env:USERPROFILE 'Desktop')) | Select-Object -Unique\r\n" +
                "foreach ($dd in $deskDirs) {\r\n" +
                "    if ($dd) {\r\n" +
                "        $lnk = Join-Path $dd 'MeshKit AI.lnk'\r\n" +
                "        if (Test-Path $lnk) { Remove-Item -LiteralPath $lnk -Force -ErrorAction SilentlyContinue }\r\n" +
                "    }\r\n" +
                "}\r\n" +
                "$smDirs = @((Join-Path ([Environment]::GetFolderPath('Programs')) 'MeshKit AI'), (Join-Path $env:APPDATA 'Microsoft\\Windows\\Start Menu\\Programs\\MeshKit AI')) | Select-Object -Unique\r\n" +
                "foreach ($sd in $smDirs) {\r\n" +
                "    if ($sd -and (Test-Path $sd)) { Remove-Item -LiteralPath $sd -Recurse -Force -ErrorAction SilentlyContinue }\r\n" +
                "}\r\n\r\n" +
                "# 4. 清理 Windows 应用卸载注册表项\r\n" +
                "Write-Host '[4/6] 正在清理 Windows 应用注册表卸载项...'\r\n" +
                "$regKey = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\MeshKitAI'\r\n" +
                "if (Test-Path $regKey) { Remove-Item -Path $regKey -Recurse -Force -ErrorAction SilentlyContinue }\r\n\r\n" +
                "# 5. 清理 %TEMP% 下的 MeshKit 运行时临时文件\r\n" +
                "Write-Host '[5/6] 正在清理临时缓存文件 (%TEMP%\\meshkit_*)...'\r\n" +
                "Get-ChildItem $env:TEMP -Filter 'meshkit_*' -ErrorAction SilentlyContinue | ForEach-Object {\r\n" +
                "    if ($SelfScript -and ($_.FullName -ieq $SelfScript)) { return }\r\n" +
                "    Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue\r\n" +
                "}\r\n\r\n" +
                "# 6. 循环重试彻底删除安装目录（不留任何空目录或锁文件）\r\n" +
                "Write-Host '[6/6] 正在彻底删除安装目录...'\r\n" +
                "$removed = $false\r\n" +
                "for ($i = 0; $i -lt 12; $i++) {\r\n" +
                "    if (-not (Test-Path -LiteralPath $InstallDir)) { $removed = $true; break }\r\n" +
                "    Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue\r\n" +
                "    if (-not (Test-Path -LiteralPath $InstallDir)) { $removed = $true; break }\r\n" +
                "    Start-Process cmd.exe -ArgumentList ('/c rmdir /s /q \"' + $InstallDir + '\"') -Wait -WindowStyle Hidden -ErrorAction SilentlyContinue\r\n" +
                "    if (-not (Test-Path -LiteralPath $InstallDir)) { $removed = $true; break }\r\n" +
                "    Start-Sleep -Milliseconds 500\r\n" +
                "}\r\n\r\n" +
                "if ($removed) {\r\n" +
                "    Write-Host 'MeshKit AI 已彻底卸载完成（零文件与目录残留）！'\r\n" +
                "    if (-not $Silent) {\r\n" +
                "        Add-Type -AssemblyName System.Windows.Forms\r\n" +
                "        [System.Windows.Forms.MessageBox]::Show('MeshKit AI 已彻底卸载完成（安装目录、快捷方式、插件配置与缓存均已清理干净）。', 'MeshKit AI 卸载完成', 'OK', 'Information') | Out-Null\r\n" +
                "    }\r\n" +
                "} else {\r\n" +
                "    Write-Host '部分文件可能正被打开的窗口占用，请关闭浏览器/ANSYS 后手动删除剩余文件夹。'\r\n" +
                "    if (-not $Silent) {\r\n" +
                "        Add-Type -AssemblyName System.Windows.Forms\r\n" +
                "        [System.Windows.Forms.MessageBox]::Show(\"大部分组件已卸载，但目录仍被某个打开的程序占用：`n$InstallDir`n请关闭占用程序后删除该文件夹。\", 'MeshKit AI 卸载提示', 'OK', 'Warning') | Out-Null\r\n" +
                "    }\r\n" +
                "}\r\n" +
                "if ($SelfScript -and (Test-Path -LiteralPath $SelfScript)) {\r\n" +
                "    Start-Process cmd.exe -ArgumentList ('/c timeout /t 1 /nobreak >nul & del /f /q \"' + $SelfScript + '\"') -WindowStyle Hidden\r\n" +
                "}\r\n";
            File.WriteAllText(ps1Path, uninstallPs1, new UTF8Encoding(true));

            string uninstallBat =
                "@echo off\r\n" +
                "chcp 65001 >nul\r\n" +
                "setlocal\r\n" +
                "set \"TARGET=%~dp0\"\r\n" +
                "if \"%TARGET:~-1%\"==\"\\\" set \"TARGET=%TARGET:~0,-1%\"\r\n" +
                "set \"WORKER=%TEMP%\\meshkit_uninst_%RANDOM%_%RANDOM%.ps1\"\r\n" +
                "copy /y \"%TARGET%\\uninstall_meshkit.ps1\" \"%WORKER%\" >nul 2>&1\r\n" +
                "cd /d \"%TEMP%\"\r\n" +
                "set \"EXTRA=\"\r\n" +
                ":argloop\r\n" +
                "if \"%~1\"==\"\" goto runit\r\n" +
                "if /i \"%~1\"==\"/S\" set \"EXTRA=%EXTRA% -Silent\"\r\n" +
                "if /i \"%~1\"==\"--silent\" set \"EXTRA=%EXTRA% -Silent\"\r\n" +
                "if /i \"%~1\"==\"/KEEP_PLUGINS\" set \"EXTRA=%EXTRA% -KeepPlugins\"\r\n" +
                "shift\r\n" +
                "goto argloop\r\n" +
                ":runit\r\n" +
                "start \"MeshKit AI 卸载\" powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%WORKER%\" -InstallDir \"%TARGET%\" -SelfScript \"%WORKER%\" %EXTRA%\r\n" +
                "exit /b 0\r\n";
            File.WriteAllText(Path.Combine(installDir, "卸载_MeshKit_AI.bat"), uninstallBat, new UTF8Encoding(false));
        }

        private static void RegisterUninstallEntry(string installDir, string icoPath)
        {
            try
            {
                string uninstBat = Path.Combine(installDir, "卸载_MeshKit_AI.bat");
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\MeshKitAI"))
                {
                    if (key == null) return;
                    key.SetValue("DisplayName", "MeshKit AI");
                    key.SetValue("DisplayVersion", "2026.12");
                    key.SetValue("Publisher", "MeshKit AI");
                    key.SetValue("InstallLocation", installDir);
                    key.SetValue("DisplayIcon", icoPath);
                    key.SetValue("UninstallString", "\"" + uninstBat + "\"");
                    key.SetValue("QuietUninstallString", "\"" + uninstBat + "\" /S");
                    key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                    key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                }
            }
            catch { }
        }

        private static void CreateShortcut(string lnkPath, string target, string args, string workDir, string iconLoc, string desc)
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            dynamic shell = Activator.CreateInstance(shellType);
            dynamic sc = shell.CreateShortcut(lnkPath);
            sc.TargetPath = target;
            sc.Arguments = args;
            sc.WorkingDirectory = workDir;
            if (!string.IsNullOrEmpty(iconLoc)) sc.IconLocation = iconLoc;
            sc.Description = desc;
            sc.Save();
        }
    }

    public class SetupForm : Form
    {
        private TextBox txtDir;
        private Button btnBrowse, btnInstall, btnClose;
        private CheckBox chkDesktop, chkStartMenu, chkAutoAnsys, chkAutoAi, chkLaunch;
        private ProgressBar bar;
        private Label lblStatus;
        private bool installed = false;

        public SetupForm()
        {
            Text = "MeshKit AI 安装向导";
            ClientSize = new Size(560, 452);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Color.FromArgb(245, 246, 249);
            Font = new Font("Microsoft YaHei UI", 9.5f);
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

            // Header Banner
            var pnlHead = new Panel
            {
                Dock = DockStyle.Top,
                Height = 86,
                BackColor = Color.White,
                Padding = new Padding(22, 16, 22, 14)
            };
            pnlHead.Paint += (s, e) =>
            {
                using (var pen = new Pen(Color.FromArgb(228, 232, 240)))
                    e.Graphics.DrawLine(pen, 0, pnlHead.Height - 1, pnlHead.Width, pnlHead.Height - 1);
            };
            var lblTitle = new Label
            {
                Text = "MeshKit AI",
                Font = new Font("Microsoft YaHei UI", 16f, FontStyle.Bold),
                ForeColor = Color.FromArgb(15, 23, 42),
                Location = new Point(24, 15),
                AutoSize = true
            };
            var lblSub = new Label
            {
                Text = "ANSYS 仿真自动化工作台（体检 · 分组 · 接触 · 网格 · 求解排错 · Fluent · 截图报告）",
                Font = new Font("Microsoft YaHei UI", 8.5f),
                ForeColor = Color.FromArgb(100, 116, 139),
                Location = new Point(25, 50),
                AutoSize = true
            };
            pnlHead.Controls.Add(lblTitle);
            pnlHead.Controls.Add(lblSub);
            Controls.Add(pnlHead);

            // Card container
            var pnlBody = new Panel
            {
                Location = new Point(22, 102),
                Size = new Size(516, 264),
                BackColor = Color.White
            };
            pnlBody.Paint += (s, e) =>
            {
                using (var pen = new Pen(Color.FromArgb(225, 230, 238)))
                    e.Graphics.DrawRectangle(pen, 0, 0, pnlBody.Width - 1, pnlBody.Height - 1);
            };

            var lblTip = new Label
            {
                Text = "内置便携 Python、零件归类规则与全部模型经验记忆，免配环境一键安装即用。",
                ForeColor = Color.FromArgb(0, 102, 214),
                BackColor = Color.FromArgb(239, 246, 255),
                Location = new Point(16, 14),
                Size = new Size(484, 28),
                TextAlign = ContentAlignment.MiddleLeft,
                Padding = new Padding(8, 0, 0, 0)
            };
            var lblDir = new Label
            {
                Text = "安装位置：",
                Location = new Point(16, 54),
                AutoSize = true,
                ForeColor = Color.FromArgb(51, 65, 85)
            };
            txtDir = new TextBox
            {
                Text = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MeshKit AI"),
                Location = new Point(16, 78),
                Size = new Size(404, 26),
                BorderStyle = BorderStyle.FixedSingle
            };
            btnBrowse = new Button
            {
                Text = "浏览…",
                Location = new Point(428, 76),
                Size = new Size(72, 28),
                FlatStyle = FlatStyle.Flat,
                BackColor = Color.FromArgb(244, 246, 250)
            };
            btnBrowse.FlatAppearance.BorderColor = Color.FromArgb(203, 213, 225);
            btnBrowse.Click += (s, e) =>
            {
                using (var dlg = new FolderBrowserDialog())
                {
                    dlg.Description = "选择 MeshKit AI 安装文件夹";
                    dlg.SelectedPath = txtDir.Text;
                    if (dlg.ShowDialog() == DialogResult.OK)
                    {
                        string p = dlg.SelectedPath;
                        if (!p.EndsWith("MeshKit AI", StringComparison.OrdinalIgnoreCase))
                            p = Path.Combine(p, "MeshKit AI");
                        txtDir.Text = p;
                    }
                }
            };

            chkDesktop = new CheckBox { Text = "创建桌面快捷方式（MeshKit AI）", Checked = true, Location = new Point(18, 118), AutoSize = true };
            chkStartMenu = new CheckBox { Text = "创建开始菜单快捷方式", Checked = true, Location = new Point(260, 118), AutoSize = true };
            chkAutoAnsys = new CheckBox { Text = "自动安装 ANSYS 三端插件（SpaceClaim · Mechanical · Fluent 自动连接）", Checked = true, Location = new Point(18, 146), AutoSize = true };
            chkAutoAi = new CheckBox { Text = "自动配置本机 AI 直连（Antigravity · DeepSeek Harness 插件 · Codex）", Checked = true, Location = new Point(18, 174), AutoSize = true };
            chkLaunch = new CheckBox { Text = "安装完成后立即启动 MeshKit AI", Checked = true, Location = new Point(18, 202), AutoSize = true };

            bar = new ProgressBar { Location = new Point(16, 232), Size = new Size(484, 16), Style = ProgressBarStyle.Continuous };

            pnlBody.Controls.AddRange(new Control[] { lblTip, lblDir, txtDir, btnBrowse, chkDesktop, chkStartMenu, chkAutoAnsys, chkAutoAi, chkLaunch, bar });
            Controls.Add(pnlBody);

            lblStatus = new Label
            {
                Text = "准备就绪，点击「一键安装」开始。",
                Location = new Point(24, 376),
                Size = new Size(322, 58),
                ForeColor = Color.FromArgb(71, 85, 105),
                TextAlign = ContentAlignment.MiddleLeft
            };

            btnInstall = new Button
            {
                Text = "一键安装",
                Location = new Point(358, 386),
                Size = new Size(104, 34),
                FlatStyle = FlatStyle.Flat,
                BackColor = Color.FromArgb(0, 122, 255),
                ForeColor = Color.White,
                Font = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Bold),
                Cursor = Cursors.Hand
            };
            btnInstall.FlatAppearance.BorderSize = 0;
            btnInstall.Click += OnInstallClick;

            btnClose = new Button
            {
                Text = "取消",
                Location = new Point(470, 386),
                Size = new Size(68, 34),
                FlatStyle = FlatStyle.Flat,
                BackColor = Color.White,
                ForeColor = Color.FromArgb(51, 65, 85)
            };
            btnClose.FlatAppearance.BorderColor = Color.FromArgb(203, 213, 225);
            btnClose.Click += (s, e) => Close();

            Controls.AddRange(new Control[] { lblStatus, btnInstall, btnClose });
        }

        private async void OnInstallClick(object sender, EventArgs e)
        {
            if (installed)
            {
                Close();
                return;
            }
            string target = txtDir.Text.Trim();
            if (string.IsNullOrEmpty(target))
            {
                MessageBox.Show("请选择有效的安装目录。", "MeshKit AI", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            btnInstall.Enabled = false;
            btnBrowse.Enabled = false;
            txtDir.Enabled = false;
            chkDesktop.Enabled = false;
            chkStartMenu.Enabled = false;
            chkAutoAnsys.Enabled = false;
            chkAutoAi.Enabled = false;
            bool mkDesk = chkDesktop.Checked;
            bool mkSm = chkStartMenu.Checked;
            bool mkAnsys = chkAutoAnsys.Checked;
            bool mkAi = chkAutoAi.Checked;

            try
            {
                string setupSummary = "";
                await Task.Run(() =>
                {
                    setupSummary = InstallerEngine.Install(target, mkDesk, mkSm, mkAnsys, mkAi, (pct, msg) =>
                    {
                        BeginInvoke((Action)(() =>
                        {
                            bar.Value = Math.Max(0, Math.Min(100, pct));
                            lblStatus.Text = msg;
                        }));
                    });
                });
                installed = true;
                lblStatus.ForeColor = Color.FromArgb(5, 150, 105);
                lblStatus.Text = string.IsNullOrEmpty(setupSummary) ? "安装成功！快捷方式已创建。" : ("安装成功！\r\n" + setupSummary);
                btnInstall.Text = "完成";
                btnInstall.Enabled = true;
                btnClose.Visible = false;

                if (chkLaunch.Checked)
                {
                    string launcher = Path.Combine(target, "MeshKit_Launcher.exe");
                    if (File.Exists(launcher))
                    {
                        Process.Start(new ProcessStartInfo(launcher)
                        {
                            WorkingDirectory = target,
                            UseShellExecute = true
                        });
                    }
                }
            }
            catch (Exception ex)
            {
                lblStatus.ForeColor = Color.FromArgb(220, 38, 38);
                lblStatus.Text = "安装失败：" + ex.Message;
                MessageBox.Show("安装过程发生错误：\n" + ex.Message, "MeshKit AI 安装失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                btnInstall.Enabled = true;
                btnBrowse.Enabled = true;
                txtDir.Enabled = true;
                chkDesktop.Enabled = true;
                chkStartMenu.Enabled = true;
                chkAutoAnsys.Enabled = true;
                chkAutoAi.Enabled = true;
            }
        }
    }
}
