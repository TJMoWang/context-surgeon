$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$launcher = Join-Path $repoRoot 'app_launcher.py'
$icon = Join-Path $repoRoot 'web\icon.ico'

function Test-RealPython([string]$p) {
  if (-not $p) { return $false }
  if ($p.ToLowerInvariant().Contains('windowsapps')) { return $false }
  return Test-Path -Path $p -PathType Leaf
}

$pyExe = ''
if (Test-RealPython $env:CONTEXT_SURGEON_PYTHON) {
  $pyExe = $env:CONTEXT_SURGEON_PYTHON
} else {
  foreach ($name in @('python3', 'python')) {
    $cmds = Get-Command $name -All -ErrorAction SilentlyContinue
    foreach ($cmd in $cmds) {
      if (Test-RealPython $cmd.Source) {
        $pyExe = $cmd.Source
        break
      }
    }
    if ($pyExe) { break }
  }
}

if (-not $pyExe) {
  $cands = @()
  if ($env:LOCALAPPDATA) {
    $cands += (Join-Path $env:LOCALAPPDATA 'Python\bin\python.exe')
    $progPy = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path $progPy) {
      Get-ChildItem -Path $progPy -Directory -Filter 'Python3*' | Sort-Object Name -Descending | ForEach-Object {
        $cands += (Join-Path $_.FullName 'python.exe')
      }
    }
  }
  if ($env:ProgramFiles) {
    Get-ChildItem -Path $env:ProgramFiles -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending | ForEach-Object {
      $cands += (Join-Path $_.FullName 'python.exe')
    }
  }
  foreach ($c in $cands) {
    if (Test-RealPython $c) {
      $pyExe = $c
      break
    }
  }
}

if (-not $pyExe) {
  throw 'Python 3 not found. Please install Python 3.10+ or set CONTEXT_SURGEON_PYTHON.'
}

$pyDir = Split-Path -Parent $pyExe
$pywExe = Join-Path $pyDir 'pythonw.exe'
$target = if (Test-Path $pywExe) { $pywExe } else { $pyExe }

# Register engine root for the optional Orca sidebar plugin
$runtimeDir = Join-Path $HOME '.context-surgeon'
New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
$runtimeJson = Join-Path $runtimeDir 'runtime.json'
@{ engine_root = $repoRoot; python_exe = $pyExe } | ConvertTo-Json | Set-Content -Path $runtimeJson -Encoding UTF8

$desktop = [Environment]::GetFolderPath('Desktop')
$lnkPath = Join-Path $desktop 'Context Surgeon.lnk'
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnkPath)
$sc.TargetPath = $target
$sc.Arguments = "`"$launcher`""
$sc.WorkingDirectory = $repoRoot
if (Test-Path $icon) {
  $sc.IconLocation = "$icon,0"
}
$sc.Description = 'Context Surgeon - In-place truncation for Orca & Antigravity sessions'
$sc.Save()

Write-Output "Shortcut created: $lnkPath"
Write-Output "Target: $target"
Write-Output "Runtime config written: $runtimeJson"
