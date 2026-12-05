# Installs the dev toolchain on the Windows deskbox (mirrors the Linux deskbox VM) with winget, as the logged-in admin:
# run it elevated through guestpilot (scripts/deskbox-win.sh tools). Idempotent; keeps going when one package fails.
# Log: C:\ProgramData\deskbox-win\devtools.log. Exit code 1 lists what failed.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$state = 'C:\ProgramData\deskbox-win'
New-Item -ItemType Directory -Force $state | Out-Null
Start-Transcript -Path "$state\devtools.log" -Append | Out-Null

function Sync-Path { $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') }
Sync-Path
$failed = @()

function Install-Pkg($id, $override) {
  Write-Host "== $id"
  $a = @('install', '--id', $id, '-e', '--source', 'winget', '--silent', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
  if ($override) { $a += @('--override', $override) }
  & winget @a
  # 0x8A15002B (no applicable update) and 0x8A150061 (already installed) are fine
  if ($LASTEXITCODE -notin 0, -1978335189, -1978335135) { $script:failed += "$id ($LASTEXITCODE)" }
  Sync-Path
}

# symlinks without elevation (Flutter, git), long paths (node_modules, cargo)
New-Item -Force 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock' | Out-Null
Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock' AllowDevelopmentWithoutDevLicense 1 -Type DWord
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' LongPathsEnabled 1 -Type DWord

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { Write-Host 'winget missing'; Stop-Transcript | Out-Null; exit 1 }

# newest PowerShell first, then the build tools (the slow one), then the rest
Install-Pkg 'Microsoft.PowerShell'
Install-Pkg 'Git.Git'
# MSVC + Windows SDK + CMake: what Rust (msvc target), Flutter desktop and the helper build need
Install-Pkg 'Microsoft.VisualStudio.2022.BuildTools' ('--quiet --wait --norestart --add Microsoft.VisualStudio.Component.VC.Tools.x86.x64 ' +
  '--add Microsoft.VisualStudio.Component.Windows11SDK.22621 --add Microsoft.VisualStudio.Component.VC.CMake.Project')
Install-Pkg 'Rustlang.Rustup'
Install-Pkg 'Kitware.CMake'
Install-Pkg 'Ninja-build.Ninja'
Install-Pkg 'LLVM.LLVM'
Install-Pkg 'astral-sh.uv'
Install-Pkg 'OpenJS.NodeJS.LTS'
Install-Pkg 'GitHub.cli'
Install-Pkg 'BurntSushi.ripgrep.MSVC'
Install-Pkg 'jqlang.jq'
Install-Pkg '7zip.7zip'

# the LLVM installer does not put itself on PATH
$llvm = 'C:\Program Files\LLVM\bin'
$mp = [Environment]::GetEnvironmentVariable('Path', 'Machine')
if ((Test-Path $llvm) -and $mp -notlike "*$llvm*") { [Environment]::SetEnvironmentVariable('Path', "$mp;$llvm", 'Machine'); Sync-Path }

# git: long paths, and every directory trusted (the checkout is shared with the SYSTEM-side helper)
if (Get-Command git -ErrorAction SilentlyContinue) {
  git config --system core.longpaths true
  git config --system --add safe.directory '*'
}

# Rust: stable msvc toolchain with clippy and rustfmt
$rustup = Get-Command rustup -ErrorAction SilentlyContinue
if ($rustup) {
  rustup default stable-x86_64-pc-windows-msvc
  rustup component add clippy rustfmt
} elseif (Get-Command rustup-init -ErrorAction SilentlyContinue) {
  rustup-init -y --default-toolchain stable --profile default
} else { $failed += 'rust toolchain (no rustup)' }

# Flutter: shallow stable clone, machine PATH
if (-not (Test-Path 'C:\dev\flutter\bin\flutter.bat') -and (Get-Command git -ErrorAction SilentlyContinue)) {
  New-Item -ItemType Directory -Force 'C:\dev' | Out-Null
  git clone --depth 1 -b stable https://github.com/flutter/flutter.git C:\dev\flutter
}
if (Test-Path 'C:\dev\flutter\bin\flutter.bat') {
  $mp = [Environment]::GetEnvironmentVariable('Path', 'Machine')
  if ($mp -notlike '*C:\dev\flutter\bin*') { [Environment]::SetEnvironmentVariable('Path', "$mp;C:\dev\flutter\bin", 'Machine') }
  Sync-Path
  flutter config --no-analytics --enable-windows-desktop
  flutter --version
} else { $failed += 'flutter' }

# Python 3.12 and the same tools as the Linux box, through uv
if (Get-Command uv -ErrorAction SilentlyContinue) {
  uv python install 3.12
  foreach ($t in 'maturin', 'ruff', 'mypy', 'pytest', 'build', 'twine', 'yt-dlp') { uv tool install $t; if ($LASTEXITCODE) { $failed += "uv tool $t" } }
  uv tool update-shell
} else { $failed += 'uv' }

Sync-Path
Write-Host '== versions'
foreach ($c in 'pwsh --version', 'git --version', 'rustc --version', 'cargo --version', 'cmake --version', 'ninja --version', 'clang --version',
               'uv --version', 'node --version', 'gh --version', 'rg --version', 'jq --version', 'flutter --version') {
  try { Write-Host ("{0}: {1}" -f $c.Split(' ')[0], ((Invoke-Expression "$c 2>&1" | Select-Object -First 1) -join '')) } catch { Write-Host ("{0}: MISSING" -f $c.Split(' ')[0]); $failed += $c.Split(' ')[0] }
}
if (-not (Test-Path "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe")) { $failed += 'vs build tools' }

if ($failed) { Write-Host ("FAILED: " + (($failed | Select-Object -Unique) -join ', ')); Stop-Transcript | Out-Null; exit 1 }
Write-Host 'devtools OK'
Stop-Transcript | Out-Null
