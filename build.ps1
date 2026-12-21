# Build ChatAGY Connector Portable (.exe folder bundle) with PyInstaller
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $Py)) {
    throw "Virtual environment tidak ditemukan di $Py"
}

Write-Host "1/4 Membuat ikon ChatAGY Connector..." -ForegroundColor Cyan
& $Py (Join-Path $Root "generate_icon.py")
if ($LASTEXITCODE -ne 0) {
    throw "Pembuatan ikon gagal"
}

Write-Host "2/4 Membersihkan build lama (data/ dipertahankan jika ada)..." -ForegroundColor Cyan
$OutDir = Join-Path $Root "dist\ChatAGY-Connector"
$DataBackup = Join-Path $Root "build\_data_backup"
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $DataBackup
if (Test-Path (Join-Path $OutDir "data")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $Root "build") | Out-Null
    Move-Item -Path (Join-Path $OutDir "data") -Destination $DataBackup
}
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "build\ChatAGYConnector"), $OutDir

Write-Host "3/4 Menjalankan PyInstaller (--onedir --noconsole)..." -ForegroundColor Cyan
$PyBase = (& $Py -c "import sys; print(sys.base_prefix)").Trim()
$CondaBin = Join-Path $PyBase "Library\bin"
$ExtraBins = @()
if (Test-Path $CondaBin) {
    foreach ($dll in @("ffi.dll", "libbz2.dll", "liblzma.dll", "libcrypto-3-x64.dll", "libssl-3-x64.dll", "sqlite3.dll", "expat.dll")) {
        $p = Join-Path $CondaBin $dll
        if (Test-Path $p) {
            $ExtraBins += "--add-binary"
            $ExtraBins += "$p;."
        }
    }
}

$Args = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--windowed",
    "--name", "ChatAGYConnector",
    "--icon", "$Root\vendor\app.ico",
    "--add-data", "$Root\app\ui;app/ui",
    "--add-data", "$Root\vendor\app_icon.png;vendor",
    "--hidden-import", "uvicorn.logging",
    "--hidden-import", "uvicorn.loops",
    "--hidden-import", "uvicorn.loops.auto",
    "--hidden-import", "uvicorn.protocols",
    "--hidden-import", "uvicorn.protocols.http",
    "--hidden-import", "uvicorn.protocols.http.auto",
    "--hidden-import", "uvicorn.lifespan",
    "--hidden-import", "uvicorn.lifespan.on",
    "--hidden-import", "pystray._win32",
    "--hidden-import", "PIL._tkinter_finder",
    "--hidden-import", "win32timezone",
    "--hidden-import", "clr",
    "--hidden-import", "pythonnet",
    "--hidden-import", "webview.platforms.edgechromium",
    "--hidden-import", "webview.platforms.winforms",
    "--collect-submodules", "mcp.server",
    "--collect-submodules", "mcp.shared",
    "--collect-submodules", "mcp.types",
    "--exclude-module", "mcp.cli",
    "--collect-submodules", "mcp_types",
    "--collect-submodules", "starlette",
    "--collect-submodules", "sse_starlette",
    "--collect-submodules", "anyio",
    "--collect-all", "webview",
    "--distpath", "$Root\dist",
    "--workpath", "$Root\build",
    "$Root\main.py"
) + $ExtraBins

& $Py @Args
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller gagal dengan exit code $LASTEXITCODE"
}

Move-Item -Path (Join-Path $Root "dist\ChatAGYConnector") -Destination $OutDir

Write-Host "4/4 Menyalin cloudflared.exe dan README..." -ForegroundColor Cyan
$CfSrc = Join-Path $Root "vendor\cloudflared.exe"
if (Test-Path $CfSrc) {
    New-Item -ItemType Directory -Force -Path (Join-Path $OutDir "vendor") | Out-Null
    Copy-Item -Path $CfSrc -Destination (Join-Path $OutDir "vendor\cloudflared.exe") -Force
}
Copy-Item -Path (Join-Path $Root "README.md") -Destination (Join-Path $OutDir "README.md") -Force
if (Test-Path $DataBackup) {
    Move-Item -Path $DataBackup -Destination (Join-Path $OutDir "data")
}

$SizeMB = [math]::Round(((Get-ChildItem -Path $OutDir -Recurse -File | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host ""
Write-Host "SUKSES! Folder portable ChatAGY Connector siap digunakan:" -ForegroundColor Green
Write-Host "  $OutDir"
Write-Host "  Executable: $OutDir\ChatAGYConnector.exe"
Write-Host "  Total ukuran: $SizeMB MB"
