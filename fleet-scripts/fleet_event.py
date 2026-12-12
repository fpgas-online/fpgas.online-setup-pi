#!/usr/bin/env python3
"""fleet-event: publish one boot-stage event and exit.

The event is kept in SPOOL until the broker has acknowledged it, behind the
ones already waiting there, so the site gets them in their order. What cannot
be sent now, the fleet agent sends once the broker answers (send_kept): the
result of a board's check is not lost to a broker that was restarting.
Exit status 1 only when the event is neither sent nor kept.

Usage: fleet-event <stage> [--detail k=v ...]

Hooked into systemd units for the standard stages (network-online,
time-synced, ssh-up, cam-streaming, tt-daemon-up, fpga-detected,
registered, shutdown); any other stage string is allowed."""

import argparse
import contextlib
import fcntl
import json
import pathlib
import re
import sys
import time

import fleet_agent

# Of this boot alone, as the events are. Root's: a user's event is sent or it fails
SPOOL = "/run/fpgas-fleet-events"
# For one event. All of them together: less than the 60 s fpgas-verify gives this command
ACK_SECONDS = 10
SEND_SECONDS = 40


def build(stage, details, site, serial, boot_id, ts):
    topic = fleet_agent.topics(site, serial)["event"]
    detail = dict(kv.split("=", 1) for kv in details)
    return topic, {"stage": stage, "boot_id": boot_id, "ts": ts,
                   "detail": detail}


@contextlib.contextmanager
def locked(spool, what):
    """One at a time for `what`: "send", or the order is lost; "keep", or two take one number. Not one lock for
    both: a sender waits for the broker, and an event must be kept meanwhile."""
    with open(spool / f".{what}", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def keep(spool, topic, payload):
    """Put one event behind those waiting. Whole or not at all: a name is given to a written file."""
    with locked(spool, "keep"):
        waiting = sorted(spool.glob("*.json"))
        number = int(waiting[-1].stem) + 1 if waiting else 1
        part = spool / "part"
        part.write_text(json.dumps([topic, payload]))
        part.rename(spool / f"{number:08}.json")


def connected(client, seconds):
    """Whether the broker accepts the client, waiting up to `seconds` for its answer."""
    deadline = time.monotonic() + seconds
    while not client.is_connected():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def send_kept(client, spool=SPOOL, wait=0):
    """Publish what waits, oldest first, each removed once the broker has acknowledged it. Returns how many are left:
    the first that is not acknowledged ends it. Nothing is published without a connection (`wait`: the seconds it may
    take), because the client keeps that itself and sends it later, once for every call."""
    spool = pathlib.Path(spool)
    waiting = sorted(spool.glob("*.json"))
    if not waiting or not connected(client, wait):
        return len(waiting)
    deadline = time.monotonic() + SEND_SECONDS
    with locked(spool, "send"):
        waiting = sorted(spool.glob("*.json"))
        for n, path in enumerate(waiting):
            topic, payload = json.loads(path.read_text())
            info = client.publish(topic, json.dumps(payload), qos=1)
            if not fleet_agent.confirmed([info], min(ACK_SECONDS, deadline - time.monotonic())):
                return len(waiting) - n
            path.unlink()
    return 0


def main():
    import paho.mqtt.client as mqtt

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage")
    parser.add_argument("--detail", action="append", default=[],
                        metavar="K=V")
    parser.add_argument("--config", default=fleet_agent.CONFIG_PATH)
    parser.add_argument("--spool", default=SPOOL)
    parser.add_argument("--cpuinfo", default="/proc/cpuinfo")
    args = parser.parse_args()
    cfg = fleet_agent.load_config(args.config)

    with open(args.cpuinfo) as f:
        serial = re.search(r"^Serial\s*:\s*(\S+)", f.read(), re.M).group(1)
    topic, payload = build(args.stage, args.detail, cfg["site"], serial,
                           fleet_agent.boot_id(), fleet_agent._now_iso())

    spool = pathlib.Path(args.spool)
    try:
        spool.mkdir(mode=0o755, exist_ok=True)
        keep(spool, topic, payload)
        kept = True
    except OSError as e:
        print(f"fleet-event: {args.stage} cannot be kept for a later try: {e}", file=sys.stderr)
        kept = False

    client = fleet_agent.mqtt_client(mqtt)
    try:
        client.connect(cfg["broker"], cfg["port"])
    except OSError as e:
        why = str(e)
        sent = False
    else:
        client.loop_start()
        why = f"no acknowledgement from {cfg['broker']}"
        if kept:
            sent = send_kept(client, spool, wait=ACK_SECONDS) == 0
        else:
            sent = fleet_agent.confirmed([client.publish(topic, json.dumps(payload), qos=1)], ACK_SECONDS)
        client.disconnect()
        client.loop_stop()
    if sent:
        return
    if not kept:
        sys.exit(f"fleet-event: {args.stage} was NOT sent: {why}")
    print(f"fleet-event: {args.stage} is not sent yet: {why}. It is kept in {spool}; the fleet agent sends it",
          file=sys.stderr)


if __name__ == "__main__":
    main()
