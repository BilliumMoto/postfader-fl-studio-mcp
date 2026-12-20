#!/usr/bin/env python3
"""Tests for running the user's Piano Roll scripts (fl_studio_mcp/piano_roll_scripts.py).

`FakeStudio` joins the real server module to the real FL Studio script: calls go
through that script's own dispatch, over the fake FL modules in tests/fakefl. It
adds FL's windows and a Piano Roll script that opens a dialog.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "fakefl"))
sys.path.insert(0, os.path.join(ROOT, "fl_studio_mcp", "_bridge"))
sys.path.insert(0, ROOT)
os.environ.pop("FL_BRIDGE_ENABLE_WRITES", None)

import _state  # noqa: E402
import device_UniversalBridge as bridge  # noqa: E402
import midi  # noqa: E402
import ui  # noqa: E402

from fl_studio_mcp import mcp_server  # noqa: E402
from fl_studio_mcp import piano_roll_scripts as prs  # noqa: E402
from fl_studio_mcp.bridge_client import BridgeCommandError, BridgeError  # noqa: E402
from fl_studio_mcp.verified_writer import VerifiedWritesUnavailable  # noqa: E402

SCRIPT = "edit_notes"
IDS = ["%016x" % n for n in range(1, 30)]
MENU_HANDLE = 100


class FakeStudio:
    """FL Studio with one Piano Roll script. Also the server's bridge client and Windows API."""

    transport = "midi"

    def __init__(self, folder: Path):
        _state.reset()
        _state.PIANO_ROLL_MENU = ["Open...", SCRIPT, "Quantize"]
        bridge._jobs[:] = []
        bridge._piano_roll_menu_since = None
        bridge._project_loading = False
        bridge.LEAN_WRITES_ENABLED = True
        self.pid = int(bridge.SESSION_FINGERPRINT[:16], 16)
        self.folder = folder
        self.now = 1000.0
        self.windows = {1: prs.MAIN_WINDOW}
        self.titles = {}        # A title of None: FL Studio doesn't answer.
        self.keys = []          # (window class, key) in order.
        self.notes = {}         # (pattern, channel) -> the runs whose edits stayed.
        self.calls = []
        self.arguments = []
        self.run_id = None
        self.confirming = False
        self.opens_at = None
        # What a test can change.
        self.make_title = lambda run_id: "%s %s ok |rest" % (SCRIPT, run_id)
        self.on_call = lambda command: None
        self.on_tick = lambda: None
        self.dialog_closes = True
        self.user_click = None  # (seconds, accept): the dialog ignores keys and the user clicks then.
        self.dialog_delay = 0.0

    # -- the bridge client

    def call(self, command, **arguments):
        self.calls.append(command)
        self.arguments.append(arguments)
        self.on_call(command)
        answer = bridge._dispatch({"id": 1, "cmd": command, "args": arguments})
        if isinstance(answer, bridge._Job):
            bridge._jobs[:] = [answer]
            sent = []
            with mock.patch.object(bridge, "_transport", types.SimpleNamespace(
                    alive=lambda handle: True, respond=lambda handle, value: sent.append(value))):
                while not sent:
                    bridge._advance_jobs()
            answer = sent[0]
        if not answer["ok"]:
            raise BridgeCommandError(answer["error"])
        return answer["result"]

    # -- the clock

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.on_tick()
        if self.opens_at is not None and self.now >= self.opens_at:
            self.opens_at = None
            self.open_dialog()

    # -- Windows

    def visible(self, pid):
        assert pid == self.pid
        found = dict(self.windows)
        if ui.isInPopupMenu():
            found[MENU_HANDLE] = prs.MENU_WINDOW
        return found

    def title(self, window):
        return self.titles.get(window, "")

    def is_open(self, window):
        return window in self.visible(self.pid)

    def post_key(self, window, key):
        name = self.visible(self.pid).get(window)
        if name is None:
            return False
        self.keys.append((name, key))
        if name == prs.MENU_WINDOW:
            chosen = _state.PIANO_ROLL_MENU[_state.MENU_POSITION]
            ui.closeActivePopupMenu()
            if chosen == SCRIPT:
                # A Piano Roll script reads its files when it starts.
                self.start_script((self.folder / prs.MARKER_NAME).read_text())
                if self.dialog_delay:
                    self.opens_at = self.now + self.dialog_delay
                else:
                    self.open_dialog()
        elif self.user_click is not None:
            seconds, accept = self.user_click
            first_key = self.now

            def click():
                if self.now >= first_key + seconds:
                    self.user_click, self.on_tick = None, lambda: None
                    self.close_dialog(window, accept)
            if self.on_tick.__name__ != "click":  # A second key doesn't delay the user.
                self.on_tick = click
        elif self.dialog_closes:
            self.close_dialog(window, accept=key == "enter")
        return True

    def start_script(self, marker):
        self.run_id = marker.split('"')[1]
        self.confirming = "CONFIRMING = True\n" in marker

    def open_dialog(self):
        window = 200 + len(self.titles)
        self.windows[window] = prs.SCRIPT_DIALOG
        self.titles[window] = self.make_title(self.run_id)
        self.target = (_state.CURRENT_PATTERN, _state.PIANO_ROLL_CHANNEL)

    def close_dialog(self, window, accept):
        del self.windows[window]
        if accept and not self.confirming:
            self.notes.setdefault(self.target, []).append(self.run_id)

    def dialogs(self):
        return [window for window, name in self.windows.items() if name == prs.SCRIPT_DIALOG]


def select_only(*indices):
    for number, channel in enumerate(_state.CHANNELS):
        channel.selected = number in indices


class PianoRollTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        environment = mock.patch.dict(os.environ, {
            prs.SCRIPTS_SETTING: "other; %s" % SCRIPT, prs.FOLDER_SETTING: str(self.folder)})
        environment.start()
        self.addCleanup(environment.stop)
        self.addCleanup(setattr, bridge, "LEAN_WRITES_ENABLED", False)
        self.studio = FakeStudio(self.folder)

    def run_for(self, number=0, channel=1, pattern=2, accept="auto", **fields):
        return prs.PianoRollRun(**{
            "run_id": IDS[number], "pattern": pattern, "channel": channel, "accept": accept,
            "keep_title": "%s %s ok |" % (SCRIPT, IDS[number]), "confirm": accept != "never", **fields})

    def user_closes(self, number, accept):
        """The user closes the dialog of one run before the server does."""
        def on_call(command):
            if command == "piano_roll.state" and self.studio.dialogs() and self.studio.run_id == IDS[number]:
                self.studio.close_dialog(self.studio.dialogs()[0], accept)
                self.studio.on_call = lambda command: None
        self.studio.on_call = on_call

    def execute(self, *runs, name=SCRIPT):
        def writable(_):
            return types.SimpleNamespace(session_fingerprint=bridge.SESSION_FINGERPRINT)

        return prs.PianoRollScriptRunner(
            name, list(runs), client=self.studio, windows=self.studio, require_writable=writable,
            clock=self.studio.clock, sleep=self.studio.sleep).execute()

    def outcomes(self, report):
        return [run.outcome for run in report.runs]


class RunTest(PianoRollTest):
    """Tested feature: one call runs the allowed script once per target and confirms each edit.
    Check: call the runner and compare its report, the targets the script's edits stayed in,
        the saved titles and the keys sent.
    Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock;
        the server's write mode check always passes.
    Test would be deprecated if: the server no longer starts Piano Roll scripts.
    """

    def test_several_targets_each_confirmed_and_view_restored(self):
        """Check: three targets, the last one in another pattern, with two channels selected and
        the Piano Roll hidden before the call; both come back afterwards."""
        select_only(0, 2)
        report = self.execute(
            self.run_for(0, channel=1), self.run_for(1, channel=2), self.run_for(2, channel=1, pattern=3))
        self.assertTrue(report.completed, report)
        self.assertEqual(self.outcomes(report), ["finished"] * 3)
        self.assertTrue(all(run.confirming_run for run in report.runs))
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]], (2, 2): [IDS[1]], (3, 1): [IDS[2]]})
        self.assertEqual(report.runs[0].title_start, "%s %s ok" % (SCRIPT, IDS[0]))
        # So that no command reaches a project loaded during the call.
        for command, arguments in zip(self.studio.calls, self.studio.arguments):
            if command in ("piano_roll.open", "piano_roll.highlight_script", "piano_roll.restore_view"):
                self.assertEqual(arguments["session_fingerprint"], bridge.SESSION_FINGERPRINT)
        for number in range(3):
            for suffix in (prs.RUN_SUFFIX, prs.CONFIRM_SUFFIX):
                saved = (self.folder / (IDS[number] + suffix)).read_text(encoding="utf-8")
                self.assertEqual(saved, "%s %s ok |rest" % (SCRIPT, IDS[number]))
        self.assertTrue(report.view_restored)
        self.assertEqual([c.selected for c in _state.CHANNELS], [True, False, True])
        self.assertEqual(_state.CURRENT_PATTERN, 1)
        self.assertNotIn(midi.widPianoRoll, _state.VISIBLE_WINDOWS)
        self.assertFalse((self.folder / prs.MARKER_NAME).exists())

    def test_visible_piano_roll_is_opened_again(self):
        """Check: the Piano Roll was open before the call and the run's target hid it; it shows
        afterwards, on the channel selected before."""
        ui.openEventEditor(midi.REC_Chan_PianoRoll, midi.EE_PR)
        hide = lambda command: command == "piano_roll.restore_view" and ui.hideWindow(midi.widPianoRoll)  # noqa: E731
        self.studio.on_call = hide
        self.assertTrue(self.execute(self.run_for()).view_restored)
        self.assertIn(midi.widPianoRoll, _state.VISIBLE_WINDOWS)
        self.assertEqual(_state.PIANO_ROLL_CHANNEL, 0)

    def test_view_that_does_not_come_back(self):
        """Check: FL doesn't go back to the first pattern; the edits stand and the report says the
        view isn't restored."""
        jump = bridge.patterns.jumpToPattern
        with mock.patch.object(bridge.patterns, "jumpToPattern", lambda index: index != 1 and jump(index)):
            report = self.execute(self.run_for())
        self.assertTrue(report.completed)
        self.assertFalse(report.view_restored)

    def test_opens_the_target_even_when_it_is_already_selected(self):
        """Check: the target channel is selected but the open Piano Roll shows another one, as
        FL allows; the edit still lands in the target."""
        select_only(1)
        _state.CURRENT_PATTERN = 2
        ui.openEventEditor(2 * 1024 + midi.REC_Chan_PianoRoll, midi.EE_PR)
        self.execute(self.run_for(channel=1))
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})

    def test_never_accept_keeps_nothing(self):
        """Check: a run that only reads is cancelled once, without a confirming run."""
        report = self.execute(self.run_for(accept="never"))
        self.assertEqual(self.outcomes(report), ["finished"])
        self.assertTrue(report.completed)
        self.assertEqual(self.studio.notes, {})
        self.assertEqual(self.studio.keys, [(prs.MENU_WINDOW, "enter"), (prs.SCRIPT_DIALOG, "escape")])

    def test_dialog_that_opens_late_still_counts(self):
        """Check: a dialog that takes most of DIALOG_SECONDS to open is used as usual."""
        self.studio.dialog_delay = prs.DIALOG_SECONDS * 0.8
        self.assertTrue(self.execute(self.run_for()).completed)

    def test_dialog_still_counts_when_fl_is_slow_to_answer(self):
        """Check: the menu stays open after Enter and the dialog, once open, can't give its title
        for a while; the run still goes as usual and closes the menu."""
        def title(run_id):
            _state.MENU_POSITION = 1
            return None

        def answer():
            for window in self.studio.dialogs():
                if self.studio.titles[window] is None and self.studio.now > 1000 + 2 * prs.STRANGER_SECONDS:
                    self.studio.titles[window] = "%s %s ok |" % (SCRIPT, self.studio.run_id)
        self.studio.make_title, self.studio.on_tick = title, answer
        report = self.execute(self.run_for())
        self.assertTrue(report.completed, report)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})
        self.assertFalse(ui.isInPopupMenu())

    def test_marker_that_cannot_be_deleted(self):
        """Check: another program holds the marker file; the run still closes its dialog."""
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            report = self.execute(self.run_for())
        self.assertTrue(report.completed, report)
        self.assertEqual(self.studio.dialogs(), [])

    def test_twenty_channels(self):
        """Check: twenty runs in one call leave one edit in each channel."""
        _state.CHANNELS.extend(_state.Channel("Extra %d" % n) for n in range(17))
        report = self.execute(*(self.run_for(n, channel=n) for n in range(20)))
        self.assertTrue(report.completed, report)
        self.assertEqual(len(self.studio.notes), 20)


class UserClickTest(PianoRollTest):
    """Tested feature: with accept="user" the server never accepts the dialog itself.
    Check: the user accepts, cancels or does nothing; compare the edits, outcome and keys sent.
    Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock;
        the server's write mode check always passes.
    Test would be deprecated if: the server stops offering accept="user".
    """

    def click(self, accept, also=lambda: None):
        """Close the first dialog as the user would, five seconds into the call."""
        started = self.studio.now

        def tick():
            if self.studio.dialogs() and self.studio.now > started + 5:
                self.studio.on_tick = lambda: None
                self.studio.close_dialog(self.studio.dialogs()[0], accept)
                also()
        self.studio.on_tick = tick

    def test_accepts_or_cancels(self):
        """Check: either click finishes the run and is confirmed."""
        for number, accept, notes in ((0, True, {(2, 1): [IDS[0]]}), (1, False, {})):
            with self.subTest(accept=accept):
                self.studio = FakeStudio(self.folder)
                self.click(accept)
                report = self.execute(self.run_for(number, accept="user"))
                self.assertEqual(self.outcomes(report), ["finished"])
                self.assertTrue(report.completed and report.runs[0].confirming_run)
                self.assertEqual(self.studio.notes, notes)
                self.assertNotIn((prs.SCRIPT_DIALOG, "enter"), self.studio.keys)

    def test_no_click_cancels_and_stops(self):
        """Check: after USER_SECONDS the dialog is cancelled, the confirming run still happens
        and the next run doesn't."""
        report = self.execute(self.run_for(0, accept="user"), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["finished", "not_run"])
        self.assertTrue(report.runs[0].confirming_run)
        self.assertIn("no click closed the dialog", report.stopped_because)
        self.assertEqual(self.studio.notes, {})
        self.assertGreaterEqual(report.seconds, prs.USER_SECONDS)

    def test_message_while_waiting_for_the_click(self):
        """Check: FL shows a message before the user clicked; the dialog is cancelled."""
        self.studio.on_tick = lambda: self.studio.dialogs() and self.studio.windows.update({900: prs.MESSAGE_WINDOW})
        report = self.execute(self.run_for(0, accept="user"))
        self.assertEqual((self.outcomes(report), self.studio.dialogs()), (["stopped"], []))
        self.assertIn("read it and close it", report.stopped_because)
        self.assertEqual(self.studio.notes, {})

    def test_message_after_the_click(self):
        """Check: the user accepts and the script's edit fails, so FL shows a message; the dialog did
        close, so the run counts as finished, and the report says to read the channel."""
        self.click(True, lambda: self.studio.windows.update({900: prs.MESSAGE_WINDOW}))
        report = self.execute(self.run_for(0, accept="user"), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["finished", "not_run"])
        self.assertIn("read it and close it; " + prs.READ_FIRST, report.stopped_because)

    def test_target_changed_with_the_click(self):
        """Check: the user accepts and selects another channel; the edit is confirmed on its own
        channel, then the call stops."""
        self.click(True, lambda: select_only(2))
        report = self.execute(self.run_for(0, accept="user"), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["finished", "not_run"])
        self.assertTrue(report.runs[0].confirming_run)
        self.assertIn("selected as the dialog closed", report.stopped_because)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})


class UserClosesFirstTest(PianoRollTest):
    """Tested feature: when the user closes a dialog that the server was about to close, the report
    claims nothing about the edit, and the confirming run can't add one.
    Check: the user accepts or cancels one dialog early; compare the report with the edits kept.
    Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock;
        the server's write mode check always passes.
    Test would be deprecated if: the user can no longer reach the dialogs.
    """

    def test_run(self):
        """Check: the user cancels or accepts an edit before the server accepts it, or clicks after
        a key the dialog ignored. Each way the run is finished, and its confirming run, whose title
        shows what stayed, is saved."""
        ways = (("before", lambda click: self.user_closes(0, click)),
                ("after the key", lambda click: setattr(self.studio, "user_click", (2.0, click))),
                ("after the second key", lambda click: setattr(
                    self.studio, "user_click", (prs.CLOSE_SECONDS + 1.0, click))))
        for name, user in ways:
            for click, notes in ((False, {}), (True, {(2, 1): [IDS[0]]})):
                with self.subTest(name, click=click), tempfile.TemporaryDirectory() as folder:
                    os.environ[prs.FOLDER_SETTING] = folder
                    self.studio = FakeStudio(Path(folder))
                    self.studio.make_title = lambda run_id: "%s %s ok |%d" % (
                        SCRIPT, run_id, len(self.studio.notes))
                    user(click)
                    report = self.execute(self.run_for(0))
                    self.assertTrue(report.completed, report)
                    self.assertEqual(self.outcomes(report), ["finished"])
                    self.assertEqual(self.studio.notes, notes)
                    self.assertEqual(
                        Path(folder, IDS[0] + prs.CONFIRM_SUFFIX).read_text()[-2:], "|%d" % click)

    def test_stopped_run(self):
        """Check: the user accepts an edit just as its title is unexpected, its title can't be read
        or the bridge fails; each report says the edit may be there."""
        def fail(command):
            if self.studio.dialogs():
                self.studio.close_dialog(self.studio.dialogs()[0], True)
                raise BridgeError("no answer")

        def unreadable(window, reads=[]):
            reads.append(window)
            if len(reads) < 2:
                return "%s %s ok |" % (SCRIPT, IDS[0])
            self.studio.close_dialog(window, True)
            return None
        for text, change in (
            ("other than the expected title", lambda: (
                setattr(self.studio, "make_title", lambda run_id: "%s %s refused |" % (SCRIPT, run_id)),
                self.user_closes(0, True))),
            ("no answer", lambda: setattr(self.studio, "on_call", fail)),
            ("couldn't be read", lambda: setattr(self.studio, "title", unreadable)),
        ):
            with self.subTest(text), tempfile.TemporaryDirectory() as folder:
                os.environ[prs.FOLDER_SETTING] = folder
                self.studio = FakeStudio(Path(folder))
                change()
                report = self.execute(self.run_for(0))
                self.assertEqual(self.outcomes(report), ["stopped"])
                self.assertIn(text, report.stopped_because)
                self.assertIn(prs.READ_FIRST, report.stopped_because)
                self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})

    def test_key_handled_late(self):
        """Check: FL is busy when the server's Enter arrives and closes the dialog only when it
        answers again; the run goes as usual."""
        close_dialog = self.studio.close_dialog
        waiting = []
        self.studio.close_dialog = lambda window, accept: waiting or waiting.append((window, accept))

        def answer(command):
            if waiting:
                close_dialog(*waiting.pop())
        self.studio.on_call = answer
        report = self.execute(self.run_for())
        self.assertTrue(report.completed, report)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})

    def test_second_key(self):
        """Check: the dialog ignores the first Enter; the second one accepts it."""
        post_key, ignored = self.studio.post_key, []

        def post(window, key):
            if (key, self.studio.windows.get(window)) == ("enter", prs.SCRIPT_DIALOG) and not ignored:
                ignored.append(window)
                return True
            return post_key(window, key)
        self.studio.post_key = post
        self.assertTrue(self.execute(self.run_for()).completed)
        self.assertEqual((len(ignored), self.studio.notes), (1, {(2, 1): [IDS[0]]}))

    def test_confirming_run(self):
        """Check: the user cancels an edit and then accepts its confirming run; no edit is made."""
        def close(command, seen=[]):
            for window in self.studio.dialogs():
                if command == "piano_roll.state" and window not in seen:
                    seen.append(window)
                    self.studio.close_dialog(window, accept=len(seen) == 2)
        self.studio.on_call = close
        report = self.execute(self.run_for(0))
        self.assertTrue(report.completed and report.runs[0].confirming_run, report)
        self.assertEqual(self.studio.notes, {})


class StopTest(PianoRollTest):
    """Tested feature: the call stops at the first run that doesn't go as asked, keeps no edit it
    can't vouch for, leaves nothing open, and says what did and didn't run.
    Check: make the second of three runs go wrong in one way at a time.
    Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock;
        the server's write mode check always passes.
    Test would be deprecated if: the runner no longer stops at the first problem.
    """

    def three(self, **fields):
        return self.execute(self.run_for(0), self.run_for(1, channel=2, **fields), self.run_for(2))

    def check_stopped(self, report, text):
        self.assertFalse(report.completed)
        self.assertEqual(self.outcomes(report), ["finished", "stopped", "not_run"])
        self.assertIn(text, report.stopped_because)
        self.assertLess(report.seconds, prs.DIALOG_SECONDS + 10)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})
        self.assertFalse(ui.isInPopupMenu())
        self.assertFalse((self.folder / prs.MARKER_NAME).exists())

    def test_expected_text_later_in_the_title(self):
        """Check: the title holds the expected text, but doesn't start with it; the edit isn't accepted."""
        self.studio.make_title = lambda run_id: "refused %s %s ok |" % (SCRIPT, run_id)
        report = self.execute(self.run_for())
        self.assertIn("other than the expected title", report.stopped_because)
        self.assertEqual(self.studio.notes, {})

    def test_menu_closed_during_the_search(self):
        """Check: the menu closes before the search reaches the script, as when the user picks it
        there. Its dialog is cancelled, and the run counts as started: its ID can't be used again."""
        down = ui.down

        def pick(steps):
            down(steps)
            ui.closeActivePopupMenu()
            ui.setHintMsg("")
            self.studio.start_script((self.folder / prs.MARKER_NAME).read_text())
            self.studio.open_dialog()
        with mock.patch.object(ui, "down", pick):
            report = self.execute(self.run_for())
        self.assertIn("closed before the script was found", report.stopped_because)
        self.assertIn(prs.READ_FIRST, report.stopped_because)
        self.assertEqual((self.studio.dialogs(), self.studio.notes), ([], {}))
        with self.assertRaises(prs.PianoRollRefusal):
            self.execute(self.run_for())

    def test_unexpected_title(self):
        """Check: the script reports a refusal; its dialog is cancelled and its title saved."""
        self.studio.make_title = lambda run_id: "%s %s %s |why" % (
            SCRIPT, run_id, "refused" if run_id == IDS[1] else "ok")
        report = self.three()
        self.check_stopped(report, "other than the expected title")
        self.assertEqual(report.runs[1].title_start, "%s %s refused" % (SCRIPT, IDS[1]))
        self.assertEqual(self.studio.dialogs(), [])

    def test_target_changes_while_the_dialog_opens(self):
        """Check: once the dialog is open, another channel or pattern is selected, the Piano Roll is
        hidden, or another project loads; the edit is cancelled and no title is saved."""
        for change in (lambda: select_only(0), lambda: setattr(_state, "CURRENT_PATTERN", 4),
                       lambda: ui.hideWindow(midi.widPianoRoll), bridge._rotate_project_epoch):
            with self.subTest(change), tempfile.TemporaryDirectory() as folder:
                os.environ[prs.FOLDER_SETTING] = folder
                self.folder = Path(folder)
                self.studio = FakeStudio(self.folder)

                def title(run_id):
                    if run_id == IDS[1]:
                        change()
                    return "%s %s ok |" % (SCRIPT, run_id)
                self.studio.make_title = title
                self.check_stopped(self.three(), "selected during the run; " + prs.READ_FIRST)
                self.assertEqual(self.studio.dialogs(), [])
                # The other channel's notes must not pass for this run's.
                self.assertEqual((self.folder / (IDS[1] + prs.RUN_SUFFIX)).read_text(), "")

    def test_target_changes_before_enter(self):
        """Check: another channel is selected after the script was highlighted; no Enter is sent."""
        def select(command):
            if command == "piano_roll.state" and ui.isInPopupMenu() and _state.CHANNELS[2].selected:
                select_only(0)
        self.studio.on_call = select
        self.check_stopped(self.three(), "couldn't be chosen")
        self.assertEqual(self.studio.keys.count((prs.MENU_WINDOW, "enter")), 2)

    def test_target_does_not_open(self):
        """Check: FL leaves the old channel selected when asked for the target; nothing starts."""
        select = bridge.channels.selectOneChannel
        with mock.patch.object(bridge.channels, "selectOneChannel",
                               lambda index, *rest: index != 2 and select(index, *rest)):
            self.check_stopped(self.three(), "didn't open the Piano Roll")
        self.assertFalse((self.folder / (IDS[1] + prs.RUN_SUFFIX)).exists())

    def test_title_that_cannot_be_read(self):
        """Check: FL doesn't give the second dialog's title when it is read in full; the dialog is
        cancelled."""
        title, reads = self.studio.title, []

        def once(window):
            if self.studio.run_id == IDS[1]:
                reads.append(window)
                if len(reads) > 1:
                    return None
            return title(window)
        self.studio.title = once
        self.check_stopped(self.three(), "couldn't be read")
        self.assertEqual(self.studio.dialogs(), [])

    def test_late_dialog_is_cancelled(self):
        """Check: FL shows an error message first and the dialog only as the server gives up on it;
        the dialog is cancelled, not left open."""
        open_dialog = self.studio.open_dialog

        def message():
            if self.studio.run_id == IDS[1]:
                self.studio.windows[900] = prs.MESSAGE_WINDOW
            else:
                open_dialog()
        self.studio.open_dialog = message
        clock, calls = self.studio.clock, []

        def open_late():
            if 900 in self.studio.windows and not calls and self.late_by(clock()):
                calls.append(True)
                open_dialog()
        self.late_by = lambda now, start=[]: start.append(now) or now - start[0] > prs.LATE_SECONDS / 2
        visible = self.studio.visible

        def visible_then_open(pid):
            found = visible(pid)
            open_late()
            return found
        self.studio.visible = visible_then_open
        self.check_stopped(self.three(), "read it and close it")
        self.assertEqual(calls, [True])
        self.assertEqual(self.studio.dialogs(), [])

    def test_menu_enter_sent_before_the_bridge_fails(self):
        """Check: the bridge stops answering after Enter went to the first of FL's two menu windows
        without closing it; a dialog that opens anyway is used and its run goes as usual."""
        post_key, visible, sent = self.studio.post_key, self.studio.visible, []
        read_marker = (self.folder / prs.MARKER_NAME).read_text

        def two_menus(pid):
            found = visible(pid)
            return {**({99: prs.MENU_WINDOW} if MENU_HANDLE in found else {}), **found}

        def post(window, key):
            if window != 99:
                return post_key(window, key)
            if not sent:
                self.studio.start_script(read_marker())
                self.studio.opens_at = self.studio.now + 5.0
            sent.append(window)
            return True
        self.studio.visible, self.studio.post_key = two_menus, post

        def fail(command):
            if command == "piano_roll.state" and self.studio.opens_at:
                raise BridgeError("no answer")
        self.studio.on_call = fail
        report = self.execute(self.run_for())
        self.assertTrue(report.completed, report)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})

    def test_highlight_moves_before_enter(self):
        """Check: the mouse moves the menu to another item after the script was highlighted. The
        server looks once and sends no Enter."""
        looks = []

        def move(command):
            if command == "piano_roll.state" and ui.isInPopupMenu() and _state.CHANNELS[2].selected:
                looks.append(command)
                ui.down(1)
        self.studio.on_call = move
        self.check_stopped(self.three(), "couldn't be chosen")
        # Only the first run and its confirming run.
        self.assertEqual(self.studio.keys.count((prs.MENU_WINDOW, "enter")), 2)
        self.assertEqual(len(looks), 1)

    def test_no_dialog(self):
        """Check: FL starts the script but no dialog opens, such as when it failed to load. One
        opens later after all; closing it, as the message says, lets the next call work."""
        open_dialog = self.studio.open_dialog
        self.studio.open_dialog = lambda: self.studio.run_id != IDS[1] and open_dialog()
        self.check_stopped(
            self.three(), "wasn't seen within %d seconds" % prs.DIALOG_SECONDS)
        open_dialog()
        with self.assertRaisesRegex(prs.PianoRollRefusal, "close it first"):
            self.execute(self.run_for(3))
        self.studio.close_dialog(self.studio.dialogs()[0], accept=False)
        self.studio.open_dialog = open_dialog
        self.assertTrue(self.execute(self.run_for(3)).completed)

    def test_message_window(self):
        """Check: FL opens an error message instead; it is left for the user, without any key.
        Closing it, as the report says, lets the next call work."""
        open_dialog = self.studio.open_dialog

        def message():
            if self.studio.run_id == IDS[1]:
                self.studio.windows[900] = prs.MESSAGE_WINDOW
            else:
                open_dialog()
        self.studio.open_dialog = message
        report = self.three()
        self.check_stopped(report, "read it and close it")
        self.assertIn(900, self.studio.windows)
        self.assertNotIn(prs.MESSAGE_WINDOW, [name for name, _ in self.studio.keys])
        self.assertFalse(report.view_restored)
        del self.studio.windows[900]
        self.assertTrue(self.execute(self.run_for(3)).completed)

    def test_message_after_an_edit(self):
        """Check: FL shows an error as the second run's dialog is accepted or cancelled, or while
        its channel opens, its confirming run ends or the view is restored. The call stops there,
        says so and leaves the message for the user."""
        def show():
            self.studio.windows[900] = prs.MESSAGE_WINDOW

        def closing(number):
            def close(window, accept):
                close_dialog(window, accept)
                closed.append(window)
                if len(closed) == number:
                    show()
            close_dialog, closed = self.studio.close_dialog, []
            self.studio.close_dialog = close

        def command(name, number):
            calls = []
            self.studio.on_call = lambda call: call == name and (calls.append(call) or len(calls) == number) and show()

        for name, change, outcomes, confirmed in (
            ("accepting", lambda: closing(3), ["finished", "finished", "not_run"], False),
            ("opening", lambda: command("piano_roll.open", 3), ["finished", "stopped", "not_run"], False),
            ("confirming", lambda: closing(4), ["finished", "finished", "not_run"], True),
            ("restoring", lambda: command("piano_roll.restore_view", 1), ["finished"] * 3, True),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                os.environ[prs.FOLDER_SETTING] = folder
                self.studio = FakeStudio(Path(folder))
                change()
                report = self.three()
                self.assertFalse(report.completed)
                self.assertIn("read it and close it", report.stopped_because)
                self.assertEqual((self.outcomes(report), report.runs[1].confirming_run), (outcomes, confirmed))
                self.assertEqual(prs.READ_FIRST in report.stopped_because, name == "accepting")
                self.assertIn(900, self.studio.windows)

    def test_message_after_another_problem(self):
        """Check: a run that only reads stops at its title, then FL shows a message as the view is
        restored; the reason names both, and doesn't speak of an edit."""
        self.studio.make_title = lambda run_id: "%s %s refused |" % (SCRIPT, run_id)
        self.studio.on_call = lambda command: command == "piano_roll.restore_view" and (
            self.studio.windows.update({900: prs.MESSAGE_WINDOW}))
        report = self.execute(self.run_for(accept="never"))
        self.assertRegex(report.stopped_because, "the expected title; FL Studio shows a message")
        self.assertNotIn("edit", report.stopped_because)

    def test_second_dialog_of_the_same_run(self):
        """Check: FL starts the script twice, so a second dialog with the same ID opens after the
        first; it doesn't pass for the confirming run's, and the report says to close it."""
        open_dialog, opened = self.studio.open_dialog, []

        def twice():
            open_dialog()
            opened.append(True)
            if len(opened) == 1:
                open_dialog()
        self.studio.open_dialog = twice
        report = self.execute(self.run_for(0), self.run_for(1))
        self.assertFalse(report.completed)
        self.assertIn("another script's dialog; look at it and close it", report.stopped_because)
        self.assertIn(prs.READ_FIRST, report.stopped_because)
        self.assertFalse(report.runs[0].confirming_run)
        self.assertFalse((self.folder / (IDS[0] + prs.CONFIRM_SUFFIX)).exists())
        self.assertEqual(report.runs[1].outcome, "not_run")

    def test_dialog_that_opens_as_the_view_is_restored(self):
        """Check: the run's dialog opens only after the server gave up on it; the report says to
        close it."""
        self.studio.open_dialog, open_dialog = lambda: None, self.studio.open_dialog
        self.studio.on_call = lambda command: command == "piano_roll.restore_view" and open_dialog()
        report = self.execute(self.run_for())
        self.assertIn("another script's dialog; look at it and close it", report.stopped_because)
        self.assertEqual(len(self.studio.dialogs()), 1)

    def test_mouse_picks_another_item(self):
        """Check: the mouse moves the highlight between the last look and the key, in a run that only
        reads; the report says another item may have been picked."""
        post_key = self.studio.post_key

        def moved(window, key):
            if self.studio.visible(self.studio.pid).get(window) == prs.MENU_WINDOW:
                _state.MENU_POSITION = _state.PIANO_ROLL_MENU.index("Quantize")
            return post_key(window, key)
        self.studio.post_key = moved
        report = self.execute(self.run_for(accept="never"))
        self.assertIn("picked another menu item, so check the channel", report.stopped_because)

    def test_menu_windows_that_close_slowly(self):
        """Check: the menu window that took the key stays open a while beside another one; the
        second gets no key, so each run starts the script once."""
        self.studio.on_call = lambda command: command == "piano_roll.highlight_script" and (
            self.studio.windows.update({102: prs.MENU_WINDOW, 103: prs.MENU_WINDOW}))
        report = self.execute(self.run_for())
        self.assertTrue(report.completed, report)
        self.assertEqual(self.studio.keys.count((prs.MENU_WINDOW, "enter")), 2)

    def test_user_picks_from_the_menu_first(self):
        """Check: the user picks the highlighted script before the server's Enter and its dialog
        opens a second later; it is cancelled, not left open."""
        def pick(command):
            if command == "piano_roll.state" and ui.isInPopupMenu() and _state.CHANNELS[2].selected:
                self.studio.dialog_delay = 1.0
                self.studio.post_key(MENU_HANDLE, "enter")
        self.studio.on_call = pick
        self.check_stopped(self.three(), "or picked something; " + prs.READ_FIRST)
        self.assertEqual(self.studio.dialogs(), [])

    def test_id_outside_the_title_s_start(self):
        """Check: the script puts the ID after the first 160 characters, against the setup guide;
        its dialog isn't touched, and the report says to close it."""
        self.studio.make_title = lambda run_id: "x" * prs.TITLE_START_LENGTH + run_id
        report = self.execute(self.run_for())
        self.assertIn("another script's dialog", report.stopped_because)
        self.assertEqual(len(self.studio.dialogs()), 1)

    def test_dialog_that_does_not_close(self):
        """Check: the dialog ignores the keys; the report says to close it, and the Piano Roll
        isn't touched while it is open. Once it is closed the next call works."""
        self.studio.dialog_closes = False
        report = self.execute(self.run_for(0), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["stopped", "not_run"])
        self.assertIn("close it with the X in its corner", report.stopped_because)
        self.assertNotIn("piano_roll.restore_view", self.studio.calls)
        self.studio.dialog_closes = True
        self.studio.close_dialog(self.studio.dialogs()[0], accept=False)
        self.assertTrue(self.execute(self.run_for(1)).completed)

    def test_bridge_fails_after_the_dialog_opened(self):
        """Check: the FL script stops answering with the second dialog open; the dialog is
        cancelled, not accepted."""
        def fail(command):
            if self.studio.dialogs() and self.studio.run_id == IDS[1]:
                raise BridgeError("no answer")
        self.studio.on_call = fail
        self.check_stopped(self.three(), "no answer")
        self.assertEqual(self.studio.dialogs(), [])

    def test_bridge_fails_after_the_dialog_closed(self):
        """Check: the FL script stops answering once an edit was accepted; the run stays finished and
        the report says to read the channel."""
        def fail(command):
            if (prs.SCRIPT_DIALOG, "enter") in self.studio.keys:
                raise BridgeError("no answer")
        self.studio.on_call = fail
        report = self.execute(self.run_for(0), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["finished", "not_run"])
        self.assertFalse(report.completed or report.runs[0].confirming_run or report.view_restored)
        self.assertRegex(report.stopped_because, "no answer.*" + prs.READ_FIRST)
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})

    def test_confirming_run_fails(self):
        """Check: another channel is selected while the confirming run's dialog opens; the run stays
        finished, nothing is saved for its confirming run, and the call stops."""
        seen = []

        def title(run_id):
            seen.append(run_id)
            if len(seen) == 2:
                select_only(0)
            return "%s %s ok |" % (SCRIPT, run_id)
        self.studio.make_title = title
        report = self.execute(self.run_for(0), self.run_for(1))
        self.assertEqual(self.outcomes(report), ["finished", "not_run"])
        self.assertFalse(report.runs[0].confirming_run)
        self.assertRegex(report.stopped_because, "the confirming run: another channel.*" + prs.READ_FIRST)
        self.assertFalse((self.folder / (IDS[0] + prs.CONFIRM_SUFFIX)).exists())

    def test_both_problems_are_reported(self):
        """Check: another channel is selected as the dialog closes, and the confirming run then fails
        too; the reason names both."""
        close_dialog = self.studio.close_dialog

        def close(window, accept):
            close_dialog(window, accept)
            select_only(0)
            self.studio.open_dialog = lambda: None
        self.studio.close_dialog = close
        report = self.execute(self.run_for(0))
        self.assertIn("selected as the dialog closed; the confirming run: ", report.stopped_because)

    def test_title_that_is_not_text(self):
        """Check: a title holding half of a character pair, before and after its first |; the runs
        still end with a report that can be sent as JSON."""
        self.studio.make_title = lambda run_id: "%s %s ok |\ud800" % (SCRIPT, run_id)
        self.assertTrue(self.execute(self.run_for()).completed)
        self.studio.make_title = lambda run_id: "%s %s ok \ud800|" % (SCRIPT, run_id)
        report = self.execute(self.run_for(1, keep_title=SCRIPT))
        self.assertTrue(report.completed)
        self.assertIn(IDS[1], report.model_dump_json())

    def test_script_not_in_the_menu(self):
        """Check: the script is missing from FL's menu. The report names it and speaks of no edit,
        and once the script is there, the same run works."""
        _state.PIANO_ROLL_MENU.remove(SCRIPT)
        report = self.execute(self.run_for())
        self.assertEqual(report.stopped_because, "the Piano Roll menu has no script named 'edit_notes'")
        _state.PIANO_ROLL_MENU.append(SCRIPT)
        self.assertTrue(self.execute(self.run_for()).completed)

    def test_unexpected_error(self):
        """Check: an error the runner doesn't expect, with the dialog open, comes through, and the
        dialog is cancelled."""
        title, reads = self.studio.title, []

        def fail_second(window):
            reads.append(window)
            if len(reads) == 2:
                raise ValueError("unexpected")
            return title(window)
        self.studio.title = fail_second
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.execute(self.run_for())
        self.assertEqual((self.studio.dialogs(), self.studio.notes), ([], {}))

    def test_run_started_by_another_server_meanwhile(self):
        """Check: another server uses the ID after this call checked it; the script isn't started."""
        self.studio.on_call = lambda command: command == "piano_roll.open" and (
            (self.folder / (IDS[0] + prs.RUN_SUFFIX)).touch())
        report = self.execute(self.run_for())
        self.assertIn("FileExistsError", report.stopped_because)
        self.assertEqual(self.studio.keys, [])

    def test_dialog_handle_used_again(self):
        """Check: each dialog has the same handle and shows its title only after a moment; the second
        one isn't taken for the first, left open."""
        def open_dialog():
            self.studio.windows[500], self.studio.titles[500] = prs.SCRIPT_DIALOG, ""
            self.studio.target = (_state.CURRENT_PATTERN, _state.PIANO_ROLL_CHANNEL)
            shows_at = self.studio.now + prs.STRANGER_SECONDS * 0.8

            def tick():
                if self.studio.now >= shows_at:
                    self.studio.titles[500] = self.studio.make_title(self.studio.run_id)
            self.studio.on_tick = tick
        self.studio.open_dialog = open_dialog
        report = self.execute(self.run_for(0), self.run_for(1, channel=2))
        self.assertTrue(report.completed, report)

    def test_channel_changed_since_it_was_listed(self):
        """Check: a fingerprint from before the channel was renamed stops the run; the one
        channel_list gives now is accepted."""
        before = bridge._channel_summary(2)["channel_fingerprint"]
        _state.CHANNELS[2].name = "Renamed"
        self.check_stopped(self.three(channel_fingerprint=before), "precondition failed")
        now = bridge._channel_summary(2)["channel_fingerprint"]
        self.assertTrue(self.execute(self.run_for(3, channel=2, channel_fingerprint=now)).completed)

    def test_project_loads_during_the_call(self):
        """Check: FL loads another project after the first run; the next run is refused."""
        opens = []

        def load(command):
            if command == "piano_roll.open":
                opens.append(command)
                if len(opens) == 3:  # After the first run and its confirming run.
                    bridge._rotate_project_epoch()
        self.studio.on_call = load
        self.check_stopped(self.three(), "the project changed")


class RefusalTest(PianoRollTest):
    """Tested feature: a call that shouldn't start is refused before FL Studio is touched.
    Check: set up one reason at a time, and compare the message and that FL saw no command but
        reads; where the message says what to do, do it and check the call then works.
    Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock;
        the server's write mode check always passes.
    Test would be deprecated if: the runner no longer checks before starting.
    """

    def refused(self, text, *runs, **arguments):
        with self.assertRaisesRegex(prs.PianoRollRefusal, text):
            self.execute(*(runs or (self.run_for(),)), **arguments)
        self.assertLessEqual(set(self.studio.calls), {"piano_roll.state"})
        self.assertEqual(self.studio.keys, [])

    def test_script_not_allowed(self):
        """Check: a script the settings don't name is refused; one they name works."""
        self.refused("not one of the scripts this server may start: other, edit_notes", name="Quantize")
        self.assertTrue(self.execute(self.run_for()).completed)

    def test_settings(self):
        """Check: each missing or wrong setting; the setUp values are the fix the message names."""
        for changes, text in (
            ({prs.SCRIPTS_SETTING: " ; "}, "may start no Piano Roll script"),
            ({prs.FOLDER_SETTING: ""}, "may start no Piano Roll script"),
            ({prs.FOLDER_SETTING: "relative"}, "full path"),
            ({prs.FOLDER_SETTING: str(self.folder / "missing")}, "existing folder"),
        ):
            with self.subTest(changes), mock.patch.dict(os.environ, changes):
                self.refused(text)
        self.assertTrue(self.execute(self.run_for()).completed)

    def test_something_open_in_fl(self):
        """Check: a dialog, a message or a menu is open; closing it lets the call work."""
        with mock.patch.object(self.studio, "visible", lambda pid: dict(self.studio.windows)):
            _state.MENU_POSITION = 0  # FL reports a menu whose window isn't among those found.
            self.refused("close it first", self.run_for(9))
            ui.closeActivePopupMenu()
        for number, name in enumerate((prs.SCRIPT_DIALOG, prs.MESSAGE_WINDOW, prs.MENU_WINDOW)):
            with self.subTest(name):
                self.studio = FakeStudio(self.folder)
                self.studio.windows[50] = name
                self.refused("close it first", self.run_for(number))
                del self.studio.windows[50]
                self.assertTrue(self.execute(self.run_for(number)).completed)

    def test_older_fl_script(self):
        """Check: FL Studio runs a script without the piano_roll commands; both tools say what to do.
        Installing and restarting can't be done here, so the test only checks the current script
        isn't refused."""
        handlers = {name: handler for name, handler in bridge.HANDLERS.items() if not name.startswith("piano_roll.")}
        with mock.patch.object(bridge, "HANDLERS", handlers):
            self.refused("older Universal Bridge script")
            with self.assertRaisesRegex(prs.PianoRollRefusal, "older Universal Bridge script"):
                prs.read_target(self.studio)
        self.assertTrue(self.execute(self.run_for()).completed)

    def test_no_main_window(self):
        """Check: the bridge's process shows no FL main window, so there is nowhere to post to."""
        del self.studio.windows[1]
        self.refused("no visible main window")

    def test_runs(self):
        """Check: two runs with one ID are refused, since their saved titles would collide."""
        self.refused("same run_id", self.run_for(0), self.run_for(0, channel=2))

    def test_run_ids_are_used_once(self):
        """Check: the same runs sent again, as after a client's timeout, are refused and change
        nothing; new IDs, as the message says, work. A run that never started can be sent again."""
        self.studio.make_title = lambda run_id: "%s %s %s |" % (
            SCRIPT, run_id, "refused" if run_id == IDS[1] else "ok")
        runs = [self.run_for(0), self.run_for(1), self.run_for(2)]
        self.assertEqual(self.outcomes(self.execute(*runs)), ["finished", "stopped", "not_run"])
        for number in (0, 1):
            with self.assertRaisesRegex(prs.PianoRollRefusal, "already started: %s" % IDS[number]):
                self.execute(runs[number])
        self.assertEqual(self.studio.notes, {(2, 1): [IDS[0]]})
        self.assertTrue(self.execute(runs[2], self.run_for(3)).completed)

    def test_true_is_not_a_number(self):
        """Check: true as a channel or pattern is refused, not taken for 1."""
        for field in ("channel", "pattern"):
            with self.subTest(field), self.assertRaisesRegex(ValueError, "valid integer"):
                self.run_for(**{field: True})

    def test_edit_needs_a_confirming_run(self):
        """Check: a run that may be accepted is refused without confirm, since nothing would show
        whether its edit was made; with it, as the message says, it is allowed."""
        for accept in ("auto", "user"):
            with self.subTest(accept), self.assertRaisesRegex(ValueError, "needs confirm=true"):
                self.run_for(accept=accept, confirm=False)
            self.run_for(accept=accept, confirm=True)

    def test_second_call_at_the_same_time(self):
        """Check: a call made while another runs is refused; once that one ends it works."""
        refused = []

        def call_again():
            self.studio.on_tick = lambda: None
            with self.assertRaisesRegex(prs.PianoRollRefusal, "still running"):
                self.execute(self.run_for(5))
            refused.append(True)
        self.studio.dialog_delay = 1.0
        self.studio.on_tick = call_again
        self.assertTrue(self.execute(self.run_for(0)).completed)
        self.assertEqual(refused, [True])
        self.assertTrue(self.execute(self.run_for(5)).completed)

    def test_leftover_marker_is_removed(self):
        """Check: a marker left by a server that stopped is gone before FL opens anything."""
        marker = self.folder / prs.MARKER_NAME
        marker.write_text('RUN_ID = "%s"\n' % IDS[9], encoding="ascii")
        seen = []
        self.studio.on_call = lambda command: command == "piano_roll.open" and seen.append(marker.exists())
        self.execute(self.run_for())
        self.assertFalse(seen[0])


class FlScriptTest(PianoRollTest):
    """Tested feature: the FL Studio script's own piano_roll commands.
    Check: send commands to its dispatch and compare the answers and the fake FL state.
    Mocks: the fake FL modules in tests/fakefl.
    Test would be deprecated if: the FL Studio script stops targeting the Piano Roll.
    """

    def highlight(self):
        self.studio.call("piano_roll.open", channel=1, index_scope="global", pattern=1)
        return self.studio.call("piano_roll.highlight_script", name=SCRIPT)

    def test_write_mode_off_allows_only_the_read(self):
        """Check: with write mode off every command but piano_roll.state is refused."""
        bridge.LEAN_WRITES_ENABLED = False
        for command in ("open", "highlight_script", "close_menu", "restore_view"):
            with self.subTest(command), self.assertRaisesRegex(BridgeCommandError, "prohibited"):
                self.studio.call("piano_roll." + command)
        self.assertEqual(self.studio.call("piano_roll.state")["channel_indices"], [0])

    def test_open_menu_is_refused_until_closed(self):
        """Check: with the user's menu open, opening a target and highlighting are refused and the
        menu stays; once it is closed, as the message says, both work."""
        _state.MENU_POSITION = 0
        ui.showWindow(midi.widPianoRoll)
        for command, arguments in (("open", {"channel": 1, "index_scope": "global", "pattern": 1}),
                                   ("highlight_script", {"name": SCRIPT})):
            with self.subTest(command), self.assertRaisesRegex(BridgeCommandError, "close it first"):
                self.studio.call("piano_roll." + command, **arguments)
        self.assertTrue(ui.isInPopupMenu())
        ui.closeActivePopupMenu()
        self.assertEqual(self.highlight()["hint"], SCRIPT)

    def test_item_without_a_hint(self):
        """Check: FL still shows the script's name from the last run while the menu passes an item
        that sets no hint; the search goes on to the script itself."""
        _state.HINT = SCRIPT
        down = ui.down

        def quiet_first_item(steps=1):
            before = _state.HINT
            down(steps)
            if _state.MENU_POSITION == 0:
                _state.HINT = before
        with mock.patch.object(ui, "down", quiet_first_item):
            self.highlight()
        self.assertEqual(_state.PIANO_ROLL_MENU[_state.MENU_POSITION], SCRIPT)

    def test_piano_roll_that_closes_is_opened_again(self):
        """Check: FL closes the Piano Roll when asked to open the channel it shows; the command
        opens it again. If it stays closed, the answer isn't verified."""
        opened, calls = ui.openEventEditor, []

        def first_closes(*arguments):
            calls.append(arguments)
            opened(*arguments)
            if len(calls) == 1:
                ui.hideWindow(midi.widPianoRoll)
        with mock.patch.object(ui, "openEventEditor", first_closes):
            state = self.studio.call("piano_roll.open", channel=1, index_scope="global", pattern=1)
        self.assertTrue(state["verified"])
        self.assertEqual(len(calls), 2)
        ui.hideWindow(midi.widPianoRoll)
        with mock.patch.object(ui, "openEventEditor", lambda *arguments: None):
            state = self.studio.call("piano_roll.open", channel=1, index_scope="global", pattern=1)
        self.assertFalse(state["verified"])
        with self.assertRaisesRegex(BridgeCommandError, "not open"):
            self.studio.call("piano_roll.highlight_script", name=SCRIPT)
        self.assertFalse(ui.isInPopupMenu())

    def test_session_is_checked(self):
        """Check: each command that changes something refuses an earlier project's fingerprint."""
        ui.showWindow(midi.widPianoRoll)
        for command, arguments in (
            ("open", {"channel": 1, "index_scope": "global", "pattern": 1}), ("highlight_script", {"name": SCRIPT}),
            ("restore_view", {"channel_indices": [1], "pattern": 1, "piano_roll_visible": True}),
        ):
            with self.subTest(command), self.assertRaisesRegex(BridgeCommandError, "the project changed"):
                self.studio.call("piano_roll." + command, session_fingerprint="0" * 32, **arguments)

    def test_script_missing_from_the_menu(self):
        """Check: the search ends with the menu closed and names the script."""
        self.studio.call("piano_roll.open", channel=1, index_scope="global", pattern=1)
        with self.assertRaisesRegex(BridgeCommandError, "no script named 'missing'"):
            self.studio.call("piano_roll.highlight_script", name="missing")
        self.assertFalse(ui.isInPopupMenu())

    def test_closed_job_closes_its_menu(self):
        """Check: a newer request ends the search partway, as _pump does; the menu closes."""
        ui.showWindow(midi.widPianoRoll)
        job = bridge.cmd_piano_roll_highlight_script({"name": SCRIPT})
        next(job)
        next(job)
        self.assertTrue(ui.isInPopupMenu())
        job.close()
        self.assertFalse(ui.isInPopupMenu())

    def test_menu_left_open_is_closed_but_never_the_users(self):
        """Check: with no server to choose the script, the idle callback closes the menu after
        PIANO_ROLL_MENU_MAX_SECONDS; a menu the user opens later stays open."""
        self.assertEqual(self.highlight()["hint"], SCRIPT)
        with mock.patch.object(bridge.time, "monotonic") as clock:
            clock.return_value = bridge._piano_roll_menu_since + bridge.PIANO_ROLL_MENU_MAX_SECONDS
            bridge.OnIdle()
            self.assertTrue(ui.isInPopupMenu())
            clock.return_value += 0.1
            bridge.OnIdle()
            self.assertFalse(ui.isInPopupMenu())
            _state.MENU_POSITION = 0
            clock.return_value += 60
            bridge.OnIdle()
            self.assertTrue(ui.isInPopupMenu())

    def test_chosen_menu_is_forgotten(self):
        """Check: after the script was chosen, a menu the user opens at once is left alone."""
        self.highlight()
        ui.closeActivePopupMenu()
        bridge.OnIdle()
        _state.MENU_POSITION = 0
        self.assertEqual(self.studio.call("piano_roll.close_menu"), {"closed": False})
        self.assertTrue(ui.isInPopupMenu())

    def test_bad_targets(self):
        """Check: each target FL doesn't have is refused before anything is selected."""
        for arguments in ({"channel": 99, "pattern": 1}, {"channel": 1, "pattern": 0},
                          {"channel": 1, "pattern": 1000}, {"channel": True, "pattern": 1}):
            with self.subTest(arguments), self.assertRaises(BridgeCommandError):
                self.studio.call("piano_roll.open", index_scope="global", **arguments)
        self.assertTrue(_state.CHANNELS[0].selected)


class WriteModeTest(PianoRollTest):
    def test_write_mode_and_session_are_checked_first(self):
        """Tested feature: the server starts no script while write mode is off or the project changed.
        Check: through the real VerifiedWriter and the FL script's own ping, call with write mode off
            and with an old session fingerprint: each is refused and no key is sent. With write mode
            on and the current fingerprint, as the messages say, the call works.
        Mocks: FakeStudio: the fake FL modules, FL's windows, the Piano Roll script and the clock.
        Test would be deprecated if: the server no longer gates this tool by write mode."""
        writer = prs.VerifiedWriter(types.SimpleNamespace(
            ping=lambda: self.studio.call("ping"), transport="midi"))

        def execute(session):
            return prs.PianoRollScriptRunner(
                SCRIPT, [self.run_for()], session_fingerprint=session, client=self.studio,
                windows=self.studio, require_writable=writer._require_writable,
                clock=self.studio.clock, sleep=self.studio.sleep).execute()

        bridge.LEAN_WRITES_ENABLED = False
        with self.assertRaisesRegex(VerifiedWritesUnavailable, "session_set_write_mode"):
            execute(None)
        bridge.LEAN_WRITES_ENABLED = True
        with self.assertRaisesRegex(VerifiedWritesUnavailable, "session precondition failed"):
            execute("0" * 32)
        self.assertEqual((set(self.studio.calls), self.studio.keys), ({"ping"}, []))
        self.assertTrue(execute(bridge.SESSION_FINGERPRINT).completed)


class ToolTest(PianoRollTest):
    def test_tools(self):
        """Tested feature: the two MCP tools reach the runner and return its refusals as tool errors.
        Check: call both tools through the server, once with a script that isn't allowed.
        Mocks: FakeStudio, in place of the bridge client, Windows' API and the write mode check.
        Test would be deprecated if: the piano_roll tools are removed."""
        def writable(*_):
            return types.SimpleNamespace(session_fingerprint=bridge.SESSION_FINGERPRINT)

        async def use():
            target = await mcp_server.piano_roll_get_target()
            report = await mcp_server.piano_roll_run_script(SCRIPT, [self.run_for(accept="never")])
            with self.assertRaisesRegex(mcp_server.ToolError, "not one of the scripts"):
                await mcp_server.piano_roll_run_script("Quantize", [self.run_for()])
            return target, report

        with (mock.patch.object(prs, "get_client", return_value=self.studio),
              mock.patch.object(prs, "NativeWindows", return_value=self.studio),
              mock.patch.object(prs.VerifiedWriter, "_require_writable", writable)):
            target, report = asyncio.run(use())
        self.assertEqual((target.channel_indices, target.pattern_number), ([0], 1))
        self.assertEqual(self.outcomes(report), ["finished"])


@unittest.skipUnless(sys.platform == "win32", "Windows' own window functions")
class NativeWindowsTest(unittest.TestCase):
    def test_reads_titles_and_posts_keys(self):
        """Tested feature: NativeWindows finds a process's windows, reads whole titles of any
        length and posts keys to one window.
        Check: make an off-screen window that can't take focus in this process, read its 30,000
            character title back, post Escape, and read the two messages from its queue.
        Mocks: none.
        Test would be deprecated if: the server stops using window messages.
        """
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        title = "agent 0123456789abcdef " + "n" * 30000
        # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW: no focus, no taskbar button.
        # WS_POPUP | WS_VISIBLE, at a place no monitor covers.
        window = user32.CreateWindowExW(
            0x08000080, "Static", title, 0x90000000, -32000, -32000, 10, 10, None, None, None, None)
        self.assertTrue(window)
        windows = prs.NativeWindows()
        try:
            self.assertEqual(windows.visible(os.getpid()).get(window), "Static")
            self.assertNotIn(window, windows.visible(os.getpid() + 1))
            self.assertEqual(windows.title(window), title)
            windows.post_key(window, "escape")
            message = wintypes.MSG()
            received = []
            while user32.PeekMessageW(ctypes.byref(message), window, 0x0100, 0x0101, 1):
                received.append((message.message, message.wParam, message.lParam & 0xFFFFFFFF))
        finally:
            user32.DestroyWindow(window)
        self.assertEqual(received, [(0x0100, 0x1B, 0x00010001), (0x0101, 0x1B, 0xC0010001)])
        self.assertFalse(windows.is_open(window))
        self.assertFalse(windows.post_key(window, "enter"))


if __name__ == "__main__":
    unittest.main()
