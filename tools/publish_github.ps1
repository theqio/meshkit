# -*- coding: utf-8 -*-
# publish_github.ps1 — 纯 PowerShell 零加密 GitHub 覆盖发布脚本（免 git.exe）
# 功能：
#   1. 先通过 tools\verify_no_encrypted.ps1 硬门禁扫描，确保 0 个加密文件、0 个个人密钥/缓存
#   2. 通过 GitHub 官方 HTTPS Git Data API 原子覆盖更新 https://github.com/theqio/meshkit (main 分支)，
#      自动清理 2026-11 旧版残留文件，仅保留当前最新干净源码与文档
#   3. 可选上传 dist\MeshKit_AI_Setup.exe 与 dist\latest.json 为对应版本的 GitHub Release，
#      让所有已安装 MeshKit 的同事自动弹出「发现新版本 · 一键升级」
#
# 用法示例：
#   $env:GITHUB_TOKEN = 'ghp_xxx'
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\publish_github.ps1
#   （只预演检查不上传：加 -DryRun；跳过 Release 附件上传：加 -SkipRelease）

param(
    [string]$Repo = 'theqio/meshkit',
    [string]$Branch = 'main',
    [string]$Token = '',
    [string]$CommitMessage = '',
    [switch]$SkipRelease,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root = Split-Path -Parent $PSScriptRoot
$VerPath = Join-Path $Root 'app\version.json'
$VerObj = if (Test-Path $VerPath) { Get-Content $VerPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$Version = if ($VerObj -and $VerObj.version) { [string]$VerObj.version } else { '2.2.0' }
$Tag = "v$Version"
$Changelog = if ($VerObj -and $VerObj.changelog) { [string]$VerObj.changelog } else { "MeshKit AI $Tag" }

if (-not $CommitMessage) {
    $CommitMessage = "Release ${Tag}: full MeshKit AI update (3D MCP App, 40 AI tools, dual plugins, auto-updater)"
}

# 1. 在临时目录整理一份干净的待发布源码树（完全不碰源目录，剔除个人密钥/缓存/旧备份/报告/大二进制）
$StageDir = Join-Path $env:TEMP ('meshkit_gh_stage_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$StageDir = (New-Item -ItemType Directory -Force -Path $StageDir).FullName.TrimEnd('\', '/')

try {
    Write-Host "[1/5] 整理干净源码树: $StageDir"
    # 根目录文件（仅保留必要脚本/文档/规则）
    $KeepRootFiles = @(
        'README.md', 'mesh_requirements.json', '新机开发环境一键配置.bat'
    )
    foreach ($rf in $KeepRootFiles) {
        $sp = Join-Path $Root $rf
        if (Test-Path $sp) { Copy-Item $sp (Join-Path $StageDir $rf) -Force }
    }

    # 生成标准 .gitignore
    $GitIgnore = @'
__pycache__/
*.pyc
*.bak*
app/ipc/
app/config.json
reports/
dist/
python/
tools/vendor_wheels/
.env
'@
    [System.IO.File]::WriteAllText((Join-Path $StageDir '.gitignore'), $GitIgnore, (New-Object System.Text.UTF8Encoding($false)))

    # 复制 docs/ 与 tools/（剔除 tools/vendor_wheels）
    foreach ($d in @('docs', 'tools')) {
        $sd = Join-Path $Root $d
        if (Test-Path $sd) {
            Copy-Item $sd (Join-Path $StageDir $d) -Recurse -Force
        }
    }
    $vw = Join-Path $StageDir 'tools\vendor_wheels'
    if (Test-Path $vw) { Remove-Item $vw -Recurse -Force -ErrorAction SilentlyContinue }

    # 复制 app/ 源码与规则记忆库（剔除个人密钥 config.json、ipc/、备份、测试探测脚本）
    $AppDst = Join-Path $StageDir 'app'
    New-Item -ItemType Directory -Force -Path $AppDst | Out-Null
    $ExcludeApp = @(
        '*.bak*', 'debug_ovr.txt', '_probe_write.txt', 'group_overrides__*.json',
        'group_undo.json', 'config.json', '_enable_act.py', 'build_wbex.py',
        'check_ui.py', 'hot_reload_bridge.py', '_refactor_cols*.py',
        'test_*.py', 'eval_recognition.py', 'compare_grouping.py'
    )
    Get-ChildItem (Join-Path $Root 'app') -File | ForEach-Object {
        $skip = $false
        foreach ($pat in $ExcludeApp) { if ($_.Name -like $pat) { $skip = $true; break } }
        if (-not $skip) { Copy-Item $_.FullName (Join-Path $AppDst $_.Name) -Force }
    }
    # 写入脱敏默认 config.json（不含任何个人 API Key）
    $CleanCfg = @'
{
  "mode": "container",
  "llm": {
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
    "api_key": ""
  },
  "updater": {
    "github_repo": "theqio/meshkit",
    "custom_url": ""
  }
}
'@
    [System.IO.File]::WriteAllText((Join-Path $AppDst 'config.json'), $CleanCfg, (New-Object System.Text.UTF8Encoding($false)))

    foreach ($sub in @('static', 'scdm_addin', 'mech_addin', 'dsh_plugin', 'agy_plugin')) {
        $srcSub = Join-Path $Root "app\$sub"
        if (Test-Path $srcSub) {
            $dstSub = Join-Path $AppDst $sub
            Copy-Item $srcSub $dstSub -Recurse -Force
            Get-ChildItem $dstSub -Recurse -File -Filter '*.backup*' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
        }
    }
    Get-ChildItem $StageDir -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    # 2. 强制加密门禁：绝不允许任何透明加密文件上传到 GitHub！
    Write-Host "[2/5] 执行零加密安全门禁检查…"
    & (Join-Path $Root 'tools\verify_no_encrypted.ps1') -TargetDir $StageDir

    $Files = @(Get-ChildItem $StageDir -Recurse -File | Sort-Object FullName)
    $TotalBytes = ($Files | Measure-Object -Property Length -Sum).Sum
    Write-Host ("      待发布干净源码文件：{0} 个（共 {1} MB）" -f $Files.Count, [math]::Round($TotalBytes / 1MB, 2))

    if ($DryRun) {
        Write-Host "[DryRun] 预演校验全部通过（未实际推送 GitHub）。示例文件："
        $Files | Select-Object -First 15 | ForEach-Object { Write-Host ("  " + $_.FullName.Substring($StageDir.Length).TrimStart('\', '/').Replace('\', '/')) }
        return
    }

    # 3. 获取 GitHub Token（顺序：参数 -> $env:GITHUB_TOKEN -> 本机 DPAPI 加密凭据 -> 交互输入并自动加密保存）
    $DpapiDir = Join-Path $env:LOCALAPPDATA 'MeshKit_AI'
    $DpapiFile = Join-Path $DpapiDir 'github_pat.dpapi'
    if (-not $Token) { $Token = $env:GITHUB_TOKEN }
    if (-not $Token -and (Test-Path $DpapiFile)) {
        try {
            $encTxt = (Get-Content -Path $DpapiFile -Raw -Encoding UTF8).Trim()
            if ($encTxt) {
                $secLoaded = ConvertTo-SecureString $encTxt
                $bstrL = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secLoaded)
                try { $Token = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstrL) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstrL) }
            }
        } catch {
            Write-Host "WARN: 读取本机加密 GitHub 凭据失败，将改为手动输入。" -ForegroundColor Yellow
        }
    }
    if (-not $Token) {
        $sec = Read-Host "请输入 GitHub Personal Access Token (需要 $Repo 的 Contents 读写权限，输入后将自动本机 DPAPI 加密保存)" -AsSecureString
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        try { $Token = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        if ($Token) {
            try {
                New-Item -ItemType Directory -Force -Path $DpapiDir | Out-Null
                ($sec | ConvertFrom-SecureString) | Set-Content -Path $DpapiFile -Encoding UTF8
                Write-Host "      已使用 Windows DPAPI 加密保存至本机用户目录（不含明文、不进仓库）。"
            } catch {}
        }
    }
    if (-not $Token) { throw "未提供 GitHub Token，已取消发布。" }

    $ApiBase = "https://api.github.com/repos/$Repo"
    $Headers = @{
        'Authorization'        = "Bearer $Token"
        'Accept'               = 'application/vnd.github+json'
        'User-Agent'           = 'MeshKit-AI-Publisher/2.2'
        'X-GitHub-Api-Version' = '2022-11-28'
    }

    # 读取当前分支 HEAD commit 与已有树（相同 SHA-1 的 blob 直接复用，大幅提速）
    Write-Host "[3/5] 连接 GitHub ($Repo · $Branch) 并比对文件哈希…"
    $refObj = Invoke-RestMethod -Uri "$ApiBase/git/ref/heads/$Branch" -Headers $Headers -Method Get
    $parentSha = $refObj.object.sha
    $parentCommit = Invoke-RestMethod -Uri "$ApiBase/git/commits/$parentSha" -Headers $Headers -Method Get
    $existingMap = @{}
    try {
        $oldTree = Invoke-RestMethod -Uri "$ApiBase/git/trees/$($parentCommit.tree.sha)?recursive=1" -Headers $Headers -Method Get
        foreach ($item in @($oldTree.tree)) {
            if ($item.type -eq 'blob') { $existingMap[$item.path] = $item.sha }
        }
    } catch {}

    $sha1 = [System.Security.Cryptography.SHA1]::Create()
    $treeEntries = New-Object System.Collections.ArrayList
    $uploaded = 0; $reused = 0
    $idx = 0

    Write-Host "[4/5] 同步文件对象到 GitHub（复用未变动文件，自动清理旧版残留）…"
    foreach ($f in $Files) {
        $idx++
        $rel = $f.FullName.Substring($StageDir.Length).TrimStart('\', '/').Replace('\', '/')
        $bytes = [System.IO.File]::ReadAllBytes($f.FullName)
        # 计算标准 git blob SHA-1 = sha1("blob <len>\0" + bytes)
        $hdrBytes = [System.Text.Encoding]::ASCII.GetBytes("blob $($bytes.Length)`0")
        $combo = New-Object byte[] ($hdrBytes.Length + $bytes.Length)
        [Buffer]::BlockCopy($hdrBytes, 0, $combo, 0, $hdrBytes.Length)
        [Buffer]::BlockCopy($bytes, 0, $combo, $hdrBytes.Length, $bytes.Length)
        $localSha = ([BitConverter]::ToString($sha1.ComputeHash($combo))).Replace('-', '').ToLowerInvariant()

        if ($existingMap.ContainsKey($rel) -and $existingMap[$rel] -eq $localSha) {
            $blobSha = $localSha
            $reused++
        } else {
            $blobBody = @{
                content  = [Convert]::ToBase64String($bytes)
                encoding = 'base64'
            } | ConvertTo-Json -Compress
            $blobResp = Invoke-RestMethod -Uri "$ApiBase/git/blobs" -Headers $Headers -Method Post -ContentType 'application/json' -Body $blobBody
            $blobSha = $blobResp.sha
            $uploaded++
            if (($uploaded % 15) -eq 0) { Write-Host "      已上传 $uploaded 个变动文件（进度 $idx / $($Files.Count)）…" }
        }

        [void]$treeEntries.Add([pscustomobject]@{
            path = $rel
            mode = '100644'
            type = 'blob'
            sha  = $blobSha
        })
    }
    Write-Host "      Blob 同步完成：上传 $uploaded 个，复用 $reused 个。"

    # 创建全新完整树（不传 base_tree -> 自动清理 2026-11 旧版残留文件，实现干净覆盖！）
    $treeBody = ([pscustomobject]@{ tree = $treeEntries.ToArray() }) | ConvertTo-Json -Depth 4 -Compress
    $newTree = Invoke-RestMethod -Uri "$ApiBase/git/trees" -Headers $Headers -Method Post -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($treeBody))

    $commitBody = @{
        message = $CommitMessage
        tree    = $newTree.sha
        parents = @($parentSha)
    } | ConvertTo-Json -Depth 4 -Compress
    $newCommit = Invoke-RestMethod -Uri "$ApiBase/git/commits" -Headers $Headers -Method Post -ContentType 'application/json' -Body ([System.Text.Encoding]::UTF8.GetBytes($commitBody))

    $refPatch = @{ sha = $newCommit.sha; force = $false } | ConvertTo-Json -Compress
    $null = Invoke-RestMethod -Uri "$ApiBase/git/refs/heads/$Branch" -Headers $Headers -Method Patch -ContentType 'application/json' -Body $refPatch
    Write-Host "SUCCESS_SOURCE: https://github.com/$Repo/commit/$($newCommit.sha)"

    # 5. 发布 GitHub Release（上传 MeshKit_AI_Setup.exe + latest.json 供全员自动检查更新）
    if (-not $SkipRelease) {
        $exePath = Join-Path $Root 'dist\MeshKit_AI_Setup.exe'
        $latestPath = Join-Path $Root 'dist\latest.json'
        if (Test-Path $exePath) {
            Write-Host "[5/5] 创建/更新 GitHub Release $Tag 并上传安装包与 latest.json…"
            $relObj = $null
            try {
                $relObj = Invoke-RestMethod -Uri "$ApiBase/releases/tags/$Tag" -Headers $Headers -Method Get
            } catch {}

            $exeSha = (Get-FileHash -Path $exePath -Algorithm SHA256).Hash.ToLowerInvariant()
            $relNotes = "$Changelog`n`n---`n- 安装包：``MeshKit_AI_Setup.exe```n- SHA256: ``$exeSha``"
            if ($null -eq $relObj) {
                $relBody = @{
                    tag_name         = $Tag
                    target_commitish = $Branch
                    name             = "MeshKit AI $Tag"
                    body             = $relNotes
                    draft            = $false
                    prerelease       = $false
                } | ConvertTo-Json -Depth 4
                $relObj = Invoke-RestMethod -Uri "$ApiBase/releases" -Headers $Headers -Method Post -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($relBody))
            } else {
                $relBody = @{ name = "MeshKit AI $Tag"; body = $relNotes } | ConvertTo-Json -Depth 4
                $relObj = Invoke-RestMethod -Uri "$ApiBase/releases/$($relObj.id)" -Headers $Headers -Method Patch -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($relBody))
            }

            $uploadBase = ($relObj.upload_url -replace '\{\?name,label\}$', '')
            $assetsToUpload = @($exePath)
            if (Test-Path $latestPath) { $assetsToUpload += $latestPath }

            foreach ($ap in $assetsToUpload) {
                $aname = [System.IO.Path]::GetFileName($ap)
                # 若同名附件已存在先删除再上传
                foreach ($oldA in @($relObj.assets)) {
                    if ($oldA.name -eq $aname) {
                        Invoke-RestMethod -Uri "$ApiBase/releases/assets/$($oldA.id)" -Headers $Headers -Method Delete | Out-Null
                    }
                }
                $ctype = if ($aname.EndsWith('.json')) { 'application/json' } else { 'application/octet-stream' }
                $upUrl = "${uploadBase}?name=$([uri]::EscapeDataString($aname))"
                Write-Host "      上传 Release 附件: $aname …"
                $upHeaders = @{
                    'Authorization' = "Bearer $Token"
                    'Accept'        = 'application/vnd.github+json'
                    'User-Agent'    = 'MeshKit-AI-Publisher/2.2'
                }
                $null = Invoke-RestMethod -Uri $upUrl -Headers $upHeaders -Method Post -ContentType $ctype -InFile $ap -TimeoutSec 300
            }
            Write-Host "SUCCESS_RELEASE: $($relObj.html_url)"
        } else {
            Write-Host "[5/5] 未检测到 dist\MeshKit_AI_Setup.exe，已仅同步源码（打包后再执行本脚本即可自动上传 Release）。"
        }
    }
} finally {
    Remove-Item $StageDir -Recurse -Force -ErrorAction SilentlyContinue
}
