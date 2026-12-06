# Used by `deskbox-win.sh run`: fetch the synced source tar, unpack it, run the command in it.
#   run.ps1 <tar-url> <dest-dir> <workdir-relative-to-dest> <cmd> [args...]
$ErrorActionPreference = 'Stop'
$url, $dest, $wd, $cmd = $args[0], $args[1], $args[2], $args[3]
$rest = if ($args.Count -gt 4) { $args[4..($args.Count - 1)] } else { @() }
New-Item -ItemType Directory -Force $dest | Out-Null
$tar = Join-Path $env:TEMP 'rv-src.tar'
curl.exe -fsS -o $tar $url; if ($LASTEXITCODE) { exit $LASTEXITCODE }
tar.exe -xf $tar -C $dest; if ($LASTEXITCODE) { exit $LASTEXITCODE }
Remove-Item $tar
Set-Location (Join-Path $dest $wd)
& $cmd @rest
exit $LASTEXITCODE
