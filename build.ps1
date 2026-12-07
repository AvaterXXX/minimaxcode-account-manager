$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $projectRoot

$iconPath = Join-Path $projectRoot "assets\app_icon.ico"
$versionPath = Join-Path $projectRoot "version_info.txt"
if (-not (Test-Path -LiteralPath $iconPath)) {
    throw "Missing application icon: $iconPath"
}
if (-not (Test-Path -LiteralPath $versionPath)) {
    throw "Missing version resource: $versionPath"
}

python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --noupx `
    --name "MiniMaxCodeAccountManager" `
    --icon $iconPath `
    --version-file $versionPath `
    --add-data "assets\app_icon.png;assets" `
    --add-data "assets\app_icon.ico;assets" `
    --collect-all customtkinter `
    --hidden-import atomic_io `
    --hidden-import manager `
    --hidden-import oauth_login `
    --hidden-import quota `
    --hidden-import relay `
    --hidden-import windows_app `
    main.py

$output = Join-Path $projectRoot "dist\MiniMaxCodeAccountManager.exe"
if (-not (Test-Path -LiteralPath $output)) {
    throw "Build finished without the expected executable: $output"
}

$item = Get-Item -LiteralPath $output
Write-Host "Built: $($item.FullName)"
Write-Host "Size : $([math]::Round($item.Length / 1MB, 2)) MB"
