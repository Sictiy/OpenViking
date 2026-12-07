[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$node = Get-Command node -ErrorAction Stop
$nodeVersion = & $node.Source --version
if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^v(\d+)\.' -or [int]$Matches[1] -lt 22) { throw 'Node.js 22+ is required.' }

Push-Location -LiteralPath $repo
try {
    & python -c 'from scripts.package_super_memory_plugins import pack_antigravity; print(pack_antigravity()[0])'
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the Antigravity plugin.' }
} finally {
    Pop-Location
}
$source = Join-Path $repo 'dist\super-memory\antigravity\openviking-super-memory'
$pluginRoot = Join-Path $env:USERPROFILE '.gemini\config\plugins'
$destination = Join-Path $pluginRoot 'openviking-super-memory'
if (Test-Path -LiteralPath $destination) {
    $manifest = Get-Content -LiteralPath (Join-Path $destination 'plugin.json') -Raw | ConvertFrom-Json
    if ($manifest.name -ne 'openviking-super-memory') { throw "Plugin folder is occupied: $destination" }
}
[void](New-Item -ItemType Directory -Path $pluginRoot -Force)
Copy-Item -LiteralPath $source -Destination $pluginRoot -Recurse -Force
Write-Host "Installed OpenViking Super Memory in $destination. Open a new Antigravity conversation in your project."
