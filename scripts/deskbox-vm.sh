#!/usr/bin/env bash
# Build the "deskbox VM" on a libvirt host (run it ON the host, e.g. ts-homeserver): a Debian 13 desktop guest
# with the deskbox image's toolchain, so guestpilot's libvirt backend and the Linux helper have a real guest.
#   scripts/deskbox-vm.sh create     download the image, boot the guest, provision it, snapshot "provisioned"
#   scripts/deskbox-vm.sh destroy    remove the guest and its disks
# Env: DESKBOX_VM_NAME (deskbox-vm), DESKBOX_VM_RAM_MB (6144), DESKBOX_VM_CPUS (4), DESKBOX_VM_DISK_GB (60),
#      DESKBOX_IMAGE (deskbox:latest, the toolchain source). Needs docker, virsh, virt-install, curl and KVM.
set -euo pipefail
NAME=${DESKBOX_VM_NAME:-deskbox-vm}
RAM=${DESKBOX_VM_RAM_MB:-6144}; CPUS=${DESKBOX_VM_CPUS:-4}; DISK=${DESKBOX_VM_DISK_GB:-60}
IMAGE=${DESKBOX_IMAGE:-deskbox:latest}
URL=https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2
KEY=$HOME/.ssh/$NAME
WORK=$HOME/vm/$NAME
export LIBVIRT_DEFAULT_URI=qemu:///system

ssh_vm() { ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$WORK/known_hosts" -o BatchMode=yes dev@"$IP" "$@"; }

destroy() {
  virsh destroy "$NAME" 2>/dev/null || true
  virsh undefine "$NAME" --snapshots-metadata --nvram 2>/dev/null || true
  for v in "$NAME.qcow2" "$NAME-base.qcow2"; do virsh vol-delete "$v" --pool default 2>/dev/null || true; done
  rm -rf "$WORK" "$KEY" "$KEY.pub"
}

create() {
  virsh dominfo "$NAME" >/dev/null 2>&1 && { echo "$NAME exists; run destroy first" >&2; exit 1; }
  mkdir -p "$WORK"
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -f "$KEY"
  [ -f "$WORK/base.qcow2" ] || curl -fL --retry 3 -o "$WORK/base.qcow2" "$URL"

  # the pool dir is root-owned: upload the base as a volume, then make the disk an overlay on it
  size=$(stat -c %s "$WORK/base.qcow2")
  virsh vol-create-as default "$NAME-base.qcow2" "$size" --format qcow2 >/dev/null
  virsh vol-upload "$NAME-base.qcow2" "$WORK/base.qcow2" --pool default
  virsh vol-create-as default "$NAME.qcow2" "${DISK}G" --format qcow2 \
    --backing-vol "$NAME-base.qcow2" --backing-vol-format qcow2 >/dev/null

  cat >"$WORK/user-data" <<EOF
#cloud-config
hostname: $NAME
users:
  - name: dev
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys: [$(cat "$KEY.pub")]
package_update: true
packages:
  - qemu-guest-agent
  - linux-image-amd64
  - zenity
  - xserver-xorg-core
  - xserver-xorg-input-libinput
  - xserver-xorg-video-fbdev
  - xinit
  - lightdm
  - openbox
  - xterm
  - xclip
  - xdotool
  - at-spi2-core
  - dbus-x11
  - gnome-keyring
  - libgl1-mesa-dri
  - mesa-utils
  - build-essential
  - pkg-config
  - libssl-dev
  - ca-certificates
  - curl
  - git
  - jq
  - unzip
  - xz-utils
  - libncurses6
  - cmake
  - ripgrep
  - clang
  - ninja-build
  - libgtk-3-dev
  - liblzma-dev
  - libsecret-1-dev
  - libpulse0
  - libasound2t64
  - file
write_files:
  - path: /etc/lightdm/lightdm.conf.d/50-autologin.conf
    content: |
      [Seat:*]
      autologin-user=dev
      autologin-session=openbox
  - path: /home/dev/.config/openbox/autostart
    owner: dev:dev
    defer: true
    content: |
      /usr/libexec/at-spi-bus-launcher --launch-immediately &
  - path: /etc/profile.d/deskbox.sh
    content: |
      export FLUTTER_ROOT=/opt/flutter RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo LIBGL_ALWAYS_SOFTWARE=1
      export PATH=/opt/flutter/bin:/opt/cargo/bin:/usr/lib/dart/bin:/usr/local/bin:\$HOME/.local/bin:\$PATH
runcmd:
  - systemctl enable --now qemu-guest-agent
  - systemctl set-default graphical.target
  - systemctl enable lightdm
  - echo GTK_A11Y=atspi >> /etc/environment
  - apt-get purge -y linux-image-cloud-amd64 'linux-image-*-cloud-amd64' && update-grub
EOF
  printf 'instance-id: %s\nlocal-hostname: %s\n' "$NAME" "$NAME" >"$WORK/meta-data"

  virt-install --name "$NAME" --memory "$RAM" --vcpus "$CPUS" --cpu host-passthrough --import --osinfo debian13 \
    --disk vol=default/"$NAME.qcow2",bus=virtio --network network=default,model=virtio \
    --graphics vnc,listen=127.0.0.1 --video virtio --channel unix,target_type=virtio,name=org.qemu.guest_agent.0 \
    --cloud-init user-data="$WORK/user-data",meta-data="$WORK/meta-data" --noautoconsole

  echo "waiting for the guest's address"
  for _ in $(seq 120); do
    IP=$(virsh domifaddr "$NAME" --source lease 2>/dev/null | awk '/ipv4/ {sub("/.*","",$4); print $4; exit}')
    [ -n "${IP:-}" ] && ssh_vm true 2>/dev/null && break
    sleep 5
  done
  ssh_vm true
  echo "guest at $IP; waiting for cloud-init (installs the desktop stack)"
  ssh_vm 'cloud-init status --wait' || true
  ssh_vm 'sudo systemctl reboot' || true  # onto the full kernel (DRM, so logind has a graphical seat)
  sleep 30
  until ssh_vm true 2>/dev/null; do sleep 5; done

  echo "copying the toolchain out of $IMAGE"
  docker run --rm "$IMAGE" tar -C / -c opt usr/local usr/lib/dart | ssh_vm 'sudo tar -x -C / && sudo chown -R dev /opt/flutter /opt/cargo /opt/rustup'
  ssh_vm 'bash -lc "
    set -e
    uv python install 3.12
    for t in maturin ruff mypy pytest build twine yt-dlp; do uv tool install \$t; done
    git config --global --add safe.directory \"*\"
    flutter --version && cargo --version && python3 --version
  "'

  echo "snapshotting"
  virsh shutdown "$NAME" >/dev/null
  for _ in $(seq 60); do [ "$(virsh domstate "$NAME")" = "shut off" ] && break; sleep 2; done
  virsh snapshot-create-as "$NAME" provisioned "toolchain and desktop installed" >/dev/null
  virsh start "$NAME" >/dev/null
  echo "done: $NAME (ssh -i $KEY dev@$IP); revert with: virsh snapshot-revert $NAME provisioned"
}

case "${1:-}" in
  create) create ;;
  destroy) destroy ;;
  *) echo "usage: $0 create|destroy" >&2; exit 2 ;;
esac
