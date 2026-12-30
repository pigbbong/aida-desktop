[CmdletBinding()]
param(
    [string]$BootstrapPython = "python",
    [string]$TargetTriple = "x86_64-pc-windows-msvc"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$venvDirectory = Join-Path $projectRoot ".venv-sidecar"
$venvPython = Join-Path $venvDirectory "Scripts\python.exe"
$pyInstallerExecutable = Join-Path $venvDirectory "Scripts\pyinstaller.exe"
$requirementsPath = Join-Path $PSScriptRoot "requirements-sidecar-build.txt"
$entryPoint = Join-Path $PSScriptRoot "sidecar.py"
# Model-facing prompt files, read at runtime by prompt_files.py.
$promptsDirectory = Join-Path $PSScriptRoot "prompts"
$buildDirectory = Join-Path $projectRoot ".sidecar-build"
$sidecarName = "aida-analysis-sidecar"
# A folder build (PyInstaller --onedir) starts in under a second; a single-file build unpacks
# itself on every start (about 4 s per analysis). tauri.conf.json ships this folder as a resource.
$sourceFolder = Join-Path $buildDirectory "dist\$sidecarName"
$sourceBinary = Join-Path $sourceFolder "$sidecarName.exe"
$targetRoot = Join-Path $projectRoot "src-tauri\sidecar"
$targetFolder = Join-Path $targetRoot $sidecarName
# The single-file sidecar of earlier builds; removed so nothing runs a stale copy.
$legacyBinary = Join-Path $projectRoot "src-tauri\binaries\$sidecarName-$TargetTriple.exe"

if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    $pythonCommand = Get-Command $BootstrapPython -ErrorAction Stop
    & $pythonCommand.Source -m venv $venvDirectory
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to create the sidecar build virtual environment."
    }
}

& $venvPython -m pip install --disable-pip-version-check -r $requirementsPath
if ($LASTEXITCODE -ne 0) {
    throw "Unable to install the sidecar build dependency."
}

New-Item -ItemType Directory -Path $buildDirectory -Force *> $null
New-Item -ItemType Directory -Path $targetRoot -Force *> $null

& $venvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --name $sidecarName `
    --distpath (Join-Path $buildDirectory "dist") `
    --workpath (Join-Path $buildDirectory "work") `
    --specpath $buildDirectory `
    --collect-all duckdb `
    --collect-all langgraph `
    --collect-all pyodbc `
    --collect-all psycopg `
    --collect-all psycopg_binary `
    --collect-all pymysql `
    --collect-all sqlglot `
    --collect-all pymongo `
    --collect-all bson `
    --collect-all dns `
    --collect-submodules google.auth `
    --collect-submodules google.oauth2 `
    --add-data "$promptsDirectory;prompts" `
    $entryPoint
if ($LASTEXITCODE -ne 0) {
    throw "Unable to build the Python sidecar executable."
}

if (-not (Test-Path -LiteralPath $sourceBinary -PathType Leaf)) {
    throw "The sidecar build did not produce the expected executable."
}

# Replace the whole folder: files left from an older build must not mix with the new ones.
if (Test-Path -LiteralPath $targetFolder) {
    Remove-Item -LiteralPath $targetFolder -Recurse -Force
}
Copy-Item -LiteralPath $sourceFolder -Destination $targetRoot -Recurse
if (Test-Path -LiteralPath $legacyBinary) {
    Remove-Item -LiteralPath $legacyBinary -Force
}
Write-Output "Built bundled sidecar folder: $targetFolder"
