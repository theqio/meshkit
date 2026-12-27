# -*- coding: utf-8 -*-
# build_installer.ps1 — 一键构建单文件 Windows 安装包 dist\MeshKit_AI_Setup.exe
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
# 自动探测便携 Python（优先级：项目内置 python\ -> 当前用户 DSH 缓存 -> 系统 python.exe 所在目录）
$PyCandidates = @(
    (Join-Path $Root 'python'),
    (Join-Path $env:USERPROFILE '.dsh\cache\dsh-vision-toolkit\python-bootstrap\3.13.15-win32-x64')
)
$PySrc = $null
foreach ($pc in $PyCandidates) {
    if ($pc -and (Test-Path (Join-Path $pc 'python.exe'))) { $PySrc = $pc; break }
}
if (-not $PySrc) {
    $dshPy = Get-ChildItem (Join-Path $env:USERPROFILE '.dsh\cache\dsh-vision-toolkit\python-bootstrap') -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1
    if ($dshPy -and (Test-Path (Join-Path $dshPy.FullName 'python.exe'))) { $PySrc = $dshPy.FullName }
}
if (-not $PySrc) {
    $cmdPy = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmdPy) { $PySrc = Split-Path -Parent $cmdPy.Source }
}
$Csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$DistDir = Join-Path $Root 'dist'
$StageDir = Join-Path $env:TEMP ('meshkit_build_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$ZipPath = Join-Path $StageDir 'meshkit_payload.zip'
$OutExe = Join-Path $DistDir 'MeshKit_AI_Setup.exe'

if (-not (Test-Path $Csc)) { throw "未找到 .NET 编译器: $Csc" }
if (-not (Test-Path $PySrc)) { throw "未找到便携 Python 目录: $PySrc" }

Write-Host "[1/5] 准备临时打包目录: $StageDir"
$PkgRoot = Join-Path $StageDir 'pkg'
New-Item -ItemType Directory -Path (Join-Path $PkgRoot 'app\static') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $PkgRoot 'app\ipc') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $PkgRoot 'reports') -Force | Out-Null

# 1. 复制 app/ 核心文件（剔除个人覆盖/备份/测试探测/个人密钥）
Write-Host "[2/5] 复制 MeshKit AI 应用文件（自动剔除个人缓存与密钥）…"
$ExcludeApp = @(
    '*.bak*', 'debug_ovr.txt', '_probe_write.txt', 'group_overrides__*.json',
    'group_undo.json', 'config.json', '_enable_act.py', 'build_wbex.py',
    'check_ui.py', 'hot_reload_bridge.py', '_refactor_cols*.py',
    'test_*.py', 'eval_recognition.py', 'compare_grouping.py'
)
Get-ChildItem (Join-Path $Root 'app') -File | ForEach-Object {
    $skip = $false
    foreach ($pat in $ExcludeApp) {
        if ($_.Name -like $pat) { $skip = $true; break }
    }
    if (-not $skip) {
        Copy-Item $_.FullName (Join-Path $PkgRoot "app\$($_.Name)") -Force
    }
}

# 生成干净无密钥的默认 config.json
$CleanCfg = @'
{
  "mode": "container",
  "llm": {
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
    "api_key": ""
  }
}
'@
[System.IO.File]::WriteAllText((Join-Path $PkgRoot 'app\config.json'), $CleanCfg, (New-Object System.Text.UTF8Encoding($false)))

# 复制 app/static/（剔除旧备份）
Get-ChildItem (Join-Path $Root 'app\static') -File | Where-Object { $_.Name -notlike '*.backup*' } | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $PkgRoot "app\static\$($_.Name)") -Force
}

# 1.2 显式校验并备份全部预置模型经验/零件归类/材料/工艺/报告记忆库（确保新机开箱即按规则分类，升级时自动无损合并）
$KnowledgeFiles = @(
    'part_rules.json',
    'geo_model.json',
    'model_memory.json',
    'presets_kb.json',
    'experience.json',
    'scdm_memory.json',
    'model_config__default.json',
    'model_config__tank__default.json',
    'material_library.json',
    'fluent_tank_config.json',
    'report_schemes.json'
)
$SeedDir = Join-Path $PkgRoot 'app\knowledge_seed'
New-Item -ItemType Directory -Path $SeedDir -Force | Out-Null
$PackedKB = @()
foreach ($kf in $KnowledgeFiles) {
    $srcKf = Join-Path $Root "app\$kf"
    if (Test-Path $srcKf) {
        Copy-Item $srcKf (Join-Path $PkgRoot "app\$kf") -Force
        Copy-Item $srcKf (Join-Path $SeedDir $kf) -Force
        $PackedKB += $kf
    }
}
$RootMeshReq = Join-Path $Root 'mesh_requirements.json'
if (Test-Path $RootMeshReq) {
    Copy-Item $RootMeshReq (Join-Path $PkgRoot 'mesh_requirements.json') -Force
    $PackedKB += 'mesh_requirements.json'
}
# 同步打包 docs/ 工程规范文档（含太电 10 尺双层包钢储罐规范、报告与截图规范等）
$DocsSrc = Join-Path $Root 'docs'
if (Test-Path $DocsSrc) {
    $DocsDst = Join-Path $PkgRoot 'docs'
    New-Item -ItemType Directory -Path $DocsDst -Force | Out-Null
    Get-ChildItem $DocsSrc -File -Filter '*.md' | ForEach-Object {
        Copy-Item $_.FullName (Join-Path $DocsDst $_.Name) -Force
    }
}
Write-Host ("      已内置经验与归类库 ({0} 份) + docs 规范文档: {1}" -f $PackedKB.Count, ($PackedKB -join ', '))

# 复制 app/scdm_addin/、app/mech_addin/、app/dsh_plugin/ 与 app/agy_plugin/（供新机自动注册 ANSYS 插件与双端 AI 标准插件）
foreach ($sub in @('scdm_addin', 'mech_addin', 'dsh_plugin', 'agy_plugin')) {
    $srcSub = Join-Path $Root "app\$sub"
    if (Test-Path $srcSub) {
        $dstSub = Join-Path $PkgRoot "app\$sub"
        Copy-Item $srcSub $dstSub -Recurse -Force
    }
}
# 顺带预置一份 V22 预编译的 SpaceClaim DLL 作为无编译环境目标机的兜底
$PrebuiltScdmDll = Join-Path $env:APPDATA 'SpaceClaim\AddIns\MeshKitScdmBridge\MeshKitScdmBridge.dll'
if (Test-Path $PrebuiltScdmDll) {
    Copy-Item $PrebuiltScdmDll (Join-Path $PkgRoot 'app\scdm_addin\MeshKitScdmBridge.dll') -Force
}

# 1.5 编译原生单文件启动器 MeshKit_Launcher.exe（免 VBS/PowerShell 中转，完美兼容空格/中文路径，自带错误诊断弹窗）
$LauncherCs = Join-Path $Root 'tools\launcher_src.cs'
$IcoPath = Join-Path $Root 'app\static\meshkit.ico'
$LauncherExe = Join-Path $PkgRoot 'MeshKit_Launcher.exe'
& $Csc /nologo /target:winexe /platform:x64 /optimize+ `
    "/out:$LauncherExe" `
    "/win32icon:$IcoPath" `
    /r:System.dll `
    /r:System.Windows.Forms.dll `
    "$LauncherCs"
if ($LASTEXITCODE -ne 0) { throw "MeshKit_Launcher.exe 编译失败（exit=$LASTEXITCODE）" }

# 2. 生成完全路径自适应的启动脚本（随安装位置自动定位内置 pythonw.exe）
$StartPs1 = @'
$ErrorActionPreference = 'SilentlyContinue'
$Root = $PSScriptRoot
$AppDir = Join-Path $Root 'app'
$ServerPy = Join-Path $AppDir 'server.py'
$LogDir = Join-Path $AppDir 'ipc'
$Port = 8765
$TargetUrl = "http://127.0.0.1:$Port/scdm"

function Test-MeshKitPort {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $ar = $c.BeginConnect('127.0.0.1', $Port, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(350, $false)
        if ($ok -and $c.Connected) {
            $c.EndConnect($ar); $c.Close(); return $true
        }
        $c.Close()
    } catch {}
    return $false
}

if (-not (Test-MeshKitPort)) {
    $Candidates = @(
        (Join-Path $Root 'python\pythonw.exe'),
        (Join-Path $Root 'python\python.exe')
    )
    $PyExe = $null
    foreach ($p in $Candidates) { if (Test-Path $p) { $PyExe = $p; break } }
    if (-not $PyExe) { $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue; if ($cmd) { $PyExe = $cmd.Source } }
    if (-not $PyExe) { $cmd = Get-Command python.exe -ErrorAction SilentlyContinue; if ($cmd) { $PyExe = $cmd.Source } }
    if (-not $PyExe) {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show("未找到内置 Python 运行环境，请重新安装 MeshKit AI。", "MeshKit AI")
        exit 1
    }
    if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
    $env:PYTHONUTF8 = '1'
    $env:MESHKIT_ROOT = $Root
    Start-Process -FilePath $PyExe -ArgumentList ('-u "' + $ServerPy + '"') -WorkingDirectory $AppDir -WindowStyle Hidden
    $Ready = $false
    for ($i = 0; $i -lt 50; $i++) {
        Start-Sleep -Milliseconds 250
        if (Test-MeshKitPort) { $Ready = $true; break }
    }
    if (-not $Ready) {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show("后台服务未能在端口 $Port 启动，请查看日志：`n$LogDir\server_boot.log", "MeshKit AI")
        exit 1
    }
}
Start-Process $TargetUrl
'@
[System.IO.File]::WriteAllText((Join-Path $PkgRoot 'start_meshkit.ps1'), $StartPs1, (New-Object System.Text.UTF8Encoding($true)))

$LaunchVbs = @'
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
ps = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & root & "\start_meshkit.ps1"""
sh.Run ps, 0, False
'@
[System.IO.File]::WriteAllText((Join-Path $PkgRoot 'launch_meshkit.vbs'), $LaunchVbs, (New-Object System.Text.UTF8Encoding($false)))

# 3. 复制精简后的便携版 Python 3.13（剔除 test / tkinter / tcl / include / libs / __pycache__）
Write-Host "[3/5] 嵌入精简便携版 Python 3.13 运行环境…"
$PyDst = Join-Path $PkgRoot 'python'
New-Item -ItemType Directory -Path $PyDst -Force | Out-Null
# 根目录 exe/dll
Get-ChildItem $PySrc -File | Where-Object { $_.Extension -in '.exe', '.dll', '.txt' } | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $PyDst $_.Name) -Force
}
# DLLs（跳过 tk/tcl）
$DllDst = Join-Path $PyDst 'DLLs'
New-Item -ItemType Directory -Path $DllDst -Force | Out-Null
Get-ChildItem (Join-Path $PySrc 'DLLs') -File | Where-Object {
    $_.Name -notlike 'tk*' -and $_.Name -notlike 'tcl*' -and $_.Name -notlike '_tkinter*'
} | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $DllDst $_.Name) -Force
}
# Lib（跳过大体积无关包）
$SkipLibDirs = @('test', 'tests', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'venv', 'pydoc_data', '__pycache__')
$LibSrc = Join-Path $PySrc 'Lib'
$LibDst = Join-Path $PyDst 'Lib'
New-Item -ItemType Directory -Path $LibDst -Force | Out-Null
Get-ChildItem $LibSrc -Force | ForEach-Object {
    if ($_.PSIsContainer) {
        if ($SkipLibDirs -contains $_.Name) { return }
        $dstSub = Join-Path $LibDst $_.Name
        Copy-Item $_.FullName $dstSub -Recurse -Force
    } else {
        Copy-Item $_.FullName (Join-Path $LibDst $_.Name) -Force
    }
}
# 清理 __pycache__ 与 .pyc 缩小安装包体积
Get-ChildItem $PyDst -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 3.5 使用纯 PowerShell 从干净官方 PyPI wheel 替换可能被本机 pip 透明加密的第三方包（python-docx / lxml / typing_extensions）
$WhlDir = Join-Path $Root 'tools\vendor_wheels'
$SiteDst = Join-Path $PyDst 'Lib\site-packages'
if (Test-Path $WhlDir) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    New-Item -ItemType Directory -Path $SiteDst -Force | Out-Null
    foreach ($pat in @('docx', 'python_docx-*', 'lxml', 'lxml-*', 'typing_extensions*')) {
        Get-ChildItem -Path $SiteDst -Filter $pat -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }
    Get-ChildItem -Path $WhlDir -File -Filter '*.whl' | ForEach-Object {
        $zf = [System.IO.Compression.ZipFile]::OpenRead($_.FullName)
        try {
            foreach ($entry in $zf.Entries) {
                if ($entry.FullName.EndsWith('/')) { continue }
                $destPath = Join-Path $SiteDst ($entry.FullName.Replace('/', '\'))
                $destParent = Split-Path -Parent $destPath
                if (-not (Test-Path $destParent)) { New-Item -ItemType Directory -Path $destParent -Force | Out-Null }
                [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $destPath, $true)
            }
        } finally { $zf.Dispose() }
    }
    Write-Host "      已用干净官方 wheel 替换 site-packages（docx / lxml / typing_extensions）"
}

# 3.6 强制加密门禁：打包前扫描全部待打包文件，发现任何透明加密头立即中止构建
& (Join-Path $Root 'tools\verify_no_encrypted.ps1') -TargetDir $PkgRoot

# 4. 打包为高压缩比 zip
Write-Host "[4/5] 压缩内嵌安装包资源…"
Add-Type -AssemblyName System.IO.Compression.FileSystem
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
[System.IO.Compression.ZipFile]::CreateFromDirectory($PkgRoot, $ZipPath, [System.IO.Compression.CompressionLevel]::Optimal, $false)
$zipMB = [math]::Round((Get-Item $ZipPath).Length / 1MB, 2)
Write-Host "      payload.zip = $zipMB MB"

# 5. 编译为单文件原生 Windows GUI 安装包 MeshKit_AI_Setup.exe
Write-Host "[5/5] 编译单文件安装包: $OutExe"
New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
$CsPath = Join-Path $Root 'tools\installer_src.cs'
$IcoPath = Join-Path $Root 'app\static\meshkit.ico'

& $Csc /nologo /target:winexe /platform:x64 /optimize+ `
    "/out:$OutExe" `
    "/win32icon:$IcoPath" `
    "/resource:$ZipPath,meshkit_payload.zip" `
    /r:System.dll `
    /r:System.Core.dll `
    /r:System.Drawing.dll `
    /r:System.Windows.Forms.dll `
    /r:System.IO.Compression.dll `
    /r:System.IO.Compression.FileSystem.dll `
    /r:Microsoft.CSharp.dll `
    "$CsPath"

if ($LASTEXITCODE -ne 0) { throw "csc.exe 编译失败（exit=$LASTEXITCODE）" }

# 清理临时目录
Remove-Item $StageDir -Recurse -Force -ErrorAction SilentlyContinue

$exeItem = Get-Item $OutExe
$exeMB = [math]::Round($exeItem.Length / 1MB, 2)
$exeSha = (Get-FileHash -Path $OutExe -Algorithm SHA256).Hash.ToLowerInvariant()

# 同步生成 dist\latest.json（供 GitHub Releases 与局域网共享盘自动检查更新使用）
$VerJsonPath = Join-Path $Root 'app\version.json'
$VerObj = if (Test-Path $VerJsonPath) { Get-Content $VerJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$VerStr = if ($VerObj -and $VerObj.version) { [string]$VerObj.version } else { '2.2.0' }
$RepoStr = if ($VerObj -and $VerObj.github_repo) { [string]$VerObj.github_repo } else { 'theqio/meshkit' }
$ChgStr = if ($VerObj -and $VerObj.changelog) { [string]$VerObj.changelog } else { '' }
$LatestManifest = [ordered]@{
    version      = $VerStr
    tag          = "v$VerStr"
    build_date   = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    github_repo  = $RepoStr
    asset_name   = 'MeshKit_AI_Setup.exe'
    size_bytes   = [int64]$exeItem.Length
    sha256       = $exeSha
    download_url = "https://github.com/$RepoStr/releases/download/v$VerStr/MeshKit_AI_Setup.exe"
    html_url     = "https://github.com/$RepoStr/releases/tag/v$VerStr"
    changelog    = $ChgStr
}
$LatestPath = Join-Path $DistDir 'latest.json'
[System.IO.File]::WriteAllText($LatestPath, (($LatestManifest | ConvertTo-Json -Depth 4) + "`n"), (New-Object System.Text.UTF8Encoding($false)))
Write-Host "SUCCESS: $OutExe ($exeMB MB, sha256=$($exeSha.Substring(0,16))...)"
Write-Host "MANIFEST: $LatestPath (v$VerStr)"
