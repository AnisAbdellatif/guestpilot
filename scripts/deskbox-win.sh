#!/usr/bin/env bash
# Build the "deskbox win" VM on a libvirt host (run it ON the host, e.g. ts-homeserver): an unattended Windows 11
# (Tiny11) install with the QEMU guest agent, so guestpilot's libvirt backend and the Windows helper have a real guest.
#   scripts/deskbox-win.sh create     boot the installer unattended, wait for the guest agent and the ready marker
#   scripts/deskbox-win.sh helper     install the guestpilot Windows helper (needs src/guestpilot/bin/guestpilot-agent-x64.exe, or a release)
#   scripts/deskbox-win.sh tools [optimize.ps1|devtools.ps1]   optimize the guest (services, registry, Defender excludes) and install the dev toolchain + newest PowerShell
#   scripts/deskbox-win.sh run <slug> <dir> -- <cmd...>   run a command in the synced tree ~/build/<slug>/<dir> on the host, inside the guest (used by remote-verify.sh windows)
#   scripts/deskbox-win.sh snapshot   save a "provisioned" restore point (disk clone); revert restores it
#   scripts/deskbox-win.sh status     VM state, guest agent, setup log tail
#   scripts/deskbox-win.sh destroy    remove the guest, its disk, the restore point and the unattend USB disk (keeps the cached virtio download)
# From another machine: LIBVIRT_DEFAULT_URI=qemu+ssh://ts-homeserver/system scripts/deskbox-win.sh helper|tools|snapshot|revert|status
# Env: DESKBOX_WIN_ISO  Windows ISO volume name in pool boot-scratch (tiny11-20261127-001354-x64.iso)
#      DESKBOX_WIN_NAME (deskbox-win), _RAM_MB (6144), _CPUS (4), _DISK_GB (80), _USER (dev)
# Needs virsh, virt-install, mkfs.vfat, uv, curl, python3, openssl, KVM, and your user in the libvirt group.
set -euo pipefail
NAME=${DESKBOX_WIN_NAME:-deskbox-win}
RAM=${DESKBOX_WIN_RAM_MB:-6144}; CPUS=${DESKBOX_WIN_CPUS:-4}; DISK=${DESKBOX_WIN_DISK_GB:-80}
WINUSER=${DESKBOX_WIN_USER:-dev}
ISO_VOL=${DESKBOX_WIN_ISO:-tiny11-20261127-001354-x64.iso}
ISO_POOL=boot-scratch
UNATTEND_VOL=$NAME-unattend.img
TOOLS_URL=https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/latest-virtio/virtio-win-guest-tools.exe
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$HOME/vm/$NAME
export LIBVIRT_DEFAULT_URI=${LIBVIRT_DEFAULT_URI:-qemu:///system}

# guest-exec through the QEMU guest agent; prints the exit code (agent must be up)
ga() { virsh qemu-agent-command "$NAME" "$1" 2>/dev/null; }
ga_exit() { # ga_exit <cmd.exe args...>
  local args pid out
  args=$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@")
  pid=$(ga "{\"execute\":\"guest-exec\",\"arguments\":{\"path\":\"C:\\\\Windows\\\\System32\\\\cmd.exe\",\"arg\":$args}}" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["return"]["pid"])') || return 1
  for _ in $(seq 20); do
    out=$(ga "{\"execute\":\"guest-exec-status\",\"arguments\":{\"pid\":$pid}}") || return 1
    python3 -c 'import json,sys; r=json.load(sys.stdin)["return"]; sys.exit(0 if r["exited"] else 1)' <<<"$out" && {
      python3 -c 'import json,sys; print(json.load(sys.stdin)["return"].get("exitcode", 1))' <<<"$out"; return 0; }
    sleep 1
  done
  return 1
}
agent_up() { ga '{"execute":"guest-ping"}' >/dev/null; }

destroy() {
  virsh destroy "$NAME" 2>/dev/null || true
  virsh undefine "$NAME" --snapshots-metadata --nvram --tpm 2>/dev/null || virsh undefine "$NAME" --snapshots-metadata --nvram 2>/dev/null || true
  virsh vol-delete "$NAME.qcow2" --pool default 2>/dev/null || true
  virsh vol-delete "$NAME-provisioned.qcow2" --pool default 2>/dev/null || true
  virsh vol-delete "$UNATTEND_VOL" --pool "$ISO_POOL" 2>/dev/null || true
  rm -rf "$WORK/unattend" "$WORK/password" "$WORK/unattend.img"
}

create() {
  virsh dominfo "$NAME" >/dev/null 2>&1 && { echo "$NAME exists; run destroy first" >&2; exit 1; }
  virsh pool-refresh "$ISO_POOL" >/dev/null
  virsh vol-info "$ISO_VOL" --pool "$ISO_POOL" >/dev/null || { echo "Windows ISO $ISO_VOL not in pool $ISO_POOL" >&2; exit 1; }
  mkdir -p "$WORK/unattend"; chmod 700 "$WORK"
  [ -s "$WORK/virtio-win-guest-tools.exe" ] || curl -fL --retry 3 -o "$WORK/virtio-win-guest-tools.exe" "$TOOLS_URL"
  [ "$(stat -c %s "$WORK/virtio-win-guest-tools.exe")" -gt 10000000 ] || { echo "virtio download looks truncated" >&2; exit 1; }

  # random admin password, kept only here (0600) and inside the guest
  ( umask 077; openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c 20 >"$WORK/password" )
  PW=$(cat "$WORK/password")
  sed -e "s|@NAME@|$(echo "$NAME" | tr a-z A-Z)|" -e "s|@USER@|$WINUSER|" -e "s|@PASSWORD@|$PW|" "$HERE/windows/autounattend.xml" >"$WORK/unattend/autounattend.xml"
  cp "$HERE/windows/firstlogon.ps1" "$WORK/virtio-win-guest-tools.exe" "$WORK/unattend/"
  : >"$WORK/unattend/deskbox-unattend.marker"
  # The Tiny11 ISO ships its own autounattend.xml and setup uses the first one it finds on a CD, so ours goes on a removable
  # USB FAT32 disk, which setup searches before any CD. pyfatfs fills the image without root/mount.
  truncate -s 96M "$WORK/unattend.img"; mkfs.vfat -F 32 -n UNATTEND "$WORK/unattend.img" >/dev/null
  ( cd "$HERE/.." && uv run --no-project --with pyfatfs --with 'setuptools<81' python -W ignore -c '
import shutil, sys
from pyfatfs.PyFatFS import PyFatFS
fs = PyFatFS(sys.argv[1])
for f in sys.argv[2:]:
    with open(f, "rb") as s, fs.openbin("/" + f.rsplit("/", 1)[1], "w") as d: shutil.copyfileobj(s, d)
fs.close()' "$WORK/unattend.img" "$WORK"/unattend/* )
  virsh vol-create-as "$ISO_POOL" "$UNATTEND_VOL" "$(stat -c %s "$WORK/unattend.img")" --format raw >/dev/null
  virsh vol-upload "$UNATTEND_VOL" "$WORK/unattend.img" --pool "$ISO_POOL"
  rm -f "$WORK/unattend/autounattend.xml"  # holds the password; the USB image has the only other copy

  # SATA disk + e1000e NIC: Windows setup needs no virtio drivers; the guest tools add them afterwards
  virt-install --name "$NAME" --memory "$RAM" --vcpus "$CPUS" --cpu host-passthrough --machine q35 --osinfo win11 \
    --disk pool=default,size="$DISK",format=qcow2,bus=sata \
    --disk vol="$ISO_POOL/$ISO_VOL",device=cdrom,bus=sata \
    --disk vol="$ISO_POOL/$UNATTEND_VOL",device=disk,bus=usb,format=raw,target.removable=on \
    --network network=default,model=e1000e --graphics vnc,listen=127.0.0.1 --video vga \
    --boot uefi,cdrom,hd --tpm backend.type=emulator,backend.version=2.0,model=tpm-crb \
    --channel unix,target.type=virtio,target.name=org.qemu.guest_agent.0 \
    --import --noautoconsole

  # UEFI CD boot shows "Press any key to boot from CD or DVD": answer it for the first ~40 s
  for _ in $(seq 40); do virsh send-key "$NAME" KEY_SPACE >/dev/null 2>&1 || true; sleep 1; done

  echo "installing Windows unattended (about 15-30 min); VNC: $(virsh domdisplay "$NAME"), password in $WORK/password"
  for _ in $(seq 360); do  # up to 60 min
    agent_up && [ "$(ga_exit /c 'if exist C:\ProgramData\deskbox-win\ready (exit 0) else (exit 1)' || echo 1)" = 0 ] && break
    sleep 10
  done
  agent_up || { echo "guest agent never answered; check the console (virsh screenshot) and the setup log" >&2; exit 1; }
  echo "ready marker seen; waiting for the post-setup reboot"
  sleep 45
  for _ in $(seq 60); do agent_up && break; sleep 5; done
  agent_up || { echo "guest agent did not come back after the reboot" >&2; exit 1; }
  # CDs are no longer needed
  for t in $(virsh domblklist "$NAME" --details | awk '$2=="cdrom" {print $3}'); do
    virsh change-media "$NAME" "$t" --eject --force --live --config >/dev/null 2>&1 || true
  done
  # the unattend USB disk (it holds the admin password) is not needed any more
  usb=$(virsh domblklist "$NAME" --details | awk -v v="$UNATTEND_VOL" 'index($4, v) {print $3}')
  [ -z "$usb" ] || virsh detach-disk "$NAME" "$usb" --live --config >/dev/null
  echo "done: $NAME (user $WINUSER, password in $WORK/password); next: $0 helper, then tools, then snapshot"
}

# pushes optimize.ps1 + devtools.ps1 into the guest and runs them elevated as the logged-in user (winget needs a user session);
# streams the job log. Needs the helper. devtools takes 30-60 min on a slow link.
tools() {
  cd "$HERE/.."
  GUESTPILOT_LIBVIRT=$LIBVIRT_DEFAULT_URI uv run python - "$NAME" "$@" <<'PY'
import asyncio, sys
from pathlib import Path
from guestpilot import ops, vms

vm = vms.find(sys.argv[1]).id
dst = "C:\\ProgramData\\deskbox-win\\"

async def run(script):
    vms.transfer(vm, Path("scripts/windows") / script, dst + script, False)
    job = await ops.vm_job_start(vm, ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", dst + script], as_="admin")
    off = 0
    while True:
        r = await ops.vm_job_log(vm, job["id"], offset=off, wait=30)
        if r["text"]:
            print(r["text"], end="", flush=True)
        off = r["next_offset"]
        if not r["running"]:
            return r.get("exit_code")

async def main():
    for script in (sys.argv[2:] or ["optimize.ps1", "devtools.ps1"]):
        print(f"\n===== {script} =====", flush=True)
        code = await run(script)
        print(f"\n===== {script} exit code {code} =====", flush=True)
        if code:
            sys.exit(1)

asyncio.run(main())
PY
}

# run <slug> <dir> -- <cmd...>: ships ~/build/<slug> (files listed in each subdir's .rv-files, as written by remote-verify.sh)
# to C:\build\<slug> in the guest over HTTP from the host's libvirt bridge, then runs <cmd> in <dir> as the logged-in user.
# Streams the output, exits with the command's exit code. One VM run at a time: holds ~/build/.vm.lock on the host.
# Needs LIBVIRT_DEFAULT_URI=qemu+ssh://<host>/system and DESKBOX_WIN_HOST (ssh name, default: the URI's host), the helper installed.
run() {
  cd "$HERE/.."
  local host=${DESKBOX_WIN_HOST:-$(printf '%s' "$LIBVIRT_DEFAULT_URI" | sed -E 's#^[a-z+]*://([^/@]*@)?([^/]+)/.*#\2#')}
  [ -n "$host" ] && [ "$host" != "$LIBVIRT_DEFAULT_URI" ] || { echo "run: set LIBVIRT_DEFAULT_URI=qemu+ssh://<host>/system" >&2; exit 2; }
  GUESTPILOT_LIBVIRT=$LIBVIRT_DEFAULT_URI RV_HOST=$host RV_NAME=$NAME uv run python - "$@" <<'PY'
import asyncio, os, subprocess, sys, time
from pathlib import Path
from guestpilot import ops, vms

host, name = os.environ["RV_HOST"], os.environ["RV_NAME"]
slug, rdir, *cmd = sys.argv[1:]
if cmd[:1] == ["--"]:
    cmd = cmd[1:]
if not cmd:
    sys.exit("run: no command")
port = 8000 + os.getpid() % 1000
ssh = lambda *a, **k: subprocess.Popen(["ssh", host, *a], **k)

# One VM at a time: a remote shell holds flock while it waits on our stdin; closing the pipe (or dying) ends it (EOF),
# which releases the lock. Signals do not reliably reach the remote (tailscale ssh), EOF does.
lock = subprocess.Popen(["ssh", host, "exec 8>>~/build/.vm.lock; flock 8 && echo LOCKED; cat >/dev/null"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
srv = None
try:
    print(f"waiting for the VM lock on {host}...", file=sys.stderr, flush=True)
    for line in lock.stdout:
        if "LOCKED" in line:
            break
    else:
        sys.exit("could not take ~/build/.vm.lock")

    vm = vms.find(name).id
    subprocess.run(["virsh", "start", name], capture_output=True)  # no-op error when already running

    async def main():
        global srv
        r = await ops.vm_ready(vm, timeout=300)
        if not r["ready"]:
            sys.exit(f"VM not ready: {r.get('missing')}")
        # Source tar from every synced dir under ~/build/<slug>, served on the libvirt bridge (the guest reaches it directly).
        prep = (f"set -e; cd ~/build/{slug}; d=$(mktemp -d); "
                "for m in */.rv-files; do p=${m%.rv-files}; sed \"s#^#$p#\" \"$m\"; done | tar -cf \"$d/src.tar\" -T -; "
                "echo $d")
        d = subprocess.run(["ssh", host, prep], capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1]
        srv = ssh(f"cd {d} && exec timeout 600 python3 -m http.server {port} --bind 192.168.122.1", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        gdir = "C:\\ProgramData\\deskbox-win\\"
        vms.transfer(vm, Path("scripts/windows/run.ps1"), gdir + "run.ps1", False)
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", gdir + "run.ps1",
                f"http://192.168.122.1:{port}/src.tar", f"C:\\build\\{slug}", rdir, *cmd]
        job = await ops.vm_job_start(vm, argv)
        off = 0
        while True:
            r = await ops.vm_job_log(vm, job["id"], offset=off, wait=30)
            print(r["text"], end="", flush=True)
            off = r["next_offset"]
            if not r["running"]:
                subprocess.run(["ssh", host, f"rm -rf {d}"])
                return r.get("exit_code") or 0

    code = asyncio.run(main())
finally:
    if srv:  # killing the local ssh does not reach the remote server; stop it by name (timeout 600 is the backstop)
        srv.kill()
        subprocess.run(["ssh", host, f"pkill -f 'http.server {port} '"])
    lock.stdin.close()
    lock.wait(timeout=30)
sys.exit(code)
PY
}

stop_vm() {
  virsh shutdown "$NAME" >/dev/null 2>&1 || true
  for _ in $(seq 60); do [ "$(virsh domstate "$NAME")" = "shut off" ] && return; sleep 2; done
  virsh destroy "$NAME" >/dev/null
}

start_vm() {
  virsh start "$NAME" >/dev/null
  for _ in $(seq 60); do agent_up && return; sleep 5; done
  echo "guest agent did not come back" >&2; exit 1
}

# "provisioned" restore point: a clone of the disk (libvirt cannot take internal snapshots of this UEFI + TPM guest: its
# NVRAM is raw, and external ones cannot be reverted by libvirt). The NVRAM and TPM state stay in place, they do not change.
snapshot() {
  stop_vm
  virsh vol-delete "$NAME-provisioned.qcow2" --pool default 2>/dev/null || true
  virsh vol-clone "$NAME.qcow2" "$NAME-provisioned.qcow2" --pool default >/dev/null
  start_vm
  echo "restore point saved; revert with: $0 revert"
}

revert() {
  virsh vol-info "$NAME-provisioned.qcow2" --pool default >/dev/null || { echo "no restore point; run snapshot first" >&2; exit 1; }
  stop_vm
  virsh vol-delete "$NAME.qcow2" --pool default
  virsh vol-clone "$NAME-provisioned.qcow2" "$NAME.qcow2" --pool default >/dev/null
  start_vm
  echo "reverted to the restore point"
}

helper() {
  cd "$HERE/.."
  GUESTPILOT_LIBVIRT=$LIBVIRT_DEFAULT_URI uv run python -c '
import sys
from guestpilot import guest, vms
print(guest.install_helper(vms.find(sys.argv[1]).id))' "$NAME"
}

status() {
  virsh domstate "$NAME"
  if agent_up; then echo "guest agent: up"; else echo "guest agent: down"; fi
  ga_exit /c 'if exist C:\ProgramData\deskbox-win\ready (exit 0) else (exit 1)' | sed 's/^0$/setup: ready/; s/^1$/setup: not finished/' || true
}

case "${1:-}" in
  create) create ;;
  helper) helper ;;
  tools) shift; tools "$@" ;;
  run) shift; run "$@" ;;
  snapshot) snapshot ;;
  revert) revert ;;
  status) status ;;
  destroy) destroy ;;
  *) echo "usage: $0 create|helper|tools|snapshot|revert|status|destroy" >&2; exit 2 ;;
esac
