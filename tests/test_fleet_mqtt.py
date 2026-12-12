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
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "fleet-scripts"))
import fleet_agent  # noqa: E402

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
        assert done.returncode == 0 and f"{stage} is not sent yet" in done.stderr
    assert len(waiting(event)) == 2
    site = Listener(broker)
    import fleet_event
    fleet_agent.run({"site": "welland", "broker": "127.0.0.1", "port": broker}, fleet_agent.mqtt_client(mqtt),
                    lambda: DOC, sleep_fn=lambda s: None, beats=1, notify_fn=lambda m: None,
                    kept_fn=lambda client: fleet_event.send_kept(client, event.spool))
    site.until(lambda: len(site.stages()) == 3)
    assert site.stages() == ["fpga-verifying", "fpga-verified", "shutdown"] and waiting(event) == []
    assert [kind for kind, _ in site.got][0] == "registration"  # the site drops events of a machine it does not know


def test_beats_without_a_broker_do_not_multiply_an_event(event):
    """The client keeps what it is given while it is not connected, and sends all of it later."""
    import fleet_event
    event(free_port(), "fpga-verified")
    client = fleet_agent.mqtt_client(mqtt)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        client.connect("127.0.0.1", silent.getsockname()[1])
        client.loop_start()
        assert [fleet_event.send_kept(client, event.spool) for _ in range(3)] == [1, 1, 1]
        assert len(client._out_messages) == 0
        client.disconnect()
        client.loop_stop()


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
    assert done.returncode == 0 and "no acknowledgement from 127.0.0.1" in done.stderr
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
    import threading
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
