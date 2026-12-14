[CmdletBinding()]
param(
    [string]$InstallRoot = $(if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' })
)

$ErrorActionPreference = 'Stop'
$packageRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallRoot)
$petsRoot = Join-Path $InstallRoot 'pets'
$backupRoot = Join-Path $InstallRoot 'pet-backups'
$target = Join-Path $petsRoot 'trixie'
$stage = Join-Path $petsRoot '.trixie-install'
$previous = Join-Path $backupRoot 'trixie.previous'
$manifestSource = Join-Path $packageRoot 'pet.json'
$spritesheetSource = Join-Path $packageRoot 'spritesheet.png'

if (-not (Test-Path -LiteralPath $manifestSource -PathType Leaf)) {
    throw "Missing package file: $manifestSource"
}
if (-not (Test-Path -LiteralPath $spritesheetSource -PathType Leaf)) {
    throw "Missing package file: $spritesheetSource"
}

$manifest = Get-Content -LiteralPath $manifestSource -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.id -ne 'trixie') { throw 'pet.json id must be trixie' }
if ($manifest.spriteVersionNumber -ne 2) { throw 'pet.json spriteVersionNumber must be 2' }
if ($manifest.spritesheetPath -cne 'spritesheet.png') {
    throw 'pet.json spritesheetPath must be spritesheet.png'
}

New-Item -ItemType Directory -Path $petsRoot -Force | Out-Null
New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null

if (-not (Test-Path -LiteralPath $target) -and (Test-Path -LiteralPath $previous)) {
    Move-Item -LiteralPath $previous -Destination $target
}
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}

# Re-running this installer must not replace the last distinct recovery copy.
$samePackage = $true
# Get-FileHash is not always discoverable in noninteractive Windows PowerShell.
# Compare the same SHA-256 digests using .NET; release each stream before any rename.
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    foreach ($name in @('pet.json', $manifest.spritesheetPath)) {
        $installed = Join-Path $target $name
        if (-not [System.IO.File]::Exists($installed)) { $samePackage = $false; break }
        $stream = [System.IO.File]::OpenRead($installed)
        try { $installedHash = [BitConverter]::ToString($sha256.ComputeHash($stream)) }
        finally { $stream.Dispose() }
        $stream = [System.IO.File]::OpenRead((Join-Path $packageRoot $name))
        try { $sourceHash = [BitConverter]::ToString($sha256.ComputeHash($stream)) }
        finally { $stream.Dispose() }
        if ($installedHash -ne $sourceHash) { $samePackage = $false; break }
    }
}
finally { $sha256.Dispose() }
if ($samePackage) {
    Write-Output "Trixie v2 is already installed at $target"
    return
}

try {
    New-Item -ItemType Directory -Path $stage | Out-Null
    Copy-Item -LiteralPath $manifestSource -Destination (Join-Path $stage 'pet.json')
    Copy-Item -LiteralPath $spritesheetSource -Destination (Join-Path $stage $manifest.spritesheetPath)

    if (Test-Path -LiteralPath $previous) {
        Remove-Item -LiteralPath $previous -Recurse -Force
    }
    if (Test-Path -LiteralPath $target) {
        Move-Item -LiteralPath $target -Destination $previous
    }
    Move-Item -LiteralPath $stage -Destination $target
}
catch {
    if (Test-Path -LiteralPath $stage) {
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
    if (-not (Test-Path -LiteralPath $target) -and (Test-Path -LiteralPath $previous)) {
        Move-Item -LiteralPath $previous -Destination $target
    }
    throw
}

Write-Output "Installed Trixie v2 at $target"
