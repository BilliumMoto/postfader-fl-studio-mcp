"""Run one allowed Piano Roll script of the user's in FL Studio's open project.

Added by this fork. The user names the scripts the server may start and one
folder (``SCRIPTS_SETTING`` and ``FOLDER_SETTING``). The server writes no
scripts and knows nothing of what they do. FL Studio's Piano Roll Python can't
write files, so a script reports back in the title of its own dialog, and the
caller says which title start means the dialog may be accepted.

One run, for each entry the caller gives:

1. The FL Studio script selects the target, opens its Piano Roll, and steps the
   Piano Roll menu down to the script's name.
2. The server writes ``current_run.py`` into the folder, holding the run's ID.
   The Piano Roll script imports it to know which of the caller's files to use.
3. The server posts Enter to FL Studio's own menu window, and the Piano Roll
   script's dialog opens with the run's ID in its title.
4. The server checks that the target is still selected, saves the title to the
   folder, and posts Enter (accept) or Escape (cancel) to that dialog. Where
   the caller says so, the user clicks instead.

The posted keys are window messages to one FL Studio window each. They don't go
through the operating system's input, so they can't reach another program, and
FL Studio doesn't have to be in front. Windows only.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .bridge_client import BridgeCommandError, BridgeError, get_client
from .verified_writer import VerifiedWriter


SCRIPTS_SETTING = "FL_PIANO_ROLL_SCRIPTS"
FOLDER_SETTING = "FL_PIANO_ROLL_FOLDER"
MARKER_NAME = "current_run.py"
RUN_SUFFIX = ".run.txt"
CONFIRM_SUFFIX = ".confirm.txt"
RUN_ID_PATTERN = r"^[0-9a-f]{16}$"

# Window classes in FL Studio 26.2.1.
MAIN_WINDOW = "TFruityLoopsMainForm"
MENU_WINDOW = "TQuickPopupMenuWindow"
SCRIPT_DIALOG = "TScriptDialog"
MESSAGE_WINDOW = "TMsgForm"

# A dialog with a 28,560 character title took 4.8 seconds to appear.
DIALOG_SECONDS = 30.0
CLOSE_SECONDS = 3.0
# How soon a dialog closes once FL Studio has handled the server's key. One that
# closes later may have been closed by the user.
KEY_SECONDS = 0.3
# How long a new dialog or message without the run's ID may stay before it counts
# as someone else's.
STRANGER_SECONDS = 2.0
USER_SECONDS = 60.0
POLL_SECONDS = 0.03
# The dialog's title text before its first "|", which the result quotes.
TITLE_START_LENGTH = 160
UNKNOWN_EDIT = "the dialog closed without the server's key, such as by the user, so its edit may be there"

Outcome = Literal[
    "accepted",
    "cancelled",
    "closed_by_user",
    "user_timeout",
    "unexpected_title",
    "target_changed",
    "no_dialog",
    "other_window",
    "dialog_stuck",
    "failed",
    "not_run",
]


class PianoRollRefusal(RuntimeError):
    """A run refused before anything in FL Studio changed."""


class _Stop(Exception):
    """Ends a call after a run that did not go as the caller said."""

    def __init__(self, outcome: Outcome, reason: str):
        super().__init__(reason)
        self.outcome: Outcome = outcome


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class PianoRollRun(_Model):
    run_id: str = Field(
        pattern=RUN_ID_PATTERN,
        description="The ID the script's dialog title must hold. Each ID starts the script for one edit only.",
    )
    pattern: int = Field(ge=1, description="Pattern number.")
    channel: int = Field(ge=0, description="Global Channel Rack index from channel_list.")
    channel_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="The channel's fingerprint from channel_list; refuse if it changed.",
    )
    keep_title: str = Field(
        min_length=1,
        max_length=TITLE_START_LENGTH,
        description="What the dialog title must start with for the dialog to be accepted.",
    )
    accept: Literal["auto", "user", "never"] = Field(
        description="auto: accept the dialog. user: the user clicks, within 60 seconds. never: cancel it, for a script that only reads.",
    )
    confirm: bool = Field(
        default=True,
        description="Run the script once more afterwards and cancel it, to record the notes FL stored. Required with accept=user, where nothing else shows what the user chose.",
    )

    @model_validator(mode="after")
    def _user_needs_confirm(self) -> PianoRollRun:
        if self.accept == "user" and not self.confirm:
            raise ValueError("accept=user needs confirm=true")
        return self


class PianoRollRunResult(_Model):
    run_id: str
    pattern: int
    channel: int
    outcome: Outcome
    confirming_run: bool = Field(description="Whether the confirming run's title was saved.")
    title_start: str | None = Field(description="The dialog title up to its first '|'.")


class PianoRollScriptReport(_Model):
    completed: bool = Field(description="Every run went as asked.")
    stopped_because: str | None
    runs: list[PianoRollRunResult]
    seconds: float
    view_restored: bool = Field(
        description="The selected channels, the pattern and whether a Piano Roll shows are as before. FL Studio doesn't say which channel the Piano Roll showed, so that can differ.",
    )


class PianoRollTarget(_Model):
    channel_indices: list[int]
    pattern_number: int
    piano_roll_visible: bool
    session_fingerprint: str


class Windows(Protocol):
    """The few operations on FL Studio's windows this module uses."""

    def visible(self, pid: int) -> dict[int, str]: ...
    def title(self, window: int) -> str | None: ...
    def is_open(self, window: int) -> bool: ...
    def post_key(self, window: int, key: Literal["enter", "escape"]) -> bool: ...


class NativeWindows:
    """Windows' own API. Reads titles and posts keys; never focuses or moves a window."""

    # Virtual key, then the key-down and key-up lParam (scan code, transition bits).
    _KEYS = {"enter": (0x0D, 0x001C0001, 0xC01C0001), "escape": (0x1B, 0x00010001, 0xC0010001)}

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise PianoRollRefusal("Running Piano Roll scripts works only on Windows.")
        from ctypes import wintypes

        self._types = wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [self._callback, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_void_p,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        self._user32 = user32

    def visible(self, pid: int) -> dict[int, str]:
        found: dict[int, str] = {}

        def visit(window, _):
            owner = self._types.DWORD()
            self._user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
            if owner.value == pid and self._user32.IsWindowVisible(window):
                name = ctypes.create_unicode_buffer(256)
                self._user32.GetClassNameW(window, name, 256)
                found[window] = name.value
            return True

        self._user32.EnumWindows(self._callback(visit), 0)
        return found

    def _send(self, window: int, message: int, size: int, buffer: Any) -> int | None:
        answer = ctypes.c_size_t()
        # SMTO_ABORTIFHUNG: give up rather than wait on a hung FL Studio.
        done = self._user32.SendMessageTimeoutW(window, message, size, buffer, 2, 2000, ctypes.byref(answer))
        return answer.value if done else None

    def title(self, window: int) -> str | None:
        """Return the whole title, or None if FL Studio didn't answer."""

        length = self._send(window, 0x000E, 0, None)  # WM_GETTEXTLENGTH
        if length is None:
            return None
        text = ctypes.create_unicode_buffer(length + 1)
        copied = self._send(window, 0x000D, length + 1, ctypes.cast(text, ctypes.c_void_p))  # WM_GETTEXT
        return None if copied is None else text.value

    def is_open(self, window: int) -> bool:
        return bool(self._user32.IsWindowVisible(window))

    def post_key(self, window: int, key: Literal["enter", "escape"]) -> bool:
        """Post a key. Return False if the window is already gone."""

        code, down, up = self._KEYS[key]
        posted = bool(self._user32.PostMessageW(window, 0x0100, code, down))
        # FL Studio acts on the key-down, so the window may be gone by now. lParam is
        # signed, and the key-up value has its top bit set.
        self._user32.PostMessageW(window, 0x0101, code, up - (1 << 32))
        return posted


def settings() -> tuple[tuple[str, ...], Path]:
    """Return the allowed script names and the folder, or refuse with the setting to add."""

    names = tuple(n.strip() for n in os.environ.get(SCRIPTS_SETTING, "").split(";") if n.strip())
    folder = os.environ.get(FOLDER_SETTING, "").strip()
    if not names or not folder:
        raise PianoRollRefusal(
            "This server may start no Piano Roll script. Set %s to the script names, separated "
            "by ';', and %s to their folder in the server's environment, then restart it."
            % (SCRIPTS_SETTING, FOLDER_SETTING)
        )
    path = Path(folder)
    if not path.is_absolute() or not path.is_dir():
        raise PianoRollRefusal("%s must name an existing folder by its full path." % FOLDER_SETTING)
    return names, path


def _read_state(client: Any) -> dict[str, Any]:
    """Read the target, or refuse with the fix when FL Studio's script predates this command."""

    try:
        return client.call("piano_roll.state")
    except BridgeCommandError as error:
        if "unknown command" not in str(error):
            raise
        raise PianoRollRefusal(
            "FL Studio runs an older Universal Bridge script without these commands. Close FL Studio, "
            "rerun setup to install the current one, and start FL Studio again.") from error


def read_target(client: Any = None) -> PianoRollTarget:
    state = _read_state(client or get_client())
    return PianoRollTarget(**{name: state[name] for name in PianoRollTarget.model_fields})


# One call at a time: two would open each other's targets. Other server processes
# are kept out by the bridge client, which lets one process own the MIDI ports.
_running = threading.Lock()


class PianoRollScriptRunner:
    """One call of ``piano_roll_run_script``."""

    def __init__(
        self,
        script_name: str,
        runs: list[PianoRollRun],
        *,
        session_fingerprint: str | None = None,
        client: Any = None,
        windows: Windows | None = None,
        require_writable: Callable[[str | None], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.script_name = script_name
        self.runs = runs
        self.client = client or get_client()
        self.windows = windows or NativeWindows()
        self.clock = clock
        self.sleep = sleep
        names, self.folder = settings()
        if script_name not in names:
            raise PianoRollRefusal(
                "%r is not one of the scripts this server may start: %s" % (script_name, ", ".join(names))
            )
        if not runs:
            raise PianoRollRefusal("runs must hold at least one run.")
        if len({run.run_id for run in runs}) != len(runs):
            raise PianoRollRefusal("Two runs have the same run_id.")
        used = [
            run.run_id for run in runs
            if any((self.folder / (run.run_id + suffix)).exists() for suffix in (RUN_SUFFIX, CONFIRM_SUFFIX))
        ]
        if used:
            raise PianoRollRefusal(
                "These runs were already started: %s. Look at their results before anything else; to "
                "do more, prepare runs with new IDs." % ", ".join(used)
            )
        connection = (require_writable or VerifiedWriter()._require_writable)(session_fingerprint)
        self.session = str(connection.session_fingerprint)
        # The FL Studio script builds its fingerprint from its process ID and a counter.
        self.pid = int(self.session[:16], 16)

    # -- FL Studio -------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        return self.client.call("piano_roll.state")

    def _on_target(self, run: PianoRollRun) -> bool:
        return self._matches(self._state(), run)

    def _matches(self, state: dict[str, Any], run: PianoRollRun) -> bool:
        return (
            state["session_fingerprint"] == self.session
            and state["channel_indices"] == [run.channel]
            and state["pattern_number"] == run.pattern
            and state["piano_roll_visible"] is True
        )

    def _wait(self, seconds: float, done: Callable[[], Any]) -> Any:
        deadline = self.clock() + seconds
        while True:
            value = done()
            if value or self.clock() >= deadline:
                return value
            self.sleep(POLL_SECONDS)

    # -- one run ---------------------------------------------------------

    def _start(self, run: PianoRollRun, suffix: str) -> int:
        """Open the target, start the script and return its dialog."""

        guard = {"expected_before": {"channel_fingerprint": run.channel_fingerprint}} if run.channel_fingerprint else {}
        opened = self.client.call(
            "piano_roll.open", channel=run.channel, index_scope="global", pattern=run.pattern,
            session_fingerprint=self.session, **guard,
        )
        if not opened["verified"]:
            raise _Stop("target_changed", "FL Studio didn't open the Piano Roll of that channel and pattern")
        before = self.windows.visible(self.pid)
        if suffix == RUN_SUFFIX:
            # Uses the ID up, whatever happens next: the script may make its edit.
            (self.folder / (run.run_id + suffix)).touch(exist_ok=False)
        marker = self.folder / MARKER_NAME
        marker.write_text('RUN_ID = "%s"\n' % run.run_id, encoding="ascii")
        try:
            self._choose_script(run, before)
            return self._await_dialog(run, before)
        except BaseException as error:
            # The dialog may have opened while another problem ended the wait.
            late = self._find_dialog(run, before)
            if late is not None:
                self._abandon(late, error)
            raise
        finally:
            # The Piano Roll script reads the marker before its dialog opens.
            self._remove_marker()

    def _remove_marker(self) -> None:
        # Another program, such as a virus scanner, can hold the file. Leaving it is
        # safe, since the next run replaces it; failing here would leave a dialog open.
        with contextlib.suppress(OSError):
            (self.folder / MARKER_NAME).unlink(missing_ok=True)

    def _choose_script(self, run: PianoRollRun, before: dict[int, str]) -> None:
        """Post Enter to the menu. From then on the script may start, so return and let
        the caller wait for its dialog, however the menu behaves."""

        self.client.call(
            "piano_roll.highlight_script", name=self.script_name, session_fingerprint=self.session)
        posted = closed = False
        try:
            # FL Studio 26.2.1 shows two menu windows, and only one takes the key.
            for menu, name in self.windows.visible(self.pid).items():
                if menu in before or name != MENU_WINDOW:
                    continue
                # Checked right before each key, since the mouse moves the highlight. FL
                # Studio answers only after it has handled the key posted before.
                state = self._state()
                if not (state["menu_open"] and state["hint"] == self.script_name and self._matches(state, run)):
                    break
                posted = self.windows.post_key(menu, "enter") or posted
                closed = self._wait(1.0, lambda: not self.windows.is_open(menu))
                if closed:
                    break
        except BridgeError:
            if not posted:
                raise
        finally:
            if not closed:
                try:
                    self.client.call("piano_roll.close_menu")
                except BridgeError:
                    # The FL Studio script closes the menu by itself after a few seconds.
                    pass
        if not posted:
            raise _Stop("failed", "the script couldn't be chosen from the Piano Roll menu")

    def _find_dialog(self, run: PianoRollRun, before: dict[int, str]) -> int | None:
        for window, name in self.windows.visible(self.pid).items():
            if (
                name == SCRIPT_DIALOG
                and window not in before
                and run.run_id in (self.windows.title(window) or "")[:TITLE_START_LENGTH]
            ):
                return window
        return None

    def _await_dialog(self, run: PianoRollRun, before: dict[int, str]) -> int:
        strangers: dict[int, float] = {}

        def look() -> int | None:
            found = self._find_dialog(run, before)
            if found is not None:
                return found
            for window, name in self.windows.visible(self.pid).items():
                if window in before or name not in (SCRIPT_DIALOG, MESSAGE_WINDOW):
                    continue
                if name == SCRIPT_DIALOG and self.windows.title(window) is None:
                    continue  # FL Studio is busy, so the title can't be read yet.
                # A dialog that is still opening may not have its title yet.
                if self.clock() - strangers.setdefault(window, self.clock()) > STRANGER_SECONDS:
                    raise _Stop(
                        "other_window",
                        "FL Studio opened another window (%s); look at it and close it" % name)
            return None

        window = self._wait(DIALOG_SECONDS, look)
        if window is None:
            raise _Stop(
                "no_dialog",
                "the script's dialog wasn't seen within %d seconds. If it opens later, close it with "
                "Cancel. It may also have been closed at once, or the mouse may have picked another "
                "menu item, so read the channel before trying again" % DIALOG_SECONDS)
        return window

    def _close(self, window: int, key: Literal["enter", "escape"]) -> bool:
        """Close a script dialog. Return whether the server's key closed it.

        False means the user may have: it was already closed, or it stayed open after FL
        Studio had handled the key.
        """

        def closed() -> bool:
            return not self.windows.is_open(window)

        if closed():
            return False
        if self.windows.post_key(window, key):
            if self._wait(KEY_SECONDS, closed):
                return True
            # FL Studio may be busy. It answers this only after it has handled the key.
            with contextlib.suppress(BridgeError):
                self._state()
                if self._wait(KEY_SECONDS, closed):
                    return True
        if self._wait(CLOSE_SECONDS, closed):
            return False
        self.windows.post_key(window, key)
        if self._wait(CLOSE_SECONDS, closed):
            return False
        raise _Stop(
            "dialog_stuck",
            "the script's dialog didn't close; close it with Cancel, then read the channel, since "
            "its edit may be there")

    def _cancel(self, window: int) -> str:
        """Cancel a dialog and return what became of its edit."""

        return "it was cancelled" if self._close(window, "escape") else UNKNOWN_EDIT

    def _abandon(self, window: int, error: BaseException) -> None:
        """Cancel a dialog after a problem, and say so if its edit may still be there."""

        if not self._close(window, "escape") and isinstance(error, Exception):
            raise _Stop(
                error.outcome if isinstance(error, _Stop) else "failed",
                "%s; %s" % (error, UNKNOWN_EDIT)) from error

    def _run(self, run: PianoRollRun, result: dict[str, Any]) -> str | None:
        """Do one run and set its outcome. Return why the call must stop after it, if it must."""

        window, title = self._open(run, RUN_SUFFIX)
        result["title_start"] = title.partition("|")[0].strip()[:TITLE_START_LENGTH]
        if not title.startswith(run.keep_title):
            raise _Stop(
                "unexpected_title",
                "the script reported something other than the expected title; " + self._cancel(window))
        stop = None
        if run.accept == "user":
            result["outcome"] = "closed_by_user"
            if not self._wait(USER_SECONDS, lambda: not self.windows.is_open(window)) and self._close(window, "escape"):
                result["outcome"] = "user_timeout"
                return "the user didn't click within %d seconds; it was cancelled" % USER_SECONDS
        elif self._close(window, "enter" if run.accept == "auto" else "escape"):
            result["outcome"] = "accepted" if run.accept == "auto" else "cancelled"
        else:
            result["outcome"] = "closed_by_user"
            stop = UNKNOWN_EDIT
        # The dialog is closed, so a problem here can't change the outcome.
        try:
            if not self._on_target(run):
                stop = stop or "another channel or pattern was selected as the dialog closed"
        except BridgeError as error:
            stop = stop or "FL Studio didn't answer after the dialog closed: %s" % error
        return stop

    def _confirm(self, run: PianoRollRun) -> None:
        window, title = self._open(run, CONFIRM_SUFFIX)
        if not self._close(window, "escape"):
            raise _Stop(
                "closed_by_user",
                "its dialog closed without the server's key, such as by the user, so the edit may have "
                "been made twice")
        self._save(run, CONFIRM_SUFFIX, title)

    def _save(self, run: PianoRollRun, suffix: str, title: str) -> None:
        # Half of a character pair can't be written as UTF-8, and must not stop the report.
        (self.folder / (run.run_id + suffix)).write_text(title, encoding="utf-8", errors="replace")

    def _open(self, run: PianoRollRun, suffix: str) -> tuple[int, str]:
        """Start the script and return its dialog and title, read from the right target."""

        window = self._start(run, suffix)
        try:
            title = self.windows.title(window)
            if title is None:
                raise OSError("the title of the script's dialog couldn't be read")
            on_target = self._on_target(run)
            if on_target and suffix == RUN_SUFFIX:
                self._save(run, suffix, title)
        except BaseException as error:
            self._abandon(window, error)
            raise
        if not on_target:
            raise _Stop(
                "target_changed",
                "another channel or pattern was selected during the run; " + self._cancel(window))
        return window, title

    # -- the call --------------------------------------------------------

    def execute(self) -> PianoRollScriptReport:
        if not _running.acquire(blocking=False):
            raise PianoRollRefusal("Another piano_roll_run_script call is still running.")
        try:
            return self._execute()
        finally:
            _running.release()

    def _execute(self) -> PianoRollScriptReport:
        started = self.clock()
        windows = self.windows.visible(self.pid)
        if MAIN_WINDOW not in windows.values():
            raise PianoRollRefusal("The connected FL Studio has no visible main window.")
        view = _read_state(self.client)
        if view["menu_open"] or {SCRIPT_DIALOG, MESSAGE_WINDOW, MENU_WINDOW} & set(windows.values()):
            raise PianoRollRefusal("FL Studio has a menu or dialog open; close it first.")
        # A server that stopped during a run can have left one.
        self._remove_marker()
        results: list[dict[str, Any]] = [
            {"run_id": run.run_id, "pattern": run.pattern, "channel": run.channel,
             "outcome": "not_run", "confirming_run": False, "title_start": None}
            for run in self.runs
        ]
        stopped = None
        for run, result in zip(self.runs, results):
            try:
                stopped = self._run(run, result)
            except _Stop as stop:
                result["outcome"], stopped = stop.outcome, str(stop)
                break
            except (BridgeError, OSError) as error:
                result["outcome"], stopped = "failed", "%s: %s" % (type(error).__name__, error)
                break
            if run.confirm:
                # Its own problems don't change what the first run did.
                try:
                    self._confirm(run)
                    result["confirming_run"] = True
                except (_Stop, BridgeError, OSError) as error:
                    stopped = "; ".join(filter(None, (stopped, "the confirming run failed: %s" % error)))
            if stopped is not None:
                break
        return PianoRollScriptReport(
            completed=stopped is None,
            stopped_because=stopped,
            runs=[PianoRollRunResult(**result) for result in results],
            seconds=round(self.clock() - started, 1),
            view_restored=self._restore(view),
        )

    def _restore(self, view: dict[str, Any]) -> bool:
        # FL Studio answers with an error window when asked to open a Piano Roll
        # while a script's dialog is open.
        if {SCRIPT_DIALOG, MESSAGE_WINDOW} & set(self.windows.visible(self.pid).values()):
            return False
        try:
            return self.client.call(
                "piano_roll.restore_view", channel_indices=view["channel_indices"],
                pattern=view["pattern_number"], piano_roll_visible=view["piano_roll_visible"],
                session_fingerprint=self.session,
            )["verified"]
        except BridgeError:
            return False


def run_piano_roll_script(
    script_name: str, runs: list[PianoRollRun], *, session_fingerprint: str | None = None
) -> PianoRollScriptReport:
    return PianoRollScriptRunner(script_name, runs, session_fingerprint=session_fingerprint).execute()
