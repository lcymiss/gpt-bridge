<#
.SYNOPSIS
    Uninstall gpt-bridge global skills from Antigravity (does not touch ~/.codex or codex-subagent).
#>
[CmdletBinding()]
param(
    [switch]$KeepData
)

$ErrorActionPreference = "Stop"
$skillsRoot = Join-Path $env:USERPROFILE ".gemini\config\skills"
$routerSkills = @(
    "gpt-chat", "gpt-work", "gpt-codex", "gpt-ask", "gpt-send", "gpt-continue",
    "gpt-list", "gpt-open", "gpt-status", "gpt-result", "gpt-review", "gpt-doctor"
)

foreach ($name in $routerSkills) {
    $dir = Join-Path $skillsRoot $name
    if (Test-Path $dir) {
        Remove-Item -Path $dir -Recurse -Force
        Write-Host "  [-] Removed skill: $name"
    }
}

$bridgeDir = Join-Path $skillsRoot "gpt-bridge"
if (Test-Path $bridgeDir) {
    if ($KeepData) {
        Get-ChildItem -Path $bridgeDir -Exclude "data","backups" | Remove-Item -Recurse -Force
        Write-Host "  [-] Removed gpt-bridge code (kept data/ and backups/)"
    } else {
        Remove-Item -Path $bridgeDir -Recurse -Force
        Write-Host "  [-] Removed gpt-bridge directory"
    }
}

Write-Host "If you registered the MCP server, remove 'gpt-bridge' from %USERPROFILE%\.gemini\config\mcp_config.json."
