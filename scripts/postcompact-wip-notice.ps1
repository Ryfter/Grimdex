#requires -Version 7
Set-StrictMode -Version Latest

# postcompact-wip-notice.ps1 — Claude Code SessionStart hook (matcher `compact`). If
# precompact-snapshot.ps1 saved unsaved work for this session just before the compaction, tell
# the agent once (additionalContext), so the summary-only session knows the work exists and
# where. Always exits 0.

. "$PSScriptRoot/precompact-lib.ps1"

try {
    $raw = [Console]::In.ReadToEnd()
    $session = $null
    if ($raw -and $raw.Trim()) {
        try { $j = $raw | ConvertFrom-Json; if ($j.PSObject.Properties['session_id']) { $session = [string]$j.session_id } } catch { }
    }
    $text = Read-WipPending -SessionId $session
    if ($text) {
        @{ hookSpecificOutput = @{ hookEventName = 'SessionStart'; additionalContext = $text } } | ConvertTo-Json -Compress -Depth 4
    }
} catch { }
exit 0
