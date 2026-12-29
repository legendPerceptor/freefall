"""Bounded progress checks for clients negotiating window.chain.v1."""

import re
from collections import deque
from io import BytesIO

from PIL import Image


def screen_buttons(frame):
    """Resolve unique foreground button names only on the model's own frame."""
    points = {}
    for row in (frame.meta or {}).get("screen_buttons", []):
        if not isinstance(row, dict):
            continue
        name, x, y = row.get("title"), row.get("x"), row.get("y")
        if not (isinstance(name, str) and name.isprintable() and name.strip() and len(name) <= 24
                and type(x) is int and 0 <= x < frame.width and type(y) is int and 0 <= y < frame.height):
            continue
        points[name] = None if name in points else (x, y)
    return {key: point for key, point in points.items() if point is not None}


def pending_control(cmd, table):
    """Keep a navigation label across dismissal, never a stale ID, point or field value."""
    if cmd.verb == "el_press":
        hits = [cmd.args["element"]]
    elif single_click(cmd) and table:
        x, y = cmd.args["x"], cmd.args["y"]
        hits = [e for e in table.elements.values()
                if e.get("role") in ("AXButton", "AXMenuItem", "AXTab", "AXLink")
                and e["x"] <= x < e["x"] + e["w"] and e["y"] <= y < e["y"] + e["h"]]
    else:
        return None
    if len(hits) != 1 or hits[0].get("role") not in ("AXButton", "AXMenuItem", "AXTab", "AXLink"):
        return None
    title = hits[0].get("title")
    return title if isinstance(title, str) and title.strip() and title.isprintable() and len(title) <= 80 else None


def single_click(cmd):
    return cmd.verb == "click" and cmd.args.get("count") == 1 and cmd.args.get("button") == "left"


def screen_follows(previous, cmd, linked_input=False):
    """Only clients that recheck focus can type against a click receipt."""
    if linked_input and cmd.verb == "type" and not any(ord(c) < 32 for c in cmd.args["text"]):
        return single_click(previous) or previous.raw.lower() == "press ctrl+a"
    if single_click(previous):
        return single_click(cmd) or cmd.raw.lower() == "press ctrl+a"
    return previous.raw.lower() == "press ctrl+a" and single_click(cmd)


def follows(previous, cmd):
    """Mirror WindowSequence.canFollow. A new turn never replays the suffix."""
    if cmd.verb in ("type", "el_type"):
        return ("\n" not in cmd.args["text"] and
                (previous.verb in ("click", "el_press") or previous.raw.lower() == "press ctrl+a"))
    if previous.raw.lower() == "press ctrl+a" and single_click(cmd):
        return True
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
        self.failed_focus_target = None

    def needs_focus_frame(self, scope, prefix, verb):
        """After a failed click+type, separate only that target's next write."""
        return bool(scope and scope == self.scope and prefix and verb in ("type", "el_type")
                    and prefix[-1] == self.failed_focus_target)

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
            self.failed_focus_target = None
        if not scope or not actions:
            return
        if focus_failed:
            if (len(actions) >= 2 and actions[-1][0] in ("type", "el_type")
                    and actions[-2][0] in ("click", "el_press")):
                self.failed_focus_target = actions[-2]
            self.history.clear()
            self.focus_failures.append((layout_key(table), tuple(actions), thumbnail(frame.jpeg)))
            if len(self.focus_failures) >= 2:
                return "warn", "Repeated focus failure. Inspect the intended field on the screenshot. Avoid repeating the same click."
            return
        if any(a[0] in ("type", "el_type", "el_focus") for a in actions):
            self.focus_failures.clear()
            self.failed_focus_target = None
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


def verification_only(remaining):
    # Match a single check, never an actionable list such as "save and verify".
    return bool(re.fullmatch(
        r"(?:none|(?:final )?(?:verify|confirm|check)(?: (?:applied|result|completion|formatting|changes|success))?"
        r"|无|(?:只需|仅需|最后)?(?:验证|确认|核对|检查)(?:结果|是否生效|已应用|格式)?)",
        remaining.strip().rstrip(".。"), re.I))


class TaskProgress:
    """Task-local planner memory. Never retain typed text or clipboard contents."""

    def __init__(self):
        self.remaining = ""
        self.receipts = deque(maxlen=4)
        self.transfer = ""

    def completion_error(self, plan):
        # Called only for an explicit done. A fresh visual judgment supersedes
        # planner bookkeeping, never the dispatch gate or the device check.
        if plan.get("judge") == "success" and (
                "remaining" not in plan or verification_only(plan["remaining"])):
            return None
        remaining = plan.get("remaining", self.remaining)
        if remaining and remaining.casefold() != "none":
            return 'Unfinished steps remain. Verify the whole goal before reporting remaining="none".'
        return None

    def record(self, plan, results):
        # Predictions never stand in for dispatch receipts. Read-only turns keep
        # the last known work list, even if a later reply omits plan metadata.
        remaining = plan.get("remaining", "")
        if remaining and remaining.casefold() != "none":
            self.remaining = remaining
        elif remaining and plan.get("judge") == "success":
            self.remaining = ""
        batch = []
        for cmd, result in results:
            key = cmd.raw.lower() if cmd.verb == "press" else ""
            copy = key in ("press ctrl+c", "press cmd+c")
            paste = key in ("press ctrl+v", "press cmd+v")
            verb = "copy selection" if copy else "paste" if paste else cmd.verb
            ok = not result.error and result.posted_t is not None
            batch.append(verb + (" acknowledged" if ok else " not confirmed"))
            if copy:
                if not ok:
                    self.transfer = "copy_failed"
                elif result.via == "window-press":
                    self.transfer = "copy_confirmed"
                else:
                    self.transfer = "copy_sent"
            elif paste:
                self.transfer = "paste_sent" if ok else "paste_unconfirmed"
            elif cmd.verb == "copy" or key in ("press ctrl+x", "press cmd+x"):
                self.transfer = "source_changed"
            elif self.transfer and ((cmd.verb == "open" and ok) or result.opened_app
                                    or key in ("press escape", "press esc")):
                self.transfer = "source_changed"
        if batch:
            self.receipts.append(batch[:24])

    def context(self):
        state = {}
        if self.remaining:
            state["remaining (previous plan, verify)"] = self.remaining
        if self.receipts:
            state["recent batches (acknowledgement is not proof of effect)"] = list(self.receipts)
        if self.transfer:
            state["transfer"] = self.transfer
            state["check"] = {
                "copy_confirmed": "Clipboard change confirmed, contents unknown. If transfer requested, verify the "
                                  "destination in the same window, paste once with press ctrl+v, then verify the result.",
                "copy_sent": "Copy shortcut sent only. Check the source selection and copy indicator before pasting. "
                             "If transfer requested and confirmed, select the destination, paste once and verify.",
                "copy_failed": "Copy not confirmed. Do not paste stale clipboard contents. Recheck source and selection.",
                "paste_sent": "Paste sent. Inspect destination for requested content. Do not paste again to verify.",
                "paste_unconfirmed": "Paste uncertain. Check destination before any retry. Avoid duplicate writes.",
                "source_changed": "Clipboard or window context changed. Do not rely on the earlier copy.",
            }[self.transfer]
        return state
