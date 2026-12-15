#!/usr/bin/env python3
"""fleet-event: publish one boot-stage event and exit.

The event is kept in SPOOL until the broker has acknowledged it, behind the
ones already waiting there, so the site gets them in their order. What cannot
be sent now, the fleet agent sends once the broker answers (deliver): the
result of a board's check is not lost to a broker that was restarting.
Exit status: 0 sent, 75 (KEPT) not sent but kept, 1 neither.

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
# For the connection, and for each event. All of it together: less than the 60 s fpgas-verify gives this command
ACK_SECONDS = 10
SEND_SECONDS = 40
KEPT = 75  # sysexits.h, EX_TEMPFAIL. Not 0: fpgas-verify sends no more progress in a run that cannot send


def build(stage, details, site, serial, boot_id, ts):
    topic = fleet_agent.topics(site, serial)["event"]
    detail = dict(kv.split("=", 1) for kv in details)
    return topic, {"stage": stage, "boot_id": boot_id, "ts": ts,
                   "detail": detail}


def remaining(deadline):
    return deadline - time.monotonic()


@contextlib.contextmanager
def locked(spool, what, deadline=None):
    """One at a time for `what`: "send", or the order is lost; "keep", or two take one number. Not one lock for
    both: a sender waits for the broker, and an event must be kept meanwhile. Gives False when it is still another's
    at `deadline`."""
    with open(spool / f".{what}", "w") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if deadline else 0))
                yield True
                return
            except BlockingIOError:
                if remaining(deadline) <= 0:
                    break
            time.sleep(0.05)
        yield False


def keep(spool, topic, payload):
    """Put one event behind those waiting. Whole or not at all: a name is given to a written file."""
    (spool / ".send").touch()  # with the event, so that who can keep one can send it
    with locked(spool, "keep"):
        waiting = sorted(spool.glob("*.json"))
        number = int(waiting[-1].stem) + 1 if waiting else 1
        part = spool / "part"
        part.write_text(json.dumps([topic, payload]))
        part.rename(spool / f"{number:08}.json")


def connected(client, deadline):
    """Whether the broker accepts the client before `deadline`."""
    while not client.is_connected():
        if remaining(deadline) <= 0:
            return False
        time.sleep(0.02)
    return True


@contextlib.contextmanager
def short_client(mqtt, broker, port, deadline):
    """A client for a few events, connected, or None. Never the agent's own: a client sends again for as long as it
    lives what was not acknowledged, so an old event would reach the site after newer ones."""
    client = fleet_agent.mqtt_client(mqtt)
    try:
        client.connect(broker, port)
    except OSError as e:
        print(f"fleet: {broker} does not answer: {e}", file=sys.stderr, flush=True)
        yield None
        return
    client.loop_start()
    try:
        yield client if connected(client, min(deadline, time.monotonic() + ACK_SECONDS)) else None
    finally:
        client.disconnect()
        client.loop_stop()


def deliver(mqtt, broker, port, spool=SPOOL):
    """Publish what waits, oldest first, each removed once the broker has acknowledged it. Returns how many are left:
    the first that is not acknowledged ends it. The site stores an event that comes twice once."""
    spool = pathlib.Path(spool)
    if not any(spool.glob("*.json")):
        return 0
    deadline = time.monotonic() + SEND_SECONDS
    with locked(spool, "send", deadline) as mine:
        waiting = sorted(spool.glob("*.json"))
        if not mine or not waiting:
            return len(waiting)
        with short_client(mqtt, broker, port, deadline) as client:
            if not client:
                return len(waiting)
            for n, path in enumerate(waiting):
                try:
                    topic, payload = json.loads(path.read_text())
                except ValueError as e:
                    print(f"fleet: {path} is no event, put aside: {e}", file=sys.stderr, flush=True)
                    path.rename(path.with_suffix(".bad"))
                    continue
                if remaining(deadline) < 1:  # no time for an answer
                    return len(waiting) - n
                info = client.publish(topic, json.dumps(payload), qos=1)
                if not fleet_agent.confirmed([info], min(ACK_SECONDS, remaining(deadline))):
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

    if kept:
        if deliver(mqtt, cfg["broker"], cfg["port"], spool):
            print(f"fleet-event: {args.stage} is not sent yet: no acknowledgement from {cfg['broker']}. It is kept in"
                  f" {spool}; the fleet agent sends it", file=sys.stderr)
            sys.exit(KEPT)
        return
    with short_client(mqtt, cfg["broker"], cfg["port"], time.monotonic() + ACK_SECONDS) as client:
        sent = client and fleet_agent.confirmed([client.publish(topic, json.dumps(payload), qos=1)], ACK_SECONDS)
    if not sent:
        sys.exit(f"fleet-event: {args.stage} was NOT sent: no acknowledgement from {cfg['broker']}")


if __name__ == "__main__":
    main()
