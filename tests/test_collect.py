import errno
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "fleet-scripts"))
import collect  # noqa: E402

ROOT = pathlib.Path(__file__).parent / "data" / "pi5-acorn"


@pytest.fixture(autouse=True)
def nothing_said_yet(monkeypatch):
    monkeypatch.setattr(collect, "_said", {})


def test_machine_section():
    m = collect.machine_section(ROOT)
    assert m["serial"] == "c36b093f773d46b8"
    assert m["model"].startswith("Raspberry Pi 5")
    assert m["revision_code"] == "a04171"
    assert m["macs"]["eth0"] == "98:fe:54:13:f5:75"


def test_software_and_connection():
    s = collect.software_section(ROOT)
    assert s["os_release"].startswith("Debian") and s["kernel"]
    c = collect.connection_section(ROOT, site="welland", hostname="pi-sw2-p47")
    assert c["site"] == "welland" and c["login_user"] == "pi"
    assert c["ssh_host_keys"][0].startswith("ssh-ed25519")


def test_peripherals_and_fpga(monkeypatch):
    p = collect.peripherals_section(ROOT)
    assert {"vid": "0403", "pid": "6010",
            "product": "FT2232C/D/H Dual UART/FIFO IC",
            "serial": "210319B3E5C5"} in p["usb"]
    # only the camera hardware, not the ISP/codec/CSI plumbing that fills
    # /sys/class/video4linux (a Pi 5 exposes ~28 nodes for one sensor)
    assert p["cameras"] == ["ov5647"]
    # bridges, RP1 and the Pi 4's onboard VL805 are all skipped: only the
    # Acorn's SQRL endpoint remains (real ids, live probe 2026-09-01)
    assert p["pcie"] == [{"vendor": "1e24", "device": "021f",
                          "class": "120000"}]
    bridge(monkeypatch, {"board": {"present": False}})
    f = collect.fpga_section(p, "http://bridge")
    assert sorted(b["kind"] for b in f["boards"]) == ["acorn-cle-215+", "arty-a7"]
    acorn = [b for b in f["boards"] if b["kind"] == "acorn-cle-215+"][0]
    assert acorn["ids"] == {"pci": "1e24:021f"}


NO_HARDWARE = {"usb": [], "pcie": [], "hats": [], "cameras": []}


def bridge(monkeypatch, health):
    """The TT bridge answers `health` (a dict), or is not read (None)."""
    def answer(url):
        if health is None:
            raise collect.NotRead(f"{url}/health: connection refused")
        return health
    monkeypatch.setattr(collect, "_tt_health", answer)


def test_a_tt_board_is_named_by_its_own_ids(monkeypatch):
    # /health as fpgas.online-tt's server.py sends it. Its "version" is the
    # bridge program's, not the board's, so it is not among the board's ids.
    bridge(monkeypatch, {"board": {"present": True, "device": "/dev/ttboard",
                                   "usb_serial": "4df39a7a6856f86f", "chip": "fpga"},
                         "kind": "fpga", "kind_reason": "", "version": "0.1.0"})
    assert collect.fpga_section(NO_HARDWARE, "http://bridge") == {
        "tt_board_present": True,
        "boards": [{"kind": "tt-demo-board",
                    "ids": {"usb_serial": "4df39a7a6856f86f", "board_kind": "fpga"}}]}


def test_a_bridge_with_no_board_is_not_a_board(monkeypatch):
    # every Pi runs the tt daemon (shared nfsroot); present=false must NOT
    # classify a board (live: Acorn Pi 5s answer with present=false)
    bridge(monkeypatch, {"board": {"present": False}, "kind": "unknown"})
    assert collect.fpga_section(NO_HARDWARE, "http://bridge") == {"tt_board_present": False, "boards": []}


def test_a_bridge_that_does_not_answer_is_not_the_same_as_no_board(monkeypatch):
    bridge(monkeypatch, None)
    f = collect.fpga_section({**NO_HARDWARE, "pcie": [{"vendor": "1e24", "device": "021f", "class": "120000"}]},
                             "http://bridge")
    assert f["tt_board_present"] is None
    assert [b["kind"] for b in f["boards"]] == ["acorn-cle-215+"]  # what was read is still said


@pytest.mark.parametrize("health", [{}, [], {"board": None}, {"board": {}}, {"board": {"present": "yes"}},
                                    {"board": {"present": True}, "kind": "fpga"},
                                    {"board": {"present": True, "usb_serial": "4d"}}])
def test_a_health_of_another_shape_is_not_read(monkeypatch, health):
    bridge(monkeypatch, health)
    assert collect.fpga_section(NO_HARDWARE, "http://bridge") == {"tt_board_present": None, "boards": []}


def test_a_root_that_does_not_start_the_bridge_says_nothing_of_it(tmp_path, monkeypatch, stale):
    """Only a site with TT boards enables it: elsewhere "not read" would stand for ever."""
    root, wants = tmp_path / "root", "etc/systemd/system/multi-user.target.wants"
    shutil.copytree(ROOT, root)
    assert "tt_board_present" not in collect.document(root=root, site="ps1")["fpga"]
    (root / wants).mkdir(parents=True)
    (root / wants / "fpgas-tt.service").symlink_to("/lib/systemd/system/fpgas-tt.service")  # as in an NFS root
    bridge(monkeypatch, None)
    assert collect.document(root=root, site="welland")["fpga"]["tt_board_present"] is None
    (root / wants / "fpgas-tt.service").unlink()
    stale(wants)
    assert collect.document(root=root, site="welland")["fpga"]["tt_board_present"] is None


def test_boards_are_not_read_when_the_buses_were_not(monkeypatch):
    bridge(monkeypatch, {"board": {"present": False}})
    for bus in ("usb", "pcie"):
        assert collect.fpga_section({**NO_HARDWARE, bus: None}, "http://bridge")["boards"] is None


def test_a_real_bridge_is_asked_over_http():
    with pytest.raises(collect.NotRead, match="/health: .*refused"):
        collect._tt_health("http://127.0.0.1:1")  # nothing listens on port 1


def test_hostname_falls_back_to_the_kernel_name(tmp_path, monkeypatch):
    # the netboot fleet's /etc/hostname is EMPTY (names come from DHCP);
    # a live collect must fall back to gethostname(), fixture roots to ""
    monkeypatch.setattr(collect.socket, "gethostname", lambda: "pi-sw2-p6")
    c = collect.connection_section(ROOT, site="welland", hostname="")
    assert c["hostname"] == ""          # fixture root: never the test host
    monkeypatch.setattr(collect, "_is_live", lambda root: True)
    c = collect.connection_section(tmp_path, site="welland", hostname="")
    assert c["hostname"] == "pi-sw2-p6"  # live, empty /etc/hostname


def test_document_carries_all_sections():
    doc = collect.document(root=ROOT, site="welland", hostname="pi-sw2-p47",
                           tt_url=None)
    assert doc["schema"] == 1
    assert set(doc) == {"schema", "machine", "software", "connection",
                        "peripherals", "fpga"}


def test_only_i2c_sensors_count_as_cameras(tmp_path):
    """v4l2 names an I2C-attached sensor '<driver> <bus>-<addr>'; every other
    v4l node is ISP, codec or CSI front-end plumbing and is not a camera."""
    v4l = tmp_path / "sys/class/video4linux"
    for node, name in {
        "v4l-subdev0": "imx477 4-001a",     # a different sensor model
        "v4l-subdev1": "ov5647 10-0036",
        "video0": "unicam-image",
        "video1": "bcm2835-isp-capture0",
        "video2": "cedrus",                 # Allwinner video engine, not a cam
        "video3": "rpi-hevc-dec",
    }.items():
        (v4l / node).mkdir(parents=True)
        (v4l / node / "name").write_text(name + "\n")
    assert collect.peripherals_section(tmp_path)["cameras"] == ["imx477", "ov5647"]


def test_board_with_no_camera_reports_none(tmp_path):
    v4l = tmp_path / "sys/class/video4linux"
    (v4l / "video0").mkdir(parents=True)
    (v4l / "video0" / "name").write_text("cedrus\n")
    assert collect.peripherals_section(tmp_path)["cameras"] == []


# --- a failed read is null, never an empty value -------------------------------------------------------------------


@pytest.fixture
def stale(monkeypatch):
    """Make reading a path fail as a replaced NFS root does: `stale("etc/os-release")`."""
    bad = set()
    real_open, real_listdir = open, os.listdir

    def check(path):
        if any(str(path).endswith(b) for b in bad):
            raise OSError(errno.ESTALE, "Stale file handle", str(path))

    def fake_open(path, *args, **kwargs):
        check(path)
        return real_open(path, *args, **kwargs)

    def fake_listdir(path="."):
        check(path)
        return real_listdir(path)

    monkeypatch.setattr(collect, "open", fake_open, raising=False)
    monkeypatch.setattr(collect.os, "listdir", fake_listdir)
    return bad.add


@pytest.mark.parametrize("path, section, field", [
    ("proc/device-tree/model", "machine", "model"),
    ("sys/class/net", "machine", "macs"),
    ("sys/class/net/eth0/address", "machine", "macs"),
    ("proc/meminfo", "machine", "mem_total_kb"),
    ("proc/sys/kernel/osrelease", "software", "kernel"),
    ("etc/os-release", "software", "os_release"),
    ("etc/os-release", "software", "os_version_id"),
    ("etc/fpgas-online/nfsroot-build.json", "software", "nfsroot_build"),
    ("etc/hostname", "connection", "hostname"),
    ("etc/ssh", "connection", "ssh_host_keys"),
    ("etc/ssh/ssh_host_ed25519_key.pub", "connection", "ssh_host_keys"),
    ("etc/ssh/password.txt", "connection", "login_password"),
    ("sys/bus/usb/devices", "peripherals", "usb"),
    ("serial", "peripherals", "usb"),
    ("sys/bus/pci/devices", "peripherals", "pcie"),
    ("0001:01:00.0/device", "peripherals", "pcie"),
    ("proc/device-tree/hat/uuid", "peripherals", "hats"),
    ("sys/class/video4linux", "peripherals", "cameras"),
])
def test_a_file_that_cannot_be_read_is_null_and_said(stale, capsys, path, section, field):
    stale(path)
    doc = collect.document(root=ROOT, site="welland", tt_url=None)
    assert doc[section][field] is None
    said = [line for line in capsys.readouterr().out.splitlines() if f"{section}.{field} " in line]
    assert len(said) == 1 and "Stale file handle" in said[0] and path in said[0]


def test_a_missing_file_is_none_where_that_is_its_meaning(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(ROOT, root)
    for gone in ("proc/device-tree/hat", "sys/class/video4linux", "sys/bus/pci"):
        shutil.rmtree(root / gone)
    (root / "etc/fpgas-online/nfsroot-build.json").unlink()
    doc = collect.document(root=root, site="welland", tt_url=None)
    assert doc["peripherals"]["hats"] == doc["peripherals"]["cameras"] == doc["peripherals"]["pcie"] == []
    assert doc["software"]["nfsroot_build"] == ""


@pytest.mark.parametrize("path, section, field", [
    ("proc/meminfo", "machine", "mem_total_kb"),
    ("proc/sys/kernel/osrelease", "software", "kernel"),
    ("etc/os-release", "software", "os_release"),
])
def test_a_file_every_pi_has_is_not_read_when_it_is_missing(tmp_path, path, section, field):
    root = tmp_path / "root"
    shutil.copytree(ROOT, root)
    (root / path).unlink()
    assert collect.document(root=root, site="welland", tt_url=None)[section][field] is None


IP = '[{"ifname":"eth-uplink","addr_info":[{"family":"inet","local":"10.21.2.9","scope":"global"},' \
     '{"family":"inet6","local":"fe80::1","scope":"link"}]}]'


def commands(monkeypatch, **answers):
    """A live system whose commands answer (exit status, stdout, stderr) or raise."""
    monkeypatch.setattr(collect, "_is_live", lambda root: True)

    def run(argv, **kwargs):
        answer = answers[argv[0].replace("-", "_")]
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, *answer)
    monkeypatch.setattr(collect.subprocess, "run", run)


def test_packages_and_addresses_of_a_live_system(monkeypatch):
    commands(monkeypatch, dpkg_query=(0, "fpgas-online-setup-pi 1.2.post3\n", ""), ip=(0, IP, ""))
    assert collect.software_section(ROOT)["packages"] == {"fpgas-online-setup-pi": "1.2.post3"}
    assert collect.connection_section(ROOT, "welland", "pi9")["addresses"] == {"ipv4": ["10.21.2.9"], "ipv6": []}


@pytest.mark.parametrize("failure, why", [
    ((2, "", "dpkg-query: error: something\n"), "exit status 2: dpkg-query: error: something"),
    ((1, "a 1\n", ""), "exit status 1"),
    (FileNotFoundError(2, "No such file or directory"), "No such file"),
    (subprocess.TimeoutExpired("x", 10), "10 seconds"),
])
def test_a_command_that_fails_is_null_and_said(monkeypatch, capsys, failure, why):
    commands(monkeypatch, dpkg_query=failure, ip=failure)
    doc = collect.document(root=ROOT, site="welland", hostname="pi9", tt_url=None)
    assert doc["software"]["packages"] is None and doc["connection"]["addresses"] is None
    out = capsys.readouterr().out
    assert out.count(why) == 2 and "software.packages" in out and "connection.addresses" in out


@pytest.mark.parametrize("output", ["", "not json", '{"a": 1}', '[{"addr_info": [{"scope": "global"}]}]'])
def test_an_ip_that_answers_something_else_is_null(monkeypatch, output):
    commands(monkeypatch, ip=(0, output, ""))
    assert collect.connection_section(ROOT, "welland", "pi9")["addresses"] is None


def test_a_fault_is_said_when_it_starts_and_when_it_ends_not_at_every_collection(monkeypatch, capsys):
    monkeypatch.setattr(collect, "_runs_tt_bridge", lambda root: True)
    bridge(monkeypatch, None)
    for _ in range(3):
        collect.document(root=ROOT, site="welland")
    bridge(monkeypatch, {"board": {"present": False}})
    for _ in range(2):
        collect.document(root=ROOT, site="welland")
    lines = [line for line in capsys.readouterr().out.splitlines() if "tt_board_present" in line]
    assert len(lines) == 2 and "connection refused" in lines[0] and lines[1].endswith("read again")


# --- no serial, no registration ------------------------------------------------------------------------------------


@pytest.mark.parametrize("cpuinfo", ["", "Hardware\t: BCM2835\n", "Serial\t\t: \nModel\t\t: Raspberry Pi 5\n",
                                     "Serial\t\t: 0000000000000000\n"])
def test_a_pi_without_a_serial_stops_with_an_error(tmp_path, cpuinfo):
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/cpuinfo").write_text(cpuinfo)
    with pytest.raises(SystemExit, match="serial"):
        collect.machine_section(tmp_path)


def test_a_cpuinfo_that_cannot_be_read_stops_with_an_error(stale):
    stale("proc/cpuinfo")
    with pytest.raises(SystemExit, match="Stale file handle"):
        collect.machine_section(ROOT)
