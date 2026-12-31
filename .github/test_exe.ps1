# Runs the built exe on the Windows runner: self-test, FFmpeg install, a short recording and a look at the window.
$ErrorActionPreference = 'Continue'
$exe = Resolve-Path dist/ImCaptureRecorder.exe
$data = Join-Path $env:APPDATA 'ImCaptureRecorder'
$out = New-Item -ItemType Directory -Force result
try { Set-DisplayResolution -Width 1920 -Height 1080 -Force } catch { "resolution: $_" }

function Shot($name) {
    python -c "from PIL import ImageGrab; ImageGrab.grab().save(r'$out\$name.png')"
}
function RunExe($name, $arguments, $seconds) {
    $p = Start-Process $exe -ArgumentList $arguments -PassThru
    if (-not $p.WaitForExit($seconds * 1000)) { $p.Kill(); "TIMEOUT" | Add-Content "$out\$name.txt" }
    "exit code: $($p.ExitCode)" | Add-Content "$out\$name.txt"
    Get-Content "$data\selftest.txt" -ErrorAction SilentlyContinue | Add-Content "$out\$name.txt"
    Get-Content "$out\$name.txt"
}

"=== self-test before FFmpeg"
RunExe '1_before_ffmpeg' '--selftest' 90

"=== window without FFmpeg"
New-Item -ItemType Directory -Force $data | Out-Null
'{"hide_window": false}' | Set-Content "$data\settings.json" -Encoding ascii
$p = Start-Process $exe -PassThru
Start-Sleep 12
Shot '2_window_no_ffmpeg'
Get-Process ImCaptureRecorder -ErrorAction SilentlyContinue | Stop-Process -Force

"=== install FFmpeg the way the program does"
python -c "import recorder; print('installed:', recorder.install_ffmpeg())" *>&1 | Tee-Object "$out\3_install.txt"
Get-Content recorder.log -ErrorAction SilentlyContinue | Add-Content "$out\3_install.txt"

"=== self-test"
RunExe '4_selftest' '--selftest' 120

"=== recording"
RunExe '5_recording' '--test-record 5 --quiet' 120
Get-ChildItem dist -Recurse | Select-Object FullName, Length | Out-String -Width 200 | Add-Content "$out\5_recording.txt"

"=== window"
'{"hide_window": false}' | Set-Content "$data\settings.json" -Encoding ascii
$p = Start-Process $exe -PassThru
Start-Sleep 25
Shot '6_window'
Get-Process ImCaptureRecorder -ErrorAction SilentlyContinue | Stop-Process -Force
Get-Content "$data\recorder.log" -ErrorAction SilentlyContinue | Set-Content "$out\7_log.txt"

# The build only counts as good if the exe started, has sound support and showed no crash
$self = Get-Content "$out\4_selftest.txt" -Raw
if ($self -notmatch 'audio lib   : OK') { Write-Error 'audio library missing in the exe'; exit 1 }
if ((Get-Content "$out\7_log.txt" -Raw) -match 'CRASH') { Write-Error 'the window crashed'; exit 1 }
exit 0
