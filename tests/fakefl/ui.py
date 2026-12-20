import _state
import midi

def getVersion(mode=4): return "Producer Edition v26.1.3 [build 5336]"
def getProgTitle(): return "FL Studio 2026"
def setHintMsg(msg): _state.HINT = msg
def isMetronomeEnabled(): return _state.METRONOME
def isPrecountEnabled(): return _state.PRECOUNT
def getHintMsg(): return _state.HINT


def showWindow(window):
    _state.VISIBLE_WINDOWS.add(window)


def getVisible(window):
    return window in _state.VISIBLE_WINDOWS


def hideWindow(window):
    _state.VISIBLE_WINDOWS.discard(window)


def setFocused(window):
    if window in _state.VISIBLE_WINDOWS:
        _state.FOCUSED_WINDOW = window


def getFocused(window):
    return _state.FOCUSED_WINDOW == window and window in _state.VISIBLE_WINDOWS


def openEventEditor(event_id, mode, new_window=False):
    _state.PIANO_ROLL_CHANNEL = (event_id - midi.REC_Chan_PianoRoll) // 1024
    _state.VISIBLE_WINDOWS.add(midi.widPianoRoll)


def isInPopupMenu():
    return _state.MENU_POSITION is not None


def closeActivePopupMenu():
    _state.MENU_POSITION = None


def down(steps=1):
    if _state.MENU_POSITION is not None:
        _state.MENU_POSITION = (_state.MENU_POSITION + steps) % len(_state.PIANO_ROLL_MENU)
        _state.HINT = _state.PIANO_ROLL_MENU[_state.MENU_POSITION]
