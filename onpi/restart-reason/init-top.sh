#!/bin/sh
# /usr/share/initramfs-tools/scripts/init-top/fpgas-restart-reason
#
# Says why this Pi started: a power-on reset, or a restart that kept the power (a reboot, a watchdog). The chip
# remembers it (PM_RSTS) until the next start. Read here, as the first thing after the kernel, because a Pi with a
# bad supply may live for seconds only: the line is in the kernel log, so the network console sends it as soon as
# the network is up (fpgas.online-infra#352). The fleet agent reports the file, which moves to the running system
# with /run.
PREREQ=""
case "$1" in
    prereqs) echo "$PREREQ"; exit 0 ;;
esac

VCIO=${VCIO:-/dev/vcio}
VCGENCMD=${VCGENCMD:-vcgencmd}
KMSG=${KMSG:-/dev/kmsg}
OUT=${OUT:-/run/fpgas-restart-reason}
MODEL=${MODEL:-/proc/device-tree/model}

unreadable() {
    echo "<4>fpgas: the reason for this start cannot be read: $1" >"$KMSG"
    echo "unreadable -" >"$OUT"
    exit 0
}

if [ ! -e "$VCIO" ]; then
    model=""
    if [ -e "$MODEL" ]; then read -r model <"$MODEL"; fi # it ends in no newline, so read "fails"
    case "$model" in
        "Raspberry Pi"*) unreadable "there is no $VCIO" ;;
    esac
    exit 0 # the Orange Pis start from the same root
fi

said=$($VCGENCMD get_rsts 2>&1)
value=${said#get_rsts=}
case "$said" in
    get_rsts=?*) ;;
    *) value=x ;;
esac
case "$value" in
    *[!0-9a-fA-F]*) unreadable "vcgencmd get_rsts said '$said'" ;;
esac

# Two flags of the register decide (the names are from raspberrypi/linux#932). They add up until the firmware clears
# them: a Pi 4 or 5 reads 1000 after its power came on and 1020 after the first reboot. So the watchdog's flag is
# asked first; a reboot of Linux goes through the watchdog too. 1000 is no proof that the power was away: a pulled
# reset line gives it as well, and so can a reboot of a Pi 4B older than Rev 1.4.
if [ $((0x$value & 0x20)) -ne 0 ]; then
    reason=restart
    words="a restart that kept the power (a reboot or a watchdog)"
elif [ $((0x$value & 0x1000)) -ne 0 ]; then
    reason=power-on-reset
    words="a power-on reset: its power came on, or its reset line was pulled"
else
    reason=unknown
    words="not known"
fi
echo "<5>fpgas: the reason for this start: $words; PM_RSTS 0x$value" >"$KMSG"
echo "$reason 0x$value" >"$OUT"
