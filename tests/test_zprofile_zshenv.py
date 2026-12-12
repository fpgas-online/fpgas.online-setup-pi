"""onpi/tmux/zshenv: a command given to ssh runs in bash, everything else stays in zsh."""

import os
import pathlib
import shutil
import subprocess

import pytest

ZSHENV = pathlib.Path(__file__).parent.parent / "onpi" / "tmux" / "zshenv"
SSH = {"SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22"}


def zsh(tmp_path, *args, **env):
    if shutil.which("zsh") is None:
        if os.environ.get("ZPROFILE_TESTS_REQUIRED") == "1":
            pytest.fail("zsh not installed and ZPROFILE_TESTS_REQUIRED=1")
        pytest.skip("needs zsh")
    shutil.copy(ZSHENV, tmp_path / ".zshenv")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env}  # no SHLVL, as sshd starts it
    return subprocess.run(["zsh", *args], env=env, capture_output=True, text=True, timeout=30)


WHICH = 'echo "bash=$BASH_VERSION zsh=$ZSH_VERSION"'


def test_a_command_given_to_ssh_runs_in_bash(tmp_path):
    got = zsh(tmp_path, "-c", "a='1 2'; for i in $a; do echo $i; done; echo /nothing*; exit 3", **SSH)
    assert (got.returncode, got.stdout, got.stderr) == (3, "1\n2\n/nothing*\n", "")


@pytest.mark.parametrize("env", [{}, {**SSH, "SHLVL": "1"}], ids=["no-ssh", "from-another-shell"])
def test_other_zsh_commands_stay_in_zsh(tmp_path, env):
    assert "bash= zsh=5" in zsh(tmp_path, "-c", WHICH, **env).stdout


def test_a_login_shell_reads_on(tmp_path):
    """What an interactive login is, apart from the terminal: .zprofile must still run."""
    (tmp_path / ".zprofile").write_text("echo zprofile; exit 0\n")
    assert zsh(tmp_path, "-l", "-i", **SSH).stdout == "zprofile\n"
