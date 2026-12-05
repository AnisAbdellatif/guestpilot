#!/usr/bin/env bash
# Build the "deskbox win" VM on a libvirt host (run it ON the host, e.g. ts-homeserver): an unattended Windows 11
# (Tiny11) install with the QEMU guest agent, so guestpilot's libvirt backend and the Windows helper have a real guest.
#   scripts/deskbox-win.sh create     boot the installer unattended, wait for the guest agent and the ready marker
#   scripts/deskbox-win.sh helper     install the guestpilot Windows helper (needs src/guestpilot/bin/guestpilot-agent-x64.exe, or a release)
#   scripts/deskbox-win.sh status     VM state, guest agent, setup log tail
#   scripts/deskbox-win.sh destroy    remove the guest, its disk and the unattend CD (keeps the cached virtio download)
# Env: DESKBOX_WIN_ISO  Windows ISO volume name in pool boot-scratch (tiny11-20261127-001354-x64.iso)
#      DESKBOX_WIN_NAME (deskbox-win), _RAM_MB (6144), _CPUS (4), _DISK_GB (80), _USER (dev)
# Needs virsh, virt-install, xorriso, curl, python3, openssl, KVM, and your user in the libvirt group.
set -euo pipefail
NAME=${DESKBOX_WIN_NAME:-deskbox-win}
RAM=${DESKBOX_WIN_RAM_MB:-6144}; CPUS=${DESKBOX_WIN_CPUS:-4}; DISK=${DESKBOX_WIN_DISK_GB:-80}
WINUSER=${DESKBOX_WIN_USER:-dev}
ISO_VOL=${DESKBOX_WIN_ISO:-tiny11-20261127-001354-x64.iso}
ISO_POOL=boot-scratch
UNATTEND_VOL=$NAME-unattend.iso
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
  virsh vol-delete "$UNATTEND_VOL" --pool "$ISO_POOL" 2>/dev/null || true
  rm -rf "$WORK/unattend" "$WORK/password" "$WORK/unattend.iso"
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
  xorriso -as mkisofs -quiet -J -R -V UNATTEND -o "$WORK/unattend.iso" "$WORK/unattend"
  virsh vol-create-as "$ISO_POOL" "$UNATTEND_VOL" "$(stat -c %s "$WORK/unattend.iso")" --format raw >/dev/null
  virsh vol-upload "$UNATTEND_VOL" "$WORK/unattend.iso" --pool "$ISO_POOL"
  rm -f "$WORK/unattend/autounattend.xml"  # holds the password; the CD has the only other copy

  # SATA disk + e1000e NIC: Windows setup needs no virtio drivers; the guest tools add them afterwards
  virt-install --name "$NAME" --memory "$RAM" --vcpus "$CPUS" --cpu host-passthrough --machine q35 --osinfo win11 \
    --disk pool=default,size="$DISK",format=qcow2,bus=sata \
    --disk vol="$ISO_POOL/$ISO_VOL",device=cdrom,bus=sata \
    --disk vol="$ISO_POOL/$UNATTEND_VOL",device=cdrom,bus=sata \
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
  echo "done: $NAME (user $WINUSER, password in $WORK/password); next: $0 helper"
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
  status) status ;;
  destroy) destroy ;;
  *) echo "usage: $0 create|helper|status|destroy" >&2; exit 2 ;;
esac
