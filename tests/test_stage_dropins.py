"""The boot events are tied to units that exist: a drop-in that names one that does not is ignored without a word."""

import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).parent.parent
DROPINS = sorted((REPO / "onpi/fleet/stage-dropins").glob("*.conf"))
# Units of other packages on the Pi, and who ships each
ELSEWHERE = {
    "fpgas-cam.service": "fpgas-online/fpgas.online-cam, nfpm.yaml",
    "fpgas-tt.service": "fpgas-online/fpgas.online-tt",
    "ssh.service": "Debian, openssh-server",
    "network-online.target": "systemd", "time-sync.target": "systemd", "systemd-user-sessions.service": "systemd",
}


@pytest.mark.parametrize("dropin", [*DROPINS, REPO / "onpi/fleet/fpgas-cam-event.conf"], ids=lambda p: p.stem)
def test_every_unit_a_drop_in_names_exists(dropin):
    lines = [line for line in dropin.read_text().splitlines() if not line.startswith("#")]
    units = set(re.findall(r"[\w@.-]+\.(?:service|target)", "\n".join(lines)))
    ours = {unit for unit in units if unit.startswith("fpgas-fleet-event@")}
    assert units and units - ours <= set(ELSEWHERE)
    for unit in ours:
        assert (REPO / "onpi/fleet/stage-dropins" / (unit.split("@")[1].removesuffix(".service") + ".conf")).exists()


def test_an_event_that_fails_does_not_fail_the_camera():
    commands = re.findall(r"^Exec\w+=(.*)$", (REPO / "onpi/fleet/fpgas-cam-event.conf").read_text(), re.M)
    assert commands and all(command.startswith("-") for command in commands)


def test_the_camera_s_event_is_packaged_on_both_sides():
    nfpm = (REPO / "nfpm.yaml").read_text()
    assert "dst: /usr/lib/systemd/system/fpgas-cam.service.d/fleet-event.conf" in nfpm
    assert "dst: /usr/lib/systemd/system/fpgas-fleet-event@cam-streaming.service.d/stage.conf" in nfpm
