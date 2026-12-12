#!/bin/sh
# /usr/share/initramfs-tools/hooks/fpgas-restart-reason: what init-top/fpgas-restart-reason needs.
# A root without vcgencmd fails the build of the initramfs, rather than leave the reason out unnoticed.
PREREQ=""
case "$1" in
    prereqs) echo "$PREREQ"; exit 0 ;;
esac

# shellcheck disable=SC1091
. /usr/share/initramfs-tools/hook-functions
copy_exec /usr/bin/vcgencmd /usr/bin
