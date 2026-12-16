#!/usr/bin/env bash
# Build the "devbox linux" VM on a libvirt host (run it ON the host, e.g. asus-tuf): a Debian 13 desktop guest
# with the deskbox image's toolchain, so guestpilot's libvirt backend and the Linux helper have a real guest.
#   scripts/devbox-linux.sh create     download the image, boot the guest, provision it, snapshot "provisioned"
#   scripts/devbox-linux.sh destroy    remove the guest and its disks
# Env: DEVBOX_LINUX_NAME (devbox-linux), DEVBOX_LINUX_RAM_MB (6144), DEVBOX_LINUX_CPUS (4), DEVBOX_LINUX_DISK_GB (60),
#      DESKBOX_IMAGE (deskbox:latest, the toolchain source). Needs docker, virsh, virt-install, curl and KVM.
set -euo pipefail
NAME=${DEVBOX_LINUX_NAME-devbox-linux}
# Validate before touching paths or libvirt, including an explicitly empty name.
[[ "$NAME" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]*$ ]] || { printf 'invalid DEVBOX_LINUX_NAME\n' >&2; exit 1; }
RAM=${DEVBOX_LINUX_RAM_MB:-6144}; CPUS=${DEVBOX_LINUX_CPUS:-4}; DISK=${DEVBOX_LINUX_DISK_GB:-60}
IMAGE=${DESKBOX_IMAGE:-deskbox:latest}
URL=https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2
WORK=$HOME/vm/$NAME
KEY=$WORK/id_ed25519
export LIBVIRT_DEFAULT_URI=qemu:///system LC_ALL=C
umask 077

fail() { printf '%s; state kept at %s. Inspect libvirt resources manually; do not adopt legacy resources.\n' "$*" "$WORK" >&2; exit 1; }
ssh_vm() { ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$WORK/known_hosts" -o BatchMode=yes dev@"$IP" "$@"; }

inventory() {
  domains=$(virsh list --all --name) || fail 'cannot list domains'
  uuids=$(virsh list --all --uuid) || fail 'cannot list domain UUIDs'
  volumes=$(virsh vol-list --pool default --name) || fail 'cannot list volumes'
}
contains() { [[ $'\n'$1$'\n' == *$'\n'"$2"$'\n'* ]]; }
plain_file() { [ -f "$1" ] && [ ! -L "$1" ] && [ -O "$1" ]; }
volume_identity() {
  volume_key=$(virsh vol-key "$1" --pool default) || fail "cannot identify volume $1"
  volume_path=$(virsh vol-path "$1" --pool default) || fail "cannot locate volume $1"
  [ -f "$volume_path" ] && [ ! -L "$volume_path" ] || fail "not a regular volume: $volume_path"
  # Keys in directory pools are reusable paths; also pin the underlying file identity.
  volume_stat=$(stat -Lc '%d:%i:%W' "$volume_path") || fail "cannot stat volume $1"
}
record_volume() {
  volume_identity "$2"
  printf '%s\n%s\n%s\n' "$2" "$volume_key" "$volume_stat" >"$WORK/$1.volume"
  rm "$WORK/$1.pending"
}
check_volume() {
  local slot=$1 expected=$2 recorded key identity extra
  if [ -e "$WORK/$slot.pending" ] || [ -L "$WORK/$slot.pending" ]; then
    plain_file "$WORK/$slot.pending" || fail "invalid acquisition marker $slot"
    contains "$volumes" "$expected" && fail "uncertain acquisition of $expected"
  fi
  if [ -e "$WORK/$slot.volume" ] || [ -L "$WORK/$slot.volume" ]; then
    plain_file "$WORK/$slot.volume" || fail "invalid volume marker $slot"
    { IFS= read -r recorded && IFS= read -r key && IFS= read -r identity && ! IFS= read -r extra; } <"$WORK/$slot.volume" || fail "invalid volume record $slot"
    [ "$recorded" = "$expected" ] && [ -n "$key" ] && [ -n "$identity" ] || fail "invalid volume identity $slot"
    if contains "$volumes" "$expected"; then
      volume_identity "$expected"
      [ "$volume_key" = "$key" ] && [ "$volume_stat" = "$identity" ] || fail "changed volume $expected"
    fi
  elif contains "$volumes" "$expected"; then
    fail "unowned volume $expected"
  fi
}
check_domain() {
  domain_present=false
  if [ -e "$WORK/domain.uuid" ] || [ -L "$WORK/domain.uuid" ]; then
    plain_file "$WORK/domain.uuid" || fail 'invalid domain marker'
    UUID=$(<"$WORK/domain.uuid")
    [[ "$UUID" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] || fail 'invalid domain UUID'
    if contains "$domains" "$NAME"; then
      current=$(virsh domuuid "$NAME") || fail 'cannot verify domain UUID'
      [ "$current" = "$UUID" ] || fail 'changed domain UUID'
      domain_present=true
    elif contains "$uuids" "$UUID"; then
      fail 'owned domain was renamed'
    fi
  elif contains "$domains" "$NAME"; then
    fail "unowned domain $NAME"
  fi
}

destroy() {
  [ -d "$HOME/vm" ] && [ ! -L "$HOME/vm" ] && [ -d "$WORK" ] && [ ! -L "$WORK" ] && [ -O "$WORK" ] || fail 'not a private work directory'
  [ "$(stat -c %a "$WORK")" = 700 ] || fail 'work directory must have mode 700'
  plain_file "$WORK/owner" && [ "$(<"$WORK/owner")" = "guestpilot-deskbox-v1 $NAME" ] || fail 'unmarked or legacy work directory'
  inventory
  # Verify every resource before making any destructive call.
  check_domain
  check_volume base "$NAME-base.qcow2"
  check_volume disk "$NAME.qcow2"
  if "$domain_present"; then
    state=$(virsh domstate "$UUID") || fail 'cannot read domain state'
    if [ "$state" != 'shut off' ]; then virsh destroy "$UUID" || fail 'domain destroy failed'; fi
    virsh undefine "$UUID" --snapshots-metadata --nvram || fail 'domain undefine failed'
  fi
  for slot in disk base; do
    if [ "$slot" = disk ]; then v=$NAME.qcow2; else v=$NAME-base.qcow2; fi
    if contains "$volumes" "$v"; then
      check_volume "$slot" "$v"
      virsh vol-delete "$volume_key" --pool default || fail "volume delete failed: $v"
    fi
  done
  rm -rf -- "$WORK"
}

create() {
  inventory
  contains "$domains" "$NAME" && fail "domain $NAME exists"
  for v in "$NAME.qcow2" "$NAME-base.qcow2"; do contains "$volumes" "$v" && fail "volume $v exists"; done
  [ ! -L "$HOME/vm" ] || fail 'vm parent is a symlink'
  mkdir -p "$HOME/vm"
  mkdir -m 700 "$WORK" || fail 'work directory already exists or cannot be created'
  printf 'guestpilot-deskbox-v1 %s\n' "$NAME" >"$WORK/owner"
  ssh-keygen -q -t ed25519 -N "" -f "$KEY"
  curl -fL --retry 3 -o "$WORK/base.qcow2" "$URL"

  size=$(stat -c %s "$WORK/base.qcow2")
  : >"$WORK/base.pending"
  virsh vol-create-as default "$NAME-base.qcow2" "$size" --format qcow2 >/dev/null
  record_volume base "$NAME-base.qcow2"
  virsh vol-upload "$NAME-base.qcow2" "$WORK/base.qcow2" --pool default
  : >"$WORK/disk.pending"
  virsh vol-create-as default "$NAME.qcow2" "${DISK}G" --format qcow2 \
    --backing-vol "$NAME-base.qcow2" --backing-vol-format qcow2 >/dev/null
  record_volume disk "$NAME.qcow2"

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

  # Reserve a random identity before virt-install: even a partially defined domain stays identifiable.
  IFS= read -r UUID </proc/sys/kernel/random/uuid
  contains "$uuids" "$UUID" && fail 'generated UUID already exists'
  printf '%s\n' "$UUID" >"$WORK/domain.uuid"
  virt-install --name "$NAME" --uuid "$UUID" --memory "$RAM" --vcpus "$CPUS" --cpu host-passthrough --import --osinfo debian13 \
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
