#!/usr/bin/env python3
"""Build the fleet registration document (see the fleet self-registration
design in fpgas.online-infra docs/superpowers/specs/).

Every reader takes a `root` so the whole module is testable against a plain
fixture directory tree; anything that needs a live system (dpkg, ip) only
runs when root is the real "/". All lists are sorted so the document
fingerprint (canonical-JSON sha256, shared with the server) is stable.

Deliberately NO FPGA DNA read: JTAG against a PCIe-attached Acorn wedges
the link; DNA stays an operator-CLI concern.

A field that could not be read is null and the reason goes to the journal:
null is "not read", an empty value is "read, and there is none". Null stands
only for a whole field of a section (software.packages, never one package),
so a list that lacks an entry never looks whole. A Pi whose serial cannot be
read has no name to register under: SystemExit.
"""

import fnmatch
import http.client
import json
import os
import re
import socket
import subprocess
import urllib.request

SCHEMA = 1
# hubs contribute nothing to hardware identity and differ per cable layout
USB_SKIP_VENDORS = {"1d6b", "0424", "2109"}
PCI_BRIDGE_CLASS = "0604"
PCI_SKIP_VENDORS = {"1de4"}  # RP1 south bridge: present on every Pi 5
# onboard, not connected hardware: the Pi 4's VL805 USB controller
PCI_SKIP_DEVICES = {("1106", "3483")}
# SQRL Acorn CLE-215+ under its default gateware (live probe 2026-09-01:
# every stock Acorn at welland enumerates as 1e24:021f)
ACORN_PCI_VENDOR = "1e24"
# A camera sensor is an I2C subdev, which v4l2 names "<driver> <bus>-<addr>"
# (e.g. "ov5647 10-0036"). Everything else under /sys/class/video4linux is
# ISP, codec or CSI front-end plumbing -- a Pi 5 exposes ~28 such nodes for
# a single camera. Verified in sysfs on pi-sw2-p47: only the sensor's device
# link resolves into an i2c bus, the rest hang off platform blocks. Matching
# the naming convention rather than a list of model names keeps imx219,
# imx477, ov9281 and friends working.
SENSOR_NAME = re.compile(r"^([a-z][a-z0-9_]*) \d+-[0-9a-f]{4}$")


class NotRead(Exception):
    """Why a field could not be read: it is registered as null."""


# {"section.field": why} of the collection being made, and of the one before
_faults = {}
_said = {}


def _section(name, readers):
    """{field: what its reader returns}, null for a reader that raises NotRead."""
    fields = {}
    for field, reader in readers.items():
        try:
            fields[field] = reader()
        except NotRead as exc:
            fields[field] = None
            _faults[f"{name}.{field}"] = str(exc)
    return fields


def _say_faults():
    """A line in the journal for each field not read, and one when it is read
    again; not the same line at every collection (once a minute at first)."""
    for field, why in _faults.items():
        if _said.get(field) != why:
            print(f"fleet agent: {field} not read: {why}", flush=True)
    for field in _said.keys() - _faults.keys():
        print(f"fleet agent: {field} read again", flush=True)
    _said.clear()
    _said.update(_faults)


def _read(root, rel):
    """One file, stripped of whitespace and device-tree NULs; '' if there is
    no such file. Any other failure is NotRead."""
    try:
        with open(os.path.join(root, rel), errors="replace") as f:
            return f.read().replace("\x00", "").strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise NotRead(f"/{rel}: {exc.strerror or exc}") from exc


def _needed(root, rel):
    """_read of a file that must be there and say something."""
    text = _read(root, rel)
    if not text:
        raise NotRead(f"/{rel}: missing or empty")
    return text


def _names(root, rel, pattern="*"):
    """The names in a directory that match, sorted; [] if there is no such
    directory. Not glob: it gives [] for a directory it cannot read too."""
    try:
        return sorted(fnmatch.filter(os.listdir(os.path.join(root, rel)), pattern))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise NotRead(f"/{rel}: {exc.strerror or exc}") from exc


def _output(*argv):
    """What a command prints; NotRead unless it ran and exited with 0."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:  # incl. a timeout
        raise NotRead(f"{argv[0]}: {exc}") from exc
    if done.returncode:
        said = " ".join(done.stderr.split())[:200]
        raise NotRead(f"{argv[0]}: exit status {done.returncode}" + (f": {said}" if said else ""))
    return done.stdout


def _is_live(root):
    return os.path.abspath(str(root)) == "/"


def machine_section(root):
    try:
        cpuinfo = _needed(root, "proc/cpuinfo")
    except NotRead as exc:
        raise SystemExit(f"fleet agent: this Pi's serial could not be read, so it cannot register: {exc}") from exc
    fields = dict(re.findall(r"^([A-Za-z ]+?)[ \t]*:[ \t]*(\S.*)$", cpuinfo, re.M))
    serial = fields.get("Serial", "").strip()
    if not serial.strip("0"):  # none, or the zeros a kernel says for a bootloader that passed none
        raise SystemExit(f"fleet agent: /proc/cpuinfo gives this Pi no serial ({serial!r}), so it cannot register")

    def model():
        name = _read(root, "proc/device-tree/model") or fields.get("Model", "")
        if not name:
            raise NotRead("neither /proc/device-tree/model nor /proc/cpuinfo names one")
        return name

    def macs():
        found = {}
        for iface in _names(root, "sys/class/net"):
            if re.match(r"^(eth|en|wlan)", iface):
                mac = _read(root, f"sys/class/net/{iface}/address")
                if mac and mac != "00:00:00:00:00:00":
                    found[iface] = mac
        return found

    def mem_total_kb():
        mem = re.search(r"^MemTotal:\s*(\d+) kB", _needed(root, "proc/meminfo"), re.M)
        if not mem:
            raise NotRead("/proc/meminfo: no MemTotal")
        return int(mem.group(1))

    return {"serial": serial, "revision_code": fields.get("Revision", ""),
            **_section("machine", {"model": model, "macs": macs, "mem_total_kb": mem_total_kb})}


def software_section(root):
    def os_release():
        return dict(re.findall(r'^(\w+)="?(.*?)"?$', _needed(root, "etc/os-release"), re.M))

    def pretty_name():
        name = os_release().get("PRETTY_NAME", "")
        if not name:
            raise NotRead("/etc/os-release: no PRETTY_NAME")
        return name

    def packages():
        if not _is_live(root):
            return {}
        out = _output("dpkg-query", "-W", "-f", "${Package} ${Version}\n", "fpgas-online-*")
        return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)

    return _section("software", {
        "kernel": lambda: _needed(root, "proc/sys/kernel/osrelease"),
        "os_release": pretty_name,
        # Debian testing has none
        "os_version_id": lambda: os_release().get("VERSION_ID", ""),
        # a root built by hand has none
        "nfsroot_build": lambda: _read(root, "etc/fpgas-online/nfsroot-build.json"),
        "packages": packages,
    })


def connection_section(root, site, hostname):
    def name():
        # the netboot fleet's /etc/hostname is empty (names come from DHCP),
        # so a live collect falls through to the kernel hostname
        found = hostname or _read(root, "etc/hostname")
        return socket.gethostname() if not found and _is_live(root) else found

    def addresses():
        found = {"ipv4": [], "ipv6": []}
        if not _is_live(root):
            return found
        out = _output("ip", "-json", "addr")
        try:
            for iface in json.loads(out):
                for a in iface.get("addr_info", []):
                    if a["scope"] == "global":
                        found["ipv6" if a["family"] == "inet6" else "ipv4"].append(a["local"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise NotRead(f"ip -json addr: {exc!r} in its output {out[:80]!r}") from exc
        return {kind: sorted(found[kind]) for kind in found}

    def login_password():
        lines = [line for line in _read(root, "etc/ssh/password.txt").splitlines()
                 if line and not line.startswith("#")]
        return lines[-1] if lines else ""

    return {"site": site, "login_user": "pi", **_section("connection", {
        "hostname": name,
        "addresses": addresses,
        "ssh_host_keys": lambda: sorted(_needed(root, f"etc/ssh/{key}")
                                        for key in _names(root, "etc/ssh", "ssh_host_*_key.pub")),
        # published by design on fpgas.online -- the boards are ephemeral
        "login_password": login_password,
    })}


def peripherals_section(root):
    def usb():
        found = []
        for name in _names(root, "sys/bus/usb/devices"):
            rel = f"sys/bus/usb/devices/{name}"
            vid = _read(root, f"{rel}/idVendor")  # an interface has none
            if not vid or vid in USB_SKIP_VENDORS:
                continue
            entry = {"vid": vid, "pid": _needed(root, f"{rel}/idProduct")}
            for key in ("product", "serial"):
                value = _read(root, f"{rel}/{key}")
                if value:
                    entry[key] = value
            found.append(entry)
        return sorted(found, key=lambda e: sorted(e.items()))

    def pcie():
        found = []
        for name in _names(root, "sys/bus/pci/devices"):
            vendor, device, pci_class = (
                _needed(root, f"sys/bus/pci/devices/{name}/{key}").removeprefix("0x")
                for key in ("vendor", "device", "class"))
            if vendor in PCI_SKIP_VENDORS \
                    or (vendor, device) in PCI_SKIP_DEVICES \
                    or pci_class.startswith(PCI_BRIDGE_CLASS):
                continue
            found.append({"vendor": vendor, "device": device, "class": pci_class})
        return sorted(found, key=lambda e: sorted(e.items()))

    def hats():
        if not _read(root, "proc/device-tree/hat/product"):
            return []
        return [{key: _read(root, f"proc/device-tree/hat/{key}")
                 for key in ("product", "vendor", "product_id", "product_ver", "uuid")}]

    def cameras():
        names = (_read(root, f"sys/class/video4linux/{node}/name")
                 for node in _names(root, "sys/class/video4linux"))
        return sorted({match.group(1) for match in map(SENSOR_NAME.match, names) if match})

    return _section("peripherals", {"usb": usb, "pcie": pcie, "hats": hats, "cameras": cameras})


def _tt_health(tt_url):
    """The TT bridge's /health (fpgas.online-tt, server.py)."""
    try:
        with urllib.request.urlopen(f"{tt_url}/health", timeout=2) as resp:
            return json.load(resp)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise NotRead(f"{tt_url}/health: {exc}") from exc


def _tt_boards(tt_url):
    """The TT demo board the bridge has, as a list: [] when it has none. Not
    the bridge's own version: software.packages has fpgas-online-tt's."""
    health = _tt_health(tt_url)
    try:
        present = health["board"]["present"]
        if not isinstance(present, bool):
            raise TypeError(f"present is {present!r}")
        return [{"kind": "tt-demo-board", "ids": {"usb_serial": health["board"]["usb_serial"],
                                                  "board_kind": health["kind"]}}] if present else []
    except (KeyError, TypeError) as exc:
        raise NotRead(f"{tt_url}/health has another shape: {exc!r}") from exc


def fpga_section(peripherals, tt_url):
    """tt_board_present is the bridge's word, null when it gave none: it
    starts only after the boot check, so every boot begins with null. Then
    `boards` has every other board, and may lack a TT board. `tt_url` is
    None on a Pi that runs no bridge: nobody is asked, and it is left out."""
    tt_boards, said = [], {}
    if tt_url:
        try:
            tt_boards = _tt_boards(tt_url)
        except NotRead as exc:
            tt_boards = None
            _faults["fpga.tt_board_present"] = str(exc)
        said["tt_board_present"] = None if tt_boards is None else bool(tt_boards)

    def boards():
        if peripherals["usb"] is None or peripherals["pcie"] is None:
            raise NotRead("the USB or PCIe devices were not read")
        found = list(tt_boards or [])
        for dev in peripherals["usb"]:
            if dev["vid"] == "0403" and dev["pid"] == "6010" \
                    and dev.get("serial", "").startswith("210"):
                found.append({"kind": "arty-a7",
                              "ids": {"digilent_serial": dev["serial"]}})
        for dev in peripherals["pcie"]:
            # an Acorn running a user bitstream enumerates as bare Xilinx
            kind = {ACORN_PCI_VENDOR: "acorn-cle-215+", "10ee": "xilinx-pcie"}.get(dev["vendor"])
            if kind:
                found.append({"kind": kind, "ids": {"pci": f"{dev['vendor']}:{dev['device']}"}})
        # only one board can have a null id (the one TT board), so no two compare None
        return sorted(found, key=lambda b: (b["kind"], sorted(b["ids"].items())))

    return {**said, **_section("fpga", {"boards": boards})}


def _runs_tt_bridge(root):
    """Whether this root starts the TT bridge: only a site that has TT boards
    enables it (fpgas.online-infra, roles/fixpi/tasks/tt-site.yml)."""
    try:
        return bool(_names(root, "etc/systemd/system/multi-user.target.wants", "fpgas-tt.service"))
    except NotRead:
        return True  # ask it: no answer is then said as null


def document(root="/", site="", hostname="", tt_url="http://127.0.0.1:8765"):
    _faults.clear()
    peripherals = peripherals_section(root)
    doc = {
        "schema": SCHEMA,
        "machine": machine_section(root),
        "software": software_section(root),
        "connection": connection_section(root, site, hostname),
        "peripherals": peripherals,
        "fpga": fpga_section(peripherals, tt_url if _runs_tt_bridge(root) else None),
    }
    _say_faults()
    return doc


if __name__ == "__main__":
    print(json.dumps(document(), indent=2, sort_keys=True))
