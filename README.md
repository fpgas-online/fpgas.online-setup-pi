# fpgas.online-setup-pi

Configuration and services for Raspberry Pi nodes in the fpgas.online FPGA-as-a-Service platform.

## Overview

This repository contains everything needed to configure a Raspberry Pi as an fpgas.online node: shell environment setup, FPGA board detection services, status reporting, network interface naming, and SSH configuration. The contents are packaged as a `.deb` and deployed via the fpgas.online APT repository.

fpgas.online uses PoE-powered, network-booted Raspberry Pis, each connected to an FPGA board (Arty A7, NeTV2, Fomu, TinyTapeout). This package turns a bare Pi into a managed node. Its fleet agent reports the Pi's registration and status to the site. Its FEL boot host loads U-Boot into an Allwinner board that appears in FEL mode on the Pi's USB.

## Installation

After adding the fpgas.online APT repository:

```
apt install fpgas-online-setup-pi
```

The package is built from `nfpm.yaml` using [nfpm](https://nfpm.goreleaser.com/) and hosted at `https://apt.fpgas.online/`.

Deployment is managed by the `onpi` Ansible role in [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra).

## What It Provides

- **Shell environment** -- zsh and tmux configuration: every login with a terminal joins the shared tmux session `default` (the help window `h` and a status-line hint say how to leave), and `ssh -t pi@<board> plain` gives a login shell outside it (`onpi/tmux/plain`). When a login leaves, its window closes if only an idle shell is left in it; a window with a program running stays (`onpi/tmux/tmux-tidy`, run by tmux's client-detached hook and at each login).
- **Fleet agent** -- `fpgas-fleet-agent.service` (`fleet-scripts/fleet_agent.py`) publishes the Pi's registration and a status beat over MQTT to the site's broker. `fpgas-fleet-event@<stage>.service` (`fleet-scripts/fleet_event.py`, `onpi/fleet/`) publishes the boot stages. The package installs these units, and the `onpi` role in fpgas.online-infra enables them (`ansible/roles/onpi/tasks/fleet.yml`).
- **Arty units** -- `fpgas-arty-here`, `fpgas-arty-blink` and `fpgas-arty-wire` are installed, and nothing enables them ([setup-pi issue 14](https://github.com/fpgas-online/fpgas.online-setup-pi/issues/14)).
- **pistat units** -- `fpgas-pistat-ssh`, `fpgas-pistat-cam`, `fpgas-pistat-info` and `fpgas-pistat-shutdown` are installed, and nothing enables them ([setup-pi issue 14](https://github.com/fpgas-online/fpgas.online-setup-pi/issues/14)).
- **Console banner** -- login banner showing node identity and status.
- **Network interface naming** -- udev `.link` files, matched by device path: on a netbooted board (`nfsroot=` on the kernel command line) the onboard NIC that carries the NFS root is `eth-uplink` on every model (Pi 3B+, Pi 4B and CM4, Pi 5 and CM5, Orange Pi PC), renamed in the initramfs; a Pi 3B+'s USB port 1.2 adapter is `eth-fpga`.
- **SSH daemon setting** -- an sshd setting that shows a banner before login (`fixpi/etc/ssh/sshd_config.d/`). The package ships no ssh keys.
- **Profile scripts** -- `/etc/profile.d/` scripts for environment setup on login.
- **Keyboard configuration** -- console keyboard layout settings.
- **USB gadget console** -- on OTG-capable boards (Orange Pi H3, Pi 4/5 with `dtoverlay=dwc2,dr_mode=peripheral`) udev loads `g_serial` when a USB device controller appears and the host at the OTG port gets two CDC-ACM ports: the kernel log (replayed from boot by `fpgas-usb-console.service`) and a login getty. Booting never waits for a host. On the host side the same package captures every attached board's log port to `/var/log/fpgas-usb-console/<usb port>.log` from the first byte (`fpgas-usb-console-log@.service`), since the board's ring buffer wraps within minutes under debug logging (in `usb-console/`).
- **FEL boot host** -- udev-triggered `fpgas-felboot@.service` loads U-Boot (vendored in `felboot/u-boot/`) into Allwinner boards that enumerate in FEL mode on this Pi's USB, so PoE-cycled Orange Pi H3 boards netboot without an operator.

## Directory Structure

```
onpi/           Tmux configs, fleet agent units (onpi/fleet/), pistat and Arty units (not enabled)
fixpi/          profile.d scripts, SSH config, keyboard settings, network .link files
pistat-scripts/ Server-side pistat scripts (Python)
fleet-scripts/  Fleet agent and fleet-event (Python)
felboot/        FEL-boot script, udev rule, systemd template unit, vendored U-Boot image
usb-console/    USB gadget serial console: udev rules, modprobe options, kernel-log service
packaging/      deb-version.py: the package version, from git describe
tests/          pytest tests
nfpm.yaml       Package definition for building the .deb
ruff.toml       Python linter configuration
```

## Linting

- Python: [ruff](https://docs.astral.sh/ruff/)
- Shell: [shellcheck](https://www.shellcheck.net/)

## Related Repositories

- [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) -- Ansible playbooks that deploy this package
- [fpgas.online-netboot-pi](https://github.com/fpgas-online/fpgas.online-netboot-pi) -- Netboot filesystem preparation
- [apt](https://github.com/fpgas-online/apt) -- APT repository hosting the built `.deb`

## License

See [LICENSE](LICENSE).
