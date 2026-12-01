<#
.SYNOPSIS
  Download whisper.cpp (whisper-server.exe) and ggml-large-v3-turbo-q5_0.bin into data/whisper/ (#341).
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\setup_whisper.ps1
  powershell -ExecutionPolicy Bypass -File tools\setup_whisper.ps1 -Cpu
#>
param(
    [switch]$Cpu,
    [string]$Tag = "b5907",
    [string]$Model = "ggml-large-v3-turbo-q5_0.bin",
    [string]$TargetDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $TargetDir) {
    $TargetDir = Join-Path $RepoRoot "data\whisper"
}
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

$ZipName = if ($Cpu) { "whisper-bin-x64.zip" } else { "whisper-bin-win-cuda-12.4.0-x64.zip" }
$BinUrl = "https://github.com/ggml-org/whisper.cpp/releases/download/$Tag/$ZipName"
$ZipPath = Join-Path $TargetDir $ZipName
$ServerExe = Join-Path $TargetDir "whisper-server.exe"

if (-not (Test-Path $ServerExe)) {
    Write-Host "Downloading $ZipName from whisper.cpp ($Tag)..."
    Invoke-WebRequest -Uri $BinUrl -OutFile $ZipPath -UseBasicParsing
    $ExtractTmp = Join-Path $TargetDir "_extract"
    if (Test-Path $ExtractTmp) { Remove-Item -Recurse -Force $ExtractTmp }
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractTmp -Force
    Get-ChildItem -Path $ExtractTmp -Recurse -File | Where-Object {
        $_.Extension -in @(".exe", ".dll")
    } | ForEach-Object {
        Copy-Item -Path $_.FullName -Destination (Join-Path $TargetDir $_.Name) -Force
    }
    Remove-Item -Recurse -Force $ExtractTmp
    Remove-Item -Force $ZipPath
    Write-Host "Installed whisper-server.exe to $TargetDir"
} else {
    Write-Host "whisper-server.exe already exists: $ServerExe"
}

$ModelPath = Join-Path $TargetDir $Model
if (-not (Test-Path $ModelPath)) {
    $ModelUrl = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/$Model"
    Write-Host "Downloading model $Model (~574 MB)..."
    Invoke-WebRequest -Uri $ModelUrl -OutFile $ModelPath -UseBasicParsing
    Write-Host "Installed model to $ModelPath"
} else {
    Write-Host "Model already exists: $ModelPath"
}

Write-Host ""
Write-Host "Done! Ready for E.S. Agent local speech recognition."
