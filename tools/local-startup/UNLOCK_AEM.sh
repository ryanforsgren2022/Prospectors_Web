#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
source ./env.sh
image="$AEM_BACKUP_IMAGE"
if [[ ! -r "$image" ]]; then
  udisksctl mount -b "/dev/disk/by-uuid/$AEM_SECONDARY_UUID" -o ro,noload
fi
loop=$(losetup -j "$image" | cut -d: -f1)
if [[ -z "$loop" ]]; then
  loop=$(udisksctl loop-setup -r -f "$image" | awk '{print $NF}' | tr -d .)
fi
[[ $(lsblk -dn -o RO "$loop" | tr -d '[:space:]') = 1 ]]
device=$(lsblk -nrpo NAME,TYPE "$loop" | awk '$2=="crypt"{print $1}')
if [[ -z "$device" ]]; then
  udisksctl unlock -b "$loop" --read-only
  device=$(lsblk -nrpo NAME,TYPE "$loop" | awk '$2=="crypt"{print $1}')
fi
[[ $(lsblk -dn -o RO "$device" | tr -d '[:space:]') = 1 ]]
mount=$(findmnt -n -o TARGET "$device" || true)
if [[ -z "$mount" ]]; then
  udisksctl mount -b "$device" -o ro,noload
  mount=$(findmnt -n -o TARGET "$device")
fi
[[ "$mount" == "$AEM_BACKUP_MOUNT" ]]
[[ $(findmnt -n -o OPTIONS "$mount") =~ (^|,)ro(,|$) ]]
