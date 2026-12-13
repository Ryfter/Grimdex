Set-StrictMode -Version Latest

# precompact-lib.ps1 — the closeout-state check behind the PreCompact hook.
# Pure-ish: inspects a git repo and reports whether the closeout ran (nothing uncommitted,
# nothing unpushed). No writes. Fail-safe by construction: anything it can't determine
# (missing git, not a repo, bad path) reports Clean=$true so the guard never blocks a compact
# on a false signal.

function Get-CloseoutStatus {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RepoRoot)

    $result = [pscustomobject]@{
        IsRepo = $false; Clean = $true; Uncommitted = 0; Unpushed = 0; Reason = $null
    }

    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { return $result }
    if (-not $RepoRoot -or -not (Test-Path -LiteralPath $RepoRoot)) { return $result }

    $inside = & git -C $RepoRoot rev-parse --is-inside-work-tree 2>$null
    if ($LASTEXITCODE -ne 0 -or "$inside" -ne 'true') { return $result }
    $result.IsRepo = $true

    $porcelain = & git -C $RepoRoot status --porcelain 2>$null
    $result.Uncommitted = @($porcelain | Where-Object { $_ -and $_.Trim() }).Count

    # Unpushed only counts when an upstream exists; a branch with no upstream can't be judged
    # (fail-safe: 0), so it never blocks purely for lack of a remote.
    $upstream = & git -C $RepoRoot rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>$null
    if ($LASTEXITCODE -eq 0 -and $upstream) {
        $ahead = & git -C $RepoRoot rev-list --count '@{u}..HEAD' 2>$null
        if ($LASTEXITCODE -eq 0 -and $ahead) { $result.Unpushed = [int]$ahead }
    }

    if ($result.Uncommitted -gt 0 -or $result.Unpushed -gt 0) {
        $result.Clean = $false
        $repoName = Split-Path $RepoRoot -Leaf
        $parts = @()
        if ($result.Uncommitted -gt 0) { $parts += "$($result.Uncommitted) uncommitted file(s)" }
        if ($result.Unpushed -gt 0)    { $parts += "$($result.Unpushed) unpushed commit(s)" }
        $result.Reason = "Closeout not complete before compact: '$repoName' has " +
            ($parts -join ' and ') +
            ". Save off (commit/push, capture decisions, update memory), then compact again."
    }
    return $result
}

# --- WIP snapshot before an automatic compaction -------------------------------------------
# The closeout guard blocks only the deliberate /compact. An automatic compaction (full context
# window, or an idle compaction) must never be blocked, so instead its unsaved work is written
# down: a snapshot commit of the working tree under refs/grimdex-wip/ (local only; a normal push
# never sends it) plus a markdown note in the repo's git dir. The real index, working tree and
# branches are never touched. the operator, 2026-12-06.

function Get-TranscriptRepoRoots {
    # Repos the session edited, read from Edit/Write file paths in its transcript.
    [CmdletBinding()]
    param([string]$TranscriptPath, [int]$Max = 10)
    if (-not $TranscriptPath -or -not (Test-Path -LiteralPath $TranscriptPath -PathType Leaf)) { return @() }
    $text = [IO.File]::ReadAllText($TranscriptPath)
    $dirs = [Collections.Generic.HashSet[string]]::new()
    foreach ($m in [regex]::Matches($text, '"file_path"\s*:\s*"((?:[^"\\]|\\.)+)"')) {
        $p = $m.Groups[1].Value -replace '\\\\', '\'
        $d = Split-Path -Parent $p
        if ($d) { [void]$dirs.Add($d) }
    }
    # Shell edits leave no file_path: also take `cd <dir>` and `git -C <dir>` targets.
    foreach ($m in [regex]::Matches($text, '(?:\bcd|\bgit -C)\s+[''\\"]*((?:~|/|[A-Za-z]:\\\\)[^\s''"\\;&|)]+)')) {
        $d = $m.Groups[1].Value -replace '\\\\', '\'
        if ($d.StartsWith('~')) { $d = $HOME + $d.Substring(1) }
        [void]$dirs.Add($d)
    }
    $roots = [Collections.Generic.List[string]]::new()
    foreach ($d in $dirs) {
        if (-not (Test-Path -LiteralPath $d -PathType Container)) { continue }
        $top = & git -C $d rev-parse --show-toplevel 2>$null
        if ($LASTEXITCODE -eq 0 -and $top -and -not $roots.Contains($top)) { $roots.Add($top) }
        if ($roots.Count -ge $Max) { break }
    }
    return @($roots)
}

function Save-WipSnapshot {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$RepoRoot,
        [string]$Trigger = 'auto',
        [string]$SessionId,
        [string]$TranscriptPath,
        [long]$MaxUntrackedBytes = 5MB,
        [int]$Keep = 20,
        [datetime]$Now = (Get-Date)
    )
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { return $null }
    if (-not (Test-Path -LiteralPath $RepoRoot)) { return $null }
    $top = & git -C $RepoRoot rev-parse --show-toplevel 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $top) { return $null }

    $status = Get-CloseoutStatus -RepoRoot $top
    $result = [pscustomobject]@{
        Repo = $top; Uncommitted = $status.Uncommitted; Unpushed = $status.Unpushed
        Ref = $null; Sha = $null; Note = $null; Skipped = @()
    }
    if ($status.Uncommitted -eq 0) { return $result }

    $gitDir = & git -C $top rev-parse --absolute-git-dir
    $head = & git -C $top rev-parse --verify -q HEAD 2>$null
    if ($LASTEXITCODE -ne 0) { $head = $null }
    $branch = & git -C $top rev-parse --abbrev-ref HEAD 2>$null
    $porcelain = @(& git -C $top status --porcelain)

    $tmpIndex = Join-Path ([IO.Path]::GetTempPath()) ("grimdex-wip-" + [guid]::NewGuid().ToString('N') + '.index')
    $listFile = "$tmpIndex.list"
    $oldIndex = $env:GIT_INDEX_FILE
    try {
        $realIndex = Join-Path $gitDir 'index'
        if (Test-Path -LiteralPath $realIndex) { Copy-Item -LiteralPath $realIndex -Destination $tmpIndex }
        $env:GIT_INDEX_FILE = $tmpIndex
        if (-not (Test-Path -LiteralPath $tmpIndex)) {
            if ($head) { & git -C $top read-tree $head } else { & git -C $top read-tree --empty }
        }
        & git -C $top add -u -- . 2>$null | Out-Null

        $untracked = @((& git -C $top -c core.quotepath=off ls-files --others --exclude-standard -z) -split "`0" | Where-Object { $_ })
        $take = [Collections.Generic.List[string]]::new()
        $skipped = [Collections.Generic.List[string]]::new()
        foreach ($u in $untracked) {
            $full = Join-Path $top $u
            $len = (Get-Item -LiteralPath $full -Force -ErrorAction SilentlyContinue)?.Length
            if ($null -ne $len -and $len -gt $MaxUntrackedBytes) { $skipped.Add($u) } else { $take.Add($u) }
        }
        if ($take.Count) {
            [IO.File]::WriteAllText($listFile, ($take -join "`0"))
            & git -C $top --literal-pathspecs add --pathspec-from-file=$listFile --pathspec-file-nul 2>$null | Out-Null
        }
        $tree = & git -C $top write-tree
        if ($LASTEXITCODE -ne 0 -or -not $tree) { return $result }
        $msg = "WIP snapshot before $Trigger compaction ($($Now.ToString('yyyy-MM-dd HH:mm')))"
        $ident = @('-c', 'user.name=Grimdex WIP snapshot', '-c', 'user.email=grimdex-wip', '-c', 'commit.gpgsign=false')
        $sha = if ($head) { & git -C $top @ident commit-tree $tree -p $head -m $msg } else { & git -C $top @ident commit-tree $tree -m $msg }
        if ($LASTEXITCODE -ne 0 -or -not $sha) { return $result }
    } finally {
        if ($null -eq $oldIndex) { Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue } else { $env:GIT_INDEX_FILE = $oldIndex }
        Remove-Item -LiteralPath $tmpIndex, $listFile -Force -ErrorAction SilentlyContinue
    }

    $stamp = $Now.ToString('yyyyMMdd-HHmmss')
    $ref = "refs/grimdex-wip/$stamp-$($sha.Substring(0, 7))"
    & git -C $top update-ref $ref $sha
    $stat = if ($head) { @(& git -C $top diff --stat $head $sha) } else { @(& git -C $top show --stat --format= $sha) }

    $noteDir = Join-Path $gitDir 'grimdex-wip'
    New-Item -ItemType Directory -Force -Path $noteDir | Out-Null
    $note = Join-Path $noteDir "$stamp.md"
    $bt = [char]96
    $headShort = if ($head) { $head.Substring(0, 7) } else { '(none)' }
    $sessionText = if ($SessionId) { $SessionId } else { '(unknown)' }
    $transcriptText = if ($TranscriptPath) { "$bt$TranscriptPath$bt" } else { '(unknown)' }
    $lines = @(
        "# WIP snapshot before $Trigger compaction, $($Now.ToString('yyyy-MM-dd HH:mm zzz'))"
        ''
        "- Repo: $bt$top$bt, branch $bt$branch$bt, HEAD $bt$headShort$bt"
        "- Snapshot: $bt$ref$bt ($bt$($sha.Substring(0, 7))$bt). Local only; a normal push does not send it."
        "- Session: $sessionText; transcript: $transcriptText"
        "- Unpushed commits on the branch: $($status.Unpushed)"
        ''
        '## Uncommitted at compaction'
        '```'
        $porcelain
        '```'
        ''
        '## Diff stat vs HEAD'
        '```'
        $stat
        '```'
        ''
        '## Not captured'
        '- Git-ignored files.'
    )
    if ($skipped.Count) {
        $skipList = ($skipped | ForEach-Object { "$bt$_$bt" }) -join ', '
        $lines += "- Untracked files over $([math]::Round($MaxUntrackedBytes / 1MB, 2)) MB: $skipList"
    }
    $lines += @(
        ''
        '## Restore'
        "- See it: ${bt}git -C '$top' diff HEAD $ref$bt"
        "- One file: ${bt}git -C '$top' restore --source=$ref -- <path>$bt"
        "- Everything: ${bt}git -C '$top' restore --source=$ref --worktree -- .$bt"
        "- Done with it: ${bt}git -C '$top' update-ref -d $ref$bt"
    )
    [IO.File]::WriteAllLines($note, [string[]]$lines)

    # Keep the newest $Keep snapshots (refs and notes).
    $all = @(& git -C $top for-each-ref --sort=-refname --format='%(refname)' refs/grimdex-wip/)
    foreach ($old in ($all | Select-Object -Skip $Keep)) {
        & git -C $top update-ref -d $old
        $oldNote = Join-Path $noteDir ((($old -split '/')[-1] -split '-')[0..1] -join '-')
        Remove-Item -LiteralPath "$oldNote.md" -ErrorAction SilentlyContinue
    }

    $result.Ref = $ref; $result.Sha = $sha; $result.Note = $note; $result.Skipped = @($skipped)
    return $result
}

function Format-WipNotice {
    # One line per repo for the agent after compaction (and for the pending file).
    param([object[]]$Results)
    $lines = foreach ($r in $Results) {
        if ($r.Ref) {
            "- $($r.Repo): $($r.Uncommitted) uncommitted file(s) saved as $($r.Ref); note: $($r.Note)" +
                $(if ($r.Unpushed) { "; plus $($r.Unpushed) unpushed commit(s)" } else { '' })
        } elseif ($r.Unpushed) {
            "- $($r.Repo): $($r.Unpushed) unpushed commit(s), nothing uncommitted"
        }
    }
    return @($lines | Where-Object { $_ })
}

function Get-WipStateDir {
    param([string]$StateDir)
    if ($StateDir) { return $StateDir }
    return (Join-Path $HOME '.claude' 'grimdex-wip')
}

function Write-WipPending {
    param([string]$SessionId, [string[]]$Lines, [string]$StateDir)
    if (-not $Lines -or -not $Lines.Count) { return $null }
    $dir = Get-WipStateDir -StateDir $StateDir
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $id = if ($SessionId) { $SessionId -replace '[^\w.-]', '_' } else { 'unknown' }
    $file = Join-Path $dir "pending-$id.txt"
    [IO.File]::AppendAllLines($file, $Lines)
    return $file
}

function Read-WipPending {
    # Returns the notice text for the session and clears it, so it is shown once.
    param([string]$SessionId, [string]$StateDir)
    $dir = Get-WipStateDir -StateDir $StateDir
    $id = if ($SessionId) { $SessionId -replace '[^\w.-]', '_' } else { 'unknown' }
    $file = Join-Path $dir "pending-$id.txt"
    if (-not (Test-Path -LiteralPath $file)) { return $null }
    $body = @([IO.File]::ReadAllLines($file) | Where-Object { $_ })
    Remove-Item -LiteralPath $file -Force
    if (-not $body.Count) { return $null }
    return (@(
        'Before the automatic compaction that just ran, Grimdex saved the unsaved work it found:'
        $body
        'Nothing was committed or pushed. Before new work, tell the operator, then commit (explicit paths) and push, or restore from the snapshot ref. Each note has the restore commands.'
    ) -join "`n")
}
