# Contributing to pycangui-cia402

Bug reports, fixes and features are welcome. The plugin follows
[pycangui's policy](https://github.com/davhodg/pycangui/blob/master/CONTRIBUTING.md#policy):
open an issue before a large change, one change per pull request, a test with every change, and
nothing that can disturb equipment without asking first -- which here means a drive. Security
problems go through [SECURITY.md](SECURITY.md), not a public issue.

Where it differs from pycangui:

- **No changelog.** A release's notes are made from what was merged since the last one.
- **Licensing.** Contributions are made under the Apache License 2.0, and every source file
  starts with its SPDX licence line.

## Setting up

The plugin is the `cia402` folder, as pycangui loads it; it imports nothing of pycangui's,
only what the `app` it is handed offers. The tests run it inside a pycangui window, so
pycangui is a test dependency, taken from its master branch.

```
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -n auto
.venv/Scripts/python -m ruff check .
.venv/Scripts/python -m ruff format .
```

On Linux and macOS the folder is `.venv/bin` rather than `.venv/Scripts`.

To try an edit in pycangui, copy or link the `cia402` folder into the workspace's plugins
folder (*Plugins > Open plugins folder*) and use *Plugins > Reload plugins*.

## Continuous integration

`.github/workflows/ci.yml` runs the lint and the tests on every push: the latest Python on
Windows and Linux, and the oldest supported Python on Linux. A release tag, a pull request and a
run by hand from the Actions tab also run the tests on macOS, Apple silicon and Intel.

## Releasing

1. Set `VERSION` in `cia402/plugin.py`.
2. `python build/pack.py --list` writes `plugins.json` for the new zip: its version, URL
   and sha256. The zip is the same byte for byte on any machine, so the sha256 is known
   before the release exists. CI fails while `plugins.json` does not match.
3. Commit both, and push a tag `v<VERSION>`. CI tests it and makes a GitHub release with
   the zip, which is the file `plugins.json` points to.
