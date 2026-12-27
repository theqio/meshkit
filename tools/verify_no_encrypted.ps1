# -*- coding: utf-8 -*-
# verify_no_encrypted.ps1 — 打包前防透明加密硬门禁（发现任何加密文件立即终止构建）
param(
    [Parameter(Mandatory = $true)]
    [string]$TargetDir
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path $TargetDir)) {
    throw "加密门禁检查目标目录不存在: $TargetDir"
}

# 亿赛通 / 常见透明加密 8 字节文件头特征（0xE0A891E7D8F205AC）
$EsafenetMagic = [byte[]]@(0xE0, 0xA8, 0x91, 0xE7, 0xD8, 0xF2, 0x05, 0xAC)
$TextExts = @('.py','.json','.js','.mjs','.html','.htm','.css','.md','.bat','.ps1','.xml','.yml','.yaml','.scm','.cs','.cfg','.ini','.toml','.pth')

function Test-EsafenetMagic([byte[]]$buf, [int]$len) {
    if ($len -lt 8) { return $false }
    for ($i = 0; $i -lt 8; $i++) {
        if ($buf[$i] -ne $EsafenetMagic[$i]) { return $false }
    }
    return $true
}

$offenders = New-Object System.Collections.Generic.List[string]
$scanned = 0
$buf = New-Object byte[] 512

Get-ChildItem -Path $TargetDir -Recurse -File | ForEach-Object {
    $scanned++
    $fs = [System.IO.File]::OpenRead($_.FullName)
    try {
        $n = $fs.Read($buf, 0, $buf.Length)
    } finally {
        $fs.Dispose()
    }
    $rel = $_.FullName.Substring($TargetDir.Length).TrimStart('\', '/')
    if (Test-EsafenetMagic $buf $n) {
        $offenders.Add("[ESAFENET_MAGIC] $rel")
        return
    }
    $ext = $_.Extension.ToLowerInvariant()
    if ($TextExts -contains $ext -and $n -gt 0) {
        for ($i = 0; $i -lt $n; $i++) {
            if ($buf[$i] -eq 0) {
                $offenders.Add("[TEXT_HAS_NUL] $rel")
                break
            }
        }
    }
}

if ($offenders.Count -gt 0) {
    Write-Host "ERROR: 加密防线拦截到 $($offenders.Count) 个疑似加密/损坏文件，已强制终止打包：" -ForegroundColor Red
    $offenders | Select-Object -First 30 | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    if ($offenders.Count -gt 30) {
        Write-Host "  ... 另有 $($offenders.Count - 30) 个文件未展开" -ForegroundColor Red
    }
    throw "Pre-pack encryption gate failed: $($offenders.Count) encrypted/corrupted file(s) detected."
}

Write-Host "      [加密门禁 PASS] 已扫描 $scanned 个待打包文件，0 个加密文件。"
