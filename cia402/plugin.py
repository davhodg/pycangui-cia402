# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 davhodg
"""Driving a CiA 402 motor controller: state, mode, targets and what it is doing.

Half of this screen could be a custom pane, and it is worth being clear about
which half. The modes, the targets and the actual values are ordinary objects
at standard indices -- point a custom pane at 0x6060, 0x60FF and 0x606C and you
have them, with no code at all.

The other half cannot be. A drive does nothing until it has been walked
through a state machine: 0x06, then 0x07, then 0x0F, with the next write
depending on what the drive answered to the last one, and a fault cleared by a
*rising edge* rather than by a value. The state itself is decoded from
overlapping masks of one word, so it is not a field either. That is the case
for this being a plugin, and it is the whole of the case: everything here that
did not need code was left as objects a pane could have shown.

The one question in front of a button is on **Enable**, which is the moment a
motor becomes able to move. It is asked once per drive per session, the same
as joining a live bus and transmitting onto one -- a dialog on every press
would be dismissed unread, and one that never appeared would be worse.
"""

from __future__ import annotations

import re
import threading

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# Relative, so that the copy of drive.py sitting beside *this* file is the
# one that runs. Named absolutely, an installed plugin would reach back
# into the one pycangui ships and editing your own would do nothing.
from . import drive as cia402
from .drive import Drive, Object
from .settings import SettingsTab

API_VERSION = 3


NAME = "Motor control (CiA 402)"
#: The pane's title: a CANopen node or a drive another plugin provides.
TITLE = "Motor control"
VERSION = "2.5"
DESCRIPTION = (
    "Drives a CiA 402 motor controller over CANopen or EtherCAT: its state, mode and target, "
    "and what it is doing."
)

ENABLE_TITLE = "Enable the drive?"
ENABLE_TEXT = (
    "{node} is about to be put into Operation enabled, which is the state "
    "in which a motor turns.\n\n"
    "If a target is already set, it may move the moment it is enabled -- and "
    "what is bolted to the shaft moves with it.\n\n"
    "Enable {node}?"
)

#: Loud on purpose, and both colours given: the pane has to say that a motor is
#: live in a way that survives being glanced at, and a background with no
#: foreground would be unreadable in half the themes it might be shown in.
BANNER_STYLE = (
    "background: #b34700; color: #ffffff; padding: 6px; border-radius: 3px; font-weight: bold;"
)
DEMANDING = "DEMAND ACTIVE - {node} is enabled and acting on its target."
STALE = (
    "{node} was enabled when it was last read. Nothing is being read now, "
    "so what it is doing at this moment is not known here."
)

DISABLE_TOO_TIP = (
    "Off by default. Closing this pane always halts the drive and zeroes a\n"
    "speed or torque demand -- that part is not optional -- and so do Stop\n"
    "all and pausing pycangui's own traffic. Removing power on\n"
    "top of that is a decision about the machine rather than about the tool:\n"
    "on a vertical axis it is the load that decides, and whether a brake\n"
    "catches it is not something pycangui can know."
)

STOPPED = "Halted {node} and zeroed its demand, because {why}."
#: Why the demand was taken away, for STOPPED.
CLOSING = "this pane was closing"
STOPPING_ALL = "everything that repeats was stopped"
PAUSING = "pycangui's own traffic was paused, and nothing is watching the drive"
COULD_NOT_STOP = (
    "{node} was left enabled and could NOT be halted: {why}\n"
    "It is still acting on the last target it was given."
)
BUS_GONE = (
    "The bus closed while {node} was enabled. It is still acting on the "
    "last target it was given, and nothing here can stop it now."
)
#: Why the demand was taken away, for STOPPED, when the device was about to go
#: out of reach on purpose: an EtherCAT ring scanned or stopped, say.
LEAVING = "it was about to go out of reach"
GONE = (
    "{node} went out of reach while it was enabled. It is still acting on the "
    "last target it was given, and nothing here can stop it now."
)

#: How the numbers are shown. Position and velocity are in whatever units the
#: drive was set up in, which only the drive can say.
UNITS_NOTE = (
    "Position and velocity are in the drive's own units, as 0x60A8 and 0x60A9 "
    "say when it has them, and torque and current in per mille of rated, with "
    "N m and A beside them where the drive gives its ratings. The two speed "
    "limits are also shown in each other's unit where the drive says how to "
    "convert; positions are not, since that needs the gearing, which is the "
    "drive's business. Velocity mode's own objects are in rpm."
)


#: The two limits on speed, in two units: shown each in the other's as well.
SPEED_LIMITS = (cia402.MAX_PROFILE_VELOCITY, cia402.MAX_MOTOR_SPEED)


def amount(value: float) -> str:
    """A converted value: whole above a hundred, three figures below."""
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:,.3g}"


#: Torque and current, by the rating they are per mille of, and its whole unit.
RATED_BY = {
    cia402.TORQUE_ACTUAL.where: (cia402.MOTOR_RATED_TORQUE, "N m"),
    cia402.CURRENT_ACTUAL.where: (cia402.MOTOR_RATED_CURRENT, "A"),
}


def about(obj: Object, unit: str | None = None) -> str:
    """Which object a control reads or writes, for its tooltip.

    Every number on this pane is an index in somebody's object dictionary,
    and which one is the first thing anybody comparing this screen with a
    drive manual needs. It was only on the limits, and not even there once
    an EDS had been looked at.
    """
    return f"0x{obj.index:04X} sub {obj.sub}: {obj.name}, in {unit or obj.unit}."


DEMAND_TIP = (
    "What the drive is asking of itself, before the motor has followed.\n"
    "Still at zero with a target set: the drive has not taken it -- halted,\n"
    "or no acceleration to ramp with. Moving while the actual value is\n"
    "not: the motor is not following."
)
NO_DEMAND_TIP = "{mode} has no demand to show."
ERROR_CODE_TIP = "0x603F, read when the drive went to Fault: why it did."


def error_text(code: int, meaning: str) -> str:
    """0x603F as a line beside the state: the code, and what CiA 301 calls it."""
    return f"Error code 0x{code:04X}: {meaning}"


MISSING_TIP = "This drive's EDS does not have this object, so there is nothing to write to."
ABSENT_TIP = (
    "The drive said it has no such object when it was asked, so there is nothing to\n"
    "read or write. Choose the drive again to ask afresh."
)
#: What a value's row says when there is no object to read it from.
NOT_IN_EDS = "not in the EDS"
NOT_ON_DRIVE = "not on this drive"

#: SDO abort codes (CiA 301) that say the object is not there at all, rather
#: than that it could not be read or written just now.
ABSENT_CODES = (0x06020000, 0x06090011)


def abort_code(error) -> int | None:
    """The SDO abort code in an error, however the device reports it:
    ``code`` from CANopen, ``abort`` from EtherCAT's helper, or in its text."""
    for attribute in ("code", "abort"):
        value = getattr(error, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    found = re.search(r"0x([0-9A-Fa-f]{8})", str(error))
    return int(found.group(1), 16) if found else None


MODE_TIP = "Written to 0x6060. What the drive is actually in is beside it."
MODE_SUPPORTED_TIP = (
    "Written to 0x6060. Only the modes 0x6502 says this drive has are\n"
    "listed, and No mode, which is how a drive is told to be in none of\n"
    "them."
)
MAKER_CONTROL_TIP = (
    "Held in every controlword this pane writes, the commands and the\n"
    "closing halt included. A bit some drives need before they will act\n"
    "on anything would be worse than useless if it were dropped from the\n"
    "one write that stops the machine."
)
MAKER_STATUS_TIP = "The maker's bits in the statusword the drive last answered with."
MAKER_NONE_SET = "no maker bits in the statusword"
MAKER_NOT_READ = "statusword not read yet"


def maker_bits(bits) -> str:
    """Which of the maker's statusword bits are set, in words.

    "statusword: 14" promised the statusword and gave a bit number, which
    are two different things and one of them is already on the line above
    in hex. So this names the bit rather than appearing to equal it, and
    the number is a position counted from zero, in decimal.
    """
    if not bits:
        return MAKER_NONE_SET
    said = ", ".join(str(bit) for bit in bits)
    return f"statusword bit {said}" if len(bits) == 1 else f"statusword bits {said}"


#: Beside Go in a mode that acts on its target as soon as it is written.
GO_ELSEWHERE = "(Profile position only)"
GO_TIP = (
    "Profile position only: the drive takes the target on the rising\n"
    "edge of bit 4 and ignores it until then."
)
HOME_TIP = (
    "Homing: starts on the rising edge of bit 4, by the method and speeds\n"
    "on the Homing and stopping tab. Quick stop, Disable, or this pane going, stop it."
)
HOMING_NOTE = "Set up on the Homing and stopping tab: method, speeds, acceleration and offset."
RELATIVE_TIP = "Bit 6, sent with Go: the target is a distance from where the drive is, not a place."
IMMEDIATELY_TIP = (
    "Bit 5, sent with Go: the drive takes the new target at once, rather\n"
    "than after the move it is making."
)
INPUTS_TIP = (
    "0x60FD sub 0: the drive's inputs, read with the rest -- its limit and\n"
    "home switches and interlock by name, the maker's (bits 16 to 31) by number."
)

#: Beside the node: its NMT state, which is not the drive's CiA 402 state.
NMT_TIP = (
    "The node's NMT state, from its heartbeat -- the CANopen state, not the\n"
    "drive's. SDO, which is all this pane writes, works in Pre-operational and\n"
    "Operational; PDOs only flow in Operational, so a controlword or target\n"
    "mapped in an RPDO only arrives that way while it is."
)
#: Under the node, when an RPDO carries something this pane writes.
RPDO_CONFLICT = (
    "{lines}. Whatever sends {which} overrides what this pane writes {when}: a "
    "write from here can appear to do nothing, or flick back."
)
RPDO_CONFLICT_TIP = (
    "From the node's PDO configuration as pycangui holds it: from the EDS, or\n"
    "from the node itself after Read PDO config in the CANopen pane. An RPDO\n"
    "is the drive being written to by whoever sends it -- CAN Transmit here,\n"
    "or another master -- and it only arrives while the node is Operational."
)
RPDO_WARNING_STYLE = "color: #e07000; font-weight: bold;"
START_TITLE = "Start the node?"
START_TEXT = (
    "{node} is about to be made Operational. Its PDOs then flow both ways: "
    "an RPDO that carries the controlword or a target is acted on the moment it "
    "arrives, from whoever sends it.\n\n"
    "Start {node}?"
)
NMT_UNKNOWN_TIP = (
    "This node sends no heartbeat, so its NMT state cannot be seen: pycangui\n"
    "knows a node's state only from its heartbeat. Nothing is changed on the\n"
    "node to find out."
)


class DeviceDrive(Drive):
    """A live device -- a CANopen node, or another protocol's -- by index.

    Packed and unpacked here, from the profile, rather than by an EDS: the
    profile already says what type each of these is, so a drive nobody has a
    file for behaves exactly like one that has -- which is most drives, most
    of the time.
    """

    def __init__(self, device) -> None:
        self.device = device

    def read(self, obj: Object) -> int:
        return cia402.decode(obj, self.device.read(obj.index, obj.sub))

    def write(self, obj: Object, value: int) -> None:
        self.device.write(obj.index, obj.sub, cia402.encode(obj, value))


class MotorView(QWidget):
    def __init__(self, app) -> None:
        super().__init__()
        self.app = app
        self.statusword = 0
        self.mode = 0
        self._busy = False
        #: How many times the demand has been stopped. A command of several
        #: steps notes it when it starts and sends nothing more once it moves:
        #: see ``_still``.
        self._stops = 0
        #: Held over a command's check and its write, and over a stop being
        #: counted, so a stop never lands between the two: see ``_send``.
        self._sending = threading.Lock()
        #: Nothing has been read yet, so the state is not "Not ready to switch
        #: on" -- it is unknown, and saying the first would be inventing news.
        self._read_something = False
        #: What the node list holds, so a heartbeat that says nothing new
        #: does not rebuild it. See _fill_nodes.
        self._nodes_listed: list[int] = []
        #: Objects whose last read failed and has been complained about. A
        #: poll asks ten times a second, so an abort said every time would
        #: fill the Event Log with one fact. See _went_wrong.
        self._complained: set[tuple[int, int]] = set()
        #: Objects this drive said it does not have, when asked: greyed, and
        #: not asked again until another drive is chosen. See _note_absent.
        self._absent: set[tuple[int, int]] = set()
        #: The drive's own units, "position" and "velocity", from 0x60A8 and
        #: 0x60A9: empty until read, or when it has neither.
        self._units: dict[str, str] = {}
        #: What 0x60A9 said, as a number, and what of 0x608F and 0x6096 was
        #: read: what the two speed limits are put in one unit with.
        self._si_velocity: int | None = None
        self._scaling: dict[tuple[int, int], int] = {}
        #: Each unit on screen, with the object it is the unit of and the
        #: widgets that say which object in their tooltip.
        self._unit_labels: list[tuple[Object, QLabel, tuple]] = []

        self.node = QComboBox()
        self.node.setToolTip("Which drive.")
        self.node.currentIndexChanged.connect(lambda _i: self._forget())
        #: The device whose signals are connected: the one chosen.
        self._bound = None
        #: Whether going out of reach with the drive enabled has been said, so
        #: it is said once rather than with every state change after.
        self._gone_said = False
        #: The node's NMT state, from its heartbeat: None when it sends none.
        self.nmt = QLabel("")
        self._nmt_state: str | None = None
        #: The selected node's NMT state, set from here: the two a drive is
        #: worked in. Start is asked about first, as Enable is.
        self.pre_op_btn = self.app.with_icon(QPushButton("Pre-operational"), "pause")
        self.pre_op_btn.setToolTip(
            "Put the selected node in Pre-operational (NMT): SDO goes on working,\n"
            "and its PDOs stop -- an RPDO no longer overrides this pane."
        )
        self.pre_op_btn.clicked.connect(lambda: self._nmt("PRE-OPERATIONAL"))
        self.start_btn = self.app.with_icon(QPushButton("Start"), "start")
        self.start_btn.setToolTip(
            "Make the selected node Operational (NMT): its PDOs flow. Asked first,\n"
            "once per node, since an RPDO it is then sent may move it."
        )
        self.start_btn.clicked.connect(lambda: self._nmt("OPERATIONAL"))
        #: Said when an RPDO carries the controlword, the mode or the target.
        self.rpdo_warning = QLabel("")
        self.rpdo_warning.setWordWrap(True)
        self.rpdo_warning.setStyleSheet(RPDO_WARNING_STYLE)
        self.rpdo_warning.setToolTip(RPDO_CONFLICT_TIP)
        self.rpdo_warning.hide()

        self.state = QLabel("Not polling")
        font = self.state.font()
        font.setPointSize(font.pointSize() + 3)
        font.setWeight(QFont.DemiBold)
        self.state.setFont(font)
        self.flags = QLabel("")
        self.flags.setWordWrap(True)
        self.raw = QLabel("")
        #: Why it is in Fault: 0x603F, read once as it gets there.
        self.error_code = QLabel("")
        self.error_code.setToolTip(ERROR_CODE_TIP)
        self.error_code.hide()
        #: Whether 0x603F has been asked for this fault, so a poll does not ask
        #: again every round while it lasts.
        self._asked_why = False
        self.raw.setToolTip("The statusword read from the drive (0x6041).")

        # --- the bits the profile leaves to the maker -----------------------------------
        # Inside State rather than in a box of their own: this is the rest of
        # the statusword, and the controlword bits beside it are what the
        # commands below will carry. By number and unnamed, because one
        # drive's bit 15 is a brake release and another's is a spindle
        # orientation request. The manual says which; nothing here can.
        self.maker_control: dict[int, QCheckBox] = {}
        maker_row = QHBoxLayout()
        heading = QLabel("Manufacturer bits:")
        heading.setToolTip(MAKER_CONTROL_TIP)
        maker_row.addWidget(heading)
        for bit in cia402.MANUFACTURER_CONTROL_BITS:
            box = QCheckBox(str(bit))
            box.setToolTip(f"Controlword bit {bit}.\n{MAKER_CONTROL_TIP}")
            self.maker_control[bit] = box
            maker_row.addWidget(box)
        self.maker_status = QLabel(MAKER_NOT_READ)
        self.maker_status.setToolTip(MAKER_STATUS_TIP)
        maker_row.addWidget(self.maker_status)
        maker_row.addStretch()

        self.enable = self.app.with_icon(QPushButton("Enable"), "enable")
        self.enable.setToolTip(
            "Walk the drive to Operation enabled: shutdown, switch on, enable.\n"
            "Asks first -- this is the state in which a motor turns."
        )
        self.enable.clicked.connect(self._enable)
        self.disable = self.app.with_icon(QPushButton("Disable"), "disable")
        self.disable.setToolTip("Back to Switch on disabled. The motor is no longer driven.")
        self.disable.clicked.connect(
            lambda: self._command(lambda: cia402.steps_to_disable(self.statusword))
        )
        self.quick_stop = self.app.with_icon(QPushButton("Quick stop"), "stop")
        self.quick_stop.setToolTip(
            "Stop it the way the drive was configured to stop, which is not the\n"
            "same as removing power and is not a safety function."
        )
        self.quick_stop.clicked.connect(
            lambda: self._command(lambda: cia402.steps_to_quick_stop(self.statusword))
        )
        self.reset = self.app.with_icon(QPushButton("Reset fault"), "reset")
        self.reset.setToolTip(
            "Two writes, because the drive acts on the rising edge of bit 7\n"
            "rather than on its value."
        )
        self.reset.clicked.connect(lambda: self._command(cia402.clear_fault))

        commands = QHBoxLayout()
        for button in (self.enable, self.disable, self.quick_stop, self.reset):
            commands.addWidget(button)
        commands.addStretch()

        # --- mode ---------------------------------------------------------------------
        self.mode_box = QComboBox()
        for number, name in sorted(cia402.MODES.items()):
            self.mode_box.addItem(f"{number}  {name}", number)
        self.mode_box.setToolTip(MODE_TIP)
        set_mode = self.app.with_icon(QPushButton("Set mode"), "switch")
        set_mode.clicked.connect(self._set_mode)
        self.mode_now = QLabel("")

        # --- target -------------------------------------------------------------------
        self.target = QSpinBox()
        self.target.setRange(-2_000_000_000, 2_000_000_000)
        self.target.setGroupSeparatorShown(True)
        self.set_target = self.app.with_icon(QPushButton("Set target"), "pick")
        self.set_target.clicked.connect(self._write_target)
        self.apply_target = self.app.with_icon(QPushButton("Go"), "start")
        self.apply_target.setToolTip(GO_TIP)
        self.apply_target.clicked.connect(self._apply_target)
        #: Profile position's options, sent with Go's edge.
        self.relative = QCheckBox("Relative")
        self.relative.setToolTip(RELATIVE_TIP)
        self.immediately = QCheckBox("Change immediately")
        self.immediately.setToolTip(IMMEDIATELY_TIP)
        go_options = QHBoxLayout()
        go_options.setContentsMargins(0, 0, 0, 0)
        go_options.addWidget(self.relative)
        go_options.addWidget(self.immediately)
        go_options.addStretch()
        self.go_options = QWidget()
        self.go_options.setLayout(go_options)
        #: Beside Go, in a mode that moves as soon as its target is written:
        #: a greyed button alone left people looking for what it was for.
        self.go_note = QLabel("")
        self.go_note.setEnabled(False)
        self.target_note = QLabel("")
        self.target_note.setWordWrap(True)
        self.target_note.setEnabled(False)

        # --- settings -----------------------------------------------------------------
        # Limits, ramps, homing, windows and how it stops: set once for a
        # machine, read and written when asked, on a tab of their own.
        self.settings_tab = SettingsTab(self, lambda obj: about(obj, self._unit(obj)))
        self.settings_tab.units_note.setText(UNITS_NOTE)
        #: The limits' boxes, and each speed limit in the other's unit.
        self.limits = {
            obj.where: self.settings_tab.fields[obj.where].widget for obj in cia402.LIMITS
        }
        self.limit_in_other = self.settings_tab.in_other

        settings = QGridLayout()
        settings.addWidget(QLabel("Mode:"), 0, 0)
        settings.addWidget(self.mode_box, 0, 1)
        settings.addWidget(set_mode, 0, 2)
        settings.addWidget(self.mode_now, 0, 3)
        settings.addWidget(QLabel("Target:"), 1, 0)
        settings.addWidget(self.target, 1, 1)
        settings.addWidget(self.set_target, 1, 2)
        settings.addWidget(self.apply_target, 1, 3)
        settings.addWidget(self.go_note, 1, 4)
        settings.addWidget(self.go_options, 2, 1, 1, 4)
        settings.setColumnStretch(5, 1)

        # --- what it is doing -----------------------------------------------------------
        self.actuals: dict[tuple[int, int], QLabel] = {}
        #: Torque and current in N m and A, where the motor's ratings are known.
        self.in_real_units: dict[tuple[int, int], QLabel] = {}
        watched = QGridLayout()
        for row, obj in enumerate(
            (
                cia402.POSITION_ACTUAL,
                cia402.VELOCITY_ACTUAL,
                cia402.TORQUE_ACTUAL,
                cia402.CURRENT_ACTUAL,
            )
        ):
            value = QLabel("--")
            # Fixed pitch, so the digits do not move sideways as they change,
            # and at the size of the text around them.
            value.setFont(self.app.mono_font())
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.actuals[obj.where] = value
            name = QLabel(f"{obj.name}:")
            unit = QLabel(obj.unit)
            for widget in (name, value, unit):
                widget.setToolTip(about(obj))
            if obj.where == cia402.VELOCITY_ACTUAL.where:
                #: Relabelled in velocity mode, which reads 0x6044 in its place.
                self._velocity_row = (name, value, unit)
            else:
                self._unit_labels.append((obj, unit, (name, value, unit)))
            watched.addWidget(name, row, 0)
            watched.addWidget(value, row, 1)
            watched.addWidget(unit, row, 2)
            if obj.where in RATED_BY:
                real = QLabel("")
                real.setEnabled(False)
                self.in_real_units[obj.where] = real
                watched.addWidget(real, row, 3)
        #: The mode's demand, under what the drive is actually doing: the
        #: object changes with the mode, so the row is relabelled with it.
        demand = (QLabel(""), QLabel("--"), QLabel(""))
        demand[1].setFont(self.app.mono_font())
        demand[1].setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._demand_row = demand
        for column, widget in enumerate(demand):
            watched.addWidget(widget, 4, column)
        #: The drive's inputs: limit and home switches, read with the rest.
        self.inputs = QLabel("--")
        self.inputs.setWordWrap(True)
        inputs_name = QLabel("Inputs:")
        for widget in (inputs_name, self.inputs):
            widget.setToolTip(INPUTS_TIP)
        watched.addWidget(inputs_name, 5, 0)
        watched.addWidget(self.inputs, 5, 1, 1, 4)
        watched.setColumnStretch(4, 1)

        self.banner = QLabel("")
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(BANNER_STYLE)
        self.banner.hide()

        self.disable_too = QCheckBox("Disable the drive as well when this pane closes")
        self.disable_too.setToolTip(DISABLE_TOO_TIP)

        # A tick, as on a custom pane: polling is a state the pane is in, and a
        # button that stays down did not say which way it was.
        self.poll = QCheckBox("Poll")
        self.poll.setToolTip(
            "Read these, over and over:\n"
            + "\n".join(f"    {about(obj)}" for obj in (*cia402.WATCHED, cia402.DIGITAL_INPUTS))
            + "\nand the demand of the mode the drive is in."
        )
        self.poll.toggled.connect(self._set_polling)
        self.hz = QDoubleSpinBox()
        self.hz.setSuffix(" Hz")
        self.hz.setToolTip("A ceiling, not a promise: what is being achieved is beside it.")
        self.rate = QLabel("")

        polling = QHBoxLayout()
        polling.addWidget(self.poll)
        polling.addWidget(self.hz)
        polling.addWidget(self.rate)
        polling.addStretch()

        # --- the whole thing ----------------------------------------------------------
        where = QHBoxLayout()
        where.addWidget(QLabel("Drive:"))
        where.addWidget(self.node)
        where.addWidget(self.nmt)
        where.addWidget(self.pre_op_btn)
        where.addWidget(self.start_btn)
        where.addStretch()

        status_box = QGroupBox("State")
        inside = QVBoxLayout(status_box)
        inside.addWidget(self.banner)
        inside.addWidget(self.state)
        inside.addWidget(self.flags)
        inside.addWidget(self.error_code)
        inside.addWidget(self.raw)
        inside.addLayout(maker_row)
        inside.addLayout(commands)

        run_box = QGroupBox("Mode and target")
        run_inside = QVBoxLayout(run_box)
        run_inside.addLayout(settings)
        run_inside.addWidget(self.target_note)
        run_inside.addWidget(self.disable_too)

        watch_box = QGroupBox("What it is doing")
        watch_inside = QVBoxLayout(watch_box)
        watch_inside.addLayout(watched)
        watch_inside.addLayout(polling)

        # Two tabs: what is used while the drive runs, and what is set once
        # for a machine. The state and its commands stay above both, so Quick
        # stop and Disable are there whichever tab is showing.
        run_tab = QWidget()
        run_layout = QVBoxLayout(run_tab)
        run_layout.addWidget(run_box)
        run_layout.addWidget(watch_box)
        run_layout.addStretch()

        self.tabs = QTabWidget()
        self.tabs.addTab(run_tab, "Run")
        self.tabs.setTabToolTip(0, "Mode, target and what the drive is doing.")
        # The settings on tabs of about the Run tab's size: each a scroll area,
        # for a pane docked small.
        for title, page in self.settings_tab.pages:
            scroll = QScrollArea()
            scroll.setWidget(page)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            at = self.tabs.addTab(scroll, title)
            self.tabs.setTabToolTip(
                at, "What is set once for a machine: read and written when asked."
            )
        self._tab_titles = [self.tabs.tabText(i) for i in range(self.tabs.count())]
        self.tabs.currentChanged.connect(self._on_tab)
        # Read all and Write changed, for every settings tab at once: a change
        # made on one is written with those made on the other.
        self.settings_bar = self.settings_tab.bar
        self.settings_bar.hide()

        layout = QVBoxLayout(self)
        layout.addLayout(where)
        layout.addWidget(self.rpdo_warning)
        layout.addWidget(status_box)
        # The tabs take whatever height the pane has: they were left their own
        # size, with the rest of the pane empty below them.
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.settings_bar)

        self.poller = self.app.poller(self)
        self.hz.setRange(self.poller.MIN_HZ, self.poller.MAX_HZ)
        self.hz.setValue(self.poller.DEFAULT_HZ)
        self.poller.read.connect(self._read_one)
        self.poller.rate.connect(self._on_rate)
        self.hz.valueChanged.connect(self.poller.set_rate)
        self.poller.set_rate(self.hz.value())
        self.poller.set_paused(app.paused)

        self._fill_nodes()
        # A bound method rather than a lambda, and that is not a style choice.
        # The devices outlive this pane, so a connection to them has to end
        # when the pane does: Qt drops a bound method of a widget as the
        # widget is destroyed, and holds on to a lambda for ever. The lambda
        # was still being called after the pane closed, reaching for a combo
        # box whose C++ half had already gone.
        app.on_devices_changed(self._fill_nodes)
        if hasattr(app, "on_bus_lost"):  # plugin API 4: let go of when the plugin is
            app.on_bus_lost(self._on_bus_lost)
        else:
            app.bus.disconnected.connect(self._on_bus_lost)
        self._show_state()
        self._show_target()

    # --- which drive ---------------------------------------------------------------------
    def _device(self):
        """The device chosen, or None."""
        key = self.node.currentData()
        return None if key is None else self.app.device(key)

    def _cycled(self) -> bool:
        """Whether the chosen device sends this mode's target again every
        cycle, as process data, so one written here is held."""
        device = self._device()
        target = cia402.TARGET_FOR.get(self.mode)
        cycles = getattr(device, "cycles", None)  # a provider from before it was asked
        return bool(target is not None and cycles is not None and cycles(*target.where))

    def _label(self) -> str:
        device = self._device()
        return device.label if device is not None else "the drive"

    def _bind(self) -> None:
        """Listen to the device chosen, and no longer to the last one."""
        device = self._device()
        if device is self._bound:
            return
        if self._bound is not None:
            self._bound.state_changed.disconnect(self._show_nmt)
            self._bound.changed.disconnect(self._on_device_changed)
            self._bound.leaving.disconnect(self._on_leaving)
        self._bound = device
        self._gone_said = False
        if device is not None:
            device.state_changed.connect(self._show_nmt)
            device.changed.connect(self._on_device_changed)
            device.leaving.connect(self._on_leaving)

    def _on_leaving(self) -> None:
        """The device is about to go out of reach on purpose, and can still be
        written to: an EtherCAT ring about to be scanned or stopped. The
        demand goes now, as when the pane closes -- there and then, since the
        device is gone once this returns."""
        self.stop_demand(background=False, why=LEAVING)

    def _on_device_changed(self) -> None:
        """An EDS loaded, or the mapping changed: what is offered, and what is
        carried by process data, may be different now."""
        self._fit_to_drive()
        self._show_rpdo_conflicts()

    def _background(self, job, done) -> None:
        """Where the chosen device's reads and writes go, one after another."""
        device = self._device()
        (device.background if device is not None else self.app.run_in_background)(job, done)

    def _nmt(self, command: str) -> None:
        """Put the chosen device in a state; its heartbeat says what came of it."""
        device = self._device()
        if device is None:
            self.app.warn("No drive selected, or it cannot be reached.")
            return
        if command == "OPERATIONAL" and not self.app.confirm.ask(
            self, f"cia402.start.{device.key}", START_TITLE, START_TEXT.format(node=device.label)
        ):
            return
        device.set_state(command)
        self.app.log(f"{device.label}: {command.lower()} asked for")

    def _show_rpdo_conflicts(self) -> None:
        """Warn when an enabled RPDO carries what this pane writes.

        Only said, never acted on: which of the two should win -- the RPDO's
        sender or this pane -- is a decision about the machine.
        """
        device = self._device()
        received = [] if device is None else device.receives()
        lines = cia402.rpdo_conflicts(received, self.mode)
        if not lines:
            self.rpdo_warning.hide()
            return
        numbers = sorted({line.split()[0] for line in lines})
        operational = self._nmt_state == "OPERATIONAL"
        self.rpdo_warning.setText(
            RPDO_CONFLICT.format(
                lines="; ".join(lines),
                which=" and ".join(numbers),
                when="now, while the node is Operational"
                if operational
                else "whenever the node is Operational",
            )
        )
        self.rpdo_warning.show()

    def _show_nmt(self) -> None:
        """The selected node's NMT state, as its heartbeat last gave it.

        From the CANopen manager, which hears every heartbeat: nothing is
        sent to find it out. A node with no heartbeat says so, rather than
        showing a state somebody might take for the drive's.
        """
        device = self._device()
        state, lost = (None, False) if device is None else device.state()
        self._nmt_state = state
        self._check_reach(device)
        # Only a device that has the two states has the buttons for them.
        has_states = device is None or {"PRE-OPERATIONAL", "OPERATIONAL"} <= set(device.states)
        for button in (self.pre_op_btn, self.start_btn):
            button.setVisible(has_states)
            button.setEnabled(device is not None)
        if device is None or not has_states:
            self.nmt.setText("")
            self.nmt.setToolTip("")
        elif state is None:
            self.nmt.setText("NMT: not known (no heartbeat)")
            self.nmt.setToolTip(NMT_UNKNOWN_TIP)
        else:
            said = state.capitalize()
            self.nmt.setText(f"NMT: lost (was {said})" if lost else f"NMT: {said}")
            self.nmt.setToolTip(NMT_TIP)
        self._show_rpdo_conflicts()

    def _fill_nodes(self) -> None:
        """Rebuild the list, but only when the list has actually changed.

        This is called on node_seen, which arrives with every heartbeat --
        once a second on a quiet bus. Rebuilding then cleared the combo,
        which changed the current index, which forgot everything read so
        far: the values appeared and blanked, appeared and blanked.
        """
        devices = self.app.devices()
        keys = [device.key for device in devices]
        if keys == self._nodes_listed:
            return
        self._nodes_listed = keys
        chosen = self.node.currentData()
        self.node.blockSignals(True)  # rebuilding is not somebody choosing
        self.node.clear()
        for device in devices:
            self.node.addItem(device.label, device.key)
        at = self.node.findData(chosen)
        self.node.setCurrentIndex(max(at, 0))
        self.node.blockSignals(False)
        if self.node.currentData() != chosen:
            self._forget()

    def _forget(self) -> None:
        """A different drive knows nothing about the last one's state.

        Its mode goes too: leaving the last drive's would offer a target box
        for a mode this one may not even be in.
        """
        self._bind()
        self._read_something = False
        self.statusword = 0
        self.mode = 0
        self._asked_why = False
        self._complained.clear()  # another drive's refusals are not this one's
        self._absent.clear()  # nor what it lacked
        self._units.clear()  # nor its units
        self._si_velocity = None
        self._scaling.clear()
        self.settings_tab.forget()  # nor its settings
        self.mode_now.setText("")
        for value in self.actuals.values():
            value.setText("--")
        for real in self.in_real_units.values():
            real.setText("")
        self.inputs.setText("--")
        self._show_velocity_row()
        self._show_demand_row()
        self._show_nmt()
        self._show_state()
        self._show_target()
        # What this drive has is this drive's business: its EDS says which
        # objects exist, and 0x6502 which modes it implements.
        self._fit_to_drive()
        self._probe()

    # --- what this drive actually has ---------------------------------------------------
    def _has(self, obj: Object) -> bool:
        """Whether this drive has an object, as far as anything here knows.

        With no EDS the answer is yes: the profile says these exist, most
        drives have them, and grey controls because pycangui was never
        given a file would be worse than an SDO that comes back refused.
        With an EDS, the file is believed -- that is what it is for. Loaded
        after the pane was opened, it decides then: see _on_device_changed.
        """
        if obj.where in self._absent:
            return False  # the drive said so itself
        device = self._device()
        has = None if device is None else device.has(obj.index, obj.sub)
        return True if has is None else has

    def _missing_text(self, obj: Object) -> str:
        """What a row says for an object this drive has not got, and how that is known."""
        return NOT_ON_DRIVE if obj.where in self._absent else NOT_IN_EDS

    def _missing_tip(self, obj: Object) -> str:
        return ABSENT_TIP if obj.where in self._absent else MISSING_TIP

    def _note_absent(self, obj: Object, error) -> bool:
        """Whether an error says the drive has no such object -- an SDO abort
        of 0x06020000 or 0x06090011 -- and if so, grey it from now on.

        Without an EDS every object is offered, and one the drive lacks used
        to answer each read with a warning and each write with a failure.
        Asked once, its answer is the drive's own word on what it has.
        """
        if error is None or abort_code(error) not in ABSENT_CODES:
            return False
        if obj.where not in self._absent:
            self._absent.add(obj.where)
            self.app.log(f"{obj.name} (0x{obj.index:04X} sub {obj.sub}): not on this drive")
            self._show_presence()
        return True

    def _probe(self) -> None:
        """Ask the drive once for each value the Run tab shows, in every mode,
        so what it lacks is greyed before anybody polls it. What it answers
        is left to polling to show, as before."""
        drive = self._quietly()
        if drive is None:
            return
        wanted = {o.where: o for mode in cia402.MODES for o in cia402.watched(mode)}
        wanted[cia402.DIGITAL_INPUTS.where] = cia402.DIGITAL_INPUTS
        for obj in wanted.values():
            if not self._has(obj):
                continue

            def done(_value, error, obj=obj) -> None:
                if self._quietly() is not None:  # not gone since it was asked
                    self._note_absent(obj, error)  # anything else, polling will say

            self._background(lambda o=obj: drive.read(o), done)

    def _report(self, title: str, failures, tried: int | None = None) -> None:
        """Failures at the end of a button's writes: in one dialog listing them
        all, where pycangui offers one, and in the Event Log either way."""
        failures = list(failures)
        if not failures:
            return
        report = getattr(self.app, "report_failures", None)  # pycangui's plugin API 4
        if report is not None:
            report(title, failures, tried, self)
            return
        for what, why in failures:
            self.app.warn(f"{title}: {what}: {why}")

    def _fit_to_drive(self) -> None:
        """Offer what this drive has, and no more.

        Two sources, answering different questions. The EDS says which
        objects exist, so a control for one that does not is switched off
        rather than left to fail with an abort code nobody reads. 0x6502
        says which modes the drive implements, which an EDS cannot: every
        drive's EDS lists 0x6060, and none of them says that this one
        cannot do torque.
        """
        # Which object it is stays in a setting's tooltip either way. It used
        # to be replaced by the note, so looking at a drive with an EDS was
        # the one time the pane stopped saying what it was writing to.
        self._show_presence()
        self._show_units()
        self._read_supported_modes()
        self._read_units()

    def _show_presence(self) -> None:
        """Grey what this drive has not got, from its EDS or its own answers."""
        self.settings_tab.fit(self._has, self._missing_tip, lambda obj: about(obj, self._unit(obj)))
        missing = (NOT_IN_EDS, NOT_ON_DRIVE)
        for where, label in self.actuals.items():
            obj = self._shown_in(where)
            if not self._has(obj):
                label.setText(self._missing_text(obj))
            elif label.text() in missing:
                label.setText("--")  # a different drive, or an EDS since loaded
        if not self._has(cia402.DIGITAL_INPUTS):
            self.inputs.setText(self._missing_text(cia402.DIGITAL_INPUTS))
        elif self.inputs.text() in missing:
            self.inputs.setText("--")
        demand = cia402.DEMAND_FOR.get(self.mode)
        if demand is not None and not self._has(demand):
            self._demand_row[1].setText(self._missing_text(demand))

    # --- the drive's own units ---------------------------------------------------------
    def _unit(self, obj: Object) -> str:
        """The unit to show beside an object: the drive's, once it has said."""
        return self._units.get(obj.measures, obj.unit)

    def _read_units(self) -> None:
        """Ask 0x60A8 and 0x60A9 what units position and velocity are in.

        Asked once, when a drive is chosen. A drive without them -- older
        ones -- keeps the plain "velocity units": it may be set up in counts
        per second, rpm or millimetres per second, and nothing on the bus
        says which.
        """
        drive = self._quietly()
        if drive is None:
            return
        for measures, obj in cia402.SI_UNITS.items():
            if not self._has(obj):
                continue

            def done(value, error, measures=measures) -> None:
                if error:
                    return  # an older drive without it: the plain label stands
                if measures == "velocity":
                    self._si_velocity = int(value)
                if (unit := cia402.si_unit(int(value))) is not None:
                    self._units[measures] = unit
                self._show_units()

            self._background(lambda o=obj: drive.read(o), done)
        for obj in (*cia402.SCALING, *cia402.RATINGS):
            if not self._has(obj):
                continue

            def scaled(value, error, obj=obj) -> None:
                if not error:  # a drive without it: the limits are not converted
                    self._scaling[obj.where] = int(value)
                    self._show_units()

            self._background(lambda o=obj: drive.read(o), scaled)

    def _show_units(self) -> None:
        for obj, label, widgets in self._unit_labels:
            label.setText(self._unit(obj))
            for widget in widgets:
                widget.setToolTip(about(obj, self._unit(obj)))
        self._show_velocity_row()
        self._show_demand_row()
        self._show_target()
        self._show_speed_limits()
        self.settings_tab.show_scaling(self._units, self._si_velocity, self._scaling)

    def _show_speed_limits(self) -> None:
        """Each speed limit in the other's unit too, so they can be compared.

        0x607F is in the drive's velocity units and 0x6080 in rpm. Shown only
        where the drive says enough to convert -- 0x60A9, or the encoder
        resolution and velocity factor -- and not at all where its velocity
        units are rpm already.
        """
        if getattr(self, "settings_tab", None) is None:
            return  # still being built
        scale = cia402.rpm_per_velocity_unit(self._si_velocity, self._scaling)
        unit = self._unit(cia402.MAX_PROFILE_VELOCITY)
        profile = self.limit_in_other[cia402.MAX_PROFILE_VELOCITY.where]
        motor = self.limit_in_other[cia402.MAX_MOTOR_SPEED.where]
        if not scale or unit == "rpm":
            profile.setText("")
            motor.setText("")
            return
        profile_value = self.limits[cia402.MAX_PROFILE_VELOCITY.where].value()
        motor_value = self.limits[cia402.MAX_MOTOR_SPEED.where].value()
        profile.setText(f"= {amount(profile_value * scale)} rpm")
        motor.setText(f"= {amount(motor_value / scale)} {unit}")
        source = "0x60A9" if self._si_velocity else "0x608F and 0x6096"
        for label in (profile, motor):
            label.setToolTip(f"Worked out from {source}.")

    def _read_supported_modes(self) -> None:
        """Ask 0x6502 which modes this drive has, and offer only those."""
        self._show_modes(None)  # until it answers, offer them all
        drive = self._quietly()
        if drive is None or not self._has(cia402.SUPPORTED_MODES):
            return

        def done(value, error) -> None:
            if not self._went_wrong(cia402.SUPPORTED_MODES, error):
                self._show_modes(cia402.modes_in(int(value)))

        self._background(lambda: drive.read(cia402.SUPPORTED_MODES), done)

    def _show_modes(self, supported: set[int] | None) -> None:
        """Rebuild the mode list, keeping what was chosen if it survives."""
        chosen = self.mode_box.currentData()
        self.mode_box.blockSignals(True)
        self.mode_box.clear()
        for number, name in sorted(cia402.MODES.items()):
            # No mode is always offered: writing 0 is how a drive is told
            # to be in none of them, which is not something 0x6502 lists.
            if supported is None or number == 0 or number in supported:
                self.mode_box.addItem(f"{number}  {name}", number)
        at = self.mode_box.findData(chosen)
        self.mode_box.setCurrentIndex(max(at, 0))
        self.mode_box.blockSignals(False)
        self.mode_box.setToolTip(MODE_TIP if supported is None else MODE_SUPPORTED_TIP)

    # --- settings ------------------------------------------------------------------------
    def _on_tab(self, index: int) -> None:
        """The Settings tab shown: this drive's settings read, the first time."""
        self.settings_bar.setVisible(index != 0)
        if index != 0 and not self.settings_tab.read_once:
            self.settings_tab.read_all(quietly=True)

    def show_settings_changes(self) -> None:
        """A settings tab with changes not yet written says so in its title."""
        titles = getattr(self, "_tab_titles", None)
        if titles is None:
            return  # still being built
        for page in range(len(self.settings_tab.pages)):
            at = page + 1
            changed = self.settings_tab.changed_on(page)
            self.tabs.setTabText(at, f"{titles[at]} \u2022" if changed else titles[at])

    # --- the bits the profile leaves to the maker ----------------------------------------
    def _maker_bits(self) -> int:
        """The ticked manufacturer bits, as a word to hold in a controlword.

        Held in every controlword this pane writes, the closing halt
        included. Some drives will not act on anything without one of these
        set, so a bit dropped from the one write that stops the machine
        would be worse than a bit that was never offered.
        """
        return cia402.mask_of(bit for bit, box in self.maker_control.items() if box.isChecked())

    def _drive(self) -> DeviceDrive | None:
        device = self._device()
        if device is None or not device.available():
            self.app.warn("No drive selected, or it cannot be reached.")
            return None
        return DeviceDrive(device)

    # --- reading it ------------------------------------------------------------------------
    def _set_polling(self, on: bool) -> None:
        if on and self.node.currentData() is None:
            self.app.warn("No drive selected, or it cannot be reached.")
            self.poll.setChecked(False)
            return
        if on:
            self.poller.set_objects(obj.where for obj in cia402.watched(self.mode))
            self.poller.start(self.hz.value())
        else:
            self.poller.stop()
            self._show_state()

    def _read_one(self, index: int, sub: int) -> None:
        drive = self._quietly()
        obj = next((o for o in cia402.watched(self.mode) if o.where == (index, sub)), None)
        # An object this drive's EDS does not list is not asked for: the
        # answer would be an abort code, many times a second, and the line
        # on screen already says the file has no such object.
        if drive is None or obj is None or not self._has(obj):
            self.poller.answered(index, sub)
            return

        def done(value, error) -> None:
            if not self._went_wrong(obj, error):
                self._took(obj, value)
            self.poller.answered(index, sub)

        self._background(lambda: drive.read(obj), done)

    def _quietly(self) -> DeviceDrive | None:
        """The drive, without saying anything if there is not one.

        Polling asks many times a second, and a warning per attempt would fill
        the Event Log with one fact.
        """
        device = self._device()
        return DeviceDrive(device) if device is not None and device.available() else None

    def _went_wrong(self, obj: Object, error) -> bool:
        """Say that a read failed, once, and answer whether it did.

        An SDO that aborts while polling used to be dropped in silence:
        the value on screen simply stopped changing, which reads as a
        drive holding steady rather than as a drive not answering. Now it
        is reported -- but once, and again only after that object has
        answered, because ten aborts a second is one fact told over and
        over.
        """
        if error is None:
            self._complained.discard(obj.where)
            return False
        if self._note_absent(obj, error):
            return True  # greyed, and said once in the log: not a fault to warn of
        if obj.where not in self._complained:
            self._complained.add(obj.where)
            self.app.warn(f"{obj.name} (0x{obj.index:04X} sub {obj.sub}): {error}")
        return True

    def _read_back(self, obj: Object) -> None:
        """Read one object again after writing to the drive.

        So the screen says what happened rather than what was asked: a
        drive is free to refuse a mode, or to take a moment over it, and
        either way what it reports is the answer.
        """
        drive = self._quietly()
        if drive is None:
            return

        def done(value, error) -> None:
            if not self._went_wrong(obj, error):
                self._took(obj, value)

        self._background(lambda: drive.read(obj), done)

    def _took(self, obj: Object, value: int) -> None:
        self._read_something = True
        # By where the object is rather than by which object it is. This file
        # can be loaded twice over -- once as part of pycangui, once as the
        # installed copy of itself -- and two constants describing 0x6041 are
        # equal without being the same one.
        if obj.where == cia402.STATUSWORD.where:
            self.statusword = int(value)
            self._show_state()
            self._ask_why()
        elif obj.where == cia402.MODE_DISPLAY.where:
            was, self.mode = self.mode, int(value)
            self.mode_now.setText(f"in {cia402.mode_name(self.mode)}")
            self._show_target()
            if (was == 2) != (self.mode == 2):
                self._show_velocity_row()
            if was != self.mode:
                self._show_demand_row()
                self._show_rpdo_conflicts()  # the target it writes changed
        elif obj.where == cia402.DIGITAL_INPUTS.where:
            active = cia402.inputs_of(int(value))
            self.inputs.setText(", ".join(active) if active else "none active")
        elif obj.where == cia402.VL_VELOCITY_ACTUAL.where:
            self._velocity_row[1].setText(f"{int(value):,}")
            self._to_signals(obj, value)
        elif (demand := cia402.DEMAND_FOR.get(self.mode)) is not None and obj.where == demand.where:
            self._demand_row[1].setText(f"{int(value):,}")
            self._to_signals(obj, value)
        elif (label := self.actuals.get(obj.where)) is not None:
            label.setText(f"{int(value):,}")
            if (real := self.in_real_units.get(obj.where)) is not None:
                amount_, unit = self._in_real_units(obj, int(value))
                real.setText("" if amount_ is None else f"= {amount(amount_)} {unit}")
            self._to_signals(obj, value)

    def _in_real_units(self, obj: Object, value: int) -> tuple[float | None, str]:
        """Torque in N m, or current in A, from per mille of the motor's rating."""
        rating, unit = RATED_BY[obj.where]
        return cia402.of_rated(value, self._scaling.get(rating.where)), unit

    def _to_signals(self, obj: Object, value: int) -> None:
        """A polled value into Signals and Plot, under the drive, to plot and
        share like any other: demand against actual, say, while tuning. Only
        while polling, as custom panes do -- a value read once is a reading,
        not a series."""
        if not self.poller.running:
            return
        group = self._label()
        self.app.signal(group, obj.name, int(value), self._unit(obj))
        if obj.where in RATED_BY:
            real, unit = self._in_real_units(obj, int(value))
            if real is not None:
                self.app.signal(group, f"{obj.name} ({unit})", real, unit)

    def _shown_in(self, where: tuple[int, int]) -> Object:
        """The object a row of actual values shows in the present mode."""
        if where == cia402.VELOCITY_ACTUAL.where and self.mode == 2:
            return cia402.VL_VELOCITY_ACTUAL
        return next(obj for obj in cia402.WATCHED if obj.where == where)

    def _show_velocity_row(self) -> None:
        """Velocity mode's own speed (0x6044, rpm) in velocity mode, 0x606C otherwise.

        Shown in the units the target is set in, from the object a drive in
        that mode keeps: one may not have 0x606C at all.
        """
        obj = self._shown_in(cia402.VELOCITY_ACTUAL.where)
        name, value, unit = self._velocity_row
        name.setText(f"{obj.name}:")
        unit.setText(self._unit(obj))
        for widget in (name, value, unit):
            widget.setToolTip(about(obj, self._unit(obj)))
        value.setText("--" if self._has(obj) else self._missing_text(obj))
        poller = getattr(self, "poller", None)  # not yet, while the pane is being built
        if poller is not None and poller.running:
            poller.set_objects(o.where for o in cia402.watched(self.mode))

    def _show_demand_row(self) -> None:
        """The demand of the mode the drive is in, or that it has none."""
        obj = cia402.DEMAND_FOR.get(self.mode)
        name, value, unit = self._demand_row
        if obj is None:
            name.setText("Demand:")
            value.setText("--")
            unit.setText("")
            tip = NO_DEMAND_TIP.format(mode=cia402.mode_name(self.mode))
        else:
            name.setText(f"{obj.name}:")
            value.setText("--" if self._has(obj) else self._missing_text(obj))
            unit.setText(self._unit(obj))
            tip = f"{about(obj, self._unit(obj))}\n{DEMAND_TIP}"
        for widget in (name, value, unit):
            widget.setToolTip(tip)
        poller = getattr(self, "poller", None)  # not yet, while the pane is being built
        if poller is not None and poller.running:
            poller.set_objects(o.where for o in cia402.watched(self.mode))

    # --- why it faulted ----------------------------------------------------------------
    def _ask_why(self) -> None:
        """Read 0x603F once as the drive gets to Fault, and say what it says.

        Once per fault rather than every poll: the code does not change while
        the fault lasts, and it is cleared from the screen when the fault is.
        """
        if not cia402.is_faulted(self.statusword):
            self._asked_why = False
            self.error_code.hide()
            return
        if self._asked_why or not self._has(cia402.ERROR_CODE):
            return
        drive = self._quietly()
        if drive is None:
            return
        self._asked_why = True

        def done(value, error) -> None:
            if self._went_wrong(cia402.ERROR_CODE, error):
                return
            if cia402.is_faulted(self.statusword):  # not reset while it was asked
                self.error_code.setText(error_text(int(value), self.app.emcy_text(int(value))))
                self.error_code.show()

        self._background(lambda: drive.read(cia402.ERROR_CODE), done)

    def _on_rate(self, requested: float, achieved: float) -> None:
        # Polling starting or stopping changes what the banner is entitled to
        # say, not only what the rate label says.
        self._show_banner()
        self.rate.setText(self.poller.rate_text())

    # --- saying what it is ------------------------------------------------------------------
    def _show_state(self) -> None:
        if not self._read_something:
            self.state.setText("Not read yet")
            self.flags.setText("Tick Poll, or press one of the commands below.")
            self.raw.setText("")
            self.maker_status.setText(MAKER_NOT_READ)
            for button in (self.enable, self.disable, self.quick_stop, self.reset):
                button.setEnabled(True)
            return
        state = cia402.state_of(self.statusword)
        self.state.setText(state)
        flags = cia402.flags_of(self.statusword, self.mode)
        self.flags.setText(", ".join(flags) if flags else "no flags set")
        self.raw.setText(f"Statusword 0x{self.statusword:04X}")
        maker = cia402.bits_set(self.statusword)
        self.maker_status.setText(maker_bits(maker))
        faulted = cia402.is_faulted(self.statusword)
        self.enable.setEnabled(not cia402.is_enabled(self.statusword))
        self.quick_stop.setEnabled(cia402.is_enabled(self.statusword))
        self.reset.setEnabled(faulted)
        self.disable.setEnabled(state != "Switch on disabled")
        self._show_target()  # whether a target can be applied depends on this too
        self._show_banner()

    def _show_banner(self) -> None:
        """Say loudly when a motor is live, and say when that is only a memory.

        The distinction is the point. A drive that was enabled when it was last
        read may have been stopped by something else since, and a banner that
        went on asserting the old answer would be worse than no banner: it would
        be a confident statement about equipment nobody is watching.
        """
        node = self._label()
        if not cia402.is_enabled(self.statusword):
            self.banner.hide()
            return
        said = DEMANDING if self.poller.running else STALE
        self.banner.setText(said.format(node=node))
        self.banner.show()

    def _show_target(self) -> None:
        allowed, why = cia402.can_set_target(self.mode, self._cycled())
        obj = cia402.TARGET_FOR.get(self.mode)
        self.target.setEnabled(allowed)
        self.set_target.setEnabled(allowed)
        # Only in profile position or homing, and only while the drive is
        # enabled: making the edge writes the enable controlword, so from
        # anywhere else this button would enable the drive without asking.
        homing = self.mode == 6
        self.apply_target.setText("Start homing" if homing else "Go")
        self.apply_target.setToolTip(HOME_TIP if homing else GO_TIP)
        self.apply_target.setEnabled(self.mode in (1, 6) and cia402.is_enabled(self.statusword))
        self.go_options.setVisible(self.mode == 1)
        if homing:
            said = cia402.homing_status(self.statusword) if self._read_something else ""
            self.target_note.setText(f"{said}. {HOMING_NOTE}" if said else HOMING_NOTE)
        elif allowed and obj is not None:
            self.target_note.setText(f"{obj.name} (0x{obj.index:04X}), in {self._unit(obj)}.")
        else:
            self.target_note.setText(why)
        acts_at_once = allowed and self.mode != 1
        self.go_note.setText(GO_ELSEWHERE if acts_at_once else "")

    # --- doing something to it -----------------------------------------------------------------
    def _apply_target(self) -> None:
        """Go in profile position, with its options; Start homing in homing."""
        mode = self.mode
        if mode == 6:
            self._command(lambda: cia402.steps_to_home(mode, self.statusword))
            return
        options = (cia402.RELATIVE if self.relative.isChecked() else 0) | (
            cia402.CHANGE_IMMEDIATELY if self.immediately.isChecked() else 0
        )
        self._command(lambda: cia402.steps_to_apply_target(mode, self.statusword, options))

    def _enable(self) -> None:
        """The one command with a question in front of it."""
        device = self._device()
        if device is None:
            self.app.warn("No drive selected, or it cannot be reached.")
            return
        agreed = self.app.confirm.ask(
            self,
            f"cia402.enable.{device.key}",
            ENABLE_TITLE,
            ENABLE_TEXT.format(node=device.label),
        )
        if agreed:
            self._command(lambda: cia402.steps_to_enable(self.statusword))

    def _command(self, plan) -> None:
        """Read where the drive actually is, then work out what to write.

        The statusword is read again rather than taken from the last poll.
        Which writes a command needs *is* the state, so planning from a value
        read thirty seconds ago -- or, with polling switched off, from one
        never read at all -- is planning from a guess, and the guess would be
        that a drive nobody has asked is in the state whose statusword is zero.

        The refusals are the interesting half: a drive still reacting to a
        fault, or one whose statusword matches no state the profile has, is a
        drive that would ignore the command rather than obey it -- and a button
        that appears to work and does nothing is worse than one that says why
        it will not.
        """
        drive = self._drive()
        if drive is None or self._busy:
            return
        stops = self._stops

        def planned(value, error) -> None:
            self._busy = False
            if not self._still(stops):
                return
            if error:
                self._report("Command", [("Reading the statusword", error)])
                return
            self._took(cia402.STATUSWORD, value)
            try:
                steps = plan()
            except ValueError as exc:
                self._report("Command", [("Not sent", exc)])
                return
            if not steps:
                self.app.log(f"{cia402.state_of(self.statusword)} already; nothing to write.")
                return
            self._run(steps)

        self._busy = True
        self._background(lambda: drive.read(cia402.STATUSWORD), planned)

    def _run(self, steps) -> None:
        """Write a sequence of controlwords, off the GUI thread.

        The steps are worked out from the statusword this pane last read, so a
        drive that has moved on since will be walked from where it was. That is
        the case the state machine copes with by design: every one of these
        writes is a command rather than a transition, and a drive already in the
        state a command asks for stays in it.
        """
        drive = self._drive()
        if drive is None or self._busy or not steps:
            return

        held = self._maker_bits() | cia402.operation_bits(self.mode)
        stops = self._stops

        def job():
            for step in steps:
                if not self._send(stops, drive, cia402.CONTROLWORD, step.controlword | held):
                    return None
                # The next step is valid only from where this one leads.
                status = lambda: drive.read(cia402.STATUSWORD)  # noqa: E731
                if not cia402.wait_for(status, step, lambda: self._still(stops)):
                    return None
            return steps[-1].what

        def done(_last, error) -> None:
            self._busy = False
            if not self._still(stops):
                return
            if error:
                failed = getattr(error, "step", steps[0])  # the step the drive did not follow
                self._report("Command", [(failed.what, error)])
                return
            self.app.log(", ".join(step.what for step in steps))
            self._read_statusword()

        self._busy = True
        self._background(job, done)

    def _read_statusword(self) -> None:
        """After a command, so the screen says what happened rather than what was asked."""
        self._read_back(cia402.STATUSWORD)

    def _set_mode(self) -> None:
        """Write 0x6060, then read 0x6061 to see whether the drive took it.

        The mode on screen comes from 0x6061, which only polling was
        reading -- so with polling off, setting the mode changed nothing
        visible and the target box went on offering whatever the last mode
        allowed. A drive is also free to refuse a mode or to take a moment
        over it, and the mode display is the only thing that knows.
        """
        self._write(
            cia402.MODE,
            self.mode_box.currentData(),
            then=lambda: self._read_back(cia402.MODE_DISPLAY),
        )

    def _write_target(self) -> None:
        obj = cia402.TARGET_FOR.get(self.mode)
        allowed, why = cia402.can_set_target(self.mode, self._cycled())
        if obj is None or not allowed:
            self._report("Target", [("Not written", why)])
            return
        word = cia402.word_after_target(self.mode, self.statusword)
        if word is None:
            self._write(obj, self.target.value())
            return
        # Halt off, and the ramp on in velocity mode: see word_after_target.
        word |= self._maker_bits()

        def release() -> None:
            self._write(cia402.CONTROLWORD, word, then=self._read_statusword)

        self._write(obj, self.target.value(), then=release)

    def _write(self, obj: Object, value: int, then=None) -> None:
        """One write, and whatever has to be read back afterwards.

        ``then`` runs on the GUI thread once the drive has taken the
        write, and not at all if it refused.
        """
        drive = self._drive()
        if drive is None or self._busy:
            return
        try:
            cia402.encode(obj, value)  # refused here rather than wrapped by the drive
        except ValueError as exc:
            self._report(f"Writing {obj.name}", [(obj.name, exc)])
            return

        stops = self._stops

        def job() -> None:
            self._send(stops, drive, obj, value)

        def done(_result, error) -> None:
            self._busy = False
            if not self._still(stops):
                return
            if error:
                self._note_absent(obj, error)
                self._report(f"Writing {obj.name}", [(obj.name, error)])
                return
            self.app.log(f"{obj.name} = {value}")
            if then is not None:
                then()

        self._busy = True
        self._background(job, done)

    def _still(self, stops: int) -> bool:
        """Whether no stop has been sent since a command noted ``stops``.

        A command is often more than one write: a target, then the controlword
        that takes the halt off; a statusword read, then the steps to enable.
        The stop goes there and then, on the GUI thread, while the rest of such
        a command may still be queued, or waiting for the GUI thread to send
        it. Sent after the stop, the rest would undo it -- the halt taken off,
        or the drive enabled again -- so it is not sent. Checked again before
        each write on the worker, together with the write (``_send``), so
        none comes after the stop.
        """
        return stops == self._stops

    def _send(self, stops: int, drive, obj: Object, value: int) -> bool:
        """Write for a command, unless a stop has been made since it began.

        The check and the write are one step, which a stop waits for: checked
        and then written apart, a stop made between the two -- on the GUI
        thread, as the window closes -- was followed by the write, and a halt
        it had just set was taken off again.
        """
        with self._sending:
            if not self._still(stops):
                return False
            drive.write(obj, value)
            return True

    # --- and stopping when nobody is looking ------------------------------------------------
    def set_visible_to_user(self, on: bool) -> None:
        """Put the drive down when the pane is put away.

        Two things, and the second is the one that matters. Polling stops
        because every read is a round trip on somebody's bus and a pane nobody
        can see is a pane with no reader. The *demand* stops because it would
        not otherwise: a drive holds the last controlword and target it was
        given and goes on acting on them, so a window that commanded motion and
        then went away has left a motor turning with nobody watching the screen
        that says so.

        The same rule the transmit panes follow. Out of sight is not a reason
        to go on sending.
        """
        if on:
            return
        if self.poller.running:
            self.poll.setChecked(False)
        self.stop_demand()

    def stop_all(self) -> None:
        """Stop all: the demand taken away and polling unticked, for good."""
        self.stop_demand(why=STOPPING_ALL)
        self.poll.setChecked(False)

    def set_paused(self, on: bool) -> None:
        """pycangui's own traffic paused -- a flash, most likely -- or going again.

        Polling waits, and with nothing reading the drive a demand running is
        a motor turning with nobody watching it, so the drive is put in the
        same safe state as when the pane closes. Not given back when the
        pause lifts: setting a drive moving again is asked for, never assumed.
        """
        self.poller.set_paused(on)
        if on:
            self.stop_demand(why=PAUSING)

    def stop_demand(self, background: bool = True, why: str = CLOSING) -> None:
        """Halt the drive and take back a rate demand, if it is running at all.

        ``background`` is false when the tool itself is closing. The writes then
        go on the GUI thread, because the worker is about to be shut down and a
        safety stop handed to a queue that never runs is worse than none: it
        would look like one. A close that pauses for an SDO timeout is a fair
        price.
        """
        # First, and even with nothing to write: whatever a command still had
        # to send would undo the stop, or start what it has just put down.
        # Under the lock, so a command's write already going finishes first,
        # and the stop's writes come after it.
        with self._sending:
            self._stops += 1
        node = self._label()
        writes = cia402.stop_writes(self.mode, self.statusword, self.disable_too.isChecked())
        if not writes:
            return  # not driving anything, as far as anything here knows
        drive = self._quietly()
        if drive is None:
            self.app.error(COULD_NOT_STOP.format(node=node, why="it can no longer be reached"))
            return

        held = self._maker_bits()

        def job():
            for obj, value in writes:
                drive.write(obj, value | held if obj.where == cia402.CONTROLWORD.where else value)

        def done(_result, error) -> None:
            if error:
                self.app.error(COULD_NOT_STOP.format(node=node, why=error))
                return
            self.app.log(STOPPED.format(node=node, why=why))
            # What it is doing now is no longer known: the pane is going, and
            # the next thing to read it should read it rather than trust this.
            self.statusword = 0
            self._read_something = False
            self._show_state()

        if background:
            self._background(job, done)
            return
        try:
            job()
        except Exception as exc:  # a bus that has already gone, most likely
            done(None, exc)
        else:
            done(None, None)

    def _check_reach(self, device) -> None:
        """Say so, once, if the device went out of reach with the drive enabled.

        A device that said ``leaving`` first has had its demand taken away
        already, so it only comes to this if that stop failed. A CAN bus
        closing is said by ``_on_bus_lost``.
        """
        if device is None or device.available():
            self._gone_said = False
        elif cia402.is_enabled(self.statusword) and not self._gone_said:
            self._gone_said = True
            self.app.error(GONE.format(node=device.label))

    def _on_bus_lost(self) -> None:
        """Say the thing that cannot be done anything about.

        There is no write to make -- the bus is what has gone -- so the only
        honest response is to state it: the drive is still doing what it was
        told, and nothing in this window can reach it now.
        """
        if cia402.is_enabled(self.statusword) and not self._gone_said:
            self._gone_said = True
            self.app.error(BUS_GONE.format(node=self._label()))
        if self.poller.running:
            self.poll.setChecked(False)


def register(app) -> None:
    """Every way this pane can go away has to take the demand with it.

    Four of them, and missing any one leaves a motor turning with nothing on
    screen to say so: put away, closed for good, unloaded with the plugin, and
    the whole tool closing. The first three are the pane facade's business and
    the last is the window's, which is why the plugin API grew a hook for it.
    """
    app.add_pane(
        "main",
        TITLE,
        lambda _name: MotorView(app),
        area="right",
        shutdown=lambda view: view.stop_demand(background=False),
    )

    def the_pane():
        """The pane, if it is open: by plugin API 4 where pycangui has it."""
        if hasattr(app, "pane"):
            return app.pane("main")
        return app.panes.view(f"{app.plugin}:main")

    def shown(_pane: str, on: bool) -> None:
        if (view := the_pane()) is not None:
            view.set_visible_to_user(on)

    def closing() -> None:
        if (view := the_pane()) is not None:
            view.stop_demand(background=False)

    app.on_pane_shown(shown)
    app.on_closing(closing)

    def paused(on: bool) -> None:
        if (view := the_pane()) is not None:
            view.set_paused(on)

    def stop_all() -> None:
        if (view := the_pane()) is not None:
            view.stop_all()

    app.on_pause(paused)
    app.on_stop_all(stop_all)
