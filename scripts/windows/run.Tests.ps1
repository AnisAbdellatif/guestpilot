# Pester 3.x (ships with Windows PowerShell): Invoke-Pester scripts\windows\run.Tests.ps1
# curl.exe reads file:// URLs, so run.ps1 is tested without a server.
$script:run = Join-Path $PSScriptRoot 'run.ps1'

function New-Tar($root, $files) { # tar of {relative path -> content} plus the manifest listing them
    $src = Join-Path $root 'src'; New-Item -ItemType Directory -Force $src | Out-Null
    foreach ($f in $files.Keys) {
        $p = Join-Path $src $f; New-Item -ItemType Directory -Force (Split-Path $p) | Out-Null
        Set-Content -LiteralPath $p -Value $files[$f]
    }
    Set-Content -LiteralPath (Join-Path $src '.rv-files-all') -Value (@($files.Keys | Sort-Object) + @('.rv-files-all'))
    $tar = Join-Path $root ([guid]::NewGuid().ToString() + '.tar')
    tar.exe -cf $tar -C $src .
    Remove-Item -Recurse -Force $src
    'file:///' + ($tar -replace '\\', '/')
}

function Invoke-Run($url, $dest, $cmd, $argv) {
    $out = & powershell.exe -NoProfile -File $script:run $url $dest '.' $cmd @argv 2>&1
    [pscustomobject]@{ Code = $LASTEXITCODE; Out = ($out -join "`n") }
}

Describe 'run.ps1' {
    BeforeEach {
        $script:root = Join-Path $env:TEMP ('rv-pester-' + [guid]::NewGuid())
        New-Item -ItemType Directory -Force $script:root | Out-Null
        $script:dest = Join-Path $script:root 'dest'
    }
    AfterEach { Remove-Item -Recurse -Force $script:root -ErrorAction SilentlyContinue }

    It 'passes the exit code through' {
        $r = Invoke-Run (New-Tar $script:root @{ 'a.txt' = 'x' }) $script:dest 'cmd.exe' @('/c', 'exit 3')
        $r.Code | Should Be 3
    }

    It 'runs in the unpacked tree' {
        $r = Invoke-Run (New-Tar $script:root @{ 'a.txt' = 'hello' }) $script:dest 'cmd.exe' @('/c', 'type a.txt')
        $r.Code | Should Be 0
        $r.Out | Should Match 'hello'
    }

    It 'deletes files that left the manifest, keeps the rest' {
        Invoke-Run (New-Tar $script:root @{ 'keep.txt' = '1'; 'sub\gone.txt' = '2' }) $script:dest 'cmd.exe' @('/c', 'exit 0') | Out-Null
        Invoke-Run (New-Tar $script:root @{ 'keep.txt' = '1' }) $script:dest 'cmd.exe' @('/c', 'exit 0') | Out-Null
        Test-Path (Join-Path $script:dest 'keep.txt') | Should Be $true
        Test-Path (Join-Path $script:dest 'sub\gone.txt') | Should Be $false
    }

    It 'never deletes outside the destination (.. and rooted paths in the old manifest)' {
        $victim = Join-Path $script:root 'victim.txt'; Set-Content $victim 'precious'
        $dest = $script:dest; New-Item -ItemType Directory -Force $dest | Out-Null
        Set-Content -LiteralPath (Join-Path $dest '.rv-files-all') -Value @('..\victim.txt', $victim, '.rv-files-all')
        Invoke-Run (New-Tar $script:root @{ 'a.txt' = 'x' }) $dest 'cmd.exe' @('/c', 'exit 0') | Out-Null
        Test-Path $victim | Should Be $true
    }

    It 'fails when the tar cannot be fetched' {
        $r = Invoke-Run 'file:///C:/nonexistent/none.tar' $script:dest 'cmd.exe' @('/c', 'exit 0')
        $r.Code | Should Not Be 0
    }
}
