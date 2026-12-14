"""onpi/restart-reason/init-top.sh, run as the initramfs runs it, with a stand-in for vcgencmd; and what the fleet
agent makes of the file it leaves."""
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).parent.parent
SCRIPT = REPO / "onpi/restart-reason/init-top.sh"
sys.path.insert(0, str(REPO / "fleet-scripts"))
import fleet_agent  # noqa: E402

# the shells an initramfs has: busybox's where it is built in, else dash
SHELLS = [s for s in (["busybox", "sh"], ["dash"], ["sh"]) if shutil.which(s[0])]


@pytest.fixture(params=SHELLS, ids=lambda s: s[0])
def start(request, tmp_path):
    def run(says, model="Raspberry Pi 5 Model B Rev 1.0", vcio=True):
        stub = tmp_path / "vcgencmd"
        stub.write_text(f"#!/bin/sh\n[ \"$1\" = get_rsts ] || exit 1\ncat <<'X'\n{says}\nX\n")
        stub.chmod(0o755)
        if vcio:
            (tmp_path / "vcio").touch()
        (tmp_path / "model").write_text(model + "\0")
        kmsg, out = tmp_path / "kmsg", tmp_path / "out"
        done = subprocess.run([*request.param, str(SCRIPT)], capture_output=True, text=True, timeout=10, env={
            "PATH": "/usr/bin:/bin", "VCIO": str(tmp_path / "vcio"), "VCGENCMD": str(stub), "KMSG": str(kmsg),
            "OUT": str(out), "MODEL": str(tmp_path / "model")})
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
        return kmsg.read_text() if kmsg.exists() else "", fleet_agent.start_reason(out, tmp_path / "model")
    return run


@pytest.mark.parametrize("value, reason, words", [
    ("1000", "power-on-reset", "a power-on reset: its power came on, or its reset line was pulled"),
    ("00001000", "power-on-reset", "a power-on reset: its power came on, or its reset line was pulled"),  # a Pi 5 writes the zeros
    ("20", "restart", "a restart that kept the power (a reboot or a watchdog)"),
    ("1020", "restart", "a restart that kept the power (a reboot or a watchdog)"),  # the first one after a power-on
    ("0", "unknown", "not known"),
    ("555", "unknown", "not known"),  # a partition number alone (bits 0, 2, 4, 6, 8 and 10)
])
def test_the_reason_goes_to_the_kernel_log_and_the_fleet_agent(start, value, reason, words):
    assert start(f"get_rsts={value}") == (f"<5>fpgas: the reason for this start: {words}; PM_RSTS 0x{value}\n",
                                          {"reason": reason, "rsts": f"0x{value}"})


@pytest.mark.parametrize("says", ["", "get_rsts=", "get_rsts=zz", "1000", 'error=1 error_msg="Command not registered"',
                                  "Can't open device file: /dev/vcio_gencmd", "get_rsts=10 00", "get_rsts=1;reboot"])
def test_an_answer_that_is_no_value_is_said_and_reported_as_unreadable(start, says):
    line, sent = start(says)
    assert line.startswith("<4>fpgas: the reason for this start cannot be read: vcgencmd get_rsts said '")
    assert says in line and sent == {"reason": "unreadable", "rsts": None}


def test_a_board_that_is_no_raspberry_pi_says_nothing(start):
    assert start("get_rsts=1000", model="Xunlong Orange Pi PC Plus", vcio=False) == ("", None)


def test_a_raspberry_pi_without_the_device_is_said(start):
    line, sent = start("get_rsts=1000", vcio=False)
    assert "cannot be read: there is no /" in line and sent == {"reason": "unreadable", "rsts": None}


def test_initramfs_tools_can_ask_for_the_order():
    for script in ("init-top.sh", "hook.sh"):
        done = subprocess.run(["sh", str(SCRIPT.parent / script), "prereqs"], capture_output=True, text=True)
        assert (done.returncode, done.stdout.strip(), done.stderr) == (0, "", "")
