#!/bin/sh
# Pick the install disk: the largest non-removable disk that is not the USB stick we booted from.
CD=$(grep -m1 " /cdrom " /proc/mounts | cut -d" " -f1)
CD=$(echo "$CD" | sed -e 's/p[0-9]*$//' -e 's/[0-9]*$//')
DISK=""; BEST=0
for d in $(list-devices disk); do
    n=${d#/dev/}
    [ "$(cat /sys/block/$n/removable 2>/dev/null)" = "1" ] && continue
    [ -n "$CD" ] && [ "$d" = "$CD" ] && continue
    s=$(cat /sys/block/$n/size 2>/dev/null || echo 0)
    [ "$s" -gt "$BEST" ] && BEST=$s && DISK=$d
done
[ -z "$DISK" ] && DISK=$(list-devices disk | head -1)
logger -t vw-pickdisk "boot media=$CD chosen=$DISK"
debconf-set partman-auto/disk "$DISK"
