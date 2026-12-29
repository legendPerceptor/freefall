"""Bounded progress checks for clients negotiating window.chain.v1."""

import re
from collections import deque
from io import BytesIO

from PIL import Image

from ..types import Frame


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


_CONTROLS = {"AXButton", "AXMenuItem", "AXTab", "AXLink"}


def _inside(e, x, y):
    return e["x"] <= x < e["x"] + e["w"] and e["y"] <= y < e["y"] + e["h"]


def _leaf(table, x, y):
    hits = [e for e in table.elements.values() if e.get("role") in _CONTROLS and _inside(e, x, y)]
    # Only discard strict ancestors. Overlapping siblings and coincident
    # controls remain ambiguous, even if one has a smaller area.
    leaves = [e for e in hits if not any(
        f["w"] * f["h"] < e["w"] * e["h"] and _inside(e, f["x"], f["y"])
        and _inside(e, f["x"] + f["w"] - 1, f["y"] + f["h"] - 1) for f in hits)]
    return leaves[0] if len(leaves) == 1 else None


def _target(cmd, table):
    if cmd.verb == "el_press":
        row = cmd.args["element"]
    elif single_click(cmd) and table:
        x, y = cmd.args["x"], cmd.args["y"]
        row = _leaf(table, x, y)
        if not row:
            return None
    else:
        return None
    name = row.get("title")
    if (row.get("role") in _CONTROLS and isinstance(name, str) and name.strip()
            and name.isprintable() and len(name) <= 80):
        return row


def _identity(row):
    return tuple(row.get(k) for k in ("role", "title", "value", "x", "y", "w", "h"))


def _stable_patch(old, new, row):
    # Check the control itself, not the surrounding popup. A flat patch
    # cannot establish that an underlying AX control is actually visible.
    from PIL import ImageChops, ImageStat
    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > new.width or y + h > new.height:
        return False
    try:
        patches = []
        for frame in (old, new):
            with Image.open(BytesIO(frame.jpeg)) as im:
                if im.size != (new.width, new.height):
                    return False
                patches.append(im.crop((x, y, x + w, y + h)).convert("L"))
        diff = ImageChops.difference(*patches)
        center = (max(0, w // 2 - 18), 0, min(w, w // 2 + 18), h)
        if ImageStat.Stat(diff.crop(center)).mean[0] >= 3:
            return False
        # A popup may cover one end of a long row. Require stable
        # visible detail on the other side as well as the click point.
        regions = [(0, 0, w, h)]
        if w > 6 * h:
            regions = [(0, 0, w // 2, h), (w // 2, 0, w, h)]
        return any(ImageStat.Stat(patches[1].crop(box)).stddev[0] > 4
                   and ImageStat.Stat(diff.crop(box)).mean[0] < 3 for box in regions)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


class UnverifiedWrite:
    """Protect the uncertain edit, while leaving independent navigation available."""

    def __init__(self, cmd, seq, *, search=False, empty_retry=False):
        self.seq = seq
        self.editor = self.field(cmd)
        self.search = search
        self.empty_retry = empty_retry

    def retry_target(self, frame, table):
        # A hidden AX value is not proof of emptiness. Only a client able to
        # recheck the original field locally can accept this special command.
        if not (self.search or self.empty_retry) or frame.seq <= self.seq or not table or table.frame_seq != frame.seq:
            return None
        role = self.editor[0] if self.empty_retry and self.editor else "AXSearchField"
        if role not in ("AXSearchField", "AXTextField"):
            return None
        fields = [row for row in table.elements.values() if row.get("role") == role
                  and (not self.editor or self.editor == (row["role"], row.get("title")))]
        return fields[0] if len(fields) == 1 and not fields[0].get("value") else None

    def can_retry(self, cmd, frame, table, previous=None):
        if cmd.verb not in ("type", "el_type") or cmd.args.get("ax_only"):
            return False
        text = cmd.args.get("text", "")
        row = self.retry_target(frame, table)
        if previous:
            if not self.empty_retry or not row:
                return False
            if single_click(previous):
                if not _inside(row, previous.args["x"], previous.args["y"]):
                    return False
            elif previous.verb != "el_focus" or previous.args.get("element") != row:
                return False
        return bool(row and text.strip() and text.isprintable()
                    and (cmd.verb == "type" or cmd.args.get("element") == row))

    @staticmethod
    def field(cmd):
        row = cmd.args.get("element")
        if row and row.get("role") in ("AXTextArea", "AXTextField", "AXSearchField") and row.get("title"):
            return row["role"], row["title"]
        return None

    def blocks(self, cmd, frame, table):
        if cmd.verb == "press":
            keys = set(cmd.args.get("keys", ()))
            return bool(keys & {"enter", "return"}) or cmd.raw.lower() in (
                "press ctrl+v", "press cmd+v", "press shift+insert")
        if cmd.verb in ("type", "el_type"):
            # Neither another spelling of the same command nor clicking
            # the same field again proves the original write failed.
            other = self.field(cmd)
            return (not self.editor or not other or other == self.editor
                    or frame.seq <= self.seq or not table or table.frame_seq != frame.seq
                    or "\n" in cmd.args["text"] or "\r" in cmd.args["text"])
        row = _target(cmd, table)
        if not row and table and cmd.verb in ("click", "double"):
            row = _leaf(table, cmd.args["x"], cmd.args["y"])
        return bool(row and re.search(
            r"^(发送|提交|确认支付|付款|下单)(?:$|按钮|订单|消息|表单|\s)|^(send|submit|pay|place order)\b",
            (row.get("title") or "").strip(), re.I))


class PendingPlan:
    """One-shot continuation. Never store text, frame-local IDs or executable model lines."""

    def __init__(self, scope, frame, table, previous, commands, *, not_before=0):
        self.not_before = not_before
        self.scope = scope
        self.before = Frame(frame.jpeg, frame.width, frame.height, frame.t, seq=frame.seq)
        self.steps = []
        self.targets = []
        self.dismiss = previous.raw.lower() in ("press escape", "press esc")
        self.count = len(table) if table else 0
        self.app = table.app if table else None
        for cmd in commands:
            row = _target(cmd, table)
            target = None
            if row:
                if table and not table.truncated and sum(
                        e.get("title") == row["title"] and e.get("role") == row["role"]
                        for e in table.elements.values()) == 1:
                    target = _identity(row)
                self.steps.append((cmd.verb, row["title"]))
            else:
                self.steps.append((cmd.raw.lower() if cmd.verb == "press" else cmd.verb, None))
            self.targets.append(target)

    @property
    def target(self):
        return self.targets[0]

    def advance(self, frame):
        self.steps.pop(0)
        self.targets.pop(0)
        self.before = Frame(frame.jpeg, frame.width, frame.height, frame.t, seq=frame.seq)
        self.dismiss = False
        return self if self.steps else None

    def resolve(self, scope, frame, table):
        if (not self.target or not scope or self.scope != scope or not table or table.truncated
                or table.app != self.app or table.frame_seq != frame.seq or frame.seq <= self.before.seq
                or frame.t < self.not_before
                or (frame.width, frame.height) != (self.before.width, self.before.height)):
            return None
        role, name = self.target[:2]
        matches = [(n, e) for n, e in table.elements.items()
                   if e.get("role") == role and e.get("title") == name]
        if len(matches) != 1 or _identity(matches[0][1]) != self.target:
            return None
        n, row = matches[0]
        # The client activates the center of a numbered row. A new overlay
        # or a page-sized container must not redirect the original gesture.
        if (row["w"] * row["h"] > frame.width * frame.height // 2 or
                _leaf(table, row["x"] + row["w"] // 2, row["y"] + row["h"] // 2) is not row):
            return None
        if (re.search(r"删除|清空|清除|发送|提交|支付|购买|移除|确认|允许|授权|转账|保存|"
                      r"\b(delete|clear|send|submit|pay|buy|remove|confirm|allow|save|ok)\b", name, re.I)
                or not _stable_patch(self.before, frame, row)):
            return None
        if self.dismiss and (self.count <= len(table) or frame.jpeg == self.before.jpeg):
            return None  # no positive evidence that the popup went away
        return f"press #{n}"


def single_click(cmd):
    return cmd.verb == "click" and cmd.args.get("count") == 1 and cmd.args.get("button") == "left"


def screen_follows(previous, cmd, linked_input=False, clipboard=False):
    """Only clients that recheck focus can type against a click receipt."""
    if clipboard and cmd.raw.lower() in ("press ctrl+c", "press ctrl+v"):
        return single_click(previous) or previous.raw.lower() == "press ctrl+a"
    if linked_input and cmd.verb == "type" and not any(ord(c) < 32 for c in cmd.args["text"]):
        return single_click(previous) or previous.raw.lower() == "press ctrl+a"
    if single_click(previous):
        return single_click(cmd) or cmd.raw.lower() == "press ctrl+a"
    return previous.raw.lower() == "press ctrl+a" and single_click(cmd)


def needs_observation(previous, cmd, table=None):
    """Fast path only for targets the client can validate on the original frame."""
    if previous.verb in ("open", "scroll", "double", "drag", "type", "el_type"):
        return True
    if previous.verb == "press" and previous.raw.lower() != "press ctrl+a":
        return True
    if previous.raw.lower() == "press ctrl+a" and cmd.raw.lower() == "press backspace":
        # The device also verifies the selected field receipt and live focus.
        fields = [e for e in table.elements.values() if e.get("role") in
                  ("AXTextArea", "AXTextField", "AXSearchField")] if table else []
        return not fields
    if cmd.verb == "press":
        return cmd.raw.lower() not in ("press ctrl+a", "press ctrl+c", "press ctrl+v")
    if cmd.verb == "el_type":
        return "\n" in cmd.args["text"]
    return cmd.verb not in ("click", "el_press", "drag", "type")


def thumbnail(jpeg):
    try:
        with Image.open(BytesIO(jpeg)) as im:
            im.draft("L", (48, 32))
            return im.convert("L").resize((48, 32)).tobytes()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def same(a, b, *, selection=False):
    # Never count an action alone as a repeated state. Ignore cursor noise.
    return (a[0] == b[0] and (selection or a[1] == b[1]) and a[2] is not None and b[2] is not None and
            sum(abs(x - y) for x, y in zip(a[2], b[2])) < len(a[2]) * 1.5)


def action_key(cmd):
    # Distinguish identically named controls without retaining typed text or frame-local ids.
    el = cmd.args.get("element") or {}
    point = tuple(round(el.get(k, cmd.args.get(k, 0)) / 8) for k in ("x", "y"))
    return cmd.verb, el.get("title"), point, cmd.raw.lower() if cmd.verb == "press" else ""


def layout_key(table):
    return tuple((e.get("role"), e.get("title"), e.get("value"))
                 for e in table.elements.values()) if table else ()


def edit_point(cmd):
    if single_click(cmd):
        return cmd.args["x"], cmd.args["y"]
    if cmd.verb in ("el_press", "el_type"):
        row = cmd.args.get("element") or {}
        if all(type(row.get(k)) is int for k in ("x", "y", "w", "h")):
            return row["x"] + row["w"] // 2, row["y"] + row["h"] // 2
    return None


class EditReview:
    """One acknowledged edit. Only action kinds and positions enter the review prompt."""

    def __init__(self, scope, index, frame, batch):
        self.scope, self.index = scope, index
        self.before = Frame(frame.jpeg, frame.width, frame.height, frame.t, seq=frame.seq)
        self.points = []
        self.facts = []
        self.confirmed = self.reviewed = False
        for cmd, res in batch:
            if res.error or res.posted_t is None:
                self.facts.clear()
                self.points.clear()
                continue
            point = edit_point(cmd)
            if point is not None:
                self.points.append(point)
                if cmd.verb != "el_type":
                    self.facts.append(f"clicked ({point[0]}, {point[1]})")
            if cmd.raw.lower() in ("press ctrl+a", "press cmd+a"):
                self.facts.append("Select All")
            if cmd.verb in ("type", "el_type"):
                self.facts.append("text input")

    def matches(self, scope):
        # The first foreground report may arrive after typing. Only a
        # read-only check may use this refinement of the initial scope.
        return self.scope == scope or (isinstance(scope, tuple) and len(scope) == 3 and scope[0] == "screen"
                                       and self.scope == ("screen", "", scope[2]))

    def starts_again(self, cmd, frame):
        point = edit_point(cmd)
        return bool(self.confirmed and not self.reviewed and point and cmd.verb in ("click", "el_press")
                    and (frame.width, frame.height) == (self.before.width, self.before.height)
                    and any(abs(x - point[0]) <= 12 and abs(y - point[1]) <= 12 for x, y in self.points))

    def detail(self, frame):
        if not self.points or (frame.width, frame.height) != (self.before.width, self.before.height):
            return None
        x, y = self.points[-1]
        if not (0 <= x < frame.width and 0 <= y < frame.height):
            return None
        w, h = min(frame.width, 320), min(frame.height, 112)
        left = min(max(0, x - w // 2), frame.width - w)
        top = min(max(0, y - h // 2), frame.height - h)
        try:
            with Image.open(BytesIO(frame.jpeg)) as image:
                patch = image.crop((left, top, left + w, top + h))
                buf = BytesIO()
                patch.resize((w * 2, h * 2)).convert("RGB").save(buf, "JPEG", quality=90)
                return Frame(buf.getvalue(), w * 2, h * 2, frame.t, label="current input area")
        except (OSError, ValueError, Image.DecompressionBombError):
            return None

    def evidence(self, frame):
        images = [frame]
        note = (" Image 1 is CURRENT. Client acknowledged in order: " + ", ".join(self.facts)
                + ". These are actions, not proof that they worked. Verify the visible result. "
                "A value in an active input or suggestion alone does not prove it was applied.")
        if self.before.jpeg and self.before.seq < frame.seq:
            images.append(self.before)
            note += " Image 2 is BEFORE the edit, for comparison only. Judge completion on image 1."
        detail = self.detail(frame)
        if detail:
            images.append(detail)
            note += f" Image {len(images)} enlarges the input area of image 1."
        return note, images


class WindowProgress:
    def __init__(self):
        self.scrolls = deque(maxlen=6)
        self.checkpoints = deque(maxlen=6)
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
        for history, threshold in ((self.focus_failures, 3), (self.history, 4), (self.checkpoints, 3)):
            candidates = [old for old in history if old[1] == tuple(prefix)]
            if len(candidates) >= threshold:
                state = layout_key(table), tuple(prefix), thumbnail(frame.jpeg)
                # A background control can consume the first click dismissing a menu.
                # Do not count that against a click on the now exposed control.
                pointer = history is self.history and len(prefix) == 1 and prefix[0][0] in ("click", "el_press")
                if sum(same(old, state) and not (pointer and _panel_change(old[2], state[2]))
                       for old in candidates) >= threshold:
                    return True
        return False

    def record(self, scope, frame, table, actions, focus_failed, *, checkpoint=False):
        if not scope or scope != self.scope:
            self.history.clear()
            self.focus_failures.clear()
            self.checkpoints.clear()
            self.scrolls.clear()
            self.scope = scope
            self.failed_focus_target = None
        if not scope or not actions:
            return
        scrolling = all(a[0] == "scroll" for a in actions)
        if not scrolling:
            self.scrolls.clear()
        if not checkpoint or focus_failed:
            self.checkpoints.clear()
        if focus_failed:
            if (len(actions) >= 2 and actions[-1][0] in ("type", "el_type")
                    and actions[-2][0] in ("click", "el_press")):
                self.failed_focus_target = actions[-2]
            self.history.clear()
            self.focus_failures.append((layout_key(table), tuple(actions), thumbnail(frame.jpeg)))
            if len(self.focus_failures) >= 2:
                if table and any(e.get("role") == "AXSearchField" for e in table.elements.values()):
                    return "warn", ("Repeated focus failure. If targeting an empty listed search field, use "
                                    "focus #N followed by type #N with the query. Verify results before continuing.")
                return "warn", ("Repeated focus failure. No text sent. Inspect the current field. "
                                "If a visual write also failed, stop retrying this field. "
                                "Use a different visible control or report the blocker.")
            return
        if any(a[0] in ("type", "el_type", "el_focus") for a in actions):
            self.focus_failures.clear()
            self.failed_focus_target = None
        if scrolling:
            # Compare pre-scroll views across turns. Changing direction or
            # nudging the pointer cannot mask a loop between two endpoints.
            self.history.clear()
            self.checkpoints.clear()
            state = layout_key(table), (), thumbnail(frame.jpeg)
            self.scrolls.append(state)
            visits = sum(same(old, state) for old in self.scrolls)
            if visits >= 3 or (len(self.scrolls) >= 4 and same(self.scrolls[-1], self.scrolls[-3])
                               and same(self.scrolls[-2], self.scrolls[-4])):
                search = any(e.get("role") == "AXSearchField" for e in table.elements.values()) if table else False
                return "warn", ("Repeated scrolling returned to the same view. Inspect the current screenshot. "
                                "Check the active pane and visible buttons. " +
                                ("Check search results first. If the search field is empty and input is allowed, "
                                 "search for the exact requested label instead of guessing a category. " if search else "") +
                                "Use a different route or go back instead of reversing direction again. "
                                "If blocked, report what is missing.")
            return
        if checkpoint:
            if isinstance(checkpoint, list) and all(a[0] in ("press", "click", "el_press") for a in actions):
                # Later steps may change while the first unsent action stays stuck.
                state = layout_key(table), tuple(actions), thumbnail(frame.jpeg), checkpoint[0]
                # Varying the click inside one field should still prompt a
                # review. Withhold only an exact match in blocked().
                if self.checkpoints and self.checkpoints[-1][3] != state[3]:
                    self.checkpoints.clear()
                self.checkpoints.append(state)
                selection = actions[-1][-1] == "press ctrl+a"
                if sum(same(old, state, selection=selection and old[1][-1][-1] == "press ctrl+a")
                       for old in self.checkpoints) >= 2:
                    return "warn", ("Only the same prefix ran again. The remaining steps were NOT sent. "
                                    "Check the screenshot and start at the first missing step or use another route. "
                                    "Skip unrelated cleanup.")
            return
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
                elif result.via in ("window-press", "screen-clipboard") and not result.unconfirmed:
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

_KEEP_BOTH = re.compile(r"新增文件|保留两者|保留两个文件|keep both|add new file|save a copy", re.I)

CONFLICT_GUIDE = (
    " A duplicate-name dialog means the upload is still pending. Verify the selected source and recipient. "
    "Unless the user explicitly requested replacement or an exact unchanged name, prefer the visible "
    "non-destructive keep-both option (新增文件 / 保留两者 / Keep both). Closing the dialog cancels the "
    "upload. Never overwrite without explicit authorization. If no suitable choice is clear, ask. "
    "Make one choice, then verify the new outgoing item. Do not attach it again."
)


def _panel_change(a, b):
    """A compact region on the 48x32 grid can disappear in a global mean."""
    if not a or not b or a == b:
        return None
    cells = [i for i, (x, y) in enumerate(zip(a, b)) if abs(x - y) >= 12]
    if not 6 <= len(cells) <= 384:
        return None
    xs, ys = [i % 48 for i in cells], [i // 48 for i in cells]
    left, top, right, bottom = min(xs), min(ys), max(xs) + 1, max(ys) + 1
    w, h = right - left, bottom - top
    if w >= 3 and h >= 2 and w * h <= min(480, 5 * len(cells)):
        return left, top, right, bottom


def _near_panel(point, rect, size, margin):
    if not rect or not point:
        return False
    x, y = point[0] * 48 / size[0], point[1] * 32 / size[1]
    left, top, right, bottom = rect
    return left - margin <= x < right + margin and top - margin <= y < bottom + margin


def _same_view(a, b):
    return same(((), (), a), ((), (), b)) and not _panel_change(a, b)


class NavigationReview:
    """Explain recent visual transitions. Never dispatch or reuse a previous element id."""

    def __init__(self):
        self.steps = deque(maxlen=2)
        self.scope = None

    def remember(self, scope, frame, table, results):
        actions = [(c, r) for c, r in results if c.verb not in ("inspect", "wait", "note", "say")]
        if not actions:
            return
        if len(actions) != 1 or not scope:
            self.steps.clear()
            return
        cmd, result = actions[0]
        point = edit_point(cmd) if single_click(cmd) or cmd.verb == "el_press" else None
        if (result.error or result.unconfirmed or result.unverified or result.posted_t is None
                or (not point and cmd.raw.lower() != "press escape")):
            self.steps.clear()
            return
        key = scope, frame.width, frame.height
        if self.scope != key:
            self.steps.clear()
        self.scope = key
        target = _target(cmd, table)
        self.steps.append((frame.seq, frame.t, thumbnail(frame.jpeg), point, _identity(target) if target else None))

    def feedback(self, scope, frame, table):
        size = frame.width, frame.height
        if not self.steps:
            return
        if (self.scope != (scope, *size) or min(size) <= 0 or
                not 0 <= frame.t - self.steps[0][1] <= 45):
            self.steps.clear()
            return
        seq, _, before, point, target = self.steps[-1]
        if frame.seq <= seq or not before:
            return
        now = thumbnail(frame.jpeg)
        if not now:
            return
        if _same_view(before, now):
            if point is None:
                return ("escape_unchanged", "Escape was sent but the view looks unchanged. Check whether the "
                        "panel is still open. Do not repeat Escape. Inspect the toolbar for a safe close control, "
                        "the panel toggle or another visible navigation target. Never click through a dialog.")
            return
        rect = _panel_change(before, now)
        returned = len(self.steps) >= 2 and _same_view(self.steps[-2][2], now)
        if returned:
            opener = self.steps[-2][3]
            if _near_panel(opener, rect, size, 2) and not _near_panel(point, rect, size, 0):
                match = [n for n, row in table.elements.items() if _identity(row) == target] if table and target else []
                label = f" (current #{match[0]})" if len(match) == 1 else ""
                last = f"Click at {point}{label}" if point else "Escape"
                return ("dismissed", f"View A → B → A. Click at {opener} may have opened a popup. {last} "
                        "appears to have only closed it. Do not reopen the same list. Check the current screen. "
                        "If navigation is still needed, select the intended underlying navigation control now. "
                        "Never repeat a submission or edit based on this hint.")
        if _near_panel(point, rect, size, 2):
            left, top, right, bottom = rect
            box = (left * size[0] // 48, top * size[1] // 32, right * size[0] // 48, bottom * size[1] // 32)
            cycle = f"View A → B → A after {self.steps[-2][3] or 'Escape'} then {point}. " if returned else ""
            return ("popup", cycle +
                    f"Click at {point} changed a small region {box} (left, top, right, bottom). "
                    "Check for a popup. AX controls behind it may only dismiss it. If the desired item is absent "
                    "from an open menu, use press escape first, then locate the underlying control on a fresh "
                    "screen. Do not toggle the same menu again.")
        if returned:
            first = self.steps[-2][3]
            return ("cycle", f"View A → B → A after {first or 'Escape'} then {point or 'Escape'}. "
                    "Check which action undid the transition. Avoid repeating that pair. "
                    "Verify the goal or take a different visible route.")


class ActionReview:
    """Bounded, task-local evidence. Never replay actions from old frames."""

    def __init__(self, task):
        self.navigation = NavigationReview()
        self.outgoing = bool(re.search(r"发送|发给|发到|提交|上传|分享|投递|\b(send|submit|upload|share)\b", task, re.I))
        self.dialog = deque(maxlen=2)
        # The last few source views cover e.g. a conversation, a menu and
        # the control opening a picker. Keep no AX metadata or typed text.
        self.before = deque(maxlen=3)
        self.unconfirmed = False
        self.owner = None
        self.pending = False
        self.resolving = False
        self.events = deque(maxlen=5)
        self.drag = None
        self.misses = 0
        self.drag_retry = None
        self.source = None
        self.last_click = None
        self.zoom = None

    def screen_origin(self, front, frame):
        """A foreground switch after a click is a hint, never a window binding."""
        if self.source and frame.t - self.source[1] > 60:
            self.source = None
        if not self.outgoing or not front:
            return None, False
        if self.source and front != self.source[0]:
            return self.source[0], True
        return front, False

    def menu_zoom(self, scope, frame):
        zoom, self.zoom = self.zoom, None
        if zoom and zoom[0] == scope and frame.seq > zoom[1]:
            return zoom[2]

    def retry_ready(self, scope, frame):
        if self.drag_retry:
            prior, w, h, at = self.drag_retry
            if (prior, w, h) != (scope, frame.width, frame.height) or frame.t - at > 45:
                self.drag_retry = None
                self.misses = 0
        return self.drag_retry is not None and self.misses == 1

    def remember(self, owner, temporary, scope, frame, table, results):
        self.navigation.remember(scope, frame, table, results)
        solo = len(results) == 1
        for cmd, result in results:
            if result.error or result.unconfirmed or result.unverified or result.posted_t is None:
                continue
            if cmd.verb == "drag":
                self.drag_retry = None
                self.drag = (scope, frame.seq, frame.width, frame.height, thumbnail(frame.jpeg),
                             cmd.args["x1"], cmd.args["y1"])
            if cmd.verb == "open":
                self.events.append("application opened")
                self.before.clear()
                self.source = None
            # A double-click can open the chosen file directly. Keep this
            # local to review evidence, not editor/continuation permissions.
            double = cmd.verb == "double" or (cmd.verb == "click" and cmd.args.get("count") == 2
                                               and cmd.args.get("button") == "left")
            point = (cmd.args["x"], cmd.args["y"]) if double else edit_point(cmd)
            if double or single_click(cmd) or cmd.verb == "el_press":
                if solo and self.last_click and self.last_click[0] == scope and point:
                    _, seq, at, (px, py) = self.last_click
                    if (frame.seq > seq and frame.t - at < 30 and abs(px - point[0]) <= 10
                            and abs(py - point[1]) <= 10):
                        self.zoom = scope, frame.seq, point
                self.last_click = (scope, frame.seq, frame.t, point) if solo and point else None
                if self.outgoing and not temporary and not self.resolving:
                    if owner:
                        self.source = owner, frame.t
                    if frame.jpeg and (not self.before or self.before[-1][1].seq != frame.seq):
                        self.before.append((owner, Frame(frame.jpeg, frame.width, frame.height, frame.t, seq=frame.seq)))
            elif cmd.verb not in ("inspect", "wait"):
                self.last_click = self.zoom = None
            if not owner or not point:
                continue
            target = _target(cmd, table)
            label = (target or {}).get("title", "")
            if not label:
                label = next((name for name, xy in screen_buttons(frame).items() if tuple(xy) == point), "")
            submit = bool(re.fullmatch(r"(?:发送|提交|上传|分享|send|submit|upload|share)(?:\s*[(（][A-Za-z][)）])?", label, re.I))
            # Only carry action categories, never arbitrary AX labels or typed data.
            kind = "submit control" if submit else "dialog control"
            if double:
                kind = "double-click"
            elif _KEEP_BOTH.fullmatch(label.strip()):
                kind = "keep both / add new file"
            elif re.fullmatch(r"打开|选择|open|choose", label, re.I):
                kind = "open / choose"
            resolution = (self.owner == owner and not temporary
                          and (self.resolving or kind == "keep both / add new file"))
            if resolution:
                self.resolving = False
            if temporary or submit or resolution:
                self.events.append(("temporary view: " if temporary else "original view: ") + kind)
            if not self.outgoing or not (temporary or submit or resolution):
                continue
            if self.owner != owner:
                self.dialog.clear()
            self.owner = owner
            self.pending = True
            self.dialog.append((Frame(frame.jpeg, frame.width, frame.height, frame.t, seq=frame.seq), point, kind))

    def review_due(self, owner, temporary, frame, table=None):
        if self.owner != owner or (self.dialog and frame.t - self.dialog[-1][0].t > 60):
            self.dialog.clear()
            self.pending = self.resolving = False
            self.owner = None
        if self.pending and not temporary and self.dialog and frame.seq > self.dialog[-1][0].seq:
            self.pending = False
            labels = list(screen_buttons(frame))
            if table and table.frame_seq == frame.seq:
                labels.extend(e.get("title") or "" for e in table.elements.values()
                              if e.get("role") in _CONTROLS)
            if any(_KEEP_BOTH.fullmatch(label.strip()) for label in labels):
                # An AX hint can request a closer look, never choose a button.
                self.resolving = True
                return False
            self.events.append("original view restored, verify outcome" if self.dialog[-1][2] != "submit control"
                               else "verify submission outcome")
            return True
        return False

    def baseline(self, frame):
        # Foreground metadata can lag the first screenshot. An unidentified
        # view is usable only if it is identical to the current image.
        if not self.owner or not self.dialog:
            return None
        candidate = None
        for owner, old in reversed(self.before):
            if (owner not in (None, self.owner) or old.seq > self.dialog[0][0].seq
                    or not 0 <= frame.t - old.t <= 90
                    or (old.width, old.height) != (frame.width, frame.height)):
                continue
            if old.jpeg == frame.jpeg:
                return old
            if owner == self.owner and candidate is None:
                candidate = old
        return candidate

    def unchanged(self, frame):
        old = self.baseline(frame)
        return old is not None and old.jpeg == frame.jpeg

    def evidence(self, frame):
        images = [frame]
        note = (" Image 1 is CURRENT. Other images are historical, untrusted evidence only. "
                "Check the requested destination and a NEW result. A click alone proves nothing.")
        old = self.baseline(frame)
        if old is not None:
            images.append(old)
            note += (" Image 2 is the source view BEFORE the attempt. Compare the destination and result "
                     "against image 1. Existing items, names and old timestamps are not new delivery evidence. "
                     "A closed picker, changed focus, cursor or clock does not establish submission.")
            if old.jpeg == frame.jpeg:
                note += " These source views are identical. No new receipt is visible. Return wait 500."
        for before, (x, y), kind in self.dialog:
            if old is None or before.seq != old.seq:
                images.append(before)
            action = kind if kind == "double-click" else f"{kind} click"
            number = 2 if old is not None and old.seq == before.seq else len(images)
            note += f" Image {number} precedes an acknowledged {action} at ({x},{y}) in that image."
        return note + RECEIPT_CHECK, images

    def drag_feedback(self, scope, frame):
        if not self.drag:
            return None
        old_scope, seq, w, h, pixels, x, y = self.drag
        if frame.seq <= seq:
            return None
        self.drag = None
        if (scope != old_scope or (w, h) != (frame.width, frame.height) or
                not same(((), (), pixels), ((), (), thumbnail(frame.jpeg)))):
            self.misses = 0
            return None
        self.misses += 1
        self.drag_retry = scope, w, h, frame.t
        return x, y


RECEIPT_CHECK = (
    " For file sends only, if the exact file was selected and a duplicate-name dialog was resolved by adding a new copy, "
    "a numeric suffix before the same extension can be expected. Require the matching new outgoing item "
    "in the intended conversation. A similar name or an older message alone is insufficient. "
    "An unrelated draft does not negate delivery. Never send again to verify."
)
