# pycangui-cia402

[![CI](https://github.com/davhodg/pycangui-cia402/actions/workflows/ci.yml/badge.svg)](https://github.com/davhodg/pycangui-cia402/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/davhodg/pycangui-cia402)](https://github.com/davhodg/pycangui-cia402/releases)
![platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![license](https://img.shields.io/badge/license-Apache--2.0-green)

Motor control (CiA 402) for [pycangui](https://github.com/davhodg/pycangui): a
plugin that drives a motor controller -- its state, its mode, its target and what it is
actually doing.

The modes, targets and actual values are ordinary objects, which a custom pane could show.
What needs a plugin is the state machine: the walk to *Operation enabled* is a sequence of
writes where each depends on what the drive answered to the last, and the state is decoded
from overlapping masks of the statusword. [docs/cia402.md](docs/cia402.md) is the whole
of what it does.

It drives whatever pycangui lists as a device: a CANopen node, or a drive another plugin
provides -- an EtherCAT slave from [pycangui-ethercat](https://github.com/davhodg/pycangui-ethercat),
say, whose process data it then writes through the ring's cycle. A drive about to go out of
reach on purpose, an EtherCAT ring scanned or stopped, is halted first.

**It moves real motors.** It asks before enabling a drive, halts it when its pane is put
away or pycangui closes, and says loudly when a motor is live -- but what a drive does
when enabled is the drive's and its setup's. Try it on a bench first.

## Installing

It needs pycangui with plugin API 3, which is in the release after 0.6.2; until then,
pycangui from master.

In pycangui, *Plugins > Manage plugins...*, *Check for plugins*, then choose it and
*Install*. pycangui finds it through this repository's [plugins.json](plugins.json),
which its own plugin list includes.

Or download `cia402-<version>.zip` from [Releases](../../releases) and use *Plugins >
Install plugin...*.

pycangui 0.6 and earlier ship an older version of this plugin, under *Plugins > Supplied
with pycangui*.

## Contributing

Setting up, the tests and making a release are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Safety notice

This plugin enables drives and sets motors moving. pycangui's
[safety notice](https://github.com/davhodg/pycangui#safety-notice) applies: know what the drive
and the machine will do before you enable it, and keep a way to stop them within reach. The halt
the plugin sends when its pane goes away is not a safeguard.

If you find the plugin doing something unsafe -- writing to a drive without being asked, or not
stopping what it says it stopped -- open an issue.

## Licence

Apache-2.0, as pycangui: see [LICENSE](LICENSE).

CANopen® and CiA® are registered trademarks of CAN in Automation e.V. This project is not
affiliated with CAN in Automation.
