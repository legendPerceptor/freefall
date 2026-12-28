"""Bounded progress checks for clients negotiating window.chain.v1."""

from collections import deque
from io import BytesIO

from PIL import Image


def follows(previous, cmd):
    """Mirror WindowSequence.canFollow. A new turn never replays the suffix."""
    if cmd.verb in ("type", "el_type"):
        return ("\n" not in cmd.args["text"] and
                (previous.verb in ("click", "el_press") or previous.raw.lower() == "press ctrl+a"))
    if previous.verb == "drag" or previous.raw.lower() == "press ctrl+a":
        return cmd.raw.lower() == "press ctrl+c"
    return previous.verb in ("click", "el_press") and (
        cmd.verb in ("click", "el_press", "drag") or
        cmd.raw.lower() in ("press ctrl+a", "press ctrl+c", "press ctrl+v")
    )


def thumbnail(jpeg):
    try:
        with Image.open(BytesIO(jpeg)) as im:
            im.draft("L", (48, 32))
            return im.convert("L").resize((48, 32)).tobytes()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def same(a, b):
    # Never count an action alone as a repeated state. Ignore cursor noise.
    return (a[:2] == b[:2] and a[2] is not None and b[2] is not None and
            sum(abs(x - y) for x, y in zip(a[2], b[2])) < len(a[2]) * 1.5)


def action_key(cmd):
    # Distinguish identically named controls without retaining typed text or frame-local ids.
    el = cmd.args.get("element") or {}
    point = tuple(round(el.get(k, cmd.args.get(k, 0)) / 8) for k in ("x", "y"))
    return cmd.verb, el.get("title"), point, cmd.raw.lower() if cmd.verb == "press" else ""


def layout_key(table):
    return tuple((e.get("role"), e.get("title"), e.get("value"))
                 for e in table.elements.values()) if table else ()


class WindowProgress:
    def __init__(self):
        self.history = deque(maxlen=20)
        self.focus_failures = deque(maxlen=10)
        self.scope = None

    def blocked(self, scope, frame, table, prefix):
        if not scope or scope != self.scope:
            return False
        for history, threshold in ((self.focus_failures, 3), (self.history, 4)):
            candidates = [old for old in history if old[1] == tuple(prefix)]
            if len(candidates) >= threshold:
                state = layout_key(table), tuple(prefix), thumbnail(frame.jpeg)
                if sum(same(old, state) for old in candidates) >= threshold:
                    return True
        return False

    def record(self, scope, frame, table, actions, focus_failed):
        if not scope or scope != self.scope:
            self.history.clear()
            self.focus_failures.clear()
            self.scope = scope
        if not scope or not actions:
            return
        if focus_failed:
            self.history.clear()
            self.focus_failures.append((layout_key(table), tuple(actions), thumbnail(frame.jpeg)))
            if len(self.focus_failures) >= 2:
                return "warn", "Repeated focus failure. Select a labelled editable field or report the blocker."
            return
        if any(a[0] in ("type", "el_type", "el_focus") for a in actions):
            self.focus_failures.clear()
        # Do not suppress legitimate repeated data entry, scrolling or waits.
        if any(a[0] not in ("click", "double", "el_press", "press") for a in actions):
            self.history.clear()
            return
        layout = layout_key(table)
        self.history.append((layout, tuple(actions), thumbnail(frame.jpeg)))
        recent = list(self.history)
        # Intermediate attempts (e.g. another key in an open menu) can
        # break a strict ABAB sequence without reaching a different state.
        visits = sum(same(old, recent[-1]) for old in recent)
        if visits >= 4:
            return "avoid", "Repeated action on the same screen. Verify the result or use a different route."
        repeated = any(
            len(recent) >= period * 2 and all(same(recent[-i], recent[-i - period])
                                               for i in range(1, period + 1))
            for period in range(1, 6)
        )
        if repeated or visits >= 3:
            return "warn", ("The same window and actions recurred. Check whether the goal is already visible. "
                            "If yes, done with the observed result. Otherwise try a different route or explain the blocker.")
