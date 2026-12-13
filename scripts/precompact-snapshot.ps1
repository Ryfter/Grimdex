#requires -Version 7
Set-StrictMode -Version Latest

# precompact-snapshot.ps1 — Claude Code PreCompact hook for the `auto` trigger (full context
# window and idle compaction). Never blocks. For the session's repo (cwd) and every repo the
# transcript shows it edited, saves uncommitted work as a local snapshot ref plus a note in the
# repo's git dir, and leaves a pending notice that postcompact-wip-notice.ps1 hands to the agent
# after the compaction. The deliberate /compact is still gated by precompact-guard.ps1.
# Always exits 0. Playbook: universal/playbooks/compact-guard.md.

. "$PSScriptRoot/precompact-lib.ps1"

try {
    $raw = [Console]::In.ReadToEnd()
    $j = $null
    if ($raw -and $raw.Trim()) { try { $j = $raw | ConvertFrom-Json } catch { $j = $null } }
    function Get-Field($name) { if ($j -and $j.PSObject.Properties[$name]) { [string]$j.$name } else { $null } }
    $cwd = Get-Field 'cwd'; if (-not $cwd) { $cwd = (Get-Location).Path }
    $session = Get-Field 'session_id'
    $transcript = Get-Field 'transcript_path'
    $trigger = Get-Field 'trigger'; if (-not $trigger) { $trigger = 'auto' }

    $roots = [Collections.Generic.List[string]]::new()
    $top = & git -C $cwd rev-parse --show-toplevel 2>$null
    if ($LASTEXITCODE -eq 0 -and $top) { $roots.Add($top) }
    foreach ($r in (Get-TranscriptRepoRoots -TranscriptPath $transcript)) { if (-not $roots.Contains($r)) { $roots.Add($r) } }

    $results = foreach ($r in $roots) {
        try { Save-WipSnapshot -RepoRoot $r -Trigger $trigger -SessionId $session -TranscriptPath $transcript } catch { }
    }
    $lines = @(Format-WipNotice -Results @($results | Where-Object { $_ }))
    if ($lines.Count) {
        [void](Write-WipPending -SessionId $session -Lines $lines)
        Write-Output ("Grimdex WIP snapshot:`n" + ($lines -join "`n"))
    }
} catch { }
exit 0
