# Build the Windows app and zip it:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# Output: dist\gerber2stencil\gerber2stencil.exe and dist\gerber2stencil-<version>-windows-x64.zip
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "Create the venv first: py -m venv .venv; .venv\Scripts\pip install -e .[dev]" }

$version = & $py -c "import sys; sys.path.insert(0, r'$root\src'); import gerber2stencil; print(gerber2stencil.__version__)"
Push-Location $PSScriptRoot
try {
    & $py make_icon.py | Out-Null
    & $py -m PyInstaller gerber2stencil.spec --noconfirm --distpath "$root\dist" --workpath "$root\build"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
} finally { Pop-Location }

# Smoke test the frozen app on the bundled test board.
$test = Join-Path $env:TEMP "gerber2stencil-selftest"
Remove-Item $test -Recurse -Force -ErrorAction SilentlyContinue
$board = Join-Path $root "tests\data\sample_board"
$p = Start-Process "$root\dist\gerber2stencil\gerber2stencil.exe" -ArgumentList "--selftest", "`"$board`"", "`"$test`"" -Wait -PassThru
Get-Content "$test\report.txt"
if ($p.ExitCode -ne 0) { throw "Self-test failed" }

$zip = Join-Path $root "dist\gerber2stencil-$version-windows-x64.zip"
Remove-Item $zip -ErrorAction SilentlyContinue
Compress-Archive -Path "$root\dist\gerber2stencil" -DestinationPath $zip
Write-Host "Built $zip"
