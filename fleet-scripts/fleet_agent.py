#!/usr/bin/env python3
"""fpgas.online fleet agent.

Publishes a retained registration document, a retained 60 s status beat
(with a retained LWT so the broker flips the Pi offline within seconds of
it vanishing), and a shutdown status + event on SIGTERM. Sends the boot events
fleet-event could not (fleet_event.py). Re-collects the
document every 6 h or on SIGHUP -- and on every beat for the first hour
after boot, while the Pi settles -- and republishes registration only when
the fingerprint changes. A document with fields that could not be read is
collected again at every beat, and held back while the fault may pass
(Collector).

Config: /etc/fpgas-online/fleet.toml (site, broker, port — no credentials,
the site broker's LAN listener is anonymous). stdlib + python3-paho-mqtt.
"""

import argparse
import datetime
import hashlib
import json
import os
import signal
import socket
import time
import tomllib

CONFIG_PATH = "/etc/fpgas-online/fleet.toml"
BEAT_SECONDS = 60
RECOLLECT_EVERY = 6 * 60 * 60 // BEAT_SECONDS  # beats between re-collects
# The agent starts early in the boot, so the site knows the Pi is up, before
# what the document describes has settled: the FPGA boot check (fpgas-verify,
# up to 30 min) runs after the agent and leaves its board running a test
# design, and the TT bridge (whose /health says which TT board is fitted)
# starts only once the check is done. So until the Pi has been up this long,
# every beat re-collects (a fingerprint that did not change republishes
# nothing).
SETTLE_SECONDS = 60 * 60
# How long the first registration and status may take to be acknowledged
# before the agent tells systemd it is ready anyway (a broker that is down
# must not hold up the FPGA boot check, which is After= this unit).
READY_WAIT_SECONDS = 30
# A registration that could not be read whole (collect.py: null fields) does
# not replace a complete one until this many collections in a row, a beat
# apart, were incomplete: a passing fault never shows, a lasting one does
# within minutes.
FAULTS_HELD = 3
# There is nothing to hold at the start, so the first document is read once
# more, after this long, when something in it was not read. Once: the start
# has a time limit (fleet-agent.service, TimeoutStartSec).
START_RETRY_SECONDS = 5
# Null at every start, until the boot check is done (SETTLE_SECONDS above):
# until it has been read once, a document that lacks only this is complete.
EXPECTED_AT_START = {"fpga.tt_board_present"}
# How long a stop waits for the broker to have the last two messages. Without
# the wait the program ended before they and the DISCONNECT were out, and the
# broker then said "connection-lost" for an orderly stop.
STOP_WAIT_SECONDS = 5


def fingerprint(doc):
    # MUST stay byte-identical to fleet.services.fingerprint on the server
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def not_read(doc):
    """The fields of a registration that are null: collect.py did not read them."""
    return {f"{name}.{field}" for name, section in doc.items() if isinstance(section, dict)
            for field, value in section.items() if value is None}


class Collector:
    """collect_fn, with the last complete document held through a passing
    fault (FAULTS_HELD)."""

    def __init__(self, collect_fn, sleep_fn):
        self.collect_fn, self.sleep_fn = collect_fn, sleep_fn
        self.last = None  # the document returned last
        self.expected = EXPECTED_AT_START  # what may be null still
        self.complete = None  # the document to hold, while there is one
        self.faults = 0  # incomplete collections in a row
        self.no_serial = 0  # collections in a row that did not read the Pi's serial
        self.again = False  # something was not read: collect again at the next beat

    def __call__(self):
        self.last = self._collect()
        return self.last

    def _collect(self):
        try:
            doc = self.collect_fn()
        except SystemExit as exc:  # the Pi's serial was not read
            self.no_serial += 1
            if self.last is None or self.no_serial >= FAULTS_HELD:
                raise
            print(f"{exc}; keeping the last registration for now", flush=True)
            self.again = True
            return self.last
        self.no_serial = 0
        if self.last is None and not_read(doc) - self.expected:
            self.sleep_fn(START_RETRY_SECONDS)
            doc = self.collect_fn()
        self.again = bool(not_read(doc))
        self.expected = self.expected & not_read(doc)
        missing = not_read(doc) - self.expected
        if not missing:
            self.complete, self.faults = doc, 0
            return doc
        self.faults += 1
        if self.complete is None:
            return doc
        fields = ", ".join(sorted(missing))
        if self.faults < FAULTS_HELD:
            if self.faults == 1:
                print(f"fleet agent: keeping the last complete registration for now; not read: {fields}", flush=True)
            return self.complete
        print(f"fleet agent: still not read, registered as null: {fields}", flush=True)
        self.complete = None
        return doc


def load_config(path=CONFIG_PATH):
    with open(path, "rb") as f:
        return tomllib.load(f)


def topics(site, serial):
    base = f"fpgas/{site}/pi/{serial}"
    return {kind: f"{base}/{kind}"
            for kind in ("registration", "status", "event")}


def boot_id():
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def uptime_s():
    with open("/proc/uptime") as f:
        return int(float(f.read().split()[0]))


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def mqtt_client(mqtt):
    """A paho-mqtt client on bookworm's 1.6.1 and on trixie's 2.x alike.

    paho 2.0 added CallbackAPIVersion and wants it passed explicitly; 1.6.1
    has no such attribute, so naming it unconditionally crashed the agent on
    every bookworm Pi. The two callbacks take what either version passes: the
    reason is the one after the flags, and 1.x's on_disconnect has no flags."""
    api = getattr(mqtt, "CallbackAPIVersion", None)
    client = mqtt.Client(api.VERSION2) if api else mqtt.Client()
    said = []  # the last thing said: a client that tries for ever says each new thing once

    def say(words):
        if said != [words]:
            said[:] = [words]
            print(f"fleet: {words}", flush=True)

    def on_connect(client, userdata, flags, reason, *properties):
        if reason == 0:
            said and say("connected to the broker again")
        else:
            say(f"the broker refuses the connection: {reason if api else mqtt.connack_string(reason)}")

    def on_disconnect(client, userdata, *args):
        reason = args[1] if api else args[0]
        if reason != 0 and not (said and said[0].startswith("the broker refuses")):
            say(f"the connection to the broker is lost: {reason if api else mqtt.error_string(reason)}")

    client.on_connect, client.on_disconnect = on_connect, on_disconnect
    return client


def sd_notify(message):
    """Send `message` to systemd's notify socket (Type=notify); nothing
    outside systemd."""
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):  # abstract namespace
        path = "\0" + path[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect(path)
        s.sendall(message.encode())


def confirmed(infos, timeout, clock=time.monotonic):
    """Wait (up to `timeout` s in all) for the broker to acknowledge each
    QoS 1 publish; True when all were."""
    deadline = clock() + timeout
    for info in infos:
        try:
            info.wait_for_publish(timeout=max(0.0, deadline - clock()))
        except (RuntimeError, ValueError):
            return False
    return all(info.is_published() for info in infos)


def status_payload(boot_id, uptime_s, fingerprint):
    return {"online": True, "boot_id": boot_id, "uptime_s": uptime_s,
            "fingerprint": fingerprint, "ts": _now_iso()}


def run(cfg, client, collect_fn, now_fn=_now_iso, sleep_fn=time.sleep,
        beats=None, recollect_every=RECOLLECT_EVERY, uptime_fn=uptime_s,
        notify_fn=sd_notify, kept_fn=None):
    """The agent loop. client/collect_fn/sleep_fn/uptime_fn/notify_fn
    injectable for tests; beats=None runs until SIGTERM/SIGINT, an integer
    runs that many status beats then shuts down (as if signalled).
    kept_fn() sends the events that wait (fleet_event.deliver).

    Ready (systemd Type=notify) once the broker has acknowledged the
    registration and the first status: the FPGA boot check is After= this
    unit, and the site drops boot events from a machine it has not seen
    register, so the check's `fpga-verifying` must not get there first."""
    stopping = []
    recollect = []
    try:
        signal.signal(signal.SIGTERM, lambda *a: stopping.append(True))
        signal.signal(signal.SIGINT, lambda *a: stopping.append(True))
        signal.signal(signal.SIGHUP, lambda *a: recollect.append(True))
    except ValueError:  # not the main thread (tests)
        pass

    collect_fn = Collector(collect_fn, sleep_fn)
    doc = collect_fn()
    serial = doc["machine"]["serial"]
    t = topics(cfg["site"], serial)
    # LWT before connect: the broker owns the offline transition
    client.will_set(t["status"],
                    json.dumps({"online": False, "reason": "connection-lost"}),
                    qos=1, retain=True)
    client.connect(cfg["broker"], cfg["port"])
    client.loop_start()

    last_fp = fingerprint(doc)
    first = [client.publish(t["registration"], json.dumps(doc), qos=1,
                            retain=True)]

    beat = 0
    while not stopping and (beats is None or beat < beats):
        info = client.publish(t["status"],
                              json.dumps(status_payload(boot_id(), uptime_fn(),
                                                        last_fp)),
                              qos=1, retain=True)
        if first:
            first.append(info)
            if not confirmed(first, READY_WAIT_SECONDS):
                print("fleet agent: the broker has not acknowledged the "
                      "registration yet; carrying on", flush=True)
            notify_fn("READY=1")
            first = []
        if kept_fn:  # after the registration: the site drops an event of a machine it does not know
            kept_fn()
        beat += 1
        if (recollect or collect_fn.again or beat % recollect_every == 0
                or uptime_fn() < SETTLE_SECONDS):
            recollect.clear()
            doc = collect_fn()
            fp = fingerprint(doc)
            if fp != last_fp:
                last_fp = fp
                client.publish(t["registration"], json.dumps(doc),
                               qos=1, retain=True)
        if beats is None or beat < beats:
            for _ in range(BEAT_SECONDS):  # by the second: sleep() goes on after a signal
                if stopping or recollect:
                    break
                sleep_fn(1)

    last = [client.publish(t["status"],
                           json.dumps({"online": False, "reason": "shutdown"}),
                           qos=1, retain=True),
            client.publish(t["event"],
                           json.dumps({"stage": "shutdown", "boot_id": boot_id(),
                                       "ts": now_fn(), "detail": {}}),
                           qos=1)]
    if not confirmed(last, STOP_WAIT_SECONDS):
        print("fleet agent: the broker has not acknowledged the shutdown",
              flush=True)
    client.disconnect()
    client.loop_stop()


def main():
    import collect
    import fleet_event
    import paho.mqtt.client as mqtt

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=CONFIG_PATH)
    args = parser.parse_args()
    cfg = load_config(args.config)

    def collect_fn():
        # hostname="" -> collect falls back to /etc/hostname, then the
        # kernel hostname (the netboot fleet's /etc/hostname is empty)
        return collect.document(site=cfg["site"])

    client = mqtt_client(mqtt)
    run(cfg, client, collect_fn,
        kept_fn=lambda: fleet_event.deliver(mqtt, cfg["broker"], cfg["port"]))


if __name__ == "__main__":
    main()
