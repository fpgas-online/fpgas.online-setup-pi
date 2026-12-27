"""A program in the shared terminal can be sent either prefix key (setup-pi #44).

onpi/tmux/tmux.conf keeps tmux's default prefix, Ctrl-B, and adds Ctrl-A as a
second prefix for screen users. Typing a prefix twice must send that same key
to the program: Ctrl-B Ctrl-B sends Ctrl-B, and Ctrl-A Ctrl-A sends Ctrl-A, so
that, for example, picocom's escape (Ctrl-A) reaches picocom. With
`bind C-a send-prefix` (no -2), Ctrl-A Ctrl-A sent Ctrl-B, and no program ever
received Ctrl-A.

The test starts a private tmux server (its own socket directory and
`-L <unique name>`, with the shipped tmux.conf) whose only pane runs a reader
that logs, in hex, every byte it receives. A client attached on a
pseudo-terminal types the keys, and the test compares the bytes the reader got.
The server is killed afterwards; the user's own tmux server is never touched.

Skipped when tmux is missing; ZPROFILE_TESTS_REQUIRED=1 (set in CI) makes that
a failure instead.
"""

import os
import pathlib
import pty
import select
import shutil
import signal
import subprocess
import sys
import time
import uuid

import pytest

TMUX_CONF = pathlib.Path(__file__).parent.parent / "onpi" / "tmux" / "tmux.conf"
REQUIRED = os.environ.get("ZPROFILE_TESTS_REQUIRED") == "1"

READER = '''\
import os, sys, termios, tty
fd = sys.stdin.fileno()
tty.setraw(fd)
with open(sys.argv[1], "a", buffering=1) as log:
    log.write("ready\\n")
    while True:
        data = os.read(fd, 64)
        if not data:
            break
        log.write(data.hex() + "\\n")
        if b"q" in data:
            break
'''


@pytest.fixture(autouse=True)
def _needs_tmux():
    if shutil.which("tmux") is None:
        if REQUIRED:
            pytest.fail("tmux not installed and ZPROFILE_TESTS_REQUIRED=1")
        pytest.skip("needs tmux (apt install tmux)")


def _wait_for(predicate, what, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {what() if callable(what) else what}")


def _printed(fd):
    """What the client has written to its terminal so far, without blocking."""
    out = b""
    while select.select([fd], [], [], 0.1)[0]:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    return out


def _reap(pid, timeout=10.0):
    """Wait for the client to exit; kill it and fail if it is still there after `timeout`."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.waitpid(pid, os.WNOHANG) != (0, 0):
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    pytest.fail("the tmux client did not exit after kill-server")


def received(tmp_path, keys):
    """Type `keys` (a list of byte strings, one keypress each) into a client of a private server
    running the shipped tmux.conf, then `q`, and return the bytes the pane's program received."""
    sockets = tmp_path / "s"
    sockets.mkdir()
    reader = tmp_path / "reader.py"
    reader.write_text(READER)
    log = tmp_path / "received.log"
    # A client needs a terminal type it knows; CI runners set none.
    env = dict(os.environ, TMUX_TMPDIR=str(sockets), TERM="xterm-256color")
    env.pop("TMUX", None)
    tmux = ["tmux", "-L", f"t44-{uuid.uuid4().hex[:8]}", "-f", str(TMUX_CONF)]
    subprocess.run(tmux + ["new-session", "-d", "-x", "80", "-y", "24",
                           f"{sys.executable} -I {reader} {log}"], env=env, check=True)
    client = None
    try:
        _wait_for(lambda: log.exists() and log.read_text().startswith("ready"), "the reader to start")
        client, fd = pty.fork()
        if client == 0:
            os.execvpe("tmux", tmux + ["attach"], env)
        _wait_for(lambda: subprocess.run(tmux + ["list-clients"], env=env, capture_output=True,
                                         text=True).stdout.strip(),
                  lambda: f"the client to attach; it printed {_printed(fd)!r}")
        time.sleep(0.5)
        for key in keys + [b"q"]:
            os.write(fd, key)
            time.sleep(0.3)
        _wait_for(lambda: "71" in log.read_text(), "the reader to receive q")
    finally:
        # The server may already be gone: its only pane's program ends on `q`.
        subprocess.run(tmux + ["kill-server"], env=env, capture_output=True)
        if client:
            _reap(client)
    return bytes.fromhex("".join(log.read_text().splitlines()[1:]))


def test_ctrl_a_twice_sends_ctrl_a(tmp_path):
    assert received(tmp_path, [b"\x01", b"\x01", b"a"]) == b"\x01aq"


def test_ctrl_b_twice_sends_ctrl_b(tmp_path):
    assert received(tmp_path, [b"\x02", b"\x02", b"b"]) == b"\x02bq"
