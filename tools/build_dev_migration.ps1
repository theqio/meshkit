# -*- coding: utf-8 -*-
# build_dev_migration.ps1 — 一键构建完整开发迁移包 dist\MeshKit_Dev_Migration.zip
# 包含全部源码、12 份模型经验归类库、tools 打包工具、docs 规范文档、便携 Python 3.13 与新机一键配置脚本
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$DistDir = Join-Path $Root 'dist'
$OutZip = Join-Path $DistDir 'MeshKit_Dev_Migration.zip'
$StageDir = Join-Path $env:TEMP ('meshkit_devmig_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$PkgRoot = Join-Path $StageDir 'meshkit'

# 自动探测便携 Python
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
if (-not $PySrc) { throw "未找到便携 Python 运行环境，无法打入开发迁移包" }

Write-Host "[1/4] 准备迁移临时目录: $PkgRoot"
New-Item -ItemType Directory -Path (Join-Path $PkgRoot 'app\ipc') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $PkgRoot 'reports') -Force | Out-Null

# 1. 复制根目录全部开发文件（文档、说明、启动脚本、需求 JSON、新机一键配置）
Write-Host "[2/4] 复制完整开发源码、规则记忆、docs 文档与 tools 打包工具…"
Get-ChildItem $Root -File | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $PkgRoot $_.Name) -Force
}

# 复制 docs/ 与 tools/（跳过 tools/vendor_wheels 缓存目录以免重复膨胀迁移包体积）
foreach ($dirName in @('docs', 'tools')) {
    $srcD = Join-Path $Root $dirName
    if (Test-Path $srcD) {
        Copy-Item $srcD (Join-Path $PkgRoot $dirName) -Recurse -Force
    }
}
$MigWhlCache = Join-Path $PkgRoot 'tools\vendor_wheels'
if (Test-Path $MigWhlCache) { Remove-Item $MigWhlCache -Recurse -Force -ErrorAction SilentlyContinue }

# 复制 app/ 全部源码与数据（剔除运行时 ipc/、__pycache__/、备份与个人密钥 config.json）
$AppDst = Join-Path $PkgRoot 'app'
$ExcludeAppFiles = @('*.bak*', 'debug_ovr.txt', '_probe_write.txt', 'group_undo.json', 'config.json')
Get-ChildItem (Join-Path $Root 'app') -File | ForEach-Object {
    $skip = $false
    foreach ($pat in $ExcludeAppFiles) {
        if ($_.Name -like $pat) { $skip = $true; break }
    }
    if (-not $skip) {
        Copy-Item $_.FullName (Join-Path $AppDst $_.Name) -Force
    }
}
# 复制 app 子目录（static / scdm_addin / mech_addin / dsh_plugin / agy_plugin，跳过 ipc 和 __pycache__）
foreach ($sub in @('static', 'scdm_addin', 'mech_addin', 'dsh_plugin', 'agy_plugin')) {
    $srcSub = Join-Path $Root "app\$sub"
    if (Test-Path $srcSub) {
        $dstSub = Join-Path $AppDst $sub
        Copy-Item $srcSub $dstSub -Recurse -Force
        Get-ChildItem $dstSub -Recurse -File -Filter '*.backup*' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
    }
}
# 预置预编译的 SpaceClaim V22 DLL 兜底
$PrebuiltScdmDll = Join-Path $env:APPDATA 'SpaceClaim\AddIns\MeshKitScdmBridge\MeshKitScdmBridge.dll'
if (Test-Path $PrebuiltScdmDll) {
    Copy-Item $PrebuiltScdmDll (Join-Path $AppDst 'scdm_addin\MeshKitScdmBridge.dll') -Force
}
# 生成干净脱敏 config.json（不含个人 API Key）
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
[System.IO.File]::WriteAllText((Join-Path $AppDst 'config.json'), $CleanCfg, (New-Object System.Text.UTF8Encoding($false)))

# 2. 嵌入精简便携版 Python 3.13（含 python-docx / lxml，确保新电脑解压即用、可直接继续开发与重新打包）
Write-Host "[3/4] 嵌入便携版 Python 3.13 运行环境（含 python-docx / lxml）…"
$PyDst = Join-Path $PkgRoot 'python'
New-Item -ItemType Directory -Path $PyDst -Force | Out-Null
Get-ChildItem $PySrc -File | Where-Object { $_.Extension -in '.exe', '.dll', '.txt' } | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $PyDst $_.Name) -Force
}
$DllDst = Join-Path $PyDst 'DLLs'
New-Item -ItemType Directory -Path $DllDst -Force | Out-Null
Get-ChildItem (Join-Path $PySrc 'DLLs') -File | Where-Object {
    $_.Name -notlike 'tk*' -and $_.Name -notlike 'tcl*' -and $_.Name -notlike '_tkinter*'
} | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $DllDst $_.Name) -Force
}
$SkipLibDirs = @('test', 'tests', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'venv', 'pydoc_data', '__pycache__')
$LibSrc = Join-Path $PySrc 'Lib'
$LibDst = Join-Path $PyDst 'Lib'
New-Item -ItemType Directory -Path $LibDst -Force | Out-Null
Get-ChildItem $LibSrc -Force | ForEach-Object {
    if ($_.PSIsContainer) {
        if ($SkipLibDirs -contains $_.Name) { return }
        Copy-Item $_.FullName (Join-Path $LibDst $_.Name) -Recurse -Force
    } else {
        Copy-Item $_.FullName (Join-Path $LibDst $_.Name) -Force
    }
}
Get-ChildItem $PkgRoot -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 2.5 使用纯 PowerShell 从干净官方 PyPI wheel 替换可能被本机 pip 透明加密的第三方包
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

# 2.6 强制加密门禁：打包前扫描全部待打包文件，发现任何透明加密头立即中止构建
& (Join-Path $Root 'tools\verify_no_encrypted.ps1') -TargetDir $PkgRoot

# 3. 打包为单个 zip（根目录下直接含 meshkit/ 文件夹，解压整齐不散落）
Write-Host "[4/4] 压缩生成 $OutZip …"
New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
if (Test-Path $OutZip) { Remove-Item $OutZip -Force }
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($StageDir, $OutZip, [System.IO.Compression.CompressionLevel]::Optimal, $false)

Remove-Item $StageDir -Recurse -Force -ErrorAction SilentlyContinue
$zipMB = [math]::Round((Get-Item $OutZip).Length / 1MB, 2)
Write-Host "SUCCESS: $OutZip ($zipMB MB)"
