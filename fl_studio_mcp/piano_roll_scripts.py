"""Run one allowed Piano Roll script of the user's in FL Studio's open project.

Added by this fork. The user names the scripts the server may start and one
folder (``SCRIPTS_SETTING`` and ``FOLDER_SETTING``). The server writes no
scripts and knows nothing of what they do. FL Studio's Piano Roll Python can't
write files, so a script reports back in the title of its own dialog, and the
caller says which title start means the dialog may be accepted.

One run, for each entry the caller gives:

1. The FL Studio script selects the target and opens its Piano Roll.
2. The server writes ``current_run.py`` into the folder, holding the run's ID.
   The Piano Roll script imports it to know which of the caller's files to use.
3. The FL Studio script steps the Piano Roll menu down to the script's name. The
   server posts Enter to FL Studio's own menu window, and the Piano Roll
   script's dialog opens with the run's ID in its title.
4. The server checks that the target is still selected, saves the title to the
   folder, and posts Enter (accept) or Escape (cancel) to that dialog. Where
   the caller says so, the user clicks instead.
5. After a dialog that may have been accepted, the script runs once more with
   ``CONFIRMING = True`` in ``current_run.py``. It must then edit nothing; its
   title shows the notes FL Studio stored.

The server can't tell whether its key or the user's click closed a dialog, so it
reports only what it did and saw. The confirming run's title is what shows
whether an edit was made.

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

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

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
# How long to look for this run's dialog after a problem, to cancel it.
LATE_SECONDS = 2.0
# How long a new dialog without the run's ID may stay before it counts
# as someone else's.
STRANGER_SECONDS = 2.0
USER_SECONDS = 60.0
POLL_SECONDS = 0.03
# The dialog's title text before its first "|", which the result quotes.
TITLE_START_LENGTH = 160
# No test follows this advice, since only the user's own script can read the channel.
READ_FIRST = "read the channel before trying again, since the edit may be there"

Outcome = Literal["finished", "stopped", "not_run"]


class PianoRollRefusal(RuntimeError):
    """A run refused before anything in FL Studio changed."""


class _Stop(Exception):
    """Ends a call after a run that did not go as the caller said."""


class _NotStarted(_Stop):
    """The script wasn't in the menu, so nothing was highlighted or could be picked."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class PianoRollRun(_Model):
    run_id: str = Field(
        pattern=RUN_ID_PATTERN,
        description="The ID the script's dialog title must hold. Each ID starts the script for one edit only.",
    )
    pattern: StrictInt = Field(ge=1, description="Pattern number.")
    channel: StrictInt = Field(ge=0, description="Global Channel Rack index from channel_list.")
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
        description="auto: accept the dialog. user: the user clicks, within 60 seconds, or it is cancelled. never: cancel it, for a run that only reads.",
    )
    confirm: bool = Field(
        default=True,
        description="Run the script once more afterwards, without an edit, to record the notes FL stored. Required unless accept=never, since nothing else shows whether the edit was made.",
    )

    @model_validator(mode="after")
    def _edit_needs_confirm(self) -> PianoRollRun:
        if self.accept != "never" and not self.confirm:
            raise ValueError("accept=%s needs confirm=true" % self.accept)
        return self


class PianoRollRunResult(_Model):
    run_id: str
    pattern: int
    channel: int
    outcome: Outcome = Field(
        description="finished: the dialog had the expected title and closed. stopped: it didn't get that far. Neither says whether an edit was made; the script's own tool does, from the saved titles.",
    )
    confirming_run: bool = Field(description="Whether the confirming run's title was saved.")
    title_start: str | None = Field(description="The dialog title up to its first '|'.")


class PianoRollScriptReport(_Model):
    completed: bool = Field(description="Every step of every run was carried out.")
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
        # No test follows this advice, which restarts FL Studio.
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
        self.dialog: int | None = None  # The open dialog of the run under way.
        self.expected_id: str | None = None  # The run whose dialog hasn't opened yet.
        self.strangers: dict[int, float] = {}  # Other script dialogs, and when each was first seen.
        names, self.folder = settings()
        if script_name not in names:
            raise PianoRollRefusal(
                "%r is not one of the scripts this server may start: %s" % (script_name, ", ".join(names))
            )
        if not runs:
            raise PianoRollRefusal("runs must hold at least one run.")
        if len({run.run_id for run in runs}) != len(runs):
            raise PianoRollRefusal("Two runs have the same run_id.")
        used = [run.run_id for run in runs if (self.folder / (run.run_id + RUN_SUFFIX)).exists()]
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

    def _call(self, command: str, **arguments: Any) -> dict[str, Any]:
        answer = self.client.call(command, **arguments)
        self._check_windows()
        return answer

    def _state(self) -> dict[str, Any]:
        return self._call("piano_roll.state")

    def _look(self, stranger_seconds: float = STRANGER_SECONDS) -> str | None:
        """Find this run's dialog if it has opened. Return what else FL Studio shows that
        the user must close, if anything.

        No message or script dialog was open when the call started, so any there now is new.
        """

        problem = None
        for window, name in self.windows.visible(self.pid).items():
            if name == MESSAGE_WINDOW:
                problem = "FL Studio shows a message; read it and close it"
            if name != SCRIPT_DIALOG or window == self.dialog:
                continue
            title = self.windows.title(window)
            if self.expected_id is not None and self.expected_id in (title or "")[:TITLE_START_LENGTH]:
                self.dialog, self.expected_id = window, None
                # FL Studio may give a later dialog the same handle.
                self.strangers.pop(window, None)
                continue
            # One that is still opening may not have its title yet, and while FL Studio is
            # busy the title can't be read.
            if title is None and stranger_seconds:
                continue
            if self.clock() - self.strangers.setdefault(window, self.clock()) >= stranger_seconds:
                problem = problem or "FL Studio shows another script's dialog; look at it and close it"
        return problem

    def _check_windows(self) -> None:
        problem = self._look()
        if problem is not None:
            raise _Stop(problem)

    def _on_target(self, run: PianoRollRun) -> bool:
        return self._matches(self._state(), run)

    def _matches(self, state: dict[str, Any], run: PianoRollRun) -> bool:
        return (
            state["session_fingerprint"] == self.session
            and state["channel_indices"] == [run.channel]
            and state["pattern_number"] == run.pattern
            and state["piano_roll_visible"] is True
        )

    def _wait(self, seconds: float, done: Callable[[], Any], check: bool = True) -> Any:
        deadline = self.clock() + seconds
        while True:
            if check:
                self._check_windows()
            value = done()
            if value or self.clock() >= deadline:
                return value
            self.sleep(POLL_SECONDS)

    # -- one run ---------------------------------------------------------

    def _open(self, run: PianoRollRun, suffix: str) -> tuple[int, str]:
        """Open the target, start the script and save its title. Return its dialog and title."""

        guard = {"expected_before": {"channel_fingerprint": run.channel_fingerprint}} if run.channel_fingerprint else {}
        opened = self._call(
            "piano_roll.open", channel=run.channel, index_scope="global", pattern=run.pattern,
            session_fingerprint=self.session, **guard,
        )
        if not opened["verified"]:
            raise _Stop("FL Studio didn't open the Piano Roll of that channel and pattern")
        # A second dialog of this run's edit has the same ID, and must not pass for the confirming run's.
        left = self._look(stranger_seconds=0)
        if left is not None:
            raise _Stop(left)
        if suffix == RUN_SUFFIX:
            # Uses the ID up, whatever happens next: the script may make its edit.
            (self.folder / (run.run_id + suffix)).touch(exist_ok=False)
        try:
            try:
                (self.folder / MARKER_NAME).write_text(
                    'RUN_ID = "%s"\nCONFIRMING = %s\n' % (run.run_id, suffix == CONFIRM_SUFFIX), encoding="ascii")
                self.expected_id = run.run_id
                self._choose_script(run)
                self._wait(DIALOG_SECONDS, lambda: self.dialog)
            finally:
                # The script reads the marker before its dialog opens, and must do nothing without it.
                self._remove_marker()
            if self.dialog is None:
                raise _Stop(
                    "the script's dialog wasn't seen within %d seconds; the mouse may have picked another "
                    "menu item, so check the channel" % DIALOG_SECONDS)
            window, title = self.dialog, self.windows.title(self.dialog)
            if title is None:
                raise _Stop("the title of the script's dialog couldn't be read")
            if not self._on_target(run):
                raise _Stop("another channel or pattern was selected during the run")
            # Half of a character pair can't be written or sent as UTF-8, and must not stop the report.
            title = title.encode("utf-8", "replace").decode("utf-8")
            self._save(run, suffix, title)
        except _NotStarted:
            self.expected_id = None
            if suffix == RUN_SUFFIX:
                (self.folder / (run.run_id + suffix)).unlink(missing_ok=True)
            raise
        except (_Stop, BridgeError, OSError) as error:
            raise _Stop(_describe(error) + self._abandon()) from error
        except BaseException:
            self._abandon()
            raise
        return window, title

    def _abandon(self) -> str:
        """Cancel this run's dialog, also one that opens late. Return what to add to the reason."""

        def look() -> int | None:
            self._look()
            return self.dialog

        self._wait(LATE_SECONDS, look, check=False)
        self.expected_id = None
        if self.dialog is None:
            return "; if the script's dialog opens later, close it with the X in its corner"
        try:
            self._close(self.dialog, "escape")
        except _Stop as stop:
            return "; %s" % stop
        return ""

    def _remove_marker(self) -> None:
        # Another program, such as a virus scanner, can hold the file. Leaving it is
        # safe, since the next run replaces it; failing here would leave a dialog open.
        with contextlib.suppress(OSError):
            (self.folder / MARKER_NAME).unlink(missing_ok=True)

    def _choose_script(self, run: PianoRollRun) -> None:
        """Post Enter to the menu. From then on the script may start, so return and let
        the caller wait for its dialog, however the menu behaves."""

        try:
            self._call("piano_roll.highlight_script", name=self.script_name, session_fingerprint=self.session)
        except BridgeCommandError as error:
            if "menu has no script named" not in str(error):
                raise  # Such as a menu that closed early, where the user may have picked something.
            raise _NotStarted("the Piano Roll menu has no script named %r" % self.script_name) from error
        posted = closed = False
        try:
            # FL Studio 26.2.1 shows two menu windows, and only one takes the key.
            for menu, name in self.windows.visible(self.pid).items():
                if name != MENU_WINDOW:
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
                # The FL Studio script also closes the menu by itself after a few seconds.
                with contextlib.suppress(BridgeError):
                    self.client.call("piano_roll.close_menu")
        if not posted:
            raise _Stop(
                "the script couldn't be chosen from the Piano Roll menu; the mouse may have moved in it "
                "or picked something")

    def _close(self, window: int, key: Literal["enter", "escape"]) -> None:
        """Close this run's dialog, unless the user already has."""

        def closed() -> bool:
            return not self.windows.is_open(window)

        for _ in range(2):
            if closed():
                break
            self.windows.post_key(window, key)
            if self._wait(CLOSE_SECONDS, closed, check=False):
                break
            # FL Studio may be busy. It answers this only after it has handled the key.
            with contextlib.suppress(BridgeError):
                self.client.call("piano_roll.state")
        if not self._wait(CLOSE_SECONDS, closed, check=False):
            raise _Stop("the script's dialog didn't close; close it with the X in its corner")
        self.dialog = None

    def _run(self, run: PianoRollRun, result: dict[str, Any]) -> str | None:
        """Do one run and set its outcome. Return why the call must stop after it, if it must."""

        window, title = self._open(run, RUN_SUFFIX)
        result["title_start"] = title.partition("|")[0].strip()[:TITLE_START_LENGTH]
        if not title.startswith(run.keep_title):
            raise _Stop("the script reported something other than the expected title" + self._abandon())
        stop = None
        if run.accept == "user":
            try:
                if not self._wait(USER_SECONDS, lambda: not self.windows.is_open(window)):
                    stop = "no click closed the dialog within %d seconds, so Escape was sent" % USER_SECONDS
            except _Stop as error:
                if not self.windows.is_open(window):
                    result["outcome"] = "finished"
                raise _Stop("%s%s" % (error, self._abandon())) from error
        self._close(window, "enter" if run.accept == "auto" else "escape")
        result["outcome"] = "finished"
        if not self._on_target(run):
            stop = stop or "another channel or pattern was selected as the dialog closed"
        return stop

    def _confirm(self, run: PianoRollRun, result: dict[str, Any]) -> None:
        window, _ = self._open(run, CONFIRM_SUFFIX)
        # This run can't edit, so it doesn't matter who closes its dialog or how.
        result["confirming_run"] = True
        self._close(window, "escape")
        self._state()

    def _save(self, run: PianoRollRun, suffix: str, title: str) -> None:
        (self.folder / (run.run_id + suffix)).write_text(title, encoding="utf-8")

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
            except (_Stop, BridgeError, OSError) as error:
                stopped = _describe(error)
                if result["outcome"] == "not_run":
                    result["outcome"] = "stopped"
            else:
                if run.confirm:
                    try:
                        self._confirm(run, result)
                    except (_Stop, BridgeError, OSError) as error:
                        stopped = "; ".join(filter(None, (stopped, "the confirming run: " + _describe(error))))
            if stopped is None:
                stopped = self._look(stranger_seconds=0)
            if stopped is not None:
                script_started = (self.folder / (run.run_id + RUN_SUFFIX)).exists()
                if script_started and run.accept != "never" and not result["confirming_run"]:
                    stopped += "; " + READ_FIRST
                break
        restored = self._restore(view)
        left = self._look(stranger_seconds=0)
        if left is not None and left not in (stopped or ""):
            stopped = "; ".join(filter(None, (stopped, left)))
        return PianoRollScriptReport(
            completed=stopped is None,
            stopped_because=stopped,
            runs=[PianoRollRunResult(**result) for result in results],
            seconds=round(self.clock() - started, 1),
            view_restored=restored,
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


def _describe(error: Exception) -> str:
    return str(error) if isinstance(error, _Stop) else "%s: %s" % (type(error).__name__, error)


def run_piano_roll_script(
    script_name: str, runs: list[PianoRollRun], *, session_fingerprint: str | None = None
) -> PianoRollScriptReport:
    return PianoRollScriptRunner(script_name, runs, session_fingerprint=session_fingerprint).execute()
