# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 davhodg
"""Driving a CiA 402 motor controller, and the state machine that is the reason
this is a plugin at all.

Most of a drive screen could be a custom pane: the modes, the targets and the
actual values are ordinary objects at standard indices. What cannot is the
walk to Operation enabled -- a sequence of writes to one object where the next
one depends on what the drive answered to the last -- and the state itself,
which is decoded from overlapping masks of the statusword rather than read out
of a field. That is what most of this file is about.

Nothing here needs a bus: the state machine is handed a statusword and answers
with what to write.
"""

import struct
import threading
from pathlib import Path

import pytest
from pycangui.core import plugin_package
from pycangui.ui.main_window import MainWindow
from PySide6.QtCore import QObject, QSettings, Signal

from cia402 import drive as cia402
from cia402 import plugin
from cia402 import settings as plugin_settings
from cia402.plugin import MAKER_NONE_SET, maker_bits

#: The repository, whose cia402 folder is the plugin as it is installed.
ROOT = Path(__file__).resolve().parents[1]

#: Statuswords as a drive really sends them: the state bits, plus voltage
#: enabled and remote, which are set on anything that is powered and listening.
LIVE = (1 << 4) | (1 << 9)
NOT_READY = 0x0000
SWITCH_ON_DISABLED = 0x0040 | LIVE
READY = 0x0021 | LIVE
SWITCHED_ON = 0x0023 | LIVE
ENABLED = 0x0027 | LIVE
QUICK_STOP_ACTIVE = 0x0007 | LIVE
FAULT_REACTION = 0x000F | LIVE
FAULT = 0x0008 | LIVE


def words(steps):
    return [step.controlword for step in steps]


# --- the state, out of one word --------------------------------------------------------
def test_each_state_is_recognised_through_the_bits_around_it():
    """The masks overlap, and the bits a drive sets for other reasons are not
    part of the state: a real statusword has voltage and remote set too."""
    assert cia402.state_of(NOT_READY) == "Not ready to switch on"
    assert cia402.state_of(SWITCH_ON_DISABLED) == "Switch on disabled"
    assert cia402.state_of(READY) == "Ready to switch on"
    assert cia402.state_of(SWITCHED_ON) == "Switched on"
    assert cia402.state_of(ENABLED) == "Operation enabled"
    assert cia402.state_of(QUICK_STOP_ACTIVE) == "Quick stop active"
    assert cia402.state_of(FAULT_REACTION) == "Fault reaction active"
    assert cia402.state_of(FAULT) == "Fault"


def test_ready_to_switch_on_and_switched_on_differ_in_one_bit():
    """Which is exactly why this cannot be a field on a form."""
    assert cia402.state_of(0x0021) != cia402.state_of(0x0023)


def test_a_statusword_the_profile_does_not_describe_is_not_guessed_at():
    """0x0041 says switch on disabled and ready to switch on at once, which is
    a contradiction. Naming it anyway would put a confident word on screen
    with nothing behind it."""
    assert cia402.state_of(0x0041) == cia402.UNKNOWN


def test_the_flags_beside_the_state_are_the_ones_that_are_set():
    assert cia402.flags_of(ENABLED) == ["Voltage enabled", "Remote"]
    assert "Warning" in cia402.flags_of(ENABLED | (1 << 7))
    assert "Target reached" in cia402.flags_of(ENABLED | (1 << 10))


def test_the_quick_stop_bit_is_not_shown_as_a_flag():
    """It reads the other way up -- set means not active -- and the state table
    already says so plainly."""
    assert "Quick stop" not in " ".join(cia402.flags_of(ENABLED | (1 << 5)))


# --- and the walk to Operation enabled ------------------------------------------------------
def test_enabling_from_switch_on_disabled_is_the_three_writes():
    assert words(cia402.steps_to_enable(SWITCH_ON_DISABLED)) == [0x06, 0x07, 0x0F]


def test_it_starts_from_wherever_the_drive_already_is():
    """The whole reason it is code: which writes are needed is an answer to
    what the drive said, not a fixed list."""
    assert words(cia402.steps_to_enable(READY)) == [0x07, 0x0F]
    assert words(cia402.steps_to_enable(SWITCHED_ON)) == [0x0F]


def test_a_drive_already_enabled_needs_nothing_written_to_it():
    assert cia402.steps_to_enable(ENABLED) == []


def test_a_fault_is_cleared_on_the_way_through():
    assert words(cia402.steps_to_enable(FAULT)) == [0x00, 0x80, 0x06, 0x07, 0x0F]


def test_clearing_a_fault_is_two_writes_because_bit_seven_is_an_edge():
    """A single write of 0x80 works on a drive whose controlword happened to
    have the bit clear, and does nothing at all on one where it did not."""
    assert words(cia402.clear_fault()) == [0x0000, 0x0080]


def test_a_quick_stop_is_released_the_long_way_round():
    """The direct route back to Operation enabled exists, but only for drives
    whose quick stop option code says so. The long way works everywhere."""
    assert words(cia402.steps_to_enable(QUICK_STOP_ACTIVE)) == [0x00, 0x06, 0x07, 0x0F]


def test_every_step_says_what_it_is_doing():
    """A sequence that fails half way should say which half."""
    said = [step.what for step in cia402.steps_to_enable(FAULT)]
    assert said[-1] == "Enabling operation"
    assert any("fault" in what.lower() for what in said)


# --- what it will not command ------------------------------------------------------------------
def test_a_drive_that_is_still_starting_up_is_not_commanded():
    """It leaves that state by itself, and a controlword written now is ignored
    rather than refused -- which looks exactly like the tool doing nothing."""
    with pytest.raises(ValueError, match="starting up"):
        cia402.steps_to_enable(NOT_READY)


def test_a_drive_still_reacting_to_a_fault_is_left_to_finish():
    with pytest.raises(ValueError, match="reacting to a fault"):
        cia402.steps_to_enable(FAULT_REACTION)


def test_a_statusword_that_means_nothing_here_is_not_acted_on():
    with pytest.raises(ValueError, match="none of the states"):
        cia402.steps_to_enable(0x0041)


def test_quick_stop_is_only_offered_to_a_drive_that_is_running():
    """A drive that is not enabled is not turning under its own power, and a
    button that appears to work and does nothing is worse than one that says
    why it will not."""
    assert words(cia402.steps_to_quick_stop(ENABLED)) == [0x02]
    with pytest.raises(ValueError, match="a drive that is running"):
        cia402.steps_to_quick_stop(READY)


def test_disabling_is_one_write_from_anywhere_it_matters():
    assert words(cia402.steps_to_disable(ENABLED)) == [0x00]
    assert cia402.steps_to_disable(SWITCH_ON_DISABLED) == [], "already there"


# --- the mode, and what a target means in it ------------------------------------------------
def test_the_modes_are_named():
    assert cia402.mode_name(3) == "Profile velocity"
    assert cia402.mode_name(-5) == "Manufacturer specific (-5)"
    assert cia402.mode_name(50) == "Reserved (50)"


def test_each_mode_uses_the_target_it_uses():
    assert cia402.TARGET_FOR[1] is cia402.TARGET_POSITION
    assert cia402.TARGET_FOR[2] is cia402.VL_TARGET_VELOCITY, "velocity mode has its own"
    assert cia402.TARGET_FOR[3] is cia402.TARGET_VELOCITY
    assert cia402.TARGET_FOR[4] is cia402.TARGET_TORQUE


def test_profile_position_has_to_be_told_to_take_its_target():
    """The mode where writing the target is not enough: the drive takes it on
    the rising edge of bit 4 and ignores it until then."""
    assert words(cia402.steps_to_apply_target(1, ENABLED)) == [0x0F, 0x1F, 0x0F]


def test_no_other_mode_is_offered_that_button():
    with pytest.raises(ValueError, match="as it is written"):
        cia402.steps_to_apply_target(3, ENABLED)


def test_applying_a_target_will_not_enable_a_drive_on_the_way_past():
    """The edge is made by writing the enable controlword with bit 4 added, so
    from Switched on this would enable the drive -- which is the one thing here
    that gets asked about first. A button that quietly does what another button
    asks permission for is a hole in the permission."""
    with pytest.raises(ValueError, match="without asking"):
        cia402.steps_to_apply_target(1, SWITCHED_ON)


def test_a_cyclic_mode_will_not_take_a_target_over_sdo():
    """It expects a new one every cycle, over a PDO, from something keeping
    time. One written here would be stale before it arrived."""
    allowed, why = cia402.can_set_target(9)
    assert not allowed
    assert "every cycle" in why


def test_a_mode_with_no_target_says_so_rather_than_offering_a_box():
    allowed, why = cia402.can_set_target(6)  # homing
    assert not allowed
    assert "no target" in why


# --- the values themselves ------------------------------------------------------------------
def test_values_are_packed_as_the_profile_types_them():
    assert cia402.encode(cia402.CONTROLWORD, 0x0F) == b"\x0f\x00"
    assert cia402.encode(cia402.TARGET_POSITION, -1) == b"\xff\xff\xff\xff"
    assert cia402.encode(cia402.MODE, 3) == b"\x03"


def test_a_value_too_big_for_its_object_is_refused_rather_than_wrapped():
    """struct would happily wrap it, and the drive would do exactly what the
    wrapped number says -- which is the sort of mistake that moves machinery."""
    with pytest.raises(ValueError, match="will not fit"):
        cia402.encode(cia402.TARGET_TORQUE, 70000)


def test_what_comes_back_is_read_as_the_type_it_is():
    assert cia402.decode(cia402.STATUSWORD, b"\x37\x06") == 0x0637
    assert cia402.decode(cia402.VELOCITY_ACTUAL, struct.pack("<i", -1234)) == -1234
    # Signed, so one of a maker's own modes comes back negative rather than 253.
    assert cia402.decode(cia402.MODE_DISPLAY, b"\xfd") == -3


def test_a_drive_that_answers_with_fewer_bytes_than_asked_is_not_an_error():
    """A drive answering a 32-bit object with two bytes is being terse, not
    wrong."""
    assert cia402.decode(cia402.POSITION_ACTUAL, b"\x10\x00") == 16


# --- and as a plugin -----------------------------------------------------------------------------
def install(window) -> None:
    plugin_package.install_folder(ROOT / "cia402", window.ctx.workspace_dir / "plugins")
    window._reload_plugins()


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setenv("PYCANGUI_HOME", str(tmp_path))
    QSettings().clear()
    win = MainWindow()
    win.show()
    app.processEvents()
    install(win)
    app.processEvents()
    yield win
    win.close()


@pytest.fixture
def view(window):
    return window.panes.view("cia402:main")


@pytest.fixture(autouse=True)
def popups(monkeypatch):
    """The dialogs listing what failed, by title, rather than shown: each
    entry is the list of failures it was given."""
    from pycangui.ui import plugin_app

    shown: list[str] = []
    monkeypatch.setattr(
        plugin_app.messages, "warning", lambda _parent, title, _text: shown.append(title)
    )
    return shown


def test_it_installs_and_brings_a_pane(app, window, view):
    assert plugin.NAME in [r.label for r in window.plugins.working()]
    assert window.plugins.errors() == {}
    assert window.panes.docks["cia402:main"].windowTitle().startswith(plugin.TITLE)


def test_it_says_nothing_has_been_read_rather_than_inventing_a_state(app, view):
    """A statusword of zero is a real state -- Not ready to switch on -- and
    showing it before anything has been read would be news that never arrived."""
    assert "Not read" in view.state.text()


def test_the_state_on_screen_is_the_one_the_word_means(app, view):
    view._took(cia402.STATUSWORD, ENABLED)
    assert view.state.text() == "Operation enabled"
    assert "Voltage enabled" in view.flags.text()
    assert view.raw.text().endswith(f"0x{ENABLED:04X}")


def test_the_buttons_follow_the_state(app, view):
    view._took(cia402.STATUSWORD, ENABLED)
    assert not view.enable.isEnabled(), "already enabled"
    assert view.quick_stop.isEnabled()
    assert not view.reset.isEnabled()

    view._took(cia402.STATUSWORD, FAULT)
    assert view.reset.isEnabled()
    assert not view.quick_stop.isEnabled(), "it is not running"


def test_the_target_box_follows_the_mode(app, view):
    view._took(cia402.MODE_DISPLAY, 3)
    assert view.target.isEnabled()
    assert not view.apply_target.isEnabled(), "profile velocity acts on the target as written"

    view._took(cia402.MODE_DISPLAY, 1)
    assert not view.apply_target.isEnabled(), "not until the drive is enabled"
    view._took(cia402.STATUSWORD, ENABLED)
    assert view.apply_target.isEnabled()

    view._took(cia402.MODE_DISPLAY, 9)
    assert not view.target.isEnabled()
    assert "every cycle" in view.target_note.text()


class FakeDrive:
    """Somewhere to write, and a record of what was written."""

    #: 0x6502 with every profiled mode set, so the mode list is not
    #: restricted to No mode in tests that are about something else.
    ALL_MODES = 0x03FF

    def __init__(self, statusword, mode: int = 0):
        self.statusword = statusword
        #: What it answers for 0x6061, which need not be what was asked
        #: for: a drive is free to refuse a mode.
        self.mode = mode
        self.supported = self.ALL_MODES
        #: What it answers for 0x60A8 and 0x60A9; zero, "no unit", if not here.
        self.units: dict[tuple, int] = {}
        self.written: list[tuple] = []

    def read(self, obj):
        if obj.where == cia402.STATUSWORD.where:
            return self.statusword
        if obj.where == cia402.MODE_DISPLAY.where:
            return self.mode
        if obj.where in self.units:
            return self.units[obj.where]
        return self.supported if obj.where == cia402.SUPPORTED_MODES.where else 0

    def write(self, obj, value):
        self.written.append((obj.index, value))


class MovingDrive(FakeDrive):
    """One that acts on each controlword as CiA 402's state machine says, a
    given number of statusword reads later: a real drive takes time to move,
    and over EtherCAT the next write comes within a cycle or two."""

    def __init__(self, statusword, lag: int = 0):
        super().__init__(statusword)
        self.lag = lag
        self._next: int | None = None
        self._reads = 0
        self._last = 0

    def read(self, obj):
        if obj.where == cia402.STATUSWORD.where and self._next is not None:
            self._reads += 1
            if self._reads > self.lag:
                self.statusword, self._next = self._next, None
        return super().read(obj)

    def write(self, obj, value):
        super().write(obj, value)
        if obj.where == cia402.CONTROLWORD.where:
            moved = self._moved(cia402.state_of(self.statusword), value)
            self._last = value
            if moved is not None:
                self._next, self._reads = moved, 0

    def _moved(self, state, value):
        if state == "Fault":
            edge = value & 0x80 and not self._last & 0x80
            return SWITCH_ON_DISABLED if edge else None
        command = value & 0x8F
        if command & 0x02 == 0:  # disable voltage
            return SWITCH_ON_DISABLED
        if command & 0x87 == 0x06 and state != "Quick stop active":  # shutdown
            return READY
        if command == 0x07 and state in ("Ready to switch on", "Operation enabled"):
            return SWITCHED_ON
        if command == 0x0F and state == "Switched on":
            return ENABLED
        return None


def wired(view, monkeypatch, statusword, drive=None):
    """The pane against a drive, with the worker thread taken out of it."""
    drive = drive or MovingDrive(statusword)
    monkeypatch.setattr(view, "_drive", lambda: drive)
    monkeypatch.setattr(view, "_quietly", lambda: drive)
    monkeypatch.setattr(view, "_background", lambda job, done: done(job(), None))
    return drive


def test_a_command_is_planned_from_the_drive_rather_than_from_the_last_poll(app, view, monkeypatch):
    """Which writes are needed *is* the state, so planning from a value read
    thirty seconds ago -- or never read at all -- is planning from a guess."""
    drive = wired(view, monkeypatch, FAULT)
    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert [value for _index, value in drive.written] == [0x00, 0x80, 0x06, 0x07, 0x0F]
    assert all(index == cia402.CONTROLWORD.index for index, _value in drive.written)


def test_each_step_waits_for_the_drive_to_get_where_it_leads(app, view, monkeypatch):
    """A drive slow to move is not sent the next controlword while it is
    still where the last one found it: from there it would be ignored, and
    on EtherCAT it is then the one sent every cycle, so the drive never moves."""
    drive = wired(view, monkeypatch, SWITCH_ON_DISABLED, MovingDrive(SWITCH_ON_DISABLED, lag=3))
    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert [value for _index, value in drive.written] == [0x06, 0x07, 0x0F]
    assert drive.statusword == ENABLED


def test_a_fault_reset_waits_for_a_drive_slow_to_leave_fault(app, view, monkeypatch):
    """It is in Fault when asked, and until it answers: that is not a failure."""
    drive = wired(view, monkeypatch, FAULT, MovingDrive(FAULT, lag=3))
    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert [value for _index, value in drive.written] == [0x00, 0x80, 0x06, 0x07, 0x0F]
    assert drive.statusword == ENABLED


def test_a_drive_that_faults_on_the_way_stops_the_walk_at_once():
    """Not waited out: it will not get there from Fault."""
    step = cia402.steps_to_enable(SWITCH_ON_DISABLED)[0]
    with pytest.raises(cia402.StepError) as stopped:
        cia402.wait_for(lambda: FAULT, step, timeout=60)
    assert stopped.value.step is step


def test_a_drive_that_does_not_move_stops_the_walk_and_says_where(app, view, monkeypatch, popups):
    """No power stage, or STO open: the rest of the walk is not written."""
    import sys

    monkeypatch.setattr(sys.modules[type(view).__module__].cia402, "STEP_TIMEOUT_S", 0.05)
    drive = catching(view, monkeypatch, FakeDrive(SWITCH_ON_DISABLED))
    view.statusword = SWITCH_ON_DISABLED
    view._run(cia402.steps_to_enable(SWITCH_ON_DISABLED))

    assert [value for _index, value in drive.written] == [0x06]
    assert len(popups) == 1


def test_a_refused_command_says_why_instead_of_writing_anything(
    app, window, view, monkeypatch, popups
):
    drive = wired(view, monkeypatch, FAULT_REACTION)
    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert len(popups) == 1, "in a dialog, not only the Event Log"
    assert drive.written == []


def test_a_drive_already_where_it_was_asked_to_be_is_left_alone(app, window, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert drive.written == []
    assert "nothing to write" in window.log.toPlainText()


def test_enabling_asks_first(app, window, view, monkeypatch):
    """The moment a motor becomes able to move, which is the same class of
    thing as joining a live bus or transmitting onto one."""
    asked = []
    monkeypatch.setattr(
        window.confirm, "ask", lambda _p, key, title, text: asked.append((key, text)) or False
    )
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))
    view._enable()

    assert asked and asked[0][0] == "cia402.enable.5", "and once per drive, not once ever"


def test_with_no_drive_selected_it_says_so_rather_than_failing(app, window, view):
    view._enable()
    view.poll.setChecked(True)
    assert "No drive selected" in window.log.toPlainText()
    assert not view.poll.isChecked(), "and it does not sit there polling nothing"


def test_a_pane_nobody_can_see_stops_polling(app, window, view):
    """Every read is a round trip on somebody's equipment, and a pane put away
    is a pane with no reader."""
    view.node.addItem("Node 5", 5)
    window.panes.show("cia402:main")
    app.processEvents()
    view.poll.setChecked(True)
    assert view.poller.running

    window.panes.docks["cia402:main"].hide()
    app.processEvents()
    assert not view.poller.running


def test_unloading_it_leaves_nothing_listening(app, window):
    """The relay it registered to hear about its pane is disconnected with
    everything else it added, rather than being left pointing at code that is
    no longer there."""
    plugin_app = window.plugins.loaded["cia402"].app
    assert plugin_app._watchers, "it asked to be told about its pane"

    window.plugin_actions.set_active("cia402", False)
    app.processEvents()
    assert "cia402:main" not in window.panes.docks
    assert plugin_app._watchers == []


# --- and putting it down again -------------------------------------------------------------------
def test_a_drive_that_is_not_running_needs_nothing_taken_back():
    assert cia402.stop_writes(3, READY) == []


def test_stopping_halts_first_and_then_zeroes_a_rate_demand():
    """Halt because it means stop in every mode; the zero afterwards so that
    switching it back on later does not start from the old demand."""
    writes = cia402.stop_writes(3, ENABLED)
    assert writes == [
        (cia402.CONTROLWORD, cia402.ENABLE_OPERATION | cia402.HALT),
        (cia402.TARGET_VELOCITY, 0),
    ]


def test_velocity_mode_halts_with_its_ramp_on_and_zeroes_its_own_target():
    assert cia402.stop_writes(2, ENABLED) == [
        (cia402.CONTROLWORD, cia402.ENABLE_OPERATION | cia402.HALT | cia402.VL_RAMP),
        (cia402.VL_TARGET_VELOCITY, 0),
    ]


def test_a_position_target_is_never_zeroed():
    """Zero is a *place*. Writing it to 0x607A does not stop a drive part way
    through a move -- it sends it to position zero, which may be the longest
    move it has been asked for all day."""
    writes = cia402.stop_writes(1, ENABLED)
    assert writes == [(cia402.CONTROLWORD, cia402.ENABLE_OPERATION | cia402.HALT)]


def test_removing_power_as_well_is_asked_for_rather_than_assumed():
    """On a vertical axis it is the load that decides, and whether a brake
    catches it is not something pycangui can know."""
    assert cia402.stop_writes(3, ENABLED, disable=True)[-1] == (
        cia402.CONTROLWORD,
        cia402.DISABLE_VOLTAGE,
    )


def running(view, monkeypatch, mode=3):
    """A pane that believes it has a drive turning."""
    drive = wired(view, monkeypatch, ENABLED)
    view.node.addItem("Node 5", 5)
    view._took(cia402.MODE_DISPLAY, mode)
    view._took(cia402.STATUSWORD, ENABLED)
    drive.written.clear()
    return drive


def test_putting_the_pane_away_stops_the_drive(app, window, view, monkeypatch):
    """A drive holds the last controlword and target it was given. A window
    that commanded motion and then went away has left a motor turning with
    nobody watching the screen that says so."""
    drive = running(view, monkeypatch)
    view.set_visible_to_user(False)

    assert drive.written == [
        (cia402.CONTROLWORD.index, cia402.ENABLE_OPERATION | cia402.HALT),
        (cia402.TARGET_VELOCITY.index, 0),
    ]


def test_closing_the_pane_for_good_stops_it_too(app, window, view, monkeypatch):
    drive = running(view, monkeypatch)
    window.panes.unregister("cia402:main")
    app.processEvents()
    assert drive.written, "the pane went, and took the demand with it"


def test_closing_the_window_stops_it(app, window, view, monkeypatch):
    """The one the pane facade cannot report: a pane is not removed when the
    tool closes, it goes with the window."""
    drive = running(view, monkeypatch)
    window.close()
    app.processEvents()
    assert drive.written


def test_a_stop_that_could_not_be_sent_is_said_loudly(app, window, view, monkeypatch):
    """Silence here would read as success, and what it would mean is a motor
    still turning."""
    running(view, monkeypatch)
    monkeypatch.setattr(view, "_quietly", lambda: None)
    before = window.log.toPlainText()
    view.stop_demand(background=False)
    assert window.log.toPlainText() != before


def test_the_pane_says_loudly_when_a_motor_is_live(app, view, monkeypatch):
    running(view, monkeypatch)
    view.poller.start(2.0)
    view._show_banner()
    assert view.banner.isVisibleTo(view)
    view.poller.stop()


def test_no_banner_when_nothing_is_being_driven(app, view):
    view._took(cia402.STATUSWORD, READY)
    assert not view.banner.isVisibleTo(view)


def test_losing_the_bus_while_it_is_running_is_reported(app, window, view, monkeypatch):
    """There is no write to make -- the bus is what has gone -- so the only
    honest response is to say so."""
    running(view, monkeypatch)
    before = window.log.toPlainText()
    window.bus.disconnected.emit()
    app.processEvents()
    assert window.log.toPlainText() != before


# --- what a heartbeat must not do --------------------------------------------------------
def test_a_heartbeat_does_not_wipe_the_values(app, window, view):
    """node_seen arrives with every heartbeat -- once a second on a quiet
    bus -- and rebuilding the list cleared the values that had just been
    read: they appeared and blanked, appeared and blanked."""
    view._took(cia402.STATUSWORD, ENABLED)
    view._took(cia402.POSITION_ACTUAL, 12345)
    shown = view.actuals[cia402.POSITION_ACTUAL.where].text()
    assert "12,345" in shown

    window.canopen.node_seen.emit(5, "operational")  # as a heartbeat does
    window.canopen.node_seen.emit(5, "operational")

    assert view.actuals[cia402.POSITION_ACTUAL.where].text() == shown
    assert view.state.text() == "Operation enabled", "and the state is still known"


def test_a_heartbeat_after_the_pane_has_gone_does_not_reach_for_it(app, window, view, monkeypatch):
    """The manager outlives the pane, so the connection has to go when the
    pane does. Connected through a lambda it did not: the next heartbeat
    called into a pane whose widgets Qt had already destroyed, and the tool
    reported a bug in itself once a second.

    Through the excepthook, because PySide sends an exception raised inside a
    slot there rather than back to whoever emitted the signal.
    """
    import sys

    from PySide6.QtCore import QEvent

    assert view is not None
    window._reload_plugins()  # what updating a plugin does: unload, load again
    app.processEvents()
    app.sendPostedEvents(None, QEvent.DeferredDelete)  # the old pane, destroyed

    blew_up: list = []
    monkeypatch.setattr(sys, "excepthook", lambda *what: blew_up.append(what))
    # A node the old pane had never listed, so anything still connected to
    # the manager gets as far as its widgets rather than stopping at "the
    # list has not changed".
    monkeypatch.setattr(window.canopen, "nodes", lambda: [5])
    window.canopen.node_seen.emit(5, "operational")
    app.processEvents()
    assert not blew_up, blew_up


# --- limits ------------------------------------------------------------------------------
def test_the_limits_are_there_to_be_read_and_written(app, view):
    """Not targets: a drive in any mode is held to these."""
    assert set(view.limits) == {obj.where for obj in cia402.LIMITS}
    assert cia402.MAX_TORQUE.where in view.limits
    assert cia402.MAX_PROFILE_VELOCITY.where in view.limits
    assert cia402.MAX_MOTOR_SPEED.where in view.limits


def test_the_speed_limits_are_two_different_objects_in_two_units(app):
    """0x607F caps the profile in the same units as the velocity objects;
    0x6080 is about the motor and is in rpm by the standard."""
    assert cia402.MAX_PROFILE_VELOCITY.measures == cia402.TARGET_VELOCITY.measures
    assert not cia402.MAX_MOTOR_SPEED.measures and cia402.MAX_MOTOR_SPEED.unit == "rpm"


# --- the demand, and why it faulted -------------------------------------------------------
def test_each_mode_polls_its_own_demand():
    """Beside the actual value, the demand says whether the drive took its target."""
    demands = {
        mode: {obj.index for obj in cia402.watched(mode)} & {0x6062, 0x6043, 0x606B, 0x6074}
        for mode in (1, 2, 3, 4, 6)
    }
    assert demands == {1: {0x6062}, 2: {0x6043}, 3: {0x606B}, 4: {0x6074}, 6: set()}, (
        "homing has none"
    )


def test_the_demand_row_follows_the_mode(app, view):
    _name, value, unit = view._demand_row
    view._took(cia402.MODE_DISPLAY, 3)
    view._took(cia402.VELOCITY_DEMAND, 1200)
    assert value.text() == "1,200" and "0x606B" in value.toolTip()

    view._took(cia402.MODE_DISPLAY, 2)
    assert value.text() == "--" and unit.text() == "rpm" and "0x6043" in value.toolTip()
    view._took(cia402.VL_VELOCITY_DEMAND, 900)
    assert value.text() == "900"

    view._took(cia402.MODE_DISPLAY, 6)
    assert value.text() == "--" and unit.text() == ""


def test_a_fault_reads_the_error_code_once_and_shows_it(app, view, monkeypatch):
    drive = wired(view, monkeypatch, FAULT)
    reads = []
    answer = drive.read

    def read(obj):
        reads.append(obj.index)
        return 0x2310 if obj.where == cia402.ERROR_CODE.where else answer(obj)

    drive.read = read
    view._took(cia402.STATUSWORD, FAULT)
    view._took(cia402.STATUSWORD, FAULT)  # the next poll round
    assert reads.count(cia402.ERROR_CODE.index) == 1
    assert not view.error_code.isHidden() and "0x2310" in view.error_code.text()

    view._took(cia402.STATUSWORD, SWITCH_ON_DISABLED)  # reset
    assert view.error_code.isHidden()
    view._took(cia402.STATUSWORD, FAULT)  # a new fault is asked about again
    assert reads.count(cia402.ERROR_CODE.index) == 2


def test_a_drive_that_is_not_faulted_is_not_asked_why(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    view._took(cia402.STATUSWORD, ENABLED)
    assert view.error_code.isHidden()
    assert drive.written == []


# --- the drive's own units -----------------------------------------------------------------
def test_the_si_unit_objects_are_read_as_units():
    assert cia402.si_unit(0x00B44700) == "rpm"
    assert cia402.si_unit(0x00B40300) == "rev/s"
    assert cia402.si_unit(0x00B50300) == "inc/s"
    assert cia402.si_unit(0x00B50000) == "inc"
    assert cia402.si_unit(0xFF410000) == "0.1 °"
    assert cia402.si_unit(0xFD010300) == "0.001 m/s"
    assert cia402.si_unit(0) is None, "says nothing, so nothing is claimed"
    assert "0x7E" in cia402.si_unit(0x007E0000), "a code not in the table is shown as itself"


def test_the_drives_own_units_go_on_everything_in_them(app, view, monkeypatch):
    """A drive set up in rpm was shown in counts per second: the units are
    the drive's, and 0x60A8 and 0x60A9 say which."""
    drive = wired(view, monkeypatch, ENABLED)
    drive.units = {
        cia402.SI_UNIT_VELOCITY.where: 0x00B44700,
        cia402.SI_UNIT_POSITION.where: 0x00B50000,
    }
    view._fit_to_drive()
    view._took(cia402.MODE_DISPLAY, 3)

    units = {obj.where: label.text() for obj, label, _w in view._unit_labels}
    assert units[cia402.MAX_PROFILE_VELOCITY.where] == "rpm"
    assert units[cia402.POSITION_ACTUAL.where] == "inc"
    assert units[cia402.MAX_MOTOR_SPEED.where] == "rpm"
    assert view._velocity_row[2].text() == "rpm"
    assert view.target_note.text().endswith("in rpm.")

    drive.units = {}
    view._forget()  # another drive, without them: the first one's are not kept
    assert view._velocity_row[2].text() == cia402.VELOCITY_UNITS


def test_a_drive_without_the_si_unit_objects_claims_no_unit(app, view, monkeypatch):
    wired(view, monkeypatch, ENABLED)
    view._fit_to_drive()
    view._took(cia402.MODE_DISPLAY, 3)
    assert view._velocity_row[2].text() == cia402.VELOCITY_UNITS


def test_the_speed_limits_are_worked_out_in_one_unit():
    rpm = cia402.rpm_per_velocity_unit
    encoder = {cia402.ENCODER_INCREMENTS.where: 4096, cia402.MOTOR_REVOLUTIONS.where: 1}
    factor = {cia402.VELOCITY_FACTOR_NUMERATOR.where: 10, cia402.VELOCITY_FACTOR_DIVISOR.where: 1}
    assert rpm(0x00B44700, {}) == 1.0, "rpm already"
    assert rpm(0xFFB44700, {}) == pytest.approx(0.1), "tenths of an rpm"
    assert rpm(0x00B40300, {}) == 60.0, "rev/s"
    assert rpm(0x00100300, {}) == pytest.approx(60 / (2 * 3.141592653589793)), "rad/s"
    assert rpm(0x00B50300, encoder) == pytest.approx(60 / 4096), "inc/s, by the encoder"
    assert rpm(0x00B50300, {**encoder, **factor}) == pytest.approx(60 / 4096), "inc/s already"
    assert rpm(None, encoder) == pytest.approx(60 / 4096), "no factor group: increments"
    assert rpm(None, {**encoder, **factor}) == pytest.approx(600 / 4096), "by the factor"
    assert rpm(0x00B50300, {}) is None, "increments with no encoder resolution"
    assert rpm(None, {cia402.ENCODER_INCREMENTS.where: 4096}) is None, "half of it"
    assert rpm(0x00010300, encoder) is None, "m/s is not a speed of the motor"


def speed_limits(view) -> tuple[str, str]:
    return tuple(view.limit_in_other[obj.where].text() for obj in plugin.SPEED_LIMITS)


def test_each_speed_limit_is_shown_in_the_others_unit(app, view, monkeypatch):
    """0x607F in counts per second and 0x6080 in rpm could not be compared."""
    drive = wired(view, monkeypatch, ENABLED)
    drive.units = {cia402.ENCODER_INCREMENTS.where: 4096, cia402.MOTOR_REVOLUTIONS.where: 1}
    view._fit_to_drive()
    view.limits[cia402.MAX_PROFILE_VELOCITY.where].setValue(204_800)
    view.limits[cia402.MAX_MOTOR_SPEED.where].setValue(3000)
    assert speed_limits(view) == ("= 3,000 rpm", f"= 204,800 {cia402.VELOCITY_UNITS}")

    drive.units = {}
    view._forget()  # another drive, which says nothing to convert with
    assert speed_limits(view) == ("", "")


def test_speed_limits_already_in_rpm_are_not_converted(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    drive.units = {
        cia402.SI_UNIT_VELOCITY.where: 0x00B44700,
        cia402.ENCODER_INCREMENTS.where: 4096,
        cia402.MOTOR_REVOLUTIONS.where: 1,
    }
    view._fit_to_drive()
    view.limits[cia402.MAX_PROFILE_VELOCITY.where].setValue(3000)
    assert speed_limits(view) == ("", "")


def test_the_stop_is_reachable_whichever_tab_is_showing(app, view):
    """The state and its commands sit above the tabs, never on one."""
    for button in (view.enable, view.disable, view.quick_stop, view.reset):
        assert not view.tabs.isAncestorOf(button)
    for index in range(view.tabs.count()):
        view.tabs.setCurrentIndex(index)
        assert all(button.isVisibleTo(view) for button in (view.disable, view.quick_stop)), (
            view.tabs.tabText(index)
        )


def test_the_limits_are_settings_and_the_target_is_run(app, view):
    run, limits, homing = (view.tabs.widget(i) for i in range(3))
    assert limits.isAncestorOf(view.limits[cia402.MAX_TORQUE.where])
    assert homing.isAncestorOf(view.settings_tab.fields[cia402.HOMING_METHOD.where].widget)
    assert run.isAncestorOf(view.target) and run.isAncestorOf(view.poll)
    assert view.tabs.count() == 3


def test_one_bar_of_buttons_for_both_settings_tabs(app, view):
    """Read all and Write changed are under the tabs, for the settings on
    both, and only while a settings tab is shown."""
    bar = view.settings_bar
    assert bar.isAncestorOf(view.settings_tab.write_btn)
    assert not any(view.tabs.widget(i).isAncestorOf(bar) for i in range(view.tabs.count()))
    view.tabs.setCurrentIndex(0)
    assert not bar.isVisibleTo(view)
    for index in (1, 2):
        view.tabs.setCurrentIndex(index)
        assert bar.isVisibleTo(view)


def test_the_tabs_take_the_height_of_the_pane(app, view):
    layout = view.layout()
    assert layout.stretch(layout.indexOf(view.tabs)) > 0
    assert all(layout.itemAt(i).spacerItem() is None for i in range(layout.count()))


def test_a_settings_tab_with_unwritten_changes_says_so(app, view, monkeypatch):
    settings_drive(view, monkeypatch, {})
    view.settings_tab.read_all()
    titles = [view.tabs.tabText(i) for i in range(3)]
    field(view, cia402.HOME_OFFSET).widget.setValue(-250)
    assert view.tabs.tabText(2) != titles[2], "Homing and stopping"
    assert view.tabs.tabText(1) == titles[1], "nothing changed on Limits and profile"
    field(view, cia402.HOME_OFFSET).take(-250)  # as after writing it
    view.settings_tab._show_buttons()
    assert view.tabs.tabText(2) == titles[2]


#: SDO aborts: the object is not there, and "cannot be transferred" -- there,
#: but refused just now.
ABSENT, REFUSED = 0x06020000, 0x08000020


def settings_drive(view, monkeypatch, answers: dict, refuses=(), code=REFUSED, refuses_writes=()):
    """A drive answering ``answers`` by (index, sub), and refusing ``refuses``
    with the SDO abort ``code``; writes to ``refuses_writes`` too."""
    drive = wired(view, monkeypatch, ENABLED)
    read = drive.read
    write = drive.write

    def answer(obj):
        if obj.where in refuses:
            raise RuntimeError(f"SDO abort 0x{code:08X}")
        return answers[obj.where] if obj.where in answers else read(obj)

    def written(obj, value):
        if obj.where in refuses_writes:
            raise RuntimeError(f"SDO abort 0x{code:08X}")
        return write(obj, value)

    drive.read = answer
    drive.write = written

    def background(job, done):
        """As the worker does: a failure handed to ``done``, not raised."""
        try:
            result = job()
        except RuntimeError as exc:
            done(None, exc)
        else:
            done(result, None)

    monkeypatch.setattr(view, "_background", background)
    return drive


def field(view, obj):
    return view.settings_tab.fields[obj.where]


def test_the_settings_are_read_when_the_tab_is_first_shown(app, view, monkeypatch):
    settings_drive(view, monkeypatch, {cia402.PROFILE_ACCELERATION.where: 5000})
    view.tabs.setCurrentIndex(1)
    assert field(view, cia402.PROFILE_ACCELERATION).value() == 5000
    assert not view.settings_tab.changed(), "read, so nothing to write"
    assert not view.settings_tab.write_btn.isEnabled()

    field(view, cia402.PROFILE_ACCELERATION).widget.setValue(1)
    view.tabs.setCurrentIndex(0)
    view.tabs.setCurrentIndex(1)
    assert field(view, cia402.PROFILE_ACCELERATION).value() == 1, "read once, not on every visit"


def test_only_what_was_changed_is_written_and_only_when_agreed(app, window, view, monkeypatch):
    drive = settings_drive(view, monkeypatch, {cia402.HOMING_METHOD.where: 17})
    view.settings_tab.read_all()
    field(view, cia402.HOME_OFFSET).widget.setValue(-250)
    assert [f.obj.where for f in view.settings_tab.changed()] == [cia402.HOME_OFFSET.where]
    assert view.settings_tab.write_btn.isEnabled()

    agreed = []
    monkeypatch.setattr(window.confirm, "ask", lambda *_a: agreed.append(1) or False)
    view.settings_tab.write_changed()
    assert drive.written == [], "not agreed"

    monkeypatch.setattr(window.confirm, "ask", lambda *_a: True)
    view.settings_tab.write_changed()
    assert drive.written == [(cia402.HOME_OFFSET.index, -250)]
    assert not view.settings_tab.changed(), "written, so no longer a change"


def test_a_setting_the_drive_refuses_is_said_once_and_the_rest_are_read(
    app, window, view, monkeypatch
):
    settings_drive(
        view,
        monkeypatch,
        {cia402.QUICK_STOP_DECELERATION.where: 9000},
        refuses={cia402.HOME_OFFSET.where, cia402.POSITION_WINDOW.where},
    )
    warned = []
    monkeypatch.setattr(view.app, "warn", warned.append)
    view.settings_tab.read_all()
    assert field(view, cia402.QUICK_STOP_DECELERATION).value() == 9000
    assert len(warned) == 1


def test_settings_read_by_hand_that_fail_are_listed_in_one_dialog(
    app, window, view, monkeypatch, popups
):
    settings_drive(
        view, monkeypatch, {}, refuses={cia402.HOME_OFFSET.where, cia402.POSITION_WINDOW.where}
    )
    view.settings_tab.read_all(quietly=False)
    assert len(popups) == 1


def test_settings_that_fail_to_write_are_listed_in_one_dialog_after_them_all(
    app, window, view, monkeypatch, popups
):
    drive = settings_drive(
        view,
        monkeypatch,
        {},
        refuses_writes={cia402.HOME_OFFSET.where, cia402.QUICK_STOP_DECELERATION.where},
    )
    view.settings_tab.read_all()
    for obj in (cia402.HOME_OFFSET, cia402.QUICK_STOP_DECELERATION, cia402.PROFILE_ACCELERATION):
        field(view, obj).widget.setValue(field(view, obj).value() + 1)
    monkeypatch.setattr(window.confirm, "ask", lambda *_a: True)
    view.settings_tab.write_changed()
    assert [index for index, _v in drive.written] == [cia402.PROFILE_ACCELERATION.index]
    assert len(popups) == 1, "one dialog, after every write"


def test_an_object_the_drive_says_it_has_not_got_is_greyed(app, window, view, monkeypatch):
    """Without an EDS, what a drive has is what it says when asked: an abort
    of "object does not exist" greys the setting, rather than failing."""
    settings_drive(view, monkeypatch, {}, refuses={cia402.HOME_OFFSET.where}, code=ABSENT)
    warned = []
    monkeypatch.setattr(view.app, "warn", warned.append)
    view.settings_tab.read_all(quietly=False)
    assert not field(view, cia402.HOME_OFFSET).widget.isEnabled()
    assert field(view, cia402.HOMING_METHOD).widget.isEnabled()
    assert warned == [], "not a failure"

    view._forget()  # another drive: asked afresh
    assert field(view, cia402.HOME_OFFSET).widget.isEnabled()


def test_a_value_the_drive_has_not_got_is_greyed_on_the_run_tab(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    read = drive.read

    def answer(obj):
        if obj.where == cia402.TORQUE_ACTUAL.where:
            raise RuntimeError("SDO abort 0x06020000")
        return read(obj)

    drive.read = answer

    def background(job, done):
        try:
            result = job()
        except RuntimeError as exc:
            done(None, exc)
        else:
            done(result, None)

    monkeypatch.setattr(view, "_background", background)
    view._probe()
    assert not view._has(cia402.TORQUE_ACTUAL)
    assert view._has(cia402.POSITION_ACTUAL)


def test_the_abort_code_is_found_however_the_device_says_it(app):
    class CanopenError(Exception):
        code = 0x06020000

    class EthercatError(Exception):
        abort = 0x06090011

    assert plugin.abort_code(CanopenError("aborted")) == 0x06020000
    assert plugin.abort_code(EthercatError("aborted")) == 0x06090011
    assert plugin.abort_code(RuntimeError("SDO abort 0x08000020")) == 0x08000020
    assert plugin.abort_code(RuntimeError("timed out")) is None


def test_a_code_not_in_the_standard_is_shown_as_the_drive_has_it(app, view, monkeypatch):
    settings_drive(
        view,
        monkeypatch,
        {cia402.QUICK_STOP_OPTION.where: -3, cia402.HOMING_METHOD.where: 99},
    )
    view.settings_tab.read_all()
    assert field(view, cia402.QUICK_STOP_OPTION).value() == -3
    assert field(view, cia402.HOMING_METHOD).value() == 99
    assert not view.settings_tab.changed(), "shown, not changed"


def test_polarity_keeps_the_bits_it_does_not_show(app, window, view, monkeypatch):
    drive = settings_drive(view, monkeypatch, {cia402.POLARITY.where: 0x81})
    view.settings_tab.read_all()
    polarity = field(view, cia402.POLARITY)
    assert polarity.ticks[7].isChecked() and not polarity.ticks[6].isChecked()
    polarity.ticks[6].setChecked(True)
    monkeypatch.setattr(window.confirm, "ask", lambda *_a: True)
    view.settings_tab.write_changed()
    assert drive.written == [(cia402.POLARITY.index, 0xC1)]


def test_another_drive_forgets_the_settings(app, view, monkeypatch):
    settings_drive(view, monkeypatch, {cia402.PROFILE_DECELERATION.where: 700})
    view.settings_tab.read_all()
    field(view, cia402.PROFILE_DECELERATION).widget.setValue(3)
    view._forget()
    assert field(view, cia402.PROFILE_DECELERATION).value() == 0
    assert not view.settings_tab.changed() and not view.settings_tab.read_once


def test_a_setting_the_eds_does_not_have_is_greyed_and_not_read(app, view, monkeypatch):
    drive = settings_drive(view, monkeypatch, {})
    holds(view, monkeypatch, {obj.index for obj in plugin_settings.OBJECTS} - {0x6098})
    asked = []
    read = drive.read
    drive.read = lambda obj: asked.append(obj.where) or read(obj)
    view._fit_to_drive()
    asked.clear()
    view.settings_tab.read_all()
    assert not field(view, cia402.HOMING_METHOD).widget.isEnabled()
    assert cia402.HOMING_METHOD.where not in asked


# --- homing, profile position's options, and the inputs ------------------------------------
def test_go_sends_profile_positions_options_with_the_edge():
    relative = cia402.steps_to_apply_target(1, ENABLED, cia402.RELATIVE)
    assert words(relative) == [0x4F, 0x5F, 0x4F]
    both = cia402.steps_to_apply_target(1, ENABLED, cia402.RELATIVE | cia402.CHANGE_IMMEDIATELY)
    assert words(both) == [0x6F, 0x7F, 0x6F]
    assert words(cia402.steps_to_apply_target(1, ENABLED, cia402.HALT)) == [0x0F, 0x1F, 0x0F], (
        "only the two options"
    )


def test_homing_starts_on_the_edge_and_leaves_bit_4_set():
    """Clearing bit 4 in homing mode stops homing, so Start homing does not."""
    assert words(cia402.steps_to_home(6, ENABLED)) == [0x0F, 0x1F]
    with pytest.raises(ValueError):
        cia402.steps_to_home(6, SWITCHED_ON)  # would enable the drive without asking
    with pytest.raises(ValueError):
        cia402.steps_to_home(1, ENABLED)


def test_homing_status_is_read_from_bits_13_12_and_10():
    said = {
        bits: cia402.homing_status(ENABLED | (bits[0] << 13) | (bits[1] << 12) | (bits[2] << 10))
        for bits in cia402.HOMING_STATUS
    }
    assert said == {
        bits: cia402.HOMING_STATUS[tuple(bool(b) for b in bits)] for bits in cia402.HOMING_STATUS
    }
    assert len(set(said.values())) == 6, "each a different answer"
    assert cia402.homing_status(ENABLED | (3 << 12)) not in said.values(), "not in the table"


def test_bits_12_and_13_are_named_by_the_mode():
    word = ENABLED | (1 << 12)
    assert len(cia402.flags_of(word, 1)) == len(cia402.flags_of(word)) + 1
    assert cia402.flags_of(word, 4) == cia402.flags_of(word), "profile torque defines neither"


def test_the_inputs_are_named_by_the_standard_and_the_makers_by_number():
    names = dict(cia402.INPUT_BITS)
    assert cia402.inputs_of(0b0101) == [names[0], names[2]]
    assert cia402.inputs_of(0) == []
    assert len(cia402.inputs_of((1 << 16) | (1 << 20))) == 1, "the maker's on one line"


def test_start_homing_from_the_pane(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    drive.mode = 6
    view._took(cia402.MODE_DISPLAY, 6)
    view._took(cia402.STATUSWORD, ENABLED)
    assert view.apply_target.isEnabled()
    assert view.go_options.isHidden(), "profile position's options are not homing's"
    view.apply_target.click()
    assert controlwords(drive) == [0x0F, 0x1F]


def test_go_from_the_pane_with_relative_ticked(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    drive.mode = 1
    view._took(cia402.MODE_DISPLAY, 1)
    view._took(cia402.STATUSWORD, ENABLED)
    assert not view.go_options.isHidden()
    view.relative.setChecked(True)
    view.apply_target.click()
    assert controlwords(drive) == [0x4F, 0x5F, 0x4F]


def test_the_inputs_are_polled_and_shown(app, view):
    assert cia402.DIGITAL_INPUTS.where in {obj.where for obj in cia402.watched(3)}
    view._took(cia402.DIGITAL_INPUTS, 0b0100)
    assert view.inputs.text() == ", ".join(cia402.inputs_of(0b0100))
    view._forget()
    assert view.inputs.text() == "--"


# --- torque and current in N m and A, Signals and Plot, cyclic modes -------------------------
def test_per_mille_of_rated_in_whole_units():
    assert cia402.of_rated(500, 2400) == pytest.approx(1.2), "half of 2.4 N m"
    assert cia402.of_rated(-250, 8000) == pytest.approx(-2.0)
    assert cia402.of_rated(500, None) is None and cia402.of_rated(500, 0) is None


def test_torque_and_current_are_shown_in_n_m_and_a_once_the_ratings_are_read(
    app, view, monkeypatch
):
    drive = wired(view, monkeypatch, ENABLED)
    drive.units = {cia402.MOTOR_RATED_TORQUE.where: 2400, cia402.MOTOR_RATED_CURRENT.where: 8000}
    torque = view.in_real_units[cia402.TORQUE_ACTUAL.where]
    current = view.in_real_units[cia402.CURRENT_ACTUAL.where]
    view._took(cia402.TORQUE_ACTUAL, 500)
    assert torque.text() == "", "not until the rating is known"
    view._fit_to_drive()
    view._took(cia402.TORQUE_ACTUAL, 500)
    view._took(cia402.CURRENT_ACTUAL, 250)
    assert torque.text() == f"= {plugin.amount(1.2)} N m"
    assert current.text() == f"= {plugin.amount(2.0)} A"
    view._forget()
    assert torque.text() == current.text() == ""


def test_polled_values_go_to_signals_and_plot(app, window, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    drive.units = {cia402.MOTOR_RATED_TORQUE.where: 2400}
    view._fit_to_drive()
    sent = []
    monkeypatch.setattr(view.app, "signal", lambda *args: sent.append(args))
    view._took(cia402.TORQUE_ACTUAL, 500)
    assert sent == [], "a value read once is not a series"

    monkeypatch.setattr(type(view.poller), "running", property(lambda _self: True))
    view._took(cia402.TORQUE_ACTUAL, 500)
    view._took(cia402.MODE_DISPLAY, 3)
    view._took(cia402.VELOCITY_DEMAND, 1200)
    values = [(name, value) for _group, name, value, _unit in sent]
    assert values == [
        (cia402.TORQUE_ACTUAL.name, 500),
        (f"{cia402.TORQUE_ACTUAL.name} (N m)", pytest.approx(1.2)),
        (cia402.VELOCITY_DEMAND.name, 1200),
    ]
    assert {group for group, *_rest in sent} == {view._label()}


def test_cyclic_velocity_and_torque_take_a_target_the_device_sends_every_cycle():
    for mode in (9, 10):
        assert not cia402.can_set_target(mode)[0], "sent once, it would be stale"
        assert cia402.can_set_target(mode, cycled=True)[0]
    assert not cia402.can_set_target(8, cycled=True)[0], "a position once is a jump"
    assert cia402.can_set_target(3, cycled=True)[0], "the other modes as before"


class CyclingDevice:
    """Enough of a device for the pane to ask whether it cycles a target."""

    def __init__(self, cycled):
        self.cycled = set(cycled)

    def cycles(self, index, sub=0):
        return (index, sub) in self.cycled

    label = "Slave 1"

    def has(self, _index, _sub=0):
        return None  # nothing to go by, so everything is offered

    def receives(self):
        return []


def test_the_pane_offers_a_cyclic_target_only_where_the_device_cycles_it(app, view, monkeypatch):
    drive = wired(view, monkeypatch, ENABLED)
    device = CyclingDevice({cia402.TARGET_VELOCITY.where})
    monkeypatch.setattr(view, "_device", lambda: device)
    view._took(cia402.MODE_DISPLAY, 9)
    assert view.set_target.isEnabled()
    view.target.setValue(300)
    view._write_target()
    assert (cia402.TARGET_VELOCITY.index, 300) in drive.written

    view._took(cia402.MODE_DISPLAY, 10)
    assert not view.set_target.isEnabled(), "torque's target is not cycled here"
    drive.written.clear()
    view._write_target()
    assert drive.written == []


# --- only what this drive has ------------------------------------------------------------
def test_modes_are_restricted_to_the_ones_the_drive_reports(app, view):
    view._show_modes(cia402.modes_in(0b000111))  # profile position, velocity, profile velocity

    offered = {view.mode_box.itemData(i) for i in range(view.mode_box.count())}
    assert offered == {0, 1, 2, 3}, "and No mode, which 0x6502 does not list"

    view._show_modes(None)
    assert len(offered) < view.mode_box.count(), "unknown means offer them all"


def test_the_supported_modes_bits_are_read_the_way_the_standard_numbers_them(app):
    """Bit 0 is mode 1, so the numbering is off by one -- worth a table
    rather than working it out in the head each time."""
    assert cia402.modes_in(1 << 0) == {1}
    assert cia402.modes_in(1 << 5) == {6}, "homing is bit 5"
    assert cia402.modes_in(0) == set()


def test_an_object_the_eds_does_not_have_is_switched_off(app, view, monkeypatch):
    """An EDS is what says which objects exist; a control for one that does
    not would fail with an abort code nobody reads."""
    holds(view, monkeypatch, {0x6040: object(), 0x6041: object()})

    view._fit_to_drive()

    assert not view.limits[cia402.MAX_TORQUE.where].isEnabled()
    assert "EDS" in view.limits[cia402.MAX_TORQUE.where].toolTip()


def holds(view, monkeypatch, objects):
    """The chosen drive's dictionary holds these indexes; None: it has no EDS."""
    monkeypatch.setattr(view, "_has", lambda obj: True if objects is None else obj.index in objects)


def test_without_an_eds_everything_is_offered(app, view, monkeypatch):
    """Most drives have these, and greying a control because pycangui was
    never given a file would be worse than an SDO coming back refused."""
    holds(view, monkeypatch, None)

    view._fit_to_drive()

    assert view.limits[cia402.MAX_TORQUE.where].isEnabled()


# --- which object is behind each control ---------------------------------------------------
def test_every_value_says_which_object_it_is(app, view):
    """The first thing anybody comparing this screen with a drive manual
    needs, and the spin boxes are not obviously 0x6072 rather than 0x6080."""
    for obj in cia402.LIMITS:
        assert f"0x{obj.index:04X}" in view.limits[obj.where].toolTip()
    for obj in (cia402.POSITION_ACTUAL, cia402.VELOCITY_ACTUAL, cia402.TORQUE_ACTUAL):
        assert f"0x{obj.index:04X}" in view.actuals[obj.where].toolTip()
    for obj in cia402.WATCHED:
        assert f"0x{obj.index:04X}" in view.poll.toolTip(), "Poll says what it is reading"


def test_the_object_is_still_named_once_an_eds_has_been_looked_at(app, view, monkeypatch):
    """Fitting the pane to a drive replaced the tooltip rather than adding
    to it, so having an EDS was the one case where the pane stopped saying
    what it was writing to."""
    holds(view, monkeypatch, {obj.index: object() for obj in cia402.LIMITS})

    view._fit_to_drive()

    tip = view.limits[cia402.MAX_TORQUE.where].toolTip()
    assert f"0x{cia402.MAX_TORQUE.index:04X}" in tip
    assert view.limits[cia402.MAX_TORQUE.where].isEnabled()


def test_an_eds_loaded_after_the_pane_is_open_still_decides_what_is_offered(
    app, window, view, monkeypatch
):
    """Otherwise nothing changed until the drive was picked again, and the
    controls stayed live for objects the file says are not there."""
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))
    holds(view, monkeypatch, {0x6040: object(), 0x6041: object()})
    assert view.limits[cia402.MAX_TORQUE.where].isEnabled(), "nothing has said otherwise yet"

    window.canopen.eds_loaded.emit(5, "drive.eds", "A drive")

    assert not view.limits[cia402.MAX_TORQUE.where].isEnabled()


def test_an_object_the_eds_does_not_have_is_not_polled_for(app, view, monkeypatch):
    """Asking anyway is an abort code many times a second, and the line on
    screen already says the file has no such object."""
    holds(view, monkeypatch, {0x6041: object()})
    asked: list = []
    monkeypatch.setattr(view, "_background", lambda job, done: asked.append(job))
    monkeypatch.setattr(view, "_quietly", lambda: object())

    view._read_one(*cia402.POSITION_ACTUAL.where)
    assert not asked

    view._read_one(*cia402.STATUSWORD.where)
    assert asked, "0x6041 is in this EDS, so it is read"


# --- the bits the profile leaves to the maker ----------------------------------------------
def test_which_bits_belong_to_the_maker_in_each_word():
    """Statusword bits 12 and 13 are defined per mode by the standard, so
    calling them manufacturer bits would mislead somebody reading a manual."""
    assert cia402.MANUFACTURER_STATUS_BITS == (8, 14, 15)
    assert cia402.MANUFACTURER_CONTROL_BITS == (11, 12, 13, 14, 15)
    assert cia402.bits_set(1 << 15 | 1 << 8) == [8, 15]
    assert cia402.bits_set(ENABLED) == []
    assert cia402.mask_of([11, 15]) == 0x8800
    assert cia402.mask_of([]) == 0


def test_a_ticked_bit_goes_out_with_every_controlword(app, view, monkeypatch):
    """Some drives will not act on anything without one of these set, so a
    bit that only reached the first write would look like an intermittent
    drive rather than a missing bit."""
    drive = wired(view, monkeypatch, FAULT)
    view.maker_control[15].setChecked(True)

    view._command(lambda: cia402.steps_to_enable(view.statusword))

    assert [value for _index, value in drive.written] == [
        0x8000,
        0x8080,
        0x8006,
        0x8007,
        0x800F,
    ]


def test_the_closing_halt_carries_them_too(app, window, view, monkeypatch):
    """The one write that stops the machine is the last place to drop a bit
    the drive may need before it will act on anything."""
    drive = running(view, monkeypatch)
    view.maker_control[11].setChecked(True)

    view.set_visible_to_user(False)

    assert (
        cia402.CONTROLWORD.index,
        cia402.ENABLE_OPERATION | cia402.HALT | 0x0800,
    ) in drive.written
    assert (cia402.TARGET_VELOCITY.index, 0) in drive.written, "and the target is not touched"


def test_the_maker_bits_in_the_statusword_are_shown(app, view):
    view._took(cia402.STATUSWORD, ENABLED | (1 << 14))
    assert view.maker_status.text() == "statusword bit 14"

    view._took(cia402.STATUSWORD, ENABLED)
    assert view.maker_status.text() == MAKER_NONE_SET
    assert "0x0237" in view.raw.text(), "the statusword itself is beside it, in hex"


def test_a_bit_number_is_never_shown_as_though_it_were_the_statusword():
    """ "statusword: 14" promised the statusword and gave a bit number. The
    two are different things, and the statusword itself is on the line
    above in hex."""
    assert maker_bits([14]) == "statusword bit 14"
    assert maker_bits([8, 15]) == "statusword bits 8, 15"
    assert maker_bits([]) == MAKER_NONE_SET
    assert ":" not in maker_bits([14]), "a colon there promises a value"


# --- a drive that will not answer ---------------------------------------------------
class RefusingDrive(FakeDrive):
    """Aborts every read, the way a drive in the wrong state does."""

    def read(self, obj):
        raise RuntimeError("abort 0x06010000, Unsupported access to an object")


def catching(view, monkeypatch, drive):
    """The pane against a drive, with the worker's try/except but no thread."""
    monkeypatch.setattr(view, "_drive", lambda: drive)
    monkeypatch.setattr(view, "_quietly", lambda: drive)

    def run(job, done):
        try:
            value, error = job(), None
        except Exception as exc:  # what the real worker hands back as `error`
            value, error = None, exc
        done(value, error)

    monkeypatch.setattr(view, "_background", run)
    return drive


def refusing(view, monkeypatch):
    return catching(view, monkeypatch, RefusingDrive(0))


def test_an_sdo_that_aborts_while_polling_is_said_once(app, window, view, monkeypatch):
    """It used to be dropped in silence: the value stopped changing, which
    reads as a drive holding steady rather than as one not answering."""
    refusing(view, monkeypatch)
    view.node.addItem("Node 5", 5)

    view._read_one(*cia402.POSITION_ACTUAL.where)
    said = window.log.toPlainText()
    assert f"{cia402.POSITION_ACTUAL.name} (0x6064 sub 0)" in said
    assert "abort 0x06010000" in said

    before = window.log.toPlainText()
    for _ in range(5):
        view._read_one(*cia402.POSITION_ACTUAL.where)
    assert window.log.toPlainText() == before, "ten a second is one fact told over and over"


def test_it_is_said_again_after_the_object_answers(app, window, view, monkeypatch):
    refusing(view, monkeypatch)
    view.node.addItem("Node 5", 5)
    view._read_one(*cia402.POSITION_ACTUAL.where)

    catching(view, monkeypatch, FakeDrive(READY))  # it starts answering again
    view._read_one(*cia402.POSITION_ACTUAL.where)

    refusing(view, monkeypatch)
    before = window.log.toPlainText()
    view._read_one(*cia402.POSITION_ACTUAL.where)
    assert window.log.toPlainText() != before, "a new failure, so worth saying again"


def test_another_drive_does_not_inherit_the_silence(app, window, view, monkeypatch):
    refusing(view, monkeypatch)
    view.node.addItem("Node 5", 5)
    view._read_one(*cia402.POSITION_ACTUAL.where)

    view._forget()  # a different drive chosen

    before = window.log.toPlainText()
    view._read_one(*cia402.POSITION_ACTUAL.where)
    assert window.log.toPlainText() != before


# --- setting the mode -----------------------------------------------------------------
def test_setting_the_mode_reads_back_what_the_drive_took(app, view, monkeypatch):
    """The mode on screen comes from 0x6061, which only polling read -- so
    with polling off, setting the mode changed nothing visible."""
    drive = catching(view, monkeypatch, FakeDrive(READY))
    drive.mode = 3  # what it reports for 0x6061 once the write lands
    view.node.addItem("Node 5", 5)
    view.mode_box.setCurrentIndex(view.mode_box.findData(3))
    assert view.mode_box.currentData() == 3

    view._set_mode()

    assert (cia402.MODE.index, 3) in drive.written, "asked for"
    assert view.mode == 3, "and read back, rather than assumed"
    assert "Profile velocity" in view.mode_now.text()


def test_a_refused_mode_is_not_shown_as_taken(app, view, monkeypatch):
    """A drive is free to refuse a mode, and the mode display is the only
    thing that knows."""
    drive = catching(view, monkeypatch, FakeDrive(READY))
    drive.mode = 0  # it stayed in No mode
    view.node.addItem("Node 5", 5)
    view.mode_box.setCurrentIndex(view.mode_box.findData(4))
    assert view.mode_box.currentData() == 4

    view._set_mode()

    assert view.mode == 0, "what the drive says, not what was asked"


def test_its_values_are_in_pycangui_s_fixed_pitch_font(view):
    """Not one it names itself, at a size of its own: that one did not grow
    with the text. Asked of the app, so the plugin imports nothing for it."""
    from pycangui.ui import fonts

    value = next(iter(view.actuals.values()))
    assert value.font().family() == fonts.mono().family()
    assert value.font().pointSizeF() == fonts.mono().pointSizeF()


def test_a_pause_or_stop_all_puts_the_drive_in_its_safe_state(app, window, view, monkeypatch):
    """The global stop reaches the plugin: a running drive is halted and its
    polling unticked, as when its pane is closed."""

    halted = []
    monkeypatch.setattr(
        view, "stop_demand", lambda background=True, why=plugin.CLOSING: halted.append(why)
    )
    view.node.addItem("Node 5", 5)
    window.panes.show("cia402:main")
    app.processEvents()
    view.poll.setChecked(True)

    window.ctx.pause.hold("UDS transfer")
    assert view.poller.paused and view.poll.isChecked()
    assert halted == [plugin.PAUSING], "nothing watches it while paused: put in its safe state"
    window.ctx.pause.release("UDS transfer")
    assert not view.poller.paused and halted == [plugin.PAUSING], "and not set moving again"

    window.ctx.pause.stop_all()
    assert halted[-1] == plugin.STOPPING_ALL and not view.poll.isChecked()


# --- velocity mode (2) ---------------------------------------------------------------------
def test_only_velocity_mode_holds_the_ramp_bits():
    """Bits 4 to 6 are profile position's new set-point and more in other modes."""
    assert {mode: cia402.operation_bits(mode) for mode in (1, 2, 3, 4)} == {
        1: 0,
        2: cia402.VL_RAMP,
        3: 0,
        4: 0,
    }


def test_enabled_in_velocity_mode_every_controlword_has_the_ramp_on(app, view, monkeypatch):
    """With bits 4 to 6 clear, the ramp holds a velocity mode drive at zero
    whatever its target: enabled, and still not moving."""
    drive = wired(view, monkeypatch, SWITCH_ON_DISABLED)
    view._took(cia402.MODE_DISPLAY, 2)
    view._command(lambda: cia402.steps_to_enable(view.statusword))
    assert [value for _index, value in drive.written] == [0x76, 0x77, 0x7F]


def test_a_velocity_target_goes_to_0x6042_and_turns_the_ramp_on(app, view, monkeypatch):
    """A drive enabled before the mode was chosen has the ramp off: setting
    the target also writes the enable controlword with it on."""
    drive = wired(view, monkeypatch, ENABLED)
    view._took(cia402.MODE_DISPLAY, 2)
    view._took(cia402.STATUSWORD, ENABLED)
    view.target.setValue(1500)
    view._write_target()
    assert drive.written == [
        (cia402.VL_TARGET_VELOCITY.index, 1500),
        (cia402.CONTROLWORD.index, cia402.ENABLE_OPERATION | cia402.VL_RAMP),
    ]


def test_a_velocity_target_too_big_for_sixteen_bits_is_refused(
    app, window, view, monkeypatch, popups
):
    drive = wired(view, monkeypatch, ENABLED)
    view._took(cia402.MODE_DISPLAY, 2)
    view.target.setValue(40000)
    view._write_target()
    assert drive.written == []
    assert len(popups) == 1


def test_a_profile_velocity_target_takes_the_halt_off(app, view, monkeypatch):
    """The pane halts the drive whenever it is hidden or paused, and a target
    written after that left 0x606B at zero: the enable controlword follows it."""
    drive = wired(view, monkeypatch, ENABLED)
    view._took(cia402.MODE_DISPLAY, 3)
    view._took(cia402.STATUSWORD, ENABLED)
    view.target.setValue(1500)
    view._write_target()
    assert drive.written == [
        (cia402.TARGET_VELOCITY.index, 1500),
        (cia402.CONTROLWORD.index, cia402.ENABLE_OPERATION),
    ]


def held_back(view, monkeypatch, mode=3):
    """A pane turning a drive, with the worker's jobs queued rather than run,
    so a stop can come between the steps of a command. ``step()`` runs the
    next job and hands its answer back, as the worker would."""
    drive = wired(view, monkeypatch, ENABLED)
    view._took(cia402.MODE_DISPLAY, mode)
    view._took(cia402.STATUSWORD, ENABLED)
    queue = []
    monkeypatch.setattr(view, "_background", lambda job, done: queue.append((job, done)))

    def step(answer_after=None):
        job, done = queue.pop(0)
        result = job()
        if answer_after is not None:
            answer_after()
        done(result, None)

    return drive, queue, step


def controlwords(drive) -> list[int]:
    return [value for index, value in drive.written if index == cia402.CONTROLWORD.index]


def test_a_stop_while_a_target_is_set_is_not_undone_by_its_halt_release(app, view, monkeypatch):
    """Set target writes the target, then the controlword that takes the halt
    off. A stop between the two used to be followed by that release, leaving
    the drive enabled with the halt off after the pane said it had stopped it."""
    drive, queue, step = held_back(view, monkeypatch)
    view.target.setValue(1500)
    view._write_target()
    step()  # the target taken: the release is queued next
    assert queue
    view.stop_demand(background=False)
    while queue:
        step()
    assert controlwords(drive)[-1] & cia402.HALT
    assert drive.written[-1] == (cia402.TARGET_VELOCITY.index, 0)


def test_a_stop_before_the_target_was_answered_sends_no_release(app, view, monkeypatch):
    """The same, with the stop made while the target's write was on its way:
    its answer comes after the stop, and nothing follows it."""
    drive, queue, step = held_back(view, monkeypatch)
    view.target.setValue(1500)
    view._write_target()
    step(answer_after=lambda: view.stop_demand(background=False))
    assert not queue
    assert controlwords(drive)[-1] & cia402.HALT


def test_a_write_queued_before_a_stop_is_not_sent_after_it(app, view, monkeypatch):
    drive, queue, step = held_back(view, monkeypatch)
    view.target.setValue(1500)
    view._write_target()
    view.stop_demand(background=False)
    stopped = list(drive.written)
    while queue:
        step()
    assert drive.written == stopped, "the target went after the stop had zeroed it"


def test_an_enable_planned_before_a_stop_is_not_carried_out(app, view, monkeypatch):
    """Enable reads the statusword, then writes the steps: a stop in between
    must not be followed by the drive being switched on again."""
    drive, queue, step = held_back(view, monkeypatch)
    drive.statusword = SWITCH_ON_DISABLED
    view._command(lambda: cia402.steps_to_enable(view.statusword))
    step(answer_after=lambda: view.stop_demand(background=False))
    while queue:
        step()
    assert all(word & cia402.HALT for word in controlwords(drive)), drive.written


def test_a_stop_made_while_a_write_is_going_comes_after_it(app, view, monkeypatch):
    """The halt release already on its way on the worker when the window
    closes: the stop waits for it rather than going first and being undone."""
    drive, queue, step = held_back(view, monkeypatch)
    view.target.setValue(1500)
    view._write_target()
    step()  # the target taken: the release is queued next
    release, _done = queue.pop(0)
    writing, go = threading.Event(), threading.Event()
    write = drive.write

    def slow(obj, value):
        if obj.index == cia402.CONTROLWORD.index and not value & cia402.HALT:
            writing.set()
            go.wait(5)
        write(obj, value)

    monkeypatch.setattr(drive, "write", slow)
    worker = threading.Thread(target=release)
    worker.start()
    assert writing.wait(5)
    threading.Timer(0.2, go.set).start()  # the release lands while the stop is waiting
    view.stop_demand(background=False)
    worker.join(5)
    assert controlwords(drive)[-1] & cia402.HALT, drive.written
    assert drive.written[-1] == (cia402.TARGET_VELOCITY.index, 0)


def test_a_command_after_a_stop_goes_through(app, view, monkeypatch):
    """A stop cancels what was under way, not what is asked for after it."""
    drive, queue, step = held_back(view, monkeypatch)
    view.stop_demand(background=False)
    view._took(cia402.STATUSWORD, ENABLED)
    drive.written.clear()
    view.target.setValue(1500)
    view._write_target()
    while queue:
        step()
    assert drive.written == [
        (cia402.TARGET_VELOCITY.index, 1500),
        (cia402.CONTROLWORD.index, cia402.ENABLE_OPERATION),
    ]


def test_a_target_enables_nothing_and_profile_position_waits_for_go():
    assert cia402.word_after_target(3, SWITCH_ON_DISABLED) is None, "enabling is asked first"
    assert cia402.word_after_target(1, ENABLED) is None, "Go writes its own"
    assert cia402.word_after_target(4, ENABLED) == cia402.ENABLE_OPERATION
    assert cia402.word_after_target(2, ENABLED) == cia402.ENABLE_OPERATION | cia402.VL_RAMP
    assert not cia402.word_after_target(3, ENABLED) & cia402.HALT


def test_go_says_why_it_is_greyed_in_a_mode_that_moves_at_once(app, view):
    """In velocity and torque, Set target alone starts the drive; Go greyed
    with nothing beside it left people looking for what it did."""
    for mode, said in ((2, True), (3, True), (4, True), (1, False), (9, False)):
        view._took(cia402.MODE_DISPLAY, mode)
        assert bool(view.go_note.text()) is said, mode


def test_in_velocity_mode_the_speed_shown_is_its_own_in_rpm(app, view):
    """A drive in velocity mode keeps its speed in 0x6044, in the rpm its
    target is set in; 0x606C may not be there at all."""
    assert [o.where for o in cia402.watched(2)][: len(cia402.WATCHED)] == [
        cia402.VL_VELOCITY_ACTUAL.where if o.where == cia402.VELOCITY_ACTUAL.where else o.where
        for o in cia402.WATCHED
    ]
    assert cia402.watched(3)[: len(cia402.WATCHED)] == cia402.WATCHED

    view._took(cia402.MODE_DISPLAY, 2)
    view._took(cia402.VL_VELOCITY_ACTUAL, 1200)
    _name, value, unit = view._velocity_row
    assert (value.text(), unit.text()) == ("1,200", "rpm")
    assert "0x6044" in value.toolTip()

    view._took(cia402.MODE_DISPLAY, 3)
    assert unit.text() == cia402.VELOCITY_ACTUAL.unit and "0x606C" in value.toolTip()


# --- the node's NMT state -----------------------------------------------------------------
def test_the_nodes_nmt_state_is_shown_from_its_heartbeat(app, window, view):
    manager = window.canopen
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))
    assert view._nmt_state is None and view.nmt.text(), "no heartbeat says so"

    manager.nmt_states[5] = "OPERATIONAL"
    manager.node_seen.emit(5, "OPERATIONAL")
    assert view._nmt_state == "OPERATIONAL"

    manager.nmt_states[5] = "PRE-OPERATIONAL"
    manager.node_seen.emit(5, "PRE-OPERATIONAL")
    assert view._nmt_state == "PRE-OPERATIONAL"

    shown = view.nmt.text()
    manager.lost_nodes.add(5)
    manager.node_lost.emit(5)
    assert view.nmt.text() != shown, "a lost node is not shown as still in its state"


def test_another_nodes_heartbeat_leaves_it_alone(app, window, view):
    manager = window.canopen
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))
    manager.nmt_states[6] = "OPERATIONAL"
    manager.node_seen.emit(6, "OPERATIONAL")
    assert view._nmt_state is None


# --- an RPDO carrying what the pane writes ---------------------------------------------------
def rpdo(number, *objects, enabled=True):
    """What a device's receives() gives for an RPDO: nothing, if it is disabled."""
    return [(obj.index, obj.sub, f"RPDO{number}") for obj in objects] if enabled else []


def test_an_rpdo_carrying_the_controlword_or_the_modes_target_is_found():
    configs = [
        *rpdo(1, cia402.CONTROLWORD, cia402.TARGET_VELOCITY),
        *rpdo(2, cia402.TARGET_POSITION),
        *rpdo(3, cia402.CONTROLWORD, enabled=False),
    ]
    in_profile_velocity = cia402.rpdo_conflicts(configs, 3)
    assert [line.split()[0] for line in in_profile_velocity] == ["RPDO1", "RPDO1"]
    in_profile_position = cia402.rpdo_conflicts(configs, 1)
    assert [line.split()[0] for line in in_profile_position] == ["RPDO1", "RPDO2"]
    assert cia402.rpdo_conflicts(rpdo(4, cia402.STATUSWORD), 3) == []


def test_the_pane_warns_of_an_rpdo_and_follows_the_mode(app, window, view, monkeypatch):
    manager = window.canopen
    device = window.devices.device(5)
    monkeypatch.setattr(device, "receives", lambda: rpdo(1, cia402.TARGET_POSITION))
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))
    view._took(cia402.MODE_DISPLAY, 3)
    assert view.rpdo_warning.isHidden(), "profile velocity does not write 0x607A"
    view._took(cia402.MODE_DISPLAY, 1)
    assert not view.rpdo_warning.isHidden()

    monkeypatch.setattr(device, "receives", lambda: [])
    manager.pdo_config.emit(5)
    assert view.rpdo_warning.isHidden(), "gone once the mapping no longer has it"


# --- setting the node's NMT state ------------------------------------------------------------
@pytest.mark.parametrize(("agreed", "sent"), [(True, [(5, "OPERATIONAL")]), (False, [])])
def test_start_asks_first_and_pre_operational_does_not(
    app, window, view, monkeypatch, agreed, sent
):
    sent_now = []
    asked = []
    monkeypatch.setattr(window.canopen, "nmt", lambda n, c: sent_now.append((n, c)))
    monkeypatch.setattr(window.confirm, "ask", lambda _p, key, _t, _x: asked.append(key) or agreed)
    view.node.addItem("Node 5", 5)
    view.node.setCurrentIndex(view.node.findData(5))

    view.start_btn.click()
    assert (asked, sent_now) == (["cia402.start.5"], sent)
    view.pre_op_btn.click()
    assert sent_now[-1] == (5, "PRE-OPERATIONAL") and asked == ["cia402.start.5"]


def test_with_no_node_the_nmt_buttons_are_off(app, view):
    view._forget()
    assert not view.start_btn.isEnabled() and not view.pre_op_btn.isEnabled()


# --- a device another plugin provides --------------------------------------------------------
class ProvidedDrive(QObject):
    """A drive by a protocol pycangui does not speak, as a plugin provides one:
    its objects by index, no states of pycangui's to set, and gone on purpose
    when its plugin says so."""

    changed = Signal()
    state_changed = Signal()
    leaving = Signal()
    key = ("other", 1)
    label = "Other 1"
    states = ()

    def __init__(self):
        super().__init__()
        self.up = True
        self.objects = {cia402.STATUSWORD.where: ENABLED.to_bytes(2, "little")}
        self.written: list[tuple] = []

    def available(self):
        return self.up

    def background(self, job, done):
        done(job(), None)

    def read(self, index, sub):
        return self.objects.get((index, sub), b"\x00\x00\x00\x00")

    def write(self, index, sub, data):
        if not self.up:
            raise RuntimeError("out of reach")
        self.written.append((index, int.from_bytes(data, "little", signed=True)))

    def has(self, index, sub=0):
        return None

    def state(self):
        return None, not self.up

    def receives(self):
        return []


class Provider(QObject):
    changed = Signal()

    def __init__(self, *drives):
        super().__init__()
        self.drives = list(drives)

    def devices(self):
        return list(self.drives)

    def device(self, key):
        return next((d for d in self.drives if d.key == key), None)


def provided(app, window, view, mode=3):
    """The pane driving a provided drive it believes is turning."""
    drive = ProvidedDrive()
    window.devices.add_provider(Provider(drive))
    app.processEvents()
    view.node.setCurrentIndex(view.node.findData(drive.key))
    view._took(cia402.MODE_DISPLAY, mode)
    view._took(cia402.STATUSWORD, ENABLED)
    return drive


def errors_said(window):
    said = []
    window.ctx.events.posted.connect(lambda _message, level: said.append(level))
    return said


def test_a_provided_drive_is_in_the_list_without_the_nmt_buttons(app, window, view):
    drive = provided(app, window, view)
    assert view.node.currentData() == drive.key
    assert view._device() is drive
    assert view.start_btn.isHidden() and view.pre_op_btn.isHidden()
    assert view.rpdo_warning.isHidden()


def test_a_drive_about_to_go_out_of_reach_is_stopped_first(app, window, view):
    drive = provided(app, window, view)
    said = errors_said(window)
    drive.leaving.emit()
    assert drive.written == [
        (cia402.CONTROLWORD.index, cia402.ENABLE_OPERATION | cia402.HALT),
        (cia402.TARGET_VELOCITY.index, 0),
    ]
    drive.up = False
    drive.state_changed.emit()
    assert "error" not in said, "stopped before it went: nothing to warn of"


def test_a_drive_gone_out_of_reach_while_enabled_is_said_once(app, window, view):
    drive = provided(app, window, view)
    said = errors_said(window)
    drive.up = False
    drive.state_changed.emit()
    drive.state_changed.emit()
    assert said.count("error") == 1

    drive.up = True
    drive.state_changed.emit()
    drive.up = False
    drive.state_changed.emit()
    assert said.count("error") == 2, "said again after it came back and went again"
