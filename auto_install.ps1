# Im CaptureRecorder - automatic install / environment check (no typing needed)
#   auto_install.bat -> full install + 6 s test recording + desktop shortcut
#   _check.bat       -> check only (installs nothing)
param([switch]$CheckOnly)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$log = Join-Path $here ($(if ($CheckOnly) { '_check_log.txt' } else { '_install_log.txt' }))
Set-Content -Path $log -Value ("Im CaptureRecorder " + $(if ($CheckOnly) { 'CHECK' } else { 'INSTALL' }) + "  " + (Get-Date -Format s)) -Encoding UTF8

function Log([string]$m) { Write-Host $m; Add-Content -Path $log -Value $m -Encoding UTF8 }
function Run([string]$exe, [string[]]$argv) {
    Log ("> " + $exe + " " + ($argv -join ' '))
    & $exe @argv 2>&1 | ForEach-Object { $s = "$_".Trim(); if ($s) { Log ("  " + $s) } }
    $code = $LASTEXITCODE
    Log ("  (exit " + $code + ")")
    return $code
}

function Find-Python {
    foreach ($l in @("$env:LOCALAPPDATA\Programs\Python\Launcher\py.exe", "$env:WINDIR\py.exe")) {
        if (Test-Path $l) {
            $p = & $l -3 -c "import sys;print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $p) { return "$p".Trim() }
        }
    }
    $g = Get-Command py -ErrorAction SilentlyContinue
    if ($g) {
        $p = & $g.Source -3 -c "import sys;print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { return "$p".Trim() }
    }
    foreach ($d in 'Python313', 'Python314', 'Python312', 'Python311', 'Python310', 'Python39') {
        foreach ($root in @("$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles")) {
            $p = Join-Path (Join-Path $root $d) 'python.exe'
            if (Test-Path $p) { return $p }
        }
    }
    $w = Get-Command python -All -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike '*WindowsApps*' } | Select-Object -First 1
    if ($w) { return $w.Source }
    return $null
}

function Py-Version([string]$py) {
    $v = & $py -c "import sys;print('%d.%d.%d' % sys.version_info[:3])" 2>$null
    if ($LASTEXITCODE -eq 0) { return "$v".Trim() } else { return $null }
}

function Py-OK([string]$py) {
    if (-not $py) { return $false }
    & $py -c "import sys,tkinter;sys.exit(0 if sys.version_info>=(3,9) else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Find-FFmpeg([string]$py) {
    if ($py) {
        $f = & $py -c "import recorder;print(recorder.find_ffmpeg() or '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and "$f".Trim()) { return "$f".Trim() }
    }
    foreach ($c in @((Join-Path $here 'ffmpeg.exe'), "$env:LOCALAPPDATA\Microsoft\WinGet\Links\ffmpeg.exe")) {
        if (Test-Path $c) { return $c }
    }
    $g = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($g) { return $g.Source }
    $pk = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Directory -Filter 'Gyan.FFmpeg*' -ErrorAction SilentlyContinue |
          ForEach-Object { Get-ChildItem $_.FullName -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue } | Select-Object -First 1
    if ($pk) { return $pk.FullName }
    return $null
}

# ------------------------------------------------------------------ system info
Log "`n=== System"
try {
    $os = Get-CimInstance Win32_OperatingSystem
    Log ("OS: " + $os.Caption + " build " + $os.BuildNumber)
    Get-CimInstance Win32_VideoController | ForEach-Object { Log ("GPU: " + $_.Name + "  driver " + $_.DriverVersion) }
} catch { Log "system info failed: $_" }
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) { Run $smi.Source @('--query-gpu=name,driver_version', '--format=csv,noheader') | Out-Null }
$wg = Get-Command winget -ErrorAction SilentlyContinue
if ($wg) { Log ("winget: " + ((& winget --version) -join ' ')) } else { Log "winget: NOT FOUND" }
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Log ("admin: " + $admin)
try { $d = Get-PSDrive -Name ($here.Substring(0, 1)); Log ("free space on " + $d.Name + ": " + [math]::Round($d.Free / 1GB, 1) + " GB") } catch {}

# ------------------------------------------------------------------ python
Log "`n=== Python"
$py = Find-Python
if ($py) { Log ("found: " + $py + "  (" + (Py-Version $py) + ")") } else { Log "found: none" }
if (-not (Py-OK $py)) {
    if ($CheckOnly) { Log "STATUS python: NEED_INSTALL" }
    elseif (-not $wg) { Log "ERROR: Python missing and winget not available"; Log "ALL DONE (FAILED)"; exit 1 }
    else {
        Log "installing Python 3.13 (per-user, no admin)..."
        Run 'winget' @('install', '-e', '--id', 'Python.Python.3.13', '--scope', 'user',
            '--accept-package-agreements', '--accept-source-agreements',
            '--override', '/quiet InstallAllUsers=0 InstallLauncherAllUsers=0 PrependPath=1 Include_launcher=1 Include_tcltk=1 Include_pip=1') | Out-Null
        $py = Find-Python
        if (-not (Py-OK $py)) { Log "ERROR: Python install failed"; Log "ALL DONE (FAILED)"; exit 1 }
        Log ("installed: " + $py + "  (" + (Py-Version $py) + ")")
    }
} else { Log "STATUS python: OK" }

# ------------------------------------------------------------------ audio library
Log "`n=== PyAudioWPatch"
$hasPa = $false
if ($py) { & $py -c "import pyaudiowpatch" 2>$null; $hasPa = ($LASTEXITCODE -eq 0) }
if ($hasPa) { Log "STATUS pyaudiowpatch: OK" }
elseif ($CheckOnly) { Log "STATUS pyaudiowpatch: NEED_INSTALL" }
else {
    Run $py @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', (Join-Path $here 'requirements.txt')) | Out-Null
    & $py -c "import pyaudiowpatch" 2>$null
    if ($LASTEXITCODE -eq 0) { Log "STATUS pyaudiowpatch: OK" } else { Log "WARNING: audio library install failed (video will still work)" }
}

# ------------------------------------------------------------------ ffmpeg
Log "`n=== FFmpeg"
$ff = Find-FFmpeg $py
if ($ff) { Log ("found: " + $ff); Run $ff @('-hide_banner', '-version') | Out-Null }
if (-not $ff) {
    if ($CheckOnly) { Log "STATUS ffmpeg: NEED_INSTALL" }
    elseif (-not $wg) { Log "ERROR: FFmpeg missing and winget not available"; Log "ALL DONE (FAILED)"; exit 1 }
    else {
        Run 'winget' @('install', '-e', '--id', 'Gyan.FFmpeg', '--accept-package-agreements', '--accept-source-agreements') | Out-Null
        $ff = Find-FFmpeg $py
        if (-not $ff) { Log "ERROR: FFmpeg install failed"; Log "ALL DONE (FAILED)"; exit 1 }
        Log ("installed: " + $ff)
    }
} else { Log "STATUS ffmpeg: OK" }

# ------------------------------------------------------------------ self test
if ($py -and $ff -and (Py-OK $py)) {
    Log "`n=== Self-test"
    Run $py @('-X', 'utf8', (Join-Path $here 'recorder.py'), '--selftest') | Out-Null
}

if ($CheckOnly) { Log "`nALL DONE (CHECK)"; exit 0 }

# ------------------------------------------------------------------ test recording
Log "`n=== Test recording (6 s)"
Run $py @('-X', 'utf8', (Join-Path $here 'recorder.py'), '--test-record', '6') | Out-Null

# ------------------------------------------------------------------ desktop shortcut
Log "`n=== Desktop shortcut"
try {
    $pyw = Join-Path (Split-Path -Parent $py) 'pythonw.exe'
    if (-not (Test-Path $pyw)) { $pyw = $py }
    $desk = [Environment]::GetFolderPath('Desktop')
    $lnk = Join-Path $desk 'Im CaptureRecorder.lnk'
    $sh = New-Object -ComObject WScript.Shell
    $s = $sh.CreateShortcut($lnk)
    $s.TargetPath = $pyw
    $s.Arguments = '"' + (Join-Path $here 'recorder.py') + '"'
    $s.WorkingDirectory = $here
    $s.Description = 'Im CaptureRecorder'
    $s.IconLocation = "$env:WINDIR\System32\imageres.dll,18"
    $s.Save()
    Log ("shortcut: " + $lnk)
} catch { Log "shortcut failed: $_" }

Log "`nALL DONE (INSTALL)"
