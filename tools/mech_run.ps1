# 把一段 IronPython 命令投递到正在运行的 Mechanical 里执行，并等待产出文件。
# 用法:
#   .\mech_run.ps1 -Script "D:/ai/meshkit/probe_methods.py" -WaitFile "D:\ai\meshkit\reports\_last_methods.txt" -TimeoutSec 120
param(
  [Parameter(Mandatory=$true)][string]$Script,
  [string]$WaitFile = '',
  [int]$TimeoutSec = 180,
  [switch]$NoRun,                 # 只粘贴不执行（调试用）
  [int]$EditorX = 1750,           # 编辑器点击位置（窗口内坐标）
  [int]$EditorY = 265
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
if (-not ('MecAuto' -as [type])) {
Add-Type @"
using System; using System.Text; using System.Runtime.InteropServices;
public class MecAuto {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextLength(IntPtr h);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr h);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, UIntPtr e);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  public struct RECT { public int L,T,R,B; }
  public static IntPtr FindWindow(uint pid, string must) {
    IntPtr found = IntPtr.Zero;
    EnumWindows((h,l) => {
      if (!IsWindowVisible(h)) return true;
      uint p; GetWindowThreadProcessId(h, out p);
      if (p != pid) return true;
      int len = GetWindowTextLength(h); var sb = new StringBuilder(len+2);
      GetWindowText(h, sb, len+2);
      if (sb.ToString().Contains(must)) { found = h; return false; }
      return true;
    }, IntPtr.Zero);
    return found;
  }
  public static void Click(int x, int y) {
    SetCursorPos(x, y);
    System.Threading.Thread.Sleep(120);
    mouse_event(0x0002, 0, 0, 0, UIntPtr.Zero);   // LEFTDOWN
    System.Threading.Thread.Sleep(60);
    mouse_event(0x0004, 0, 0, 0, UIntPtr.Zero);   // LEFTUP
  }
}
"@
}

function Get-MechWindow {
  $target = Get-Process -Name 'AnsysWBU' -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowHandle -ne 0 }
  $h = [IntPtr]::Zero
  if ($target) { $h = [MecAuto]::FindWindow([uint32]$target.Id, 'Mechanical') }
  if ($h -eq [IntPtr]::Zero) {
    $target = Get-Process -Name 'AnsysFWW' -ErrorAction SilentlyContinue |
              Where-Object { $_.MainWindowHandle -ne 0 }
    if ($target) { $h = [MecAuto]::FindWindow([uint32]$target.Id, 'Mechanical') }
  }
  return $h
}

$hwnd = Get-MechWindow
if ($hwnd -eq [IntPtr]::Zero) { throw "找不到 Mechanical 窗口（AnsysWBU/AnsysFWW 都没匹配到标题含 Mechanical 的窗口）" }

if ([MecAuto]::IsIconic($hwnd)) { [void][MecAuto]::ShowWindow($hwnd, 9) }   # SW_RESTORE
[void][MecAuto]::BringWindowToTop($hwnd)
[void][MecAuto]::SetForegroundWindow($hwnd)
Start-Sleep -Milliseconds 400

$r = New-Object MecAuto+RECT; [void][MecAuto]::GetWindowRect($hwnd, [ref]$r)
$clickX = $r.L + $EditorX
$clickY = $r.T + $EditorY
Write-Host ("窗口 L={0} T={1}；点击编辑器 ({2},{3})" -f $r.L, $r.T, $clickX, $clickY)

# 把命令写进剪贴板
$text = 'execfile("' + $Script + '")'
Set-Clipboard -Value $text
Write-Host ("投递命令: {0}" -f $text)

# 点进编辑器 -> 全选 -> 粘贴
[MecAuto]::Click($clickX, $clickY)
Start-Sleep -Milliseconds 350
[System.Windows.Forms.SendKeys]::SendWait('^{a}')
Start-Sleep -Milliseconds 120
[System.Windows.Forms.SendKeys]::SendWait('^{v}')
Start-Sleep -Milliseconds 350

if ($NoRun) { Write-Host "已粘贴，未执行（-NoRun）"; return }

$fg = [MecAuto]::GetForegroundWindow()
if ($fg -ne $hwnd) { Write-Host "警告：前台窗口不是 Mechanical，重新置前"; [void][MecAuto]::SetForegroundWindow($hwnd); Start-Sleep -Milliseconds 300 }

# Ctrl+F5 = Run Script
$startTime = Get-Date
[System.Windows.Forms.SendKeys]::SendWait('^{F5}')
Write-Host "已发送 Ctrl+F5"

if (-not $WaitFile) { Write-Host "未指定 -WaitFile，不等待"; return }

$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {
  if (Test-Path -LiteralPath $WaitFile) {
    $fi = Get-Item -LiteralPath $WaitFile
    if ($fi.LastWriteTime -gt $startTime.AddSeconds(-2)) {
      Write-Host ("产出已更新: {0}  {1} 字节  {2}" -f $WaitFile, $fi.Length, $fi.LastWriteTime)
      return
    }
  }
  Start-Sleep -Milliseconds 700
}
Write-Host ("等待超时（{0} 秒）：{1} 没有更新" -f $TimeoutSec, $WaitFile)
