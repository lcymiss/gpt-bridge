<#
.SYNOPSIS
    Install gpt-bridge as an Antigravity global skill (+ 11 /gpt-* slash commands & optional MCP server).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -RegisterMcp
#>
[CmdletBinding()]
param(
    [switch]$RegisterMcp,
    [switch]$OverwriteSettings
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$skillsRoot = Join-Path $env:USERPROFILE ".gemini\config\skills"
$targetBridge = Join-Path $skillsRoot "gpt-bridge"
$userForward = ($env:USERPROFILE -replace '\\', '/')

Write-Host "Installing gpt-bridge into: $targetBridge"

# 1. Copy core scripts & config (preserve existing data/ and logs/ on upgrade)
New-Item -ItemType Directory -Path (Join-Path $targetBridge "scripts") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $targetBridge "config") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $targetBridge "data") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $targetBridge "logs") -Force | Out-Null

Copy-Item -Path (Join-Path $repoRoot "scripts\*.py") -Destination (Join-Path $targetBridge "scripts") -Force
Copy-Item -Path (Join-Path $repoRoot "README.md") -Destination (Join-Path $targetBridge "README.md") -Force

$targetSettings = Join-Path $targetBridge "config\settings.json"
if ($OverwriteSettings -or -not (Test-Path $targetSettings)) {
    Copy-Item -Path (Join-Path $repoRoot "config\settings.json") -Destination $targetSettings -Force
}

# 2. Install master skill + 11 /gpt-* router skills with resolved local paths
$skillTemplatesDir = Join-Path $repoRoot "skills"
Get-ChildItem -Path $skillTemplatesDir -Directory | ForEach-Object {
    $skillName = $_.Name
    $srcSkillMd = Join-Path $_.FullName "SKILL.md"
    if (Test-Path $srcSkillMd) {
        $dstDir = Join-Path $skillsRoot $skillName
        New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
        $content = [System.IO.File]::ReadAllText($srcSkillMd, $utf8NoBom)
        $resolved = $content.Replace("%USERPROFILE%", $userForward)
        [System.IO.File]::WriteAllText((Join-Path $dstDir "SKILL.md"), $resolved, $utf8NoBom)
        Write-Host "  [+] Installed skill: $skillName"
    }
}

# 3. Optional local stdio MCP registration
if ($RegisterMcp) {
    $mcpPath = Join-Path $env:USERPROFILE ".gemini\config\mcp_config.json"
    $backupDir = Join-Path $targetBridge "backups"
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
    if (Test-Path $mcpPath) {
        Copy-Item -Path $mcpPath -Destination (Join-Path $backupDir "mcp_config.json.bak") -Force
    }
    $pyCmd = Get-Command python -ErrorAction Stop
    $existingText = if (Test-Path $mcpPath) { [System.IO.File]::ReadAllText($mcpPath, $utf8NoBom).Trim() } else { "" }
    $mcpObj = if ($existingText) { $existingText | ConvertFrom-Json } else { [PSCustomObject]@{} }
    if (-not $mcpObj.PSObject.Properties["mcpServers"]) {
        $mcpObj | Add-Member -MemberType NoteProperty -Name "mcpServers" -Value ([PSCustomObject]@{})
    }
    $entry = [PSCustomObject]@{
        command = $pyCmd.Source
        args    = @((Join-Path $targetBridge "scripts\bridge.py").Replace("bridge.py", "mcp_server.py"))
    }
    if ($mcpObj.mcpServers.PSObject.Properties["gpt-bridge"]) {
        $mcpObj.mcpServers."gpt-bridge" = $entry
    } else {
        $mcpObj.mcpServers | Add-Member -MemberType NoteProperty -Name "gpt-bridge" -Value $entry
    }
    $jsonOut = $mcpObj | ConvertTo-Json -Depth 6
    [System.IO.File]::WriteAllText($mcpPath, $jsonOut, $utf8NoBom)
    Write-Host "  [+] Registered MCP server in: $mcpPath (backup saved in backups\)"
}

Write-Host ""
Write-Host "Done! Run diagnostics with:"
Write-Host "  python `"$targetBridge\scripts\bridge.py`" doctor"
