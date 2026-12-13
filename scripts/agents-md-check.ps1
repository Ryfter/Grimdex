#!/usr/bin/env pwsh
<#
  Flags folders under the dev root where Claude Code cannot see AGENTS.md: a CLAUDE.md,
  .claude/CLAUDE.md or CLAUDE.local.md beside it that does not import it (@AGENTS.md).
  Claude reads AGENTS.md only when no such file exists in the folder or above it.
  Archived checkouts in config/grimdex-mode.json `exclude` are skipped.
  Exit 0 = clean, 1 = findings. Run by the weekly audit (universal/playbooks/audit.md).
    pwsh scripts/agents-md-check.ps1
#>
param([string]$GrimdexRoot = (Split-Path $PSScriptRoot -Parent))
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'wire-lib.ps1')
$m = Get-GrimdexMode -GrimdexRoot $GrimdexRoot
$hits = @(Find-GrimdexHiddenAgents -DevRoot $m.dev_root -Exclude $m.exclude)
if (-not $hits.Count) { Write-Host "agents-md: clean ($($m.dev_root))"; exit 0 }
foreach ($h in $hits) { Write-Host "agents-md: $($h.project)/$($h.file) hides AGENTS.md from Claude Code (no @AGENTS.md import)" }
exit 1
