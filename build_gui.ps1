# Build "NVR Downloader" as a standalone Windows app with PyInstaller.
#
#   powershell -ExecutionPolicy Bypass -File build_gui.ps1            # folder build: dist\NVR Downloader\NVR Downloader.exe
#   powershell -ExecutionPolicy Bypass -File build_gui.ps1 -OneFile   # single exe:   dist\NVR Downloader.exe (starts slower)
#
# Needs: python -m pip install PySide6 keyring pyinstaller
# ffmpeg is not bundled: the app uses ffmpeg from PATH, or the path set in Settings.
param([switch]$OneFile)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python xmdl_gui.py --write-icon build_icon.ico
$icon = if ($LASTEXITCODE -eq 0 -and (Test-Path build_icon.ico)) { @("--icon", "build_icon.ico") } else { @() }

$mode = if ($OneFile) { "--onefile" } else { "--onedir" }
python -m PyInstaller --noconfirm --clean --windowed $mode --name "NVR Downloader" @icon `
    --hidden-import keyring.backends.Windows `
    --collect-submodules win32ctypes `
    --exclude-module tkinter `
    xmdl_gui.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Remove-Item build_icon.ico -ErrorAction SilentlyContinue
Write-Host "`nBuilt: $(Resolve-Path dist)"
