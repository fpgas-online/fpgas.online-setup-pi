"""The fleet scripts against a real paho-mqtt and a real mosquitto.

Skipped unless both are present; FLEET_MQTT_REQUIRED=1 (set in CI) turns the
skip into a failure. CI runs it once per paho-mqtt the Pi roots ship (bookworm
1.6.1, trixie 2.x): the unit tests use a fake client, which cannot catch an
API the installed library does not have."""

import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "fleet-scripts"))
import fleet_agent  # noqa: E402
import fleet_event  # noqa: E402

REQUIRED = os.environ.get("FLEET_MQTT_REQUIRED") == "1"
try:
    import paho.mqtt.client as mqtt
    import paho.mqtt.subscribe as subscribe
except ImportError:
    if REQUIRED:
        raise
    pytest.skip("paho-mqtt not installed", allow_module_level=True)
MOSQUITTO = shutil.which("mosquitto") or shutil.which("mosquitto", path="/usr/sbin")

DOC = {"schema": 1, "machine": {"serial": "c36b093f773d46b8"},
       "connection": {"site": "welland", "hostname": "pi-sw2-p47"}}


@pytest.fixture
def broker():
    if not MOSQUITTO:
        if REQUIRED:
            pytest.fail("mosquitto not installed and FLEET_MQTT_REQUIRED=1")
        pytest.skip("mosquitto not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # No config file: Ubuntu 26.04's mosquitto ships an enforced AppArmor
    # profile that only lets /usr/sbin/mosquitto read config under
    # /etc/mosquitto, so "-c <tmp file>" fails with "Unable to open config
    # file" (issue #24). With only -p, mosquitto 2.x runs in local only mode:
    # it listens on 127.0.0.1 and ::1 and allows anonymous clients.
    proc = subprocess.Popen([MOSQUITTO, "-p", str(port)])
    try:
        deadline = time.monotonic() + 10
        while True:
            if proc.poll() is not None:
                pytest.fail(f"mosquitto exited with {proc.returncode}"
                            " before it accepted connections")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        yield port
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_agent_registers_through_a_real_broker(broker):
    cfg = {"site": "welland", "broker": "127.0.0.1", "port": broker}
    client = fleet_agent.mqtt_client(mqtt)
    fleet_agent.run(cfg, client, lambda: DOC, sleep_fn=lambda s: None, beats=1)
    msg = subscribe.simple("fpgas/welland/pi/c36b093f773d46b8/registration",
                           hostname="127.0.0.1", port=broker, retained=True)
    assert json.loads(msg.payload) == DOC


EVENT = pathlib.Path(fleet_agent.__file__).with_name("fleet_event.py")
TOPIC = "fpgas/welland/pi/c36b093f773d46b8/event"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def event(tmp_path):
    """event(port, stage): run fleet-event as the Pi does; its spool is event.spool."""
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("Serial\t\t: c36b093f773d46b8\n")

    def run(port, stage, spool=None):
        (tmp_path / "fleet.toml").write_text(f'site = "welland"\nbroker = "127.0.0.1"\nport = {port}\n')
        return subprocess.run(
            [sys.executable, str(EVENT), stage, "--detail", "result=pass", "--config", str(tmp_path / "fleet.toml"),
             "--spool", str(spool or run.spool), "--cpuinfo", str(cpuinfo)],
            capture_output=True, text=True, timeout=60)

    run.spool = tmp_path / "spool"
    return run


class Listener:
    """What the broker forwards on the fleet's topics, as the site's consumer gets it."""

    def __init__(self, port):
        self.got = []
        self.client = fleet_agent.mqtt_client(mqtt)
        self.client.on_message = lambda c, u, m: self.got.append((m.topic.rsplit("/", 1)[1], json.loads(m.payload)))
        ready = []
        self.client.on_subscribe = lambda *a: ready.append(True)
        self.client.connect("127.0.0.1", port)
        self.client.loop_start()
        self.client.subscribe("fpgas/+/pi/+/+", qos=1)
        self.until(lambda: ready)

    def until(self, done, seconds=15):
        end = time.monotonic() + seconds
        while not done():
            assert time.monotonic() < end, self.got
            time.sleep(0.02)

    def stages(self):
        return [doc["stage"] for kind, doc in self.got if kind == "event"]


def waiting(event):
    return sorted(p.name for p in event.spool.glob("*.json"))


def test_an_event_is_sent_and_nothing_stays(broker, event):
    site = Listener(broker)
    done = event(broker, "fpga-verified")
    assert (done.returncode, done.stderr) == (0, "") and waiting(event) == []
    site.until(site.stages)
    kind, doc = site.got[0]
    assert kind == "event" and doc["stage"] == "fpga-verified" and doc["detail"] == {"result": "pass"}


def test_events_a_broker_missed_are_sent_by_the_agent_in_their_order(broker, event):
    """The broker is away while a board's check ends: before, the site never heard the result."""
    for stage in ("fpga-verifying", "fpga-verified"):
        done = event(free_port(), stage)
        assert done.returncode == fleet_event.KEPT and f"{stage} is not sent yet" in done.stderr
    assert len(waiting(event)) == 2
    site = Listener(broker)
    fleet_agent.run({"site": "welland", "broker": "127.0.0.1", "port": broker}, fleet_agent.mqtt_client(mqtt),
                    lambda: DOC, sleep_fn=lambda s: None, beats=1, notify_fn=lambda m: None,
                    kept_fn=lambda: deliver(broker, event))
    site.until(lambda: len(site.stages()) == 3)
    assert site.stages() == ["fpga-verifying", "fpga-verified", "shutdown"] and waiting(event) == []
    assert [kind for kind, _ in site.got][0] == "registration"  # the site drops events of a machine it does not know


def deliver(port, event):
    return fleet_event.deliver(mqtt, "127.0.0.1", port, event.spool)


class SlowBroker:
    """Accepts every client, and acknowledges an event after `delay` seconds, or never (None)."""

    def __init__(self, delay=None):
        self.delay, self.published = delay, 0
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            conn, _ = self.server.accept()
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        with conn, conn.makefile("rb") as f:
            while head := f.read(1):
                length, factor, byte = 0, 1, 128
                while byte >= 128:
                    byte = f.read(1)[0]
                    length += (byte % 128) * factor
                    factor *= 128
                body = f.read(length)
                kind = head[0] // 16
                if kind == 1:
                    conn.sendall(b"\x20\x02\x00\x00")  # CONNACK, accepted
                elif kind == 3:
                    self.published += 1
                    if self.delay is not None:
                        time.sleep(self.delay)
                        topic = int.from_bytes(body[:2], "big")
                        conn.sendall(b"\x40\x02" + body[2 + topic:4 + topic])  # PUBACK


def keep(event, *stages):
    event.spool.mkdir(exist_ok=True)
    for stage in stages:
        fleet_event.keep(event.spool, TOPIC, {"stage": stage})


def test_an_event_leaves_the_spool_only_when_it_is_acknowledged(broker, event, monkeypatch):
    monkeypatch.setattr(fleet_event, "ACK_SECONDS", 0.5)
    keep(event, "fpga-verifying", "fpga-verified")
    silent = SlowBroker()
    assert [deliver(silent.port, event) for _ in range(2)] == [2, 2]
    assert silent.published == 2  # the first one, twice: no newer one goes ahead of it
    site = Listener(broker)
    assert deliver(broker, event) == 0 and waiting(event) == []
    site.until(lambda: len(site.stages()) == 2)
    assert site.stages() == ["fpga-verifying", "fpga-verified"]


def test_a_slow_broker_does_not_take_more_than_its_time(event, monkeypatch):
    monkeypatch.setattr(fleet_event, "SEND_SECONDS", 3)
    keep(event, *map(str, range(20)))
    start = time.monotonic()
    slow = SlowBroker(delay=0.4)
    left = deliver(slow.port, event)
    assert time.monotonic() - start < 4 and 10 < left < 20 and len(waiting(event)) == left
    assert slow.published == 20 - left  # none sent with no time left for its answer


def test_two_senders_at_once_send_each_event_once_and_in_order(broker, event):
    stages = [str(n) for n in range(60)]
    keep(event, *stages)
    site = Listener(broker)
    threads = [threading.Thread(target=deliver, args=(broker, event)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    site.until(lambda: len(site.stages()) >= 60)
    time.sleep(0.3)  # for a copy that should not come
    assert site.stages() == stages


def test_a_sender_does_not_wait_longer_than_its_time_for_another(broker, event, monkeypatch):
    monkeypatch.setattr(fleet_event, "SEND_SECONDS", 1)
    keep(event, "ssh-up")
    with fleet_event.locked(event.spool, "send"):
        assert deliver(broker, event) == 1


def test_events_kept_at_once_do_not_take_each_others_place(event):
    threads = [threading.Thread(target=keep, args=(event, *[f"{n}-{m}" for m in range(25)])) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({path.read_text() for path in event.spool.glob("*.json")}) == 200


def test_a_half_written_event_is_not_one(event, monkeypatch):
    def full(path, text):
        with open(path, "w") as f:
            f.write(text[:10])
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(pathlib.Path, "write_text", full)
    with pytest.raises(OSError):
        keep(event, "ssh-up")
    assert waiting(event) == []


def test_a_file_that_is_no_event_is_put_aside_and_said(broker, event, capfd):
    keep(event, "one", "two")
    (event.spool / "00000001.json").write_text("{")
    site = Listener(broker)
    assert deliver(broker, event) == 0 and waiting(event) == []
    site.until(site.stages)
    assert site.stages() == ["two"] and (event.spool / "00000001.bad").exists()
    assert "is no event, put aside" in capfd.readouterr().err


def test_the_next_event_takes_the_waiting_ones_with_it(broker, event):
    event(free_port(), "fpga-verifying")
    site = Listener(broker)
    assert event(broker, "fpga-verified").returncode == 0
    site.until(lambda: len(site.stages()) == 2)
    assert site.stages() == ["fpga-verifying", "fpga-verified"] and waiting(event) == []


def test_an_event_the_broker_never_acknowledges_is_kept_and_said(event):
    """It was lost with exit status 0 and no word."""
    with socket.create_server(("127.0.0.1", 0)) as silent:  # takes the connection, answers nothing
        done = event(silent.getsockname()[1], "fpga-verified")
    assert done.returncode == fleet_event.KEPT and "no acknowledgement from 127.0.0.1" in done.stderr
    assert len(waiting(event)) == 1


def test_an_event_that_can_be_neither_sent_nor_kept_fails(event, tmp_path):
    (tmp_path / "file").write_text("")
    done = event(free_port(), "fpga-verified", spool=tmp_path / "file")
    assert done.returncode == 1 and "fpga-verified was NOT sent" in done.stderr


def test_an_event_that_cannot_be_kept_is_still_sent(broker, event, tmp_path):
    (tmp_path / "file").write_text("")
    site = Listener(broker)
    done = event(broker, "fpga-verified", spool=tmp_path / "file")
    assert done.returncode == 0 and "cannot be kept" in done.stderr
    site.until(site.stages)


def test_an_orderly_stop_is_no_lost_connection(broker):
    """The broker published the last will over the shutdown status when the agent ended without a DISCONNECT."""
    site = Listener(broker)
    cfg = {"site": "welland", "broker": "127.0.0.1", "port": broker}
    code = ("import sys, paho.mqtt.client as m; sys.path.insert(0, sys.argv[1]); import fleet_agent as a;"
            f"a.run({cfg!r}, a.mqtt_client(m), lambda: {DOC!r}, sleep_fn=lambda s: None, beats=1)")
    for n in range(1, 11):
        subprocess.run([sys.executable, "-c", code, str(EVENT.parent)], check=True, timeout=30)
        site.until(lambda n=n: len(site.stages()) == n)
    time.sleep(0.5)  # for a will that should not come
    ends = [doc["reason"] for kind, doc in site.got if kind == "status" and not doc["online"]]
    assert ends == ["shutdown"] * 10


def test_a_broker_that_refuses_is_named_once(capfd):
    """It used to be tried for ever without a word of the reason."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        def refuse():
            for _ in range(2):
                c, _ = s.accept()
                c.recv(1000)
                c.sendall(b"\x20\x02\x00\x05")  # CONNACK 5: not authorised
                c.close()
        thread = threading.Thread(target=refuse)
        thread.start()
        client = fleet_agent.mqtt_client(mqtt)
        client.connect("127.0.0.1", s.getsockname()[1])
        client.loop_start()
        thread.join(timeout=15)
        assert not thread.is_alive()
        time.sleep(0.5)
        client.disconnect()
        client.loop_stop()
    out = capfd.readouterr().out
    assert out.count("the broker refuses the connection") == 1 and "uthori" in out
