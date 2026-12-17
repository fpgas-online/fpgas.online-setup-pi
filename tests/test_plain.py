"""onpi/tmux/plain: `ssh -t pi@<board> plain` gives a login bash outside the shared tmux session.

A login on a terminal reads ~/.bash_profile, which hands it to zsh and so to tmux (onpi/tmux/bash_profile).
The tests run the shipped .bash_profile in a private HOME on a pseudo-terminal, with a ~/.zprofile that only
leaves a mark and exits: a login that would join the session leaves it, a plain shell does not. (A fake `zsh` on
PATH would not do: a login bash reads /etc/profile, which sets PATH afresh.) Skipped without zsh;
ZPROFILE_TESTS_REQUIRED=1 (set in CI) makes that a failure.
"""

import os
import pathlib
import pty
import select
import shutil
import subprocess
import time

import pytest

TMUX_DIR = pathlib.Path(__file__).parent.parent / "onpi" / "tmux"
PLAIN = TMUX_DIR / "plain"


REQUIRED = os.environ.get("ZPROFILE_TESTS_REQUIRED") == "1"


@pytest.fixture
def home(tmp_path):
    if shutil.which("zsh") is None:
        if REQUIRED:
            pytest.fail("zsh not installed and ZPROFILE_TESTS_REQUIRED=1")
        pytest.skip("needs zsh (apt install zsh)")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text((TMUX_DIR / "bash_profile").read_text())
    (home / ".zprofile").write_text('touch "$HOME/joined"\nexit\n')
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "NO_SHARED_SESSION", "BASH_ENV", "ENV")}
    env.update(HOME=str(home), TERM="xterm-256color")
    return home, env


def run_on_terminal(argv, env, typed, timeout=20):
    """Run argv on a pty, type `typed`, and return everything it wrote."""
    controller, terminal = pty.openpty()
    proc = subprocess.Popen(argv, stdin=terminal, stdout=terminal, stderr=terminal, env=env, start_new_session=True)
    os.close(terminal)
    os.write(controller, typed.encode())
    out, end = b"", time.monotonic() + timeout
    try:
        while time.monotonic() < end:
            ready, _, _ = select.select([controller], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(controller, 4096)
                except OSError:  # the terminal closed: the shell has ended
                    break
                if not chunk:
                    break
                out += chunk
            elif proc.poll() is not None:
                break
        else:
            pytest.fail(f"{argv} did not end in {timeout} s: {out!r}")
    finally:
        proc.kill()
        proc.wait()
        os.close(controller)
    return out.decode(errors="replace")


def test_plain_stays_out_of_the_session(home):
    home_dir, env = home
    out = run_on_terminal([str(PLAIN)], env, 'echo "MARK:${NO_SHARED_SESSION}:${0}"; exit\n')
    assert not (home_dir / "joined").exists(), out
    assert "MARK:1:bash" in out


@pytest.mark.parametrize("argv", [
    ["bash", "-l"],  # a login on a terminal
    ["bash", "-c", "bash -l"],  # what sshd runs for `ssh -t host bash -l`: it joins too
])
def test_a_login_bash_joins_the_session(home, argv):
    """The control: with the same HOME and PATH, a login bash on a terminal goes to zsh."""
    home_dir, env = home
    out = run_on_terminal(argv, env, "exit\n")
    assert (home_dir / "joined").exists(), out


def test_plain_is_shipped_executable():
    assert os.access(PLAIN, os.X_OK)
    nfpm = (TMUX_DIR.parent.parent / "nfpm.yaml").read_text()
    assert "src: onpi/tmux/plain\n    dst: /usr/local/bin/plain\n" in nfpm
    assert "src: onpi/tmux/tmux-help\n    dst: /usr/share/fpgas-online-setup-pi/tmux-help\n" in nfpm
