Set-StrictMode -Version Latest
. "$PSScriptRoot/precompact-lib.ps1"

$script:fail = 0
function Assert($label, $cond) {
    if ($cond) { Write-Host "  PASS: $label" -ForegroundColor Green }
    else { Write-Host "  FAIL: $label" -ForegroundColor Red; $script:fail++ }
}

function New-TempDir {
    $d = Join-Path ([System.IO.Path]::GetTempPath()) ("cg_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $d -Force | Out-Null
    return $d
}
function Initialize-Repo($dir) {
    git -C $dir -c init.defaultBranch=main init -q
    git -C $dir config user.email 'test@example.com' | Out-Null
    git -C $dir config user.name  'Test'             | Out-Null
    git -C $dir config commit.gpgsign false          | Out-Null
    Set-Content -LiteralPath (Join-Path $dir 'a.txt') -Value 'hello' -Encoding UTF8
    git -C $dir add -A | Out-Null
    git -C $dir commit -q -m 'init' | Out-Null
}

$cleanup = @()
$guard = Join-Path $PSScriptRoot 'precompact-guard.ps1'

Write-Host "Get-CloseoutStatus"

# clean repo
$clean = New-TempDir; $cleanup += $clean; Initialize-Repo $clean
$sc = Get-CloseoutStatus -RepoRoot $clean
Assert "clean repo -> IsRepo true"  ($sc.IsRepo -eq $true)
Assert "clean repo -> Clean true"   ($sc.Clean  -eq $true)

# dirty worktree
$dirty = New-TempDir; $cleanup += $dirty; Initialize-Repo $dirty
Set-Content -LiteralPath (Join-Path $dirty 'b.txt') -Value 'uncommitted' -Encoding UTF8
$sd = Get-CloseoutStatus -RepoRoot $dirty
Assert "dirty repo -> not Clean"        ($sd.Clean -eq $false)
Assert "dirty repo -> Uncommitted > 0"  ($sd.Uncommitted -ge 1)
Assert "dirty repo -> Reason set"       ($null -ne $sd.Reason)

# ahead of upstream (unpushed commit)
$ahead = New-TempDir; $cleanup += $ahead; Initialize-Repo $ahead
$bare = New-TempDir; $cleanup += $bare
git -C $bare init --bare -q | Out-Null
git -C $ahead remote add origin $bare | Out-Null
git -C $ahead push -u origin main -q 2>$null | Out-Null
Set-Content -LiteralPath (Join-Path $ahead 'c.txt') -Value 'new' -Encoding UTF8
git -C $ahead add -A | Out-Null
git -C $ahead commit -q -m 'ahead' | Out-Null
$sa = Get-CloseoutStatus -RepoRoot $ahead
Assert "ahead repo -> not Clean"       ($sa.Clean -eq $false)
Assert "ahead repo -> Unpushed >= 1"   ($sa.Unpushed -ge 1)

# non-repo path -> fail-safe allow
$plain = New-TempDir; $cleanup += $plain
$sp = Get-CloseoutStatus -RepoRoot $plain
Assert "non-repo -> IsRepo false"  ($sp.IsRepo -eq $false)
Assert "non-repo -> Clean (allow)" ($sp.Clean  -eq $true)

# nonexistent path -> allow
$sn = Get-CloseoutStatus -RepoRoot (Join-Path ([System.IO.Path]::GetTempPath()) 'no_such_dir_xyz')
Assert "missing path -> Clean (allow)" ($sn.Clean -eq $true)

Write-Host "precompact-guard.ps1 (hook exit codes)"

function Invoke-Guard($jsonStdin) {
    $jsonStdin | pwsh -NoProfile -File $guard | Out-Null
    return $LASTEXITCODE
}
Assert "clean repo -> exit 0 (allow)"  ((Invoke-Guard (@{ cwd = $clean } | ConvertTo-Json -Compress)) -eq 0)
Assert "dirty repo -> exit 2 (block)"  ((Invoke-Guard (@{ cwd = $dirty } | ConvertTo-Json -Compress)) -eq 2)
Assert "ahead repo -> exit 2 (block)"  ((Invoke-Guard (@{ cwd = $ahead } | ConvertTo-Json -Compress)) -eq 2)
Assert "non-repo -> exit 0 (allow)"    ((Invoke-Guard (@{ cwd = $plain } | ConvertTo-Json -Compress)) -eq 0)
Assert "garbled stdin -> exit 0 (allow)" ((Invoke-Guard 'not json at all') -eq 0)

Write-Host "Save-WipSnapshot (auto-compaction snapshot)"

$w = New-TempDir; $cleanup += $w; Initialize-Repo $w
Set-Content -LiteralPath (Join-Path $w 'a.txt') -Value 'edited' -Encoding UTF8
Set-Content -LiteralPath (Join-Path $w 'new file.txt') -Value 'brand new' -Encoding UTF8
Set-Content -LiteralPath (Join-Path $w 'staged.txt') -Value 'staged' -Encoding UTF8
git -C $w add -- staged.txt | Out-Null
Set-Content -LiteralPath (Join-Path $w '.gitignore') -Value 'secret.env' -Encoding UTF8
Set-Content -LiteralPath (Join-Path $w 'secret.env') -Value 'TOKEN=x' -Encoding UTF8
[IO.File]::WriteAllBytes((Join-Path $w 'big.bin'), [byte[]]::new(2KB))
$statusBefore = (git -C $w status --porcelain) -join "`n"
$headBefore = git -C $w rev-parse HEAD
$state = New-TempDir; $cleanup += $state

$snap = Save-WipSnapshot -RepoRoot $w -SessionId 'sess-1' -MaxUntrackedBytes 1KB
Assert "snapshot -> ref created"        ($snap.Ref -like 'refs/grimdex-wip/*')
Assert "snapshot -> ref resolves"       ((git -C $w rev-parse $snap.Ref) -eq $snap.Sha)
Assert "snapshot -> parent is HEAD"     ((git -C $w rev-parse "$($snap.Sha)^") -eq $headBefore)
Assert "snapshot -> edit captured"      ((git -C $w show "$($snap.Sha):a.txt").Trim() -eq 'edited')
Assert "snapshot -> untracked captured" ((git -C $w show "$($snap.Sha):new file.txt").Trim() -eq 'brand new')
Assert "snapshot -> staged captured"    ((git -C $w show "$($snap.Sha):staged.txt").Trim() -eq 'staged')
git -C $w cat-file -e "$($snap.Sha):secret.env" 2>$null
Assert "snapshot -> ignored file not captured" ($LASTEXITCODE -ne 0)
git -C $w cat-file -e "$($snap.Sha):big.bin" 2>$null
Assert "snapshot -> oversize untracked skipped" ($LASTEXITCODE -ne 0 -and $snap.Skipped -contains 'big.bin')
Assert "snapshot -> worktree + index untouched" (((git -C $w status --porcelain) -join "`n") -eq $statusBefore)
Assert "snapshot -> HEAD/branch untouched" ((git -C $w rev-parse HEAD) -eq $headBefore)
Assert "snapshot -> note written"       (Test-Path -LiteralPath $snap.Note)
$noteText = Get-Content -Raw -LiteralPath $snap.Note
Assert "note -> names the ref and restore" ($noteText.Contains($snap.Ref) -and $noteText.Contains('restore --source='))
Assert "note -> lists the oversize file" ($noteText.Contains('big.bin'))

$cs = Save-WipSnapshot -RepoRoot $clean
Assert "clean repo -> no snapshot ref"  ($null -eq $cs.Ref)
Assert "non-repo -> null"               ($null -eq (Save-WipSnapshot -RepoRoot $plain))

# retention: only the newest -Keep refs survive
1..3 | ForEach-Object { Save-WipSnapshot -RepoRoot $w -Keep 2 -Now ((Get-Date).AddMinutes($_)) | Out-Null }
Assert "retention -> keeps 2 refs" (@(git -C $w for-each-ref refs/grimdex-wip/).Count -eq 2)

# notice round-trip: shown once
$lines = @(Format-WipNotice -Results @($snap, $cs))
Assert "notice -> one line for the dirty repo" ($lines.Count -eq 1 -and $lines[0].Contains($snap.Ref))
[void](Write-WipPending -SessionId 'sess-1' -Lines $lines -StateDir $state)
$t1 = Read-WipPending -SessionId 'sess-1' -StateDir $state
$t2 = Read-WipPending -SessionId 'sess-1' -StateDir $state
Assert "notice -> read returns text" ($t1 -and $t1.Contains($snap.Ref))
Assert "notice -> second read empty" ($null -eq $t2)

# transcript discovery
$tx = Join-Path $state 't.jsonl'
Set-Content -LiteralPath $tx -Value ('{"input":{"file_path":"' + (Join-Path $w 'a.txt') + '"}}') -Encoding UTF8
$roots = @(Get-TranscriptRepoRoots -TranscriptPath $tx)
Assert "transcript -> finds the edited repo" ($roots.Count -eq 1 -and $roots[0] -eq (git -C $w rev-parse --show-toplevel))
Add-Content -LiteralPath $tx -Value ('{"input":{"command":"cd ' + $ahead + ' && git status"}}') -Encoding UTF8
$roots = @(Get-TranscriptRepoRoots -TranscriptPath $tx)
Assert "transcript -> finds a repo from a shell cd" ($roots.Count -eq 2 -and $roots -contains (git -C $ahead rev-parse --show-toplevel))

Write-Host "precompact-snapshot.ps1 / postcompact-wip-notice.ps1 (hooks never block)"
$snapHook = Join-Path $PSScriptRoot 'precompact-snapshot.ps1'
$noticeHook = Join-Path $PSScriptRoot 'postcompact-wip-notice.ps1'
@{ cwd = $plain; trigger = 'auto' } | ConvertTo-Json -Compress | pwsh -NoProfile -File $snapHook | Out-Null
Assert "snapshot hook, non-repo -> exit 0" ($LASTEXITCODE -eq 0)
Push-Location $plain   # garbled input falls back to the working folder; keep that a non-repo
'garbage' | pwsh -NoProfile -File $snapHook | Out-Null
Assert "snapshot hook, garbled -> exit 0" ($LASTEXITCODE -eq 0)
Pop-Location
$out = @{ cwd = $w; trigger = 'auto'; session_id = "hooktest-$PID" } | ConvertTo-Json -Compress | pwsh -NoProfile -File $snapHook
Assert "snapshot hook, dirty -> exit 0 + reports" ($LASTEXITCODE -eq 0 -and ($out -join "`n").Contains('refs/grimdex-wip/'))
$n = @{ session_id = "hooktest-$PID"; source = 'compact' } | ConvertTo-Json -Compress | pwsh -NoProfile -File $noticeHook
Assert "notice hook -> additionalContext" ($LASTEXITCODE -eq 0 -and ($n | ConvertFrom-Json).hookSpecificOutput.additionalContext.Contains('refs/grimdex-wip/'))
$n2 = @{ session_id = "hooktest-$PID"; source = 'compact' } | ConvertTo-Json -Compress | pwsh -NoProfile -File $noticeHook
Assert "notice hook -> silent second time" ($LASTEXITCODE -eq 0 -and -not $n2)

foreach ($d in $cleanup) { Remove-Item -Recurse -Force $d -ErrorAction SilentlyContinue }

if ($script:fail) { Write-Host "`n$script:fail FAILED" -ForegroundColor Red; exit 1 }
else { Write-Host "`nAll passed" -ForegroundColor Green }
