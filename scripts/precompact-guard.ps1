#requires -Version 7
Set-StrictMode -Version Latest

# precompact-guard.ps1 — Claude Code PreCompact hook entry point.
# Reads the hook JSON on stdin, resolves the git repo at `cwd`, and blocks the compaction
# (exit 2 + {"decision":"block","reason":...}) when a closeout is still pending — so context
# is never compressed with uncommitted/unpushed work. Wire it to the `manual` trigger only;
# precompact-snapshot.ps1 covers `auto` (it never blocks). Through pwsh-guard.py it needs
# --may-block, or the wrapper turns the exit 2 into an allow.
# Fail-safe: any error, missing/garbled input, or non-repo path -> exit 0 (allow), never wedge.
#
# Wiring (settings.json, hooks.PreCompact):
#   { "type": "command",
#     "command": "pwsh -NoProfile -File \"<grimdex>/scripts/precompact-guard.ps1\"" }

. "$PSScriptRoot/precompact-lib.ps1"

try {
    $raw = [Console]::In.ReadToEnd()
    $cwd = $null
    if ($raw -and $raw.Trim()) {
        try {
            $j = $raw | ConvertFrom-Json
            if ($j.PSObject.Properties['cwd']) { $cwd = [string]$j.cwd }
        } catch { exit 0 }   # garbled stdin -> allow
    }
    if (-not $cwd) { $cwd = (Get-Location).Path }

    $status = Get-CloseoutStatus -RepoRoot $cwd
    if ($status.Clean) { exit 0 }

    # Exit 2 is the block; Claude Code reads the reason from stderr on exit 2. The JSON on
    # stdout is kept for older callers and the tests.
    (@{ decision = 'block'; reason = $status.Reason } | ConvertTo-Json -Compress)
    [Console]::Error.WriteLine($status.Reason)
    exit 2
} catch {
    exit 0
}
