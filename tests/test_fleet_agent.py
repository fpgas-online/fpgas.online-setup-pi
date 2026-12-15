import json
import os
import pathlib
import signal
import socket
import sys
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "fleet-scripts"))
import fleet_agent  # noqa: E402
import fleet_event  # noqa: E402

DOC = {"schema": 1, "machine": {"serial": "c36b093f773d46b8"},
       "connection": {"site": "welland", "hostname": "pi-sw2-p47"}}
CFG = {"site": "welland", "broker": "10.21.0.1", "port": 1883}


class FakeInfo:
    def __init__(self, calls, topic):
        self.calls, self.topic = calls, topic

    def wait_for_publish(self, timeout=None):
        self.calls.append(("acked", self.topic))

    def is_published(self):
        return True


class FakeClient:
    def __init__(self):
        self.calls = []      # ordered (method, ...) tuples
        self.published = []  # (topic, payload dict, retain)

    def will_set(self, topic, payload, qos=0, retain=False):
        self.calls.append(("will_set", topic, json.loads(payload), retain))

    def connect(self, host, port):
        self.calls.append(("connect", host, port))

    def loop_start(self):
        self.calls.append(("loop_start",))

    def publish(self, topic, payload, qos=0, retain=False):
        self.calls.append(("publish", topic))
        self.published.append((topic, json.loads(payload), retain))
        return FakeInfo(self.calls, topic)

    def disconnect(self):
        self.calls.append(("disconnect",))

    def loop_stop(self):
        self.calls.append(("loop_stop",))


def run(client, collect_fn, beats, recollect_every=360, uptime=10**6):
    fleet_agent.run(CFG, client, collect_fn, sleep_fn=lambda s: None,
                    beats=beats, recollect_every=recollect_every,
                    uptime_fn=lambda: uptime,
                    notify_fn=lambda m: client.calls.append(("notify", m)))


def test_lwt_set_retained_on_status_topic_before_connect():
    client = FakeClient()
    run(client, lambda: DOC, beats=0)
    will, connect = client.calls[0], client.calls[1]
    assert will[0] == "will_set" and connect[0] == "connect"
    assert will[1] == "fpgas/welland/pi/c36b093f773d46b8/status"
    assert will[2] == {"online": False, "reason": "connection-lost"}
    assert will[3] is True  # retained


def test_registration_retained_and_republished_only_on_change():
    client = FakeClient()
    docs = [DOC, DOC, {**DOC, "peripherals": {"usb": [{"vid": "0403"}]}}]
    run(client, lambda: docs.pop(0), beats=2, recollect_every=1)
    reg_topic = "fpgas/welland/pi/c36b093f773d46b8/registration"
    regs = [(t, r) for t, _, r in client.published if t == reg_topic]
    assert regs == [(reg_topic, True), (reg_topic, True)]  # initial + change


def test_status_beats_carry_online_and_fingerprint():
    client = FakeClient()
    run(client, lambda: DOC, beats=2)
    status_topic = "fpgas/welland/pi/c36b093f773d46b8/status"
    beats = [p for t, p, r in client.published if t == status_topic and p["online"]]
    assert len(beats) == 2
    assert beats[0]["fingerprint"] == fleet_agent.fingerprint(DOC)
    assert beats[0]["ts"]  # ISO timestamp present


def test_shutdown_publishes_offline_status_and_event():
    client = FakeClient()
    run(client, lambda: DOC, beats=1)
    status_topic = "fpgas/welland/pi/c36b093f773d46b8/status"
    event_topic = "fpgas/welland/pi/c36b093f773d46b8/event"
    last_status = [p for t, p, r in client.published if t == status_topic][-1]
    assert last_status == {"online": False, "reason": "shutdown"}
    events = [p for t, p, r in client.published if t == event_topic]
    assert events and events[-1]["stage"] == "shutdown"
    assert client.calls[-2:] == [("disconnect",), ("loop_stop",)]


def test_load_config_and_topics(tmp_path):
    cfg_file = tmp_path / "fleet.toml"
    cfg_file.write_text('site = "welland"\nbroker = "10.21.0.1"\nport = 1883\n')
    cfg = fleet_agent.load_config(cfg_file)
    assert cfg == CFG
    t = fleet_agent.topics("welland", "abc")
    assert t == {"registration": "fpgas/welland/pi/abc/registration",
                 "status": "fpgas/welland/pi/abc/status",
                 "event": "fpgas/welland/pi/abc/event"}


def test_fleet_event_builds_topic_and_payload():
    topic, payload = fleet_event.build(
        stage="ssh-up", details=["port=22"], site="welland", serial="abc",
        boot_id="b1", ts="2026-09-01T00:00:00+00:00")
    assert topic == "fpgas/welland/pi/abc/event"
    assert payload == {"stage": "ssh-up", "boot_id": "b1",
                       "ts": "2026-09-01T00:00:00+00:00",
                       "detail": {"port": "22"}}


class _Paho1:
    """paho-mqtt 1.6.1 (bookworm): no CallbackAPIVersion."""
    class Client:
        def __init__(self, *args):
            self.args = args


class _Paho2(_Paho1):
    """paho-mqtt 2.x (trixie): the callback API must be chosen."""
    class CallbackAPIVersion:
        VERSION2 = "v2"


def test_mqtt_client_on_paho_1_passes_no_callback_api():
    assert fleet_agent.mqtt_client(_Paho1).args == ()


def test_mqtt_client_on_paho_2_picks_callback_api_version2():
    assert fleet_agent.mqtt_client(_Paho2).args == ("v2",)


def test_every_beat_recollects_while_the_boot_settles():
    # The FPGA check and then the TT bridge come up after the agent: while
    # the Pi has been up under SETTLE_SECONDS, each beat re-collects, so the
    # TT board (or the test design the check left running) is registered
    # within a beat, not 6 h later.
    reg_topic = "fpgas/welland/pi/c36b093f773d46b8/registration"
    tt = {**DOC, "fpga": {"boards": [{"kind": "tt-demo-board"}]}}
    client = FakeClient()
    docs = [DOC, DOC, tt]
    run(client, lambda: docs.pop(0), beats=2, uptime=120)
    regs = [p for t, p, r in client.published if t == reg_topic]
    assert regs == [DOC, tt]
    # Once settled, only every recollect_every beats (or SIGHUP).
    client = FakeClient()
    calls = []
    run(client, lambda: calls.append(1) or DOC, beats=3,
        uptime=fleet_agent.SETTLE_SECONDS)
    assert len(calls) == 1


def test_ready_only_once_registration_and_status_are_acknowledged():
    # fpgas-verify is After= the agent (Type=notify) and its fpga-verifying
    # is dropped by the site for a machine that has not registered.
    client = FakeClient()
    run(client, lambda: DOC, beats=3)
    reg = "fpgas/welland/pi/c36b093f773d46b8/registration"
    status = "fpgas/welland/pi/c36b093f773d46b8/status"
    calls = [c for c in client.calls if c[0] in ("publish", "acked", "notify")]
    ready = calls.index(("notify", "READY=1"))
    assert ("acked", reg) in calls[:ready] and ("acked", status) in calls[:ready]
    assert calls.count(("notify", "READY=1")) == 1


class Unacked(FakeInfo):
    def wait_for_publish(self, timeout=None):
        raise RuntimeError("Message publish failed: The client is not currently connected.")

    def is_published(self):
        return False


def test_ready_anyway_when_the_broker_does_not_acknowledge():
    assert fleet_agent.confirmed([Unacked([], "t")], 1) is False
    client = FakeClient()
    client.publish = lambda *a, **k: Unacked(client.calls, a[0])
    run(client, lambda: DOC, beats=1)
    assert ("notify", "READY=1") in client.calls


def test_sd_notify_sends_to_the_socket(tmp_path, monkeypatch):
    path = str(tmp_path / "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        fleet_agent.sd_notify("READY=1")
        assert server.recv(64) == b"READY=1"
    monkeypatch.delenv("NOTIFY_SOCKET")
    fleet_agent.sd_notify("READY=1")  # outside systemd: nothing, no error


def test_the_acknowledgements_share_one_deadline():
    now = [0.0]
    given = []

    class Slow(FakeInfo):
        def wait_for_publish(self, timeout=None):
            given.append(timeout)
            now[0] += timeout  # never acknowledged: waits it all out

        def is_published(self):
            return False

    infos = [Slow([], "registration"), Slow([], "status")]
    assert fleet_agent.confirmed(infos, 30, clock=lambda: now[0]) is False
    assert given == [30, 0.0] and now[0] == 30



REG_TOPIC = "fpgas/welland/pi/c36b093f773d46b8/registration"
FULL = {**DOC, "software": {"packages": {"fpgas-online-setup-pi": "1.2"}}, "fpga": {"tt_board_present": False}}
GAP = {**FULL, "software": {"packages": None}}
NO_BRIDGE = {**FULL, "fpga": {"tt_board_present": None}}


def registered(docs, uptime=10**6, retried=False):
    """What an agent that collects `docs`, one a beat, registers; and what it
    slept. `retried`: the first two are both collected at the start."""
    client, docs, slept = FakeClient(), list(docs), []
    beats = len(docs) - (2 if retried else 1)
    fleet_agent.run(CFG, client, lambda: docs.pop(0), sleep_fn=slept.append, beats=beats,
                    recollect_every=360 if uptime >= fleet_agent.SETTLE_SECONDS else 1,
                    uptime_fn=lambda: uptime, notify_fn=lambda m: None)
    return [p for t, p, r in client.published if t == REG_TOPIC], slept


def test_a_passing_fault_does_not_replace_a_complete_registration(capsys):
    docs, _ = registered([FULL, GAP, GAP, FULL], uptime=120)
    assert docs == [FULL]
    out = capsys.readouterr().out
    assert out.count("software.packages") == 1 and "keeping" in out


def test_a_fault_that_lasts_is_registered_as_it_is():
    docs, _ = registered([FULL] + [GAP] * fleet_agent.FAULTS_HELD + [FULL], uptime=120)
    assert docs == [FULL, GAP, FULL]


def test_a_fault_at_the_start_is_looked_at_again_before_the_first_registration():
    docs, slept = registered([GAP, FULL, FULL], uptime=120, retried=True)
    assert docs == [FULL] and slept[0] == fleet_agent.START_RETRY_SECONDS
    docs, slept = registered([GAP, GAP, FULL], uptime=120, retried=True)
    assert docs == [GAP, FULL]  # the Pi registers all the same: the boot check waits for that


def test_the_tt_bridge_not_up_yet_does_not_hold_up_the_start():
    # it starts after the boot check, which is After= this unit
    docs, slept = registered([NO_BRIDGE, FULL], uptime=120)
    assert docs == [NO_BRIDGE, FULL] and fleet_agent.START_RETRY_SECONDS not in slept


def test_a_passing_fault_does_not_show_while_the_tt_bridge_is_not_up_yet():
    gap = {**GAP, "fpga": {"tt_board_present": None}}
    docs, _ = registered([NO_BRIDGE, gap, gap, NO_BRIDGE, FULL], uptime=120)
    assert docs == [NO_BRIDGE, FULL]


def test_a_tt_bridge_that_goes_away_later_is_a_fault_like_any_other():
    docs, _ = registered([FULL, NO_BRIDGE, NO_BRIDGE, FULL], uptime=120)
    assert docs == [FULL]
    docs, _ = registered([NO_BRIDGE, FULL] + [NO_BRIDGE] * fleet_agent.FAULTS_HELD, uptime=120)
    assert docs == [NO_BRIDGE, FULL, NO_BRIDGE]


def test_faults_are_counted_from_the_last_complete_reading():
    docs, _ = registered([FULL, GAP, GAP, FULL, GAP, FULL], uptime=120)
    assert docs == [FULL]


def test_the_agent_goes_back_to_its_usual_pace_once_everything_is_read():
    count = []
    docs = [FULL, GAP, FULL]

    def collect_fn():
        count.append(1)
        return docs.pop(0) if docs else FULL
    # a reading at beat 10 that fails, the next one at once, and then at beat 20
    fleet_agent.run(CFG, FakeClient(), collect_fn, sleep_fn=lambda s: None, beats=25, recollect_every=10,
                    uptime_fn=lambda: 10**6, notify_fn=lambda m: None)
    assert len(count) == 4


def test_a_lasting_fault_is_said_once(capsys):
    registered([FULL] + [GAP] * 8, uptime=120)
    assert capsys.readouterr().out.count("still not read") == 1


def collects(*results):
    """A collect_fn that gives these, one a call; a SystemExit is raised."""
    results = list(results)

    def collect_fn():
        result = results.pop(0)
        if isinstance(result, SystemExit):
            raise result
        return result
    return collect_fn


def test_a_serial_not_read_once_does_not_end_a_running_agent(capsys):
    gone = SystemExit("no serial")
    collector = fleet_agent.Collector(collects(FULL, gone, gone, FULL, gone, gone, gone), lambda s: None)
    assert [collector() for _ in range(6)] == [FULL] * 6
    assert "no serial; keeping the last registration" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        collector()
    # nor while something else has not been read for long
    collector = fleet_agent.Collector(collects(FULL, GAP, GAP, GAP, GAP, gone, gone, GAP, gone), lambda s: None)
    assert [collector() for _ in range(9)] == [FULL] * 3 + [GAP] * 6


def test_an_incomplete_registration_is_collected_again_at_the_next_beat_once_settled():
    docs, _ = registered([GAP, GAP, FULL], retried=True)  # beats far apart: RECOLLECT_EVERY
    assert docs == [GAP, FULL]


def test_the_agent_stops_when_the_pi_has_no_serial():
    def collect_fn():
        raise SystemExit("no serial")
    client = FakeClient()
    with pytest.raises(SystemExit):
        run(client, collect_fn, beats=1)
    assert client.calls == []  # nothing said under an empty name


def test_a_stop_does_not_wait_for_the_next_beat():
    """It took up to 60 s, and held up the Pi's reboot for as long."""
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.01)

    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    client = FakeClient()
    try:
        fleet_agent.run(CFG, client, lambda: DOC, sleep_fn=sleep, uptime_fn=lambda: 10**6, notify_fn=lambda m: None)
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)
    assert slept == [1, 1, 1]
    assert client.published[-1][1]["stage"] == "shutdown"
    # acknowledged before the DISCONNECT, which is out before the thread ends
    assert [c[0] for c in client.calls[-4:]] == ["acked", "acked", "disconnect", "loop_stop"]


def test_sighup_is_answered_within_a_second():
    """It used to wait for the next beat, up to a minute."""
    slept, collected = [], []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 2:
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.01)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        fleet_agent.run(CFG, FakeClient(), lambda: collected.append(len(slept)) or DOC, sleep_fn=sleep, beats=2,
                        uptime_fn=lambda: 10**6, notify_fn=lambda m: None)
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)
    assert collected == [0, 2]


def test_the_agent_as_started_sends_what_waits(monkeypatch, tmp_path):
    (tmp_path / "fleet.toml").write_text('site = "welland"\nbroker = "10.21.0.1"\nport = 1883\n')
    paho, package, client = (types.ModuleType(n) for n in ("paho", "paho.mqtt", "paho.mqtt.client"))
    paho.mqtt, package.client = package, client
    for module in (paho, package, client):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    delivered = []
    monkeypatch.setattr(fleet_agent, "mqtt_client", lambda mqtt: FakeClient())
    monkeypatch.setattr(fleet_event, "deliver", lambda *args: delivered.append(args))
    monkeypatch.setattr(fleet_agent, "run", lambda cfg, client, collect_fn, kept_fn: kept_fn())
    monkeypatch.setattr(sys, "argv", ["fleet_agent.py", "--config", str(tmp_path / "fleet.toml")])
    fleet_agent.main()
    assert delivered == [(client, "10.21.0.1", 1883)]
