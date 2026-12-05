# Runs once as the auto-logged-in admin, from the UNATTEND CD (see scripts/deskbox-win.sh).
# Installs the virtio drivers + QEMU guest agent (so the host's vm_exec works), makes the desktop stay unlocked and awake,
# then writes the ready marker the host polls for. Log: C:\ProgramData\deskbox-win\setup.log
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$state = 'C:\ProgramData\deskbox-win'
New-Item -ItemType Directory -Force $state | Out-Null
Start-Transcript -Path "$state\setup.log" -Append | Out-Null

if (Test-Path "$state\ready") { Write-Host 'already set up'; Stop-Transcript | Out-Null; exit 0 }

# 1. virtio drivers + qemu-ga (needs the org.qemu.guest_agent.0 channel, which the VM has)
$tools = Join-Path $root 'virtio-win-guest-tools.exe'
if (Test-Path $tools) {
  $p = Start-Process -Wait -PassThru -FilePath $tools -ArgumentList '/install', '/quiet', '/norestart'
  Write-Host "virtio-win-guest-tools exit code: $($p.ExitCode)"
} else { Write-Host "missing $tools" }
Set-Service -Name QEMU-GA -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name QEMU-GA -ErrorAction SilentlyContinue
Get-Service QEMU-GA -ErrorAction SilentlyContinue | Format-Table -AutoSize | Out-String | Write-Host

# 2. stay logged in, awake and unlocked (the helper needs an active, unlocked session)
$wl = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
Set-ItemProperty $wl AutoAdminLogon 1
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /hibernate off
New-Item -Force 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' | Out-Null
Set-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' NoLockScreen 1 -Type DWord
New-Item -Force 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\System' | Out-Null
Set-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\System' DisableLockWorkstation 1 -Type DWord

# the helper links VCRUNTIME140.dll, which Tiny11 strips from System32 (-> 0xC0000135); Windows keeps a copy under HealthAttestationClient
if (-not (Test-Path "$env:windir\System32\vcruntime140.dll")) {
  Copy-Item "$env:windir\System32\HealthAttestationClient\vcruntime140.dll" "$env:windir\vcruntime140.dll" -Force -ErrorAction SilentlyContinue
}

# Smart App Control in evaluation mode makes every MSI wait exactly 120 s (software restriction policy check); VS Build Tools has ~69
$ci = 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy'
if ((Get-ItemProperty $ci -ErrorAction SilentlyContinue).VerifiedAndReputablePolicyState -ne 0) {
  Set-ItemProperty $ci VerifiedAndReputablePolicyState 0 -Type DWord -ErrorAction SilentlyContinue
  cmd /c 'CiTool --refresh <nul' 2>&1 | Out-Null  # CiTool ends with "Press Enter to Continue"
}

# 3. what package tooling survived the Tiny11 debloat (the host reads this from the log)
foreach ($c in 'winget', 'choco', 'scoop', 'curl.exe', 'pwsh') {
  Write-Host ("{0}: {1}" -f $c, [bool](Get-Command $c -ErrorAction SilentlyContinue))
}

# 4. done; reboot once so the drivers and policies apply cleanly (auto-logon brings the desktop back)
Set-Content "$state\ready" (Get-Date -Format o)
Stop-Transcript | Out-Null
shutdown /r /t 10 /c "deskbox-win setup finished"
