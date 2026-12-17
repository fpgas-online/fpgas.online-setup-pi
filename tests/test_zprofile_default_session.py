"""onpi/tmux/zprofile creates the shared tmux session `default` (setup-pi #20).

Every interactive login runs `exec tmux new-session -t default \\; new-window`,
which joins the session group of `default` and gives the login a window of its
own, so `default` has to exist first. The zprofile checks with
`tmux has-session -t '=default'` (exactly `default`, not a prefix match) and
creates it when it is missing: inside the group `default` when that group
still has a member, so it gets the group's windows, otherwise fresh with the
help window `h`.

The tests run the zprofile's own lines under zsh: the body of the
"start tmux?" `if` up to the `exec tmux new-session` line, and for the login
itself that line's command without `exec`, as a client on a pseudo-terminal.
`tmux` is a zsh function that sends every call to a private tmux server
(`-L <unique name>`, with `-f /dev/null` or the shipped onpi/tmux/tmux.conf),
which the fixture kills afterwards, so the user's own tmux server is never
touched.

Skipped when zsh or tmux is missing; ZPROFILE_TESTS_REQUIRED=1 (set in CI)
makes that a failure instead.
"""

import os
import pathlib
import pty
import shutil
import subprocess
import time
import uuid

import pytest

ZPROFILE = pathlib.Path(__file__).parent.parent / "onpi" / "tmux" / "zprofile"
TMUX_CONF = ZPROFILE.parent / "tmux.conf"

REQUIRED = os.environ.get("ZPROFILE_TESTS_REQUIRED") == "1"
MISSING = [tool for tool in ("zsh", "tmux") if shutil.which(tool) is None]


@pytest.fixture(autouse=True)
def _needs_zsh_and_tmux():
    if MISSING:
        if REQUIRED:
            pytest.fail(f"{' and '.join(MISSING)} not installed and ZPROFILE_TESTS_REQUIRED=1")
        pytest.skip(f"needs {' and '.join(MISSING)} (apt install zsh tmux)")


# Where tmux puts the socket of `tmux -L <name>`.
SOCKET_DIR = pathlib.Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"

# Every `tmux` the zprofile lines run goes to the private server.
TMUX_FUNCTION = (
    'tmux() { command tmux -L "${TEST_TMUX_SOCKET:?}" -f "${TEST_TMUX_CONF:-/dev/null}" "$@" }\n'
)


def zprofile_lines():
    return ZPROFILE.read_text().splitlines()


def exec_line_index(lines):
    return next(i for i, line in enumerate(lines) if line.strip().startswith("exec tmux new-session"))


HELP = ZPROFILE.parent / "tmux-help"
TIDY = ZPROFILE.parent / "tmux-tidy"


def session_vars() -> str:
    """The zprofile's SHARED_SESSION_* settings, with the help text and tmux-tidy from this checkout (the package
    puts them in /usr/share)."""
    lines = [line for line in zprofile_lines() if line.startswith("SHARED_SESSION_")]
    assert {line.split("=", 1)[0] for line in lines} == {
        "SHARED_SESSION_HELP",
        "SHARED_SESSION_TIDY",
        "SHARED_SESSION_HINT",
    }
    return "\n".join(lines) + f"\nSHARED_SESSION_HELP={HELP}\nSHARED_SESSION_TIDY={TIDY}\n"


def login_block() -> str:
    """The zprofile lines a login runs before `exec tmux new-session`."""
    lines = zprofile_lines()
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("if [[") and "STY" in line)
    block = "\n".join(lines[start + 1 : exec_line_index(lines)]) + "\n"
    assert "exec tmux" not in block
    return block


def login_command() -> str:
    """The exec line's command, without `exec`."""
    lines = zprofile_lines()
    return lines[exec_line_index(lines)].strip().removeprefix("exec ") + "\n"


class Server:
    """A private tmux server, the environment that uses it, and its pty clients."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.socket = f"setup-pi-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        home = tmp_path / "home"
        home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        self.env.update(HOME=str(home), TEST_TMUX_SOCKET=self.socket, TERM="xterm-256color")
        self.clients = []

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.socket, *args], capture_output=True, text=True, env=self.env)

    def run_login_block(self):
        script = self.tmp_path / "login.zsh"
        script.write_text(TMUX_FUNCTION + session_vars() + login_block())
        return subprocess.run(["zsh", "-f", str(script)], env=self.env, capture_output=True, text=True, timeout=30)

    def login(self):
        """A whole login on a pty: the block, then the exec line's command. Returns its session."""
        script = self.tmp_path / "login-attached.zsh"
        script.write_text(TMUX_FUNCTION + session_vars() + login_block() + login_command())
        before = set(self.tmux("list-clients", "-F", "#{client_tty}").stdout.split())
        controller, terminal = pty.openpty()
        client = subprocess.Popen(
            ["zsh", "-f", str(script)],
            stdin=terminal, stdout=terminal, stderr=terminal, env=self.env, start_new_session=True,
        )
        os.close(terminal)
        self.clients.append((client, controller))
        for _ in range(100):
            for line in self.tmux("list-clients", "-F", "#{client_tty} #{client_session}").stdout.splitlines():
                tty, session = line.split(" ", 1)
                if tty not in before:
                    return session
            time.sleep(0.05)
        pytest.fail("the login did not attach a tmux client")

    def close(self):
        # Clients first: nothing reads their pty, so one can block on a full
        # pty buffer, and kill-server would then wait for it.
        for client, controller in self.clients:
            client.kill()
            client.wait()
            os.close(controller)
        self.tmux("kill-server")
        # tmux leaves the socket file behind; it is where tmux puts -L sockets.
        (SOCKET_DIR / self.socket).unlink(missing_ok=True)


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    try:
        yield s
    finally:
        s.close()


def window_names(server, session):
    return server.tmux("list-windows", "-t", f"={session}", "-F", "#{window_name}").stdout.split()


def test_login_creates_default_session(server):
    assert server.tmux("has-session", "-t", "=default").returncode != 0

    result = server.run_login_block()

    assert server.tmux("has-session", "-t", "=default").returncode == 0, result.stderr
    assert window_names(server, "default") == ["h"]


def test_login_keeps_existing_default_session(server):
    first = server.run_login_block()
    assert server.tmux("has-session", "-t", "=default").returncode == 0, first.stderr
    created = server.tmux("display-message", "-p", "-t", "=default:", "#{session_id}").stdout

    second = server.run_login_block()

    assert "duplicate session" not in second.stderr
    assert server.tmux("display-message", "-p", "-t", "=default:", "#{session_id}").stdout == created


def test_login_recreates_default_when_only_a_login_session_is_left(server):
    """`has-session -t default` would prefix-match `default-1`; the check is exact."""
    first = server.run_login_block()
    assert server.tmux("has-session", "-t", "=default").returncode == 0, first.stderr
    left = server.tmux("new-session", "-d", "-t", "=default", "-P", "-F", "#{session_name}").stdout.strip()
    assert left == "default-1"
    assert server.tmux("kill-session", "-t", "=default").returncode == 0

    result = server.run_login_block()

    assert server.tmux("has-session", "-t", "=default").returncode == 0, result.stderr
    assert window_names(server, "default") == ["h"]


def test_recreated_default_joins_the_surviving_group(server):
    """A re-created default is put in the group default, so it has the group's windows."""
    first = server.run_login_block()
    assert server.tmux("has-session", "-t", "=default").returncode == 0, first.stderr
    member = server.tmux("new-session", "-d", "-t", "=default", "-P", "-F", "#{session_name}").stdout.strip()
    server.tmux("new-window", "-d", "-t", f"={member}:", "-n", "job")
    server.tmux("rename-session", "-t", "=default", "my-tiles")  # default is gone, its group is not

    result = server.run_login_block()

    group = server.tmux("display-message", "-p", "-t", "=default:", "#{session_group}").stdout.strip()
    assert group == "default", result.stderr
    assert sorted(window_names(server, "default")) == ["h", "job"]


def test_first_login_prints_no_tmux_error(server):
    """No server runs after boot; the has-session check must not print "error connecting"."""
    result = server.run_login_block()

    assert "error connecting" not in result.stdout + result.stderr


def test_racing_first_logins_print_nothing(server):
    """Two logins that both find no default: the second create must not print "duplicate session"."""
    first = server.run_login_block()
    assert server.tmux("has-session", "-t", "=default").returncode == 0, first.stderr
    # The second login checked before the first created default; it creates too.
    block = login_block().replace("tmux has-session -t '=default'", "false")
    script = server.tmp_path / "racing.zsh"
    script.write_text(TMUX_FUNCTION + block)

    result = subprocess.run(["zsh", "-f", str(script)], env=server.env, capture_output=True, text=True, timeout=30)

    assert "duplicate session" not in result.stdout + result.stderr


@pytest.mark.parametrize("default_exists", [False, True], ids=["first-login", "later-login"])
def test_login_gets_a_live_window_of_its_own(server, default_exists):
    """A login must land on a new window of its own, not on the help window h."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    if default_exists:
        server.run_login_block()

    session = server.login()

    windows = server.tmux("list-windows", "-t", "=default", "-F", "#{window_id} #{window_name}").stdout
    h = [line.split()[0] for line in windows.splitlines() if line.split()[1:] == ["h"]]
    assert len(h) == 1, windows
    current = server.tmux("display-message", "-p", "-t", f"={session}:", "#{window_id} #{pane_dead}").stdout.split()
    assert current[1] == "0", f"the login's current window {current[0]} is a dead pane"
    assert current[0] not in h


def test_a_window_runs_a_login_shell(server):
    """Only a login shell reads /etc/profile, which puts /sbin and /usr/sbin on a Pi's PATH.

    Without it `i2cdetect` and the like are not found in the shared session."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    home = pathlib.Path(server.env["HOME"])
    (home / ".profile").write_text('echo "$0" > "$HOME/login-shell"\n')
    server.login()
    for _ in range(100):
        if (home / "login-shell").exists() and (home / "login-shell").read_text():
            return
        time.sleep(0.05)
    pytest.fail("the login's window did not run ~/.profile, so its shell is not a login shell")


def whole_login_env(server):
    """Environment for `zsh -l` running the shipped zprofile as its .zprofile.

    `tmux` is a script on PATH, not the zsh function, so that the zprofile's
    `exec tmux` goes to the private server too. The .zprofile puts the
    script first on PATH again (a system zshenv may have rewritten PATH) and
    exits unless `tmux` is the script, so the login never reaches the user's
    own tmux server. /tmp/ssh is moved under tmp_path.
    """
    bin_dir = server.tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "tmux"
    wrapper.write_text(
        f'#!/bin/sh\nexec {shutil.which("tmux")} -L "${{TEST_TMUX_SOCKET:?}}" -f "${{TEST_TMUX_CONF:-/dev/null}}" "$@"\n'
    )
    wrapper.chmod(0o755)
    zdotdir = server.tmp_path / "zdotdir"
    zdotdir.mkdir()
    zprofile = ZPROFILE.read_text().replace("/tmp/ssh", str(server.tmp_path / "ssh"))
    guard = (
        f'path=({bin_dir} $path)\n'
        f'[[ $(command -v tmux) == {wrapper} ]] || {{ print -u2 "tmux is not the test wrapper"; exit 97 }}\n'
    )
    (zdotdir / ".zprofile").write_text(guard + zprofile)
    # Ubuntu's /etc/zsh/zshrc, unlike Debian's, runs compinit, which asks a
    # question on GitHub's runners ("insecure directories") and waits.
    (zdotdir / ".zshenv").write_text("skip_global_compinit=1\n")
    return dict(
        server.env,
        ZDOTDIR=str(zdotdir),
        PATH=f"{bin_dir}:{server.env['PATH']}",
        SSH_CONNECTION="192.0.2.1 50000 192.0.2.2 22",
    )


def test_login_without_a_terminal_runs_its_commands(server):
    """`echo cmds | ssh -T host`: a login zsh with no terminal must not exec tmux.

    tmux would fail ("open terminal failed: not a terminal") and the piped
    commands would never run. The zprofile's own messages go to stderr, so
    stdout is only the commands' output.
    """
    env = whole_login_env(server)

    result = subprocess.run(
        ["zsh", "-l"], input="echo piped-commands-ran\n", env=env, capture_output=True, text=True, timeout=30,
    )

    assert result.stdout == "piped-commands-ran\n", result.stdout + result.stderr
    assert "Not starting tmux!" in result.stderr
    assert server.tmux("list-sessions").returncode != 0, "the login started tmux"


def test_login_on_a_terminal_starts_tmux(server):
    """The whole zprofile, as an interactive ssh login on a pty, attaches to the default group."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    env = whole_login_env(server)
    controller, terminal = pty.openpty()
    client = subprocess.Popen(
        ["zsh", "-l"], stdin=terminal, stdout=terminal, stderr=terminal, env=env, start_new_session=True,
    )
    os.close(terminal)
    server.clients.append((client, controller))

    for _ in range(100):
        clients = server.tmux("list-clients", "-F", "#{session_group} #{session_name}").stdout.split()
        if clients:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the login did not start a tmux client")

    group, session = clients
    assert group == "default"
    assert session != "default"
    assert server.tmux("has-session", "-t", "=default").returncode == 0


def bash_login_env(server):
    """An account with bash as its shell and this package's files in its home.

    zsh takes its .zprofile from ZDOTDIR (whole_login_env), bash reads HOME."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    env = whole_login_env(server)
    home = pathlib.Path(env["HOME"])
    (home / ".bash_profile").write_text((ZPROFILE.parent / "bash_profile").read_text())
    (home / ".profile").write_text('echo "profile in bash=${BASH_VERSION:+yes} tmux=${TMUX:+yes}" >> ~/logins\n')
    return env


def on_a_terminal(server, argv, env):
    """Start argv on a pty. Returns the function that gives all it has printed so far."""
    controller, terminal = pty.openpty()
    client = subprocess.Popen(argv, stdin=terminal, stdout=terminal, stderr=terminal, env=env, start_new_session=True)
    os.close(terminal)
    os.set_blocking(controller, False)
    server.clients.append((client, controller))
    seen = []

    def printed():
        try:
            while data := os.read(controller, 65536):
                seen.append(data)
        except OSError:  # nothing more at the moment, or the login has ended
            pass
        return b"".join(seen).decode(errors="replace")

    printed.controller, printed.client = controller, client
    return printed


def wait_for(what, true):
    for _ in range(200):
        if true():
            return
        time.sleep(0.05)
    pytest.fail(what)


def logins(env):
    path = pathlib.Path(env["HOME"]) / "logins"
    return path.read_text().splitlines() if path.exists() else []


def test_a_bash_login_on_a_terminal_joins_the_session(server):
    env = bash_login_env(server)
    on_a_terminal(server, ["bash", "-l"], env)
    wait_for("no tmux client", lambda: server.tmux("list-clients", "-F", "#{session_group}").stdout == "default\n")
    wait_for("the window's bash did not read .profile", lambda: logins(env) == ["profile in bash=yes tmux=yes"])
    assert server.tmux("show-options", "-gv", "default-shell").stdout == "/bin/bash\n"


@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize("term", ["dumb", "no-such-terminal"])
def test_a_terminal_tmux_cannot_use_gets_a_bash(server, shell, term):
    env = bash_login_env(server)
    printed = on_a_terminal(server, [shell, "-l"], dict(env, TERM=term))
    wait_for("no bash", lambda: logins(env) == ["profile in bash=yes tmux="])
    os.write(printed.controller, b"echo still-$((40+2))\n")
    wait_for("the bash does not answer", lambda: "still-42" in printed())
    assert f"does not know the terminal '{term}'" in printed()
    assert printed.client.poll() is None
    assert server.tmux("list-sessions").returncode != 0, "the login started tmux"


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_script_on_stdin_runs_in_bash(server, shell):
    """`ssh host < script`. zsh would refuse the wildcard and not split $a."""
    env = bash_login_env(server)
    script = "a='1 2'; for i in $a; do echo $i; done; echo /nothing*; exit 3\n"
    got = subprocess.run([shell, "-l"], input=script, env=env, capture_output=True, text=True, timeout=30)
    assert (got.returncode, got.stdout) == (3, "1\n2\n/nothing*\n"), got.stderr
    assert logins(env) == ["profile in bash=yes tmux="]
    if shell == "bash":
        assert got.stderr == ""


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_command_given_to_a_login_shell_runs(server, shell):
    """`su - pi -c CMD` and `sudo -iu pi CMD`, from a script and from a terminal."""
    env = bash_login_env(server)
    argv = [shell, "-l", "-c", "echo the-command-ran; exit 5"]
    got = subprocess.run(argv, stdin=subprocess.DEVNULL, env=env, capture_output=True, text=True, timeout=30)
    assert (got.returncode, got.stdout) == (5, "the-command-ran\n"), got.stderr

    for flags in ("-lc", "-ilc"):
        printed = on_a_terminal(server, [shell, flags, argv[-1]], env)
        try:
            returncode = printed.client.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{shell} {flags} did not end. The terminal shows: {printed()!r}")
        assert returncode == 5
        assert "the-command-ran" in printed()
    assert server.tmux("list-sessions").returncode != 0, "a command started tmux"


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_tmux_that_cannot_start_gets_a_bash(server, shell):
    """tmux refuses a socket directory others can write to (after a visitor's `chmod -R 777 /tmp`)."""
    env = bash_login_env(server)
    sockets = server.tmp_path / "sockets"
    directory = sockets / f"tmux-{os.getuid()}"
    directory.mkdir(parents=True)
    directory.chmod(0o777)
    printed = on_a_terminal(server, [shell, "-l"], dict(env, TMUX_TMPDIR=str(sockets)))
    wait_for("no bash", lambda: logins(env) == ["profile in bash=yes tmux="])
    os.write(printed.controller, b"echo still-$((40+2))\n")
    wait_for("the bash does not answer", lambda: "still-42" in printed())
    assert "unsafe permissions" in printed()
    assert printed.client.poll() is None


def test_help_window_shows_the_help(server):
    """Window h shows the whole help file, with the way out and the plain command."""
    result = server.run_login_block()
    assert server.tmux("has-session", "-t", "=default").returncode == 0, result.stderr

    for _ in range(100):
        # The visible screen only: what a login sees.
        shown = server.tmux("capture-pane", "-p", "-t", "=default:h").stdout
        if "plain" in shown:
            break
        time.sleep(0.05)
    title = next(line for line in HELP.read_text().splitlines() if line)
    assert title in shown  # all of it, not tail's last ten lines
    assert "Ctrl-b d" in shown and "ssh -t -p PORT pi@HOST plain" in shown


def test_a_login_is_told_the_way_out(server):
    """Joining shows the hint in the status line; tmux keeps it in its message log."""
    server.login()
    hint = next(line for line in zprofile_lines() if line.startswith("SHARED_SESSION_HINT=")).split("=", 1)[1]
    hint = hint.strip("'")
    assert "plain" in hint and "Ctrl-b d" in hint

    for _ in range(100):
        if hint in server.tmux("show-messages").stdout:
            break
        time.sleep(0.05)
    assert hint in server.tmux("show-messages").stdout


# --- the help window is no program, and a login's idle window goes when the login does (setup-pi #37, #38) ---


def panes(server):
    """Every pane of default: window id, name, current command, dead."""
    out = server.tmux(
        "list-panes", "-s", "-t", "=default", "-F", "#{window_id} #{window_name} #{pane_current_command} #{pane_dead}"
    ).stdout
    return [line.split() for line in out.splitlines()]


def own_window(server, session):
    return server.tmux("display-message", "-p", "-t", f"={session}:", "#{window_id}").stdout.strip()


def windows(server):
    return server.tmux("list-windows", "-t", "=default", "-F", "#{window_id}").stdout.split()


def client_of(server, session):
    out = server.tmux("list-clients", "-F", "#{client_tty} #{client_session}").stdout
    return next(line.split()[0] for line in out.splitlines() if line.split()[1] == session)


def drop(server, session):
    """The login's terminal goes away, as when ssh drops or the board page is closed."""
    tty = client_of(server, session)
    # The tmux client on that tty is killed outright, as a hung-up terminal leaves it no say.
    out = server.tmux("list-clients", "-F", "#{client_pid} #{client_tty}").stdout
    os.kill(next(int(line.split()[0]) for line in out.splitlines() if line.split()[1] == tty), 9)


def test_the_help_window_is_a_live_tail(server):
    """Not a dead pane: tools that read tmux took that for a program running (setup-pi #37)."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    server.login()
    # For a moment after it is made, the pane's command is tmux's own fork, then bash, then cat.
    wait_for(
        f"the help window is not one live tail: {panes(server)}",
        lambda: [p[2:] for p in panes(server) if p[1] == "h"] == [["tail", "0"]],
    )


@pytest.mark.parametrize("how", ["terminal-closed", "detached"])
def test_a_login_s_idle_window_goes_when_the_login_does(server, how):
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    first = server.login()
    second = server.login()
    mine = own_window(server, second)
    assert mine in windows(server)
    if how == "detached":
        server.tmux("detach-client", "-t", client_of(server, second))
    else:
        drop(server, second)
    wait_for(f"window {mine} of a login that left, with an idle shell, is still there", lambda: mine not in windows(server))
    # The other login's window and the help window stay.
    assert own_window(server, first) in windows(server)
    assert any(p[1] == "h" for p in panes(server))


def test_a_window_with_a_program_running_stays(server):
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    server.login()
    second = server.login()
    mine = own_window(server, second)
    wait_for("the login's shell did not start", lambda: any(p[0] == mine and p[2] == "bash" for p in panes(server)))
    server.tmux("send-keys", "-t", mine, "sleep 300", "Enter")
    wait_for("sleep did not start", lambda: any(p[0] == mine and p[2] == "sleep" for p in panes(server)))
    drop(server, second)
    time.sleep(1)
    assert mine in windows(server), "a window with a program running was closed"


def test_a_window_with_a_job_left_by_a_subshell_stays(server):
    """`(sleep 300 &)` is no child of the shell, but it runs on the window's terminal."""
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    server.login()
    second = server.login()
    mine = own_window(server, second)
    wait_for("the login's shell did not start", lambda: any(p[0] == mine and p[2] == "bash" for p in panes(server)))
    marker = pathlib.Path(server.env["HOME"]) / "orphan-started"
    server.tmux("send-keys", "-t", mine, f"(sleep 300 & echo $! > {marker})", "Enter")
    wait_for("the subshell's job did not start", lambda: marker.exists() and marker.read_text().strip())
    pid = int(marker.read_text())
    try:
        drop(server, second)
        time.sleep(1)
        assert mine in windows(server), "a window with a job running on its terminal was closed"
    finally:
        os.kill(pid, 9)


def test_a_window_somebody_else_looks_at_stays(server):
    server.env["TEST_TMUX_CONF"] = str(TMUX_CONF)
    first = server.login()
    second = server.login()
    mine = own_window(server, second)
    server.tmux("select-window", "-t", f"={first}:{mine}")
    wait_for("the first login does not show the second's window", lambda: own_window(server, first) == mine)
    drop(server, second)
    time.sleep(1)
    assert mine in windows(server), "a window another login was looking at was closed"
