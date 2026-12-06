# build.ps1 — Krevon Server for Windows, from the folder stage.sh made
# (2026-11-30). Run on a Windows machine with Inno Setup:
#
#   powershell -ExecutionPolicy Bypass -File build.ps1 -Version 1.0.0 [-Iscc <ISCC.exe>] [-Release]
#
# Signed when this machine is set up for it (sign.ps1, signing-setup.ps1;
# docs/releasing.md "Signing the Windows builds"): every program file, Setup
# and its uninstaller. -Release: a build that would not be signed stops.
#
# Unpacks the Python, installs the server's packages into it (wheels where
# there are any), and makes dist\Krevon-Server-Setup-<version>.exe with
# krevon-server.iss.
param(
    [string]$Version = "1.0.0",
    [string]$Iscc = "C:\krevon-tools\InnoSetup\ISCC.exe",
    [switch]$Release
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

Remove-Item -Recurse -Force "$here\python", "$here\dist" -ErrorAction SilentlyContinue
New-Item -ItemType Directory "$here\pyunpack" -Force | Out-Null
tar -xzf "$here\python.tar.gz" -C "$here\pyunpack"
Move-Item "$here\pyunpack\python" "$here\python"
Remove-Item -Recurse -Force "$here\pyunpack"

$py = "$here\python\python.exe"
# pip's exit code decides, not its stderr: under "Stop" a warning on
# stderr (a retried download) aborted the build (2026-12-01).
$ErrorActionPreference = "Continue"
& $py -m pip install --no-cache-dir --disable-pip-version-check --no-warn-script-location `
    --retries 10 --timeout 60 `
    --prefer-binary -r "$here\requirements-app.txt" -c "$here\constraints.txt" *> "$here\pip.log"
$pipExit = $LASTEXITCODE
if ($pipExit -eq 0) {
    # pgsrip without its own requirements: they are in requirements-app.txt,
    # with OpenCV's headless build in place of the opencv-python it names.
    & $py -m pip install --no-cache-dir --disable-pip-version-check --no-warn-script-location `
        --retries 10 --timeout 60 --no-deps -r "$here\requirements-nodeps.txt" *>> "$here\pip.log"
    $pipExit = $LASTEXITCODE
}
$ErrorActionPreference = "Stop"
if ($pipExit -ne 0) { Get-Content "$here\pip.log" -Tail 20; throw "pip install failed" }
"packages installed"

# Not needed to run: tests, IDLE, Tk, caches.
$lib = "$here\python\Lib"
Remove-Item -Recurse -Force "$lib\test", "$lib\idlelib", "$lib\tkinter", "$lib\turtledemo", "$here\python\tcl" -ErrorAction SilentlyContinue
Get-ChildItem "$here\python" -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force

& $py -c "import fastapi, uvicorn, zeroconf, psutil, tzlocal, PySide6.QtWidgets, pgsrip, cv2, pytesseract, babelfish, faster_whisper, ctranslate2, av; print('imports ok')"
if ($LASTEXITCODE -ne 0) { throw "the packaged Python cannot import the server's packages" }

# The printed Guide: WeasyPrint with the bundled Pango renders a PDF,
# with nothing on stderr (a missing DLL, a font warning).
$fc = "$here\pango-check"
New-Item -ItemType Directory $fc -Force | Out-Null
@"
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>$env:SystemRoot\Fonts</dir>
  <cachedir>$fc\cache</cachedir>
  <alias><family>serif</family><prefer><family>Georgia</family></prefer></alias>
  <alias><family>sans-serif</family><prefer><family>Arial</family></prefer></alias>
</fontconfig>
"@ | Set-Content -Encoding UTF8 "$fc\fonts.conf"
$env:WEASYPRINT_DLL_DIRECTORIES = "$here\libs"
$env:FONTCONFIG_FILE = "$fc\fonts.conf"
$check = "from weasyprint import HTML; pdf = HTML(string='<h1 style=""font-family:sans-serif"">Guide</h1><p style=""font-family:serif"">8:00 Movie</p>').write_pdf(); assert pdf[:5] == b'%PDF-' and len(pdf) > 1000, len(pdf); print('pdf ok', len(pdf))"
$out = & $py -B -c $check 2> "$fc\stderr.txt"
$err = Get-Content "$fc\stderr.txt" -Raw
Remove-Item Env:WEASYPRINT_DLL_DIRECTORIES, Env:FONTCONFIG_FILE
if ($LASTEXITCODE -ne 0 -or $err) { $err; throw "WeasyPrint cannot make a PDF with the bundled Pango" }
$out
Remove-Item -Recurse -Force $fc

# Picture subtitles: the bundled Tesseract reads text off an image OpenCV
# draws, with the English model, and says nothing on stderr.
$oc = "$here\ocr-check"
New-Item -ItemType Directory $oc -Force | Out-Null
& $py -c "import cv2, numpy as np; img = np.full((120, 900), 255, np.uint8); cv2.putText(img, 'Previously on Krevon', (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 2, 0, 4); cv2.imwrite(r'$oc\line.png', img)"
$env:TESSDATA_PREFIX = "$here\libs\tessdata"
# The image says its resolution (--dpi), so Tesseract has nothing to note;
# stderr is checked below rather than stopping the script.
$ErrorActionPreference = "Continue"
$text = & "$here\libs\tesseract.exe" "$oc\line.png" - --dpi 300 2> "$oc\stderr.txt"
$tessExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
$err = Get-Content "$oc\stderr.txt" -Raw
Remove-Item Env:TESSDATA_PREFIX
if ($tessExit -ne 0 -or $err -or ($text -join " ") -notmatch "Previously on Krevon") {
    $text; $err; throw "the bundled Tesseract cannot read picture text" }
"ocr ok: " + ($text -join " ").Trim()
Remove-Item -Recurse -Force $oc

# Signing: the program files first, then Inno Setup signs Setup and its
# uninstaller with the same script ($f is the file, $q a quote).
$sign = "$here\sign.ps1"
$signing = Test-Path "$env:USERPROFILE\.krevon-signing\signing.json"
& $sign -Path "$here\python", "$here\libs", "$here\tools" -Required:$Release
$isccArgs = @("/Q", "/DAppVersion=$Version")
if ($signing) {
    $isccArgs += "/DSign=1"
    $isccArgs += "/Skrevon=powershell.exe -NoProfile -ExecutionPolicy Bypass -File `$q$sign`$q -Required -Path `$f"
}
& $Iscc @isccArgs "$here\krevon-server.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Get-ChildItem "$here\dist" | Select-Object Name, @{n="MB";e={[math]::Round($_.Length/1MB,1)}}
