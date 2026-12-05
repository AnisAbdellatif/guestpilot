# Trims a Tiny11 guest for unattended dev/test use: power plan, telemetry, background services and tasks, file-system
# overhead, Defender scan cost. Run elevated as the logged-in admin (scripts/deskbox-win.sh tools). Idempotent; every step
# is best-effort. Deliberately keeps: Windows Installer, AppX/ClipSVC/InstallService (winget), BITS, UAC and Defender itself.
# Log: C:\ProgramData\deskbox-win\optimize.log
$ErrorActionPreference = 'Continue'
$state = 'C:\ProgramData\deskbox-win'
New-Item -ItemType Directory -Force $state | Out-Null
Start-Transcript -Path "$state\optimize.log" -Append | Out-Null

function Reg($path, $name, $value, $type = 'DWord') {
  try { if (-not (Test-Path $path)) { New-Item -Force $path | Out-Null }; Set-ItemProperty -Path $path -Name $name -Value $value -Type $type } catch { Write-Host "reg $path\$name failed: $_" }
}

# power: always-on, high performance
powercfg /setactive SCHEME_MIN 2>&1 | Out-Null
powercfg /change standby-timeout-ac 0; powercfg /change monitor-timeout-ac 0; powercfg /hibernate off

# telemetry, consumer content, error reporting, news/widgets, OneDrive, delivery optimization, auto-update restarts
$pol = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows'
Reg "$pol\DataCollection" AllowTelemetry 0
Reg "$pol\CloudContent" DisableWindowsConsumerFeatures 1
Reg "$pol\CloudContent" DisableSoftLanding 1
Reg "$pol\Windows Error Reporting" Disabled 1
Reg "$pol\Windows Search" AllowCortana 0
Reg "$pol\OneDrive" DisableFileSyncNGSC 1
Reg "$pol\DeliveryOptimization" DODownloadMode 0
Reg "$pol\WindowsUpdate\AU" NoAutoRebootWithLoggedOnUsers 1
Reg "$pol\GameDVR" AllowGameDVR 0
Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Dsh' AllowNewsAndInterests 0
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager' SilentInstalledAppsEnabled 0
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager' SubscribedContent-338388Enabled 0
Reg 'HKCU:\System\GameConfigStore' GameDVR_Enabled 0

# more privacy/background tweaks taken from Chris Titus's WinUtil config (tweaks.json, "Essential Tweaks"); we copy the settings, we do not run the tool
Reg "$pol\System" EnableActivityFeed 0
Reg "$pol\System" PublishUserActivities 0
Reg "$pol\System" UploadUserActivities 0
Reg "$pol\Device Metadata" PreventDeviceMetadataFromNetwork 1
Reg 'HKLM:\SYSTEM\Maps' AutoUpdateEnabled 0
Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager' DisableWpbtExecution 1
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo' Enabled 0
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Privacy' TailoredExperiencesWithDiagnosticDataEnabled 0
Reg 'HKCU:\Software\Microsoft\InputPersonalization' RestrictImplicitInkCollection 1
Reg 'HKCU:\Software\Microsoft\InputPersonalization' RestrictImplicitTextCollection 1
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced' Start_TrackProgs 0
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced\TaskbarDeveloperSettings' TaskbarEndTask 1

# visual effects: best performance
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\VisualEffects' VisualFXSetting 2
Reg 'HKCU:\Control Panel\Desktop\WindowMetrics' MinAnimate '0' String
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced' TaskbarAnimations 0
Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize' EnableTransparency 0

# services: off for good (Windows Update stays manual, so winget and manual updates keep working)
$off = 'DiagTrack', 'dmwappushservice', 'SysMain', 'WSearch', 'MapsBroker', 'lfsvc', 'RetailDemo', 'WerSvc', 'Fax', 'XblAuthManager',
       'XblGameSave', 'XboxNetApiSvc', 'XboxGipSvc', 'DoSvc', 'WMPNetworkSvc', 'PcaSvc', 'diagsvc', 'TrkWks', 'CscService', 'SharedAccess'
foreach ($s in $off) {
  if (Get-Service $s -ErrorAction SilentlyContinue) {
    Stop-Service $s -Force -ErrorAction SilentlyContinue
    Set-Service $s -StartupType Disabled -ErrorAction SilentlyContinue
    Write-Host "disabled service $s"
  }
}
foreach ($s in 'wuauserv', 'UsoSvc', 'WaaSMedicSvc') {
  if (Get-Service $s -ErrorAction SilentlyContinue) { Set-Service $s -StartupType Manual -ErrorAction SilentlyContinue; Stop-Service $s -Force -ErrorAction SilentlyContinue }
}
Reg 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' NoAutoUpdate 1

# scheduled tasks that only collect data or do background upkeep
$tasks = '\Microsoft\Windows\Application Experience\Microsoft Compatibility Appraiser', '\Microsoft\Windows\Application Experience\ProgramDataUpdater',
         '\Microsoft\Windows\Application Experience\StartupAppTask', '\Microsoft\Windows\Customer Experience Improvement Program\Consolidator',
         '\Microsoft\Windows\Customer Experience Improvement Program\UsbCeip', '\Microsoft\Windows\DiskDiagnostic\Microsoft-Windows-DiskDiagnosticDataCollector',
         '\Microsoft\Windows\Windows Error Reporting\QueueReporting', '\Microsoft\Windows\Maps\MapsUpdateTask', '\Microsoft\Windows\Defrag\ScheduledDefrag',
         '\Microsoft\Windows\Feedback\Siuf\DmClient', '\Microsoft\Windows\Autochk\Proxy'
foreach ($t in $tasks) { schtasks /Change /TN $t /Disable 2>&1 | Out-Null }

# file system: no last-access stamps, no 8.3 names, no reserved storage
fsutil behavior set disablelastaccess 1 | Out-Null
fsutil behavior set disable8dot3 1 | Out-Null
dism /Online /Set-ReservedStorageState /State:Disabled 2>&1 | Out-Null

# Defender stays on; exclude the build trees and toolchain processes (cargo/rustc/link/cl scans dominate build time) and stop cloud lookups
if ((Get-Service WinDefend -ErrorAction SilentlyContinue).Status -ne 'Running') { Write-Host 'Defender not running (Tiny11 removes it): skipping exclusions' } else { try {
  foreach ($p in 'C:\dev', "$env:USERPROFILE\.cargo", "$env:USERPROFILE\.rustup", "$env:USERPROFILE\.cache\uv", "$env:LOCALAPPDATA\uv", "$env:USERPROFILE\.pub-cache", "$env:LOCALAPPDATA\Pub\Cache") {
    Add-MpPreference -ExclusionPath $p
  }
  foreach ($x in 'cargo.exe', 'rustc.exe', 'link.exe', 'cl.exe', 'clang.exe', 'lld-link.exe', 'ninja.exe', 'cmake.exe', 'dart.exe', 'node.exe', 'git.exe') { Add-MpPreference -ExclusionProcess $x }
  Set-MpPreference -MAPSReporting Disabled -SubmitSamplesConsent NeverSend
} catch { Write-Host "defender tuning failed: $_" } }

Write-Host 'optimize done'
Stop-Transcript | Out-Null
