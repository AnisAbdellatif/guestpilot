# Used by `deskbox-win.sh run`: fetch the synced source tar, unpack it, run the command in it.
#   run.ps1 <tar-url> <dest-dir> <workdir-relative-to-dest> <cmd> [args...]
$ErrorActionPreference = 'Stop'
$url, $dest, $wd, $cmd = $args[0], $args[1], $args[2], $args[3]
$rest = if ($args.Count -gt 4) { $args[4..($args.Count - 1)] } else { @() }
New-Item -ItemType Directory -Force $dest | Out-Null
$manifest = Join-Path $dest '.rv-files-all'
$old = @()
if (Test-Path -LiteralPath $manifest) {
    $old = @(Get-Content -LiteralPath $manifest -Encoding UTF8 | Where-Object { $_ -ne '' })
}
$tar = Join-Path $env:TEMP 'rv-src.tar'
curl.exe -fsS -o $tar $url; if ($LASTEXITCODE) { exit $LASTEXITCODE }
tar.exe -xf $tar -C $dest; if ($LASTEXITCODE) { exit $LASTEXITCODE }
Remove-Item -LiteralPath $tar
if ($old.Count -gt 0) {
    $new = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    if (Test-Path -LiteralPath $manifest) {
        foreach ($line in (Get-Content -LiteralPath $manifest -Encoding UTF8)) {
            if ($line -ne '') { [void]$new.Add($line) }
        }
    }
    $destFull = [System.IO.Path]::GetFullPath($dest).TrimEnd('\', '/') + '\'
    foreach ($rel in $old) {
        if ($new.Contains($rel)) { continue }
        if ([System.IO.Path]::IsPathRooted($rel) -or $rel -match '^[A-Za-z]:' -or (($rel -split '[/\\]') -contains '..')) {
            continue
        }
        $target = [System.IO.Path]::GetFullPath((Join-Path $destFull $rel))
        if (-not $target.StartsWith($destFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            continue
        }
        if (Test-Path -LiteralPath $target -PathType Leaf) {
            Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue
        }
    }
}
Set-Location (Join-Path $dest $wd)
& $cmd @rest
exit $LASTEXITCODE
