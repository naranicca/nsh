"""The bulk-rename dialog: rename rules on top, a live ``old → new`` preview
below, and the editor as a way out for anything the rules cannot say.

The layout follows what the file managers' renamers converge on: Total
Commander's Multi-Rename Tool (masks, find / replace, case, counter, all
previewed live) for the rule form, and yazi / ranger's "edit the names in your
editor" for free-form changes. Nothing is renamed until the preview is free of
conflicts and Enter is pressed.

Keys: Tab / S-Tab (or ↑↓) move between fields, Space toggles a checkbox or
cycles a case, Enter renames, Ctrl+E edits the names in the editor, Ctrl+R
starts over, PgUp / PgDn scroll the preview, Esc cancels.
"""
import asyncio
import os
import tempfile
from pathlib import Path

from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import ConditionalContainer, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.widgets import Frame

from . import bulkrename
from ..util.width import char_width, cut_to_width, pad_to_width, text_width

_DIGITS = set("0123456789")
_SIGNED = _DIGITS | {"-"}


class _Field:
    """One line of editable text with a cursor (cell-width aware rendering)."""

    def __init__(self, text="", allowed=None, placeholder=""):
        self.allowed = allowed
        self.placeholder = placeholder
        self.text = text
        self.pos = len(text)

    def set(self, text):
        self.text = text
        self.pos = len(text)

    def insert(self, text):
        text = "".join(c for c in text if c.isprintable())
        if self.allowed is not None:
            text = "".join(c for c in text if c in self.allowed)
        if not text:
            return False
        self.text = self.text[:self.pos] + text + self.text[self.pos:]
        self.pos += len(text)
        return True

    def backspace(self):
        if self.pos == 0:
            return False
        self.text = self.text[:self.pos - 1] + self.text[self.pos:]
        self.pos -= 1
        return True

    def delete(self):
        if self.pos >= len(self.text):
            return False
        self.text = self.text[:self.pos] + self.text[self.pos + 1:]
        return True

    def kill_before(self):
        if self.pos == 0:
            return False
        self.text = self.text[self.pos:]
        self.pos = 0
        return True

    def move(self, delta):
        self.pos = max(0, min(len(self.text), self.pos + delta))

    def fragments(self, width, focused):
        style = "class:dialog.input"
        if not focused:
            if not self.text and self.placeholder:
                return [("class:dialog.input.placeholder",
                         pad_to_width(self.placeholder, width))]
            return [(style, pad_to_width(self.text, width))]
        text, pos = self.text, self.pos
        at = text[pos] if pos < len(text) else " "
        cw = char_width(at) or 1
        start = 0  # scroll so the cursor cell stays visible
        while start < pos and text_width(text[start:pos]) + cw > width:
            start += 1
        before = text[start:pos]
        before_w = text_width(before)
        after = cut_to_width(text[pos + 1:], max(0, width - before_w - cw))
        pad = " " * max(0, width - before_w - cw - text_width(after))
        return [(style, before), (style + " reverse", at), (style, after + pad)]


class BulkRenameDialog:
    # focus stops, in Tab order
    STOPS = ("name_mask", "ext_mask", "find", "replace",
             "regex", "case_sensitive", "include_ext",
             "name_case", "ext_case", "start", "step", "digits",
             "preview", "ok", "editor", "reset", "cancel")
    TEXT_STOPS = ("name_mask", "ext_mask", "find", "replace", "start", "step",
                  "digits")
    TOGGLES = (("regex", "Regex"), ("case_sensitive", "Match case"),
               ("include_ext", "Include extension"))
    SHORT_TOGGLES = (("regex", "Regex"), ("case_sensitive", "Case"),
                     ("include_ext", "+Ext"))
    BUTTONS = (("ok", "Rename"), ("editor", "Edit names… ^E"),
               ("reset", "Reset ^R"), ("cancel", "Cancel"))

    _LABEL_W = 9    # " Name    "
    _LABEL2_W = 10  # "  Replace "
    _FIXED_ROWS = 10  # every row but the preview's

    HINTS = {
        "name_mask": "[N] name  [E] extension  [C] counter  [N2:5] slice  "
                     "[N0:-4] drop last 3  [[ = [",
        "ext_mask": "[E] the old extension  ·  leave it empty to drop the "
                    "extension  ·  folders keep theirs",
        "find": "every match is replaced  ·  an empty Replace deletes it",
        "replace": "an empty Replace deletes the match  ·  with Regex, \\1 "
                   "inserts group 1",
        "regex": "Space: treat Find as a Python regular expression",
        "case_sensitive": "Space: Find matches upper/lower case exactly",
        "include_ext": "Space: Find / Replace also sees the extension",
        "name_case": "Space or ←→: change the case of the name",
        "ext_case": "Space or ←→: change the case of the extension",
        "start": "the counter's first number ([C] in a mask)",
        "step": "added to the counter for each item (may be negative)",
        "digits": "zero-padded width of [C]  ·  empty = just wide enough",
        "preview": "↑↓ PgUp PgDn Home End scroll the preview",
        "ok": "Enter renames every changed row",
        "editor": "edit the new names in your editor, one per line",
        "reset": "forget the rules and edited names, start over",
        "cancel": "close without renaming anything",
    }

    def __init__(self, app):
        self.app = app
        self.active = False
        self.paths = []
        self.dirs = []
        self.base = []        # the names the rules start from
        self.edited = False   # base came back from the editor
        self.root = None
        self.plan = bulkrename.Plan([])
        self.focus = 0
        self.scroll = 0
        self.note = ""
        self.note_is_error = False
        self._on_apply = None
        self._exists = None
        self._edit_path = None
        self._edit_stamp = None
        self._watch_task = None
        self.fields = {}
        self.toggles = {}
        self.cases = {}
        self._reset_rule()

        self.control = FormattedTextControl(
            self._render, focusable=True, show_cursor=False,
            key_bindings=self._kb())
        window = Window(self.control,
                        width=lambda: Dimension.exact(self._width()),
                        height=lambda: Dimension.exact(self._height()),
                        style="class:dialog")
        self.container = ConditionalContainer(
            Frame(HSplit([window], style="class:dialog"), title=self._title),
            filter=Condition(lambda: self.active))

    # -- opening / closing -----------------------------------------------------
    def open(self, paths, on_apply, root=None, dirs=None):
        """Start a batch over ``paths`` (listing order = counter order).
        ``on_apply(plan)`` runs once Enter accepts a conflict-free plan."""
        self.paths = [Path(p) for p in paths]
        self.dirs = list(dirs) if dirs is not None else [p.is_dir() for p in self.paths]
        self.base = [p.name for p in self.paths]
        self.edited = False
        self.root = Path(root) if root is not None else None
        self._on_apply = on_apply
        self._exists = bulkrename.listing_exists(self.paths)
        self._reset_rule()
        self.focus = 0
        self.scroll = 0
        self.note = ""
        self.active = True
        self._recompute()

    def close(self):
        self.active = False
        self._on_apply = None
        self._stop_editing()
        self.app._dialog_closed()

    def _accept(self):
        plan = self.plan
        if plan.error:
            self._say(plan.error, error=True)
        elif plan.conflicts:
            n = len(plan.conflicts)
            self._say(f"{n} conflict{'s' if n != 1 else ''} — fix the rule, or "
                      "Esc to cancel", error=True)
            self._scroll_to(self.plan.rows.index(plan.conflicts[0]))
        elif not plan.changes:
            self._say("nothing to rename yet — type a mask or Find / Replace",
                      error=True)
        else:
            callback = self._on_apply
            self.close()
            if callback:
                callback(plan)
        self._invalidate()

    # -- the rule ----------------------------------------------------------------
    def _reset_rule(self):
        default = bulkrename.Rule()
        self.fields = {
            "name_mask": _Field(default.name_mask),
            "ext_mask": _Field(default.ext_mask),
            "find": _Field(),
            "replace": _Field(placeholder="(delete)"),
            "start": _Field(str(default.start), _SIGNED),
            "step": _Field(str(default.step), _SIGNED),
            "digits": _Field("", _DIGITS, placeholder="auto"),
        }
        self.toggles = {"regex": default.regex,
                        "case_sensitive": default.case_sensitive,
                        "include_ext": default.include_ext}
        self.cases = {"name_case": default.name_case, "ext_case": default.ext_case}

    def reset(self):
        """Back to the original names and the default (do-nothing) rule."""
        self.base = [p.name for p in self.paths]
        self.edited = False
        self._reset_rule()
        self._say("reset — every name is back to its original")
        self._recompute()

    def rule(self):
        """The rule the fields describe. Raises RuleError on a bad number."""
        def number(key, label, default):
            text = self.fields[key].text.strip()
            if not text:
                return default
            try:
                return int(text)
            except ValueError:
                raise bulkrename.RuleError(f"counter {label}: not a number") from None
        return bulkrename.Rule(
            name_mask=self.fields["name_mask"].text,
            ext_mask=self.fields["ext_mask"].text,
            find=self.fields["find"].text,
            replace=self.fields["replace"].text,
            regex=self.toggles["regex"],
            case_sensitive=self.toggles["case_sensitive"],
            include_ext=self.toggles["include_ext"],
            name_case=self.cases["name_case"],
            ext_case=self.cases["ext_case"],
            start=number("start", "start", 1),
            step=number("step", "step", 1),
            digits=number("digits", "digits", 0),
        )

    def _recompute(self):
        try:
            rule = self.rule()
        except bulkrename.RuleError as exc:
            self.plan = bulkrename.Plan(
                [bulkrename.Row(p, p.name) for p in self.paths], error=str(exc))
            return
        self.plan = bulkrename.build_plan(self.paths, rule, names=self.base,
                                          dirs=self.dirs, exists=self._exists)

    def _changed(self):
        """A field changed: drop the old note and rebuild the preview."""
        self.note = ""
        self._recompute()
        self._invalidate()

    # -- editing helpers -----------------------------------------------------------
    @property
    def stop(self):
        return self.STOPS[self.focus]

    def set_focus(self, name):
        self.focus = self.STOPS.index(name)
        self._invalidate()

    def type_text(self, text, name=None):
        """Insert ``text`` into the focused field (or field ``name``)."""
        if name is not None:
            self.set_focus(name)
        field = self.fields.get(self.stop)
        if field is not None and field.insert(text):
            self._changed()

    def set_field(self, name, text):
        self.fields[name].set(text)
        self._changed()

    def toggle(self, name):
        self.toggles[name] = not self.toggles[name]
        self._changed()

    def cycle_case(self, name, delta=1):
        cases = bulkrename.CASES
        self.cases[name] = cases[(cases.index(self.cases[name]) + delta) % len(cases)]
        self._changed()

    def _activate(self):
        """Space / Enter on the focused stop."""
        stop = self.stop
        if stop in self.toggles:
            self.toggle(stop)
        elif stop in self.cases:
            self.cycle_case(stop)
        elif stop == "editor":
            self.edit_names()
        elif stop == "reset":
            self.reset()
        elif stop == "cancel":
            self.close()
        elif stop == "ok":
            self._accept()

    def _say(self, text, error=False):
        self.note = text
        self.note_is_error = error
        self._invalidate()

    def _invalidate(self):
        invalidate = getattr(self.app, "invalidate", None)
        if invalidate:
            invalidate()

    # -- the editor round trip -----------------------------------------------------
    def edit_names(self):
        """Write the current new names to a file, one per line, and open it in
        the editor. Whenever the file is saved its lines become the names the
        rules start from (the rules reset, so the preview shows exactly what
        was saved). Editors that return at once (a GUI editor started from
        PowerShell) are covered too: the file is watched while the dialog is
        open."""
        self._stop_editing()
        names = [row.new for row in self.plan.rows]
        try:
            fd, path = tempfile.mkstemp(prefix="nsh-rename-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(names) + "\n")
        except OSError as exc:
            self._say(f"cannot write the names file: {exc}", error=True)
            return
        self._edit_path = path
        self._edit_stamp = self._stamp(path)
        editor = self.app.editor_command()
        self._say(f"editing the names in {editor} — save the file to load them")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no event loop (tests): load_edited_names() by hand
            return
        loop.create_task(self._run_editor(editor, path))
        self._watch_task = loop.create_task(self._watch_edit_file(path))

    async def _run_editor(self, editor, path):
        try:
            await self.app.runner.run_in_term(f'{editor} "{path}"')
        finally:
            if self._edit_path == path:
                self.load_edited_names()
            self._invalidate()

    async def _watch_edit_file(self, path):
        try:
            while self.active and self._edit_path == path:
                await asyncio.sleep(0.5)
                if self._edit_path == path:
                    self.load_edited_names()
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _stamp(path):
        try:
            st = os.stat(path)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def load_edited_names(self, force=False):
        """Take the names file's lines as the new names, once it has changed
        (or always with ``force``). Returns True when names were loaded."""
        path = self._edit_path
        if path is None:
            return False
        stamp = self._stamp(path)
        if stamp is None or (stamp == self._edit_stamp and not force):
            return False
        self._edit_stamp = stamp
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as handle:
                text = handle.read()
            names = bulkrename.read_edited_names(text, len(self.paths))
        except (OSError, bulkrename.RuleError) as exc:
            self._say(str(exc), error=True)
            return False
        self.base = names
        self.edited = True
        self._reset_rule()
        self._recompute()
        self._say("names loaded from the editor  ·  rules apply on top  ·  "
                  "Ctrl+R starts over")
        return True

    def _stop_editing(self):
        task, self._watch_task = self._watch_task, None
        if task is not None and not task.done():
            task.cancel()
        path, self._edit_path = self._edit_path, None
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    # -- geometry ------------------------------------------------------------------
    def _screen(self):
        try:
            size = self.app.application.output.get_size()
            return size.columns, size.rows
        except Exception:  # noqa: BLE001 - no terminal (tests): a roomy default
            return 120, 40

    def _width(self):
        columns, _rows = self._screen()
        return max(40, min(columns - 6, 110))

    def _preview_height(self):
        _columns, rows = self._screen()
        room = max(3, rows - self._FIXED_ROWS - 4)  # frame + a little margin
        return max(1, min(len(self.plan.rows), room))

    def _height(self):
        return self._FIXED_ROWS + self._preview_height()

    def _clamp_scroll(self, delta=0):
        top = max(0, len(self.plan.rows) - self._preview_height())
        self.scroll = max(0, min(top, self.scroll + delta))

    def _scroll_by(self, delta):
        self._clamp_scroll(delta)
        self._invalidate()

    def _scroll_to(self, index):
        height = self._preview_height()
        if index < self.scroll:
            self.scroll = index
        elif index >= self.scroll + height:
            self.scroll = index - height + 1
        self._scroll_by(0)

    # -- rendering -------------------------------------------------------------------
    def _title(self):
        n = len(self.paths)
        title = f"Bulk rename · {n} item{'s' if n != 1 else ''}"
        return title + " · edited names" if self.edited else title

    def _focus_on(self, name):
        def handler(mouse_event):
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                self.focus = self.STOPS.index(name)
                if name in self.toggles:
                    self.toggle(name)
                elif name in self.cases:
                    self.cycle_case(name)
                elif name in ("ok", "editor", "reset", "cancel"):
                    self._activate()
                self._invalidate()
                return None
            return NotImplemented
        return handler

    def _label(self, text, width):
        return ("class:dialog.label", pad_to_width(" " + text, width))

    def _field(self, name, width):
        handler = self._focus_on(name)
        return [(style, text, handler) for style, text in
                self.fields[name].fragments(width, self.stop == name)]

    def _render(self):
        width = self._width()
        out = []
        row_start = [0]

        def newline(last=False):
            # pad every row to the full width, so the dialog is one even block
            used = sum(text_width(fragment[1]) for fragment in out[row_start[0]:])
            if used < width:
                out.append(("class:dialog", " " * (width - used)))
            if not last:
                out.append(("class:dialog", "\n"))
            row_start[0] = len(out)

        label_w, label2_w = self._LABEL_W, self._LABEL2_W
        room = width - label_w - label2_w - 1
        first_w = max(8, room * 3 // 5)
        second_w = max(6, room - first_w)
        # name mask / extension mask, find / replace
        for (left, left_label), (right, right_label) in (
                (("name_mask", "Name"), ("ext_mask", "Ext")),
                (("find", "Find"), ("replace", "Replace"))):
            out.append(self._label(left_label, label_w))
            out += self._field(left, first_w)
            out.append(self._label(right_label, label2_w))
            out += self._field(right, second_w)
            newline()
        # options
        out.append(("class:dialog", " " * label_w))
        toggles = self.TOGGLES
        if label_w + sum(text_width(label) + 6 for _, label in toggles) > width:
            toggles = self.SHORT_TOGGLES  # a narrow terminal
        for name, label in toggles:
            box = "[x] " if self.toggles[name] else "[ ] "
            style = ("class:dialog.button.focus" if self.stop == name
                     else "class:dialog")
            out += [(style, box + label, self._focus_on(name)),
                    ("class:dialog", "  ")]
        newline()
        # case
        out.append(self._label("Case", label_w))
        for name, label in (("name_case", "name"), ("ext_case", "ext")):
            style = ("class:dialog.button.focus" if self.stop == name
                     else "class:dialog.input")
            out += [("class:dialog", label + " "),
                    (style, f"< {self.cases[name]:<5} >", self._focus_on(name)),
                    ("class:dialog", "   ")]
        newline()
        # counter
        out.append(self._label("Counter", label_w))
        for name, label in (("start", "start"), ("step", "step"),
                            ("digits", "digits")):
            out.append(("class:dialog", label + " "))
            out += self._field(name, 6)
            out.append(("class:dialog", "   "))
        newline()
        out.append(("class:dialog.dim", "—" * width))
        newline()
        out += self._preview(width)
        row_start[0] = len(out)  # the preview's rows are complete already
        out.append(("class:dialog.dim", "—" * width))
        newline()
        out += self._summary(width)
        newline()
        hint = self.HINTS.get(self.stop, "")
        out.append(("class:dialog.dim", pad_to_width(" " + hint, width)))
        newline()
        out += self._buttons(width)
        newline(last=True)
        return out

    def _shown_old(self, row):
        if self.root is not None and row.path.parent != self.root:
            try:
                return os.path.relpath(row.path, self.root)
            except ValueError:  # another drive
                return str(row.path)
        return row.old

    def _on_preview_mouse(self, mouse_event):
        kind = mouse_event.event_type
        if kind == MouseEventType.SCROLL_UP:
            self._scroll_by(-3)
        elif kind == MouseEventType.SCROLL_DOWN:
            self._scroll_by(3)
        elif kind == MouseEventType.MOUSE_DOWN:
            self.focus = self.STOPS.index("preview")
            self._invalidate()
        else:
            return NotImplemented
        return None

    def _preview(self, width):
        rows = self.plan.rows
        height = self._preview_height()
        self._clamp_scroll()  # after a resize; no invalidate while rendering
        shown = rows[self.scroll:self.scroll + height]
        olds = [self._shown_old(row) for row in rows]
        old_w = min(max((text_width(o) for o in olds), default=1),
                    max(8, (width - 8) // 2))
        new_w = max(8, width - 3 - old_w - 3)
        handler = self._on_preview_mouse
        out = []
        for offset, row in enumerate(shown):
            old = olds[self.scroll + offset]
            if row.error:
                marker, old_style, new_style = " ! ", "class:dialog.error", "class:dialog.error"
                # the reason right after the name; a long name gives way
                reason = f"  ({row.error})"
                name = row.new or "⌀"
                name_w = max(4, new_w - text_width(reason))
                if text_width(name) > name_w:
                    name = pad_to_width(name, name_w)
                new_text = name + reason
            elif row.changed:
                marker, old_style, new_style = "   ", "class:dialog", "class:dialog.new"
                new_text = row.new
            else:
                marker, old_style, new_style = "   ", "class:dialog.dim", "class:dialog.dim"
                new_text = row.new
            out += [(old_style, marker, handler),
                    (old_style, pad_to_width(old, old_w), handler),
                    ("class:dialog.dim", " → ", handler),
                    (new_style, pad_to_width(new_text, new_w), handler),
                    ("class:dialog", "\n")]
        for _ in range(height - len(shown)):
            out.append(("class:dialog", " " * width + "\n"))
        return out

    def _summary(self, width):
        plan = self.plan
        if self.note:
            style = "class:dialog.error" if self.note_is_error else "class:dialog.label"
            return [(style, pad_to_width(" " + self.note, width))]
        if plan.error:
            return [("class:dialog.error", pad_to_width(" " + plan.error, width))]
        parts = []
        changes, conflicts = len(plan.changes), len(plan.conflicts)
        same = len(plan.rows) - changes
        parts.append(f"{changes} to rename")
        if conflicts:
            parts.append(f"{conflicts} conflict{'s' if conflicts != 1 else ''}")
        if same:
            parts.append(f"{same} unchanged")
        height = self._preview_height()
        if len(plan.rows) > height:
            parts.append(f"rows {self.scroll + 1}-{self.scroll + height} of "
                         f"{len(plan.rows)}")
        style = "class:dialog.error" if conflicts else "class:dialog"
        return [(style, pad_to_width(" " + "  ·  ".join(parts), width))]

    def _buttons(self, width):
        out = []
        used = 0
        for name, label in self.BUTTONS:
            text = f"  {label}  "
            style = ("class:dialog.button.focus" if self.stop == name
                     else "class:dialog.button")
            out += [(style, text, self._focus_on(name)), ("class:dialog", "  ")]
            used += text_width(text) + 2
        pad = max(0, (width - used) // 2)
        return [("class:dialog", " " * pad)] + out

    # -- keys ------------------------------------------------------------------------
    def _kb(self):
        kb = KeyBindings()
        on_text = Condition(lambda: self.stop in self.TEXT_STOPS)
        on_case = Condition(lambda: self.stop in self.cases)
        on_preview = Condition(lambda: self.stop == "preview")

        def field():
            return self.fields[self.stop]

        @kb.add(Keys.Any, filter=on_text)
        def _(event):
            if event.data and field().insert(event.data):
                self._changed()

        @kb.add(Keys.BracketedPaste, filter=on_text)
        def _(event):
            text = event.data.replace("\r", " ").replace("\n", " ")
            if field().insert(text):
                self._changed()

        @kb.add("backspace", filter=on_text)
        def _(event):
            if field().backspace():
                self._changed()

        @kb.add("delete", filter=on_text)
        def _(event):
            if field().delete():
                self._changed()

        @kb.add("c-u", filter=on_text)
        def _(event):
            if field().kill_before():
                self._changed()

        @kb.add("left", filter=on_text)
        def _(event):
            field().move(-1)

        @kb.add("right", filter=on_text)
        def _(event):
            field().move(1)

        @kb.add("home", filter=on_text)
        def _(event):
            field().move(-len(field().text))

        @kb.add("end", filter=on_text)
        def _(event):
            field().move(len(field().text))

        @kb.add("left", filter=on_case)
        def _(event):
            self.cycle_case(self.stop, -1)

        @kb.add("right", filter=on_case)
        def _(event):
            self.cycle_case(self.stop, 1)

        @kb.add("tab")
        @kb.add("down", filter=~on_preview)
        def _(event):
            self.focus = (self.focus + 1) % len(self.STOPS)

        @kb.add("s-tab")
        @kb.add("up", filter=~on_preview)
        def _(event):
            self.focus = (self.focus - 1) % len(self.STOPS)

        # in the preview ↑↓ scroll; past either end they leave it
        @kb.add("up", filter=on_preview)
        def _(event):
            if self.scroll == 0:
                self.focus -= 1
            else:
                self._scroll_by(-1)

        @kb.add("down", filter=on_preview)
        def _(event):
            before = self.scroll
            self._scroll_by(1)
            if self.scroll == before:
                self.focus += 1

        @kb.add("home", filter=on_preview)
        def _(event):
            self._scroll_by(-len(self.plan.rows))

        @kb.add("end", filter=on_preview)
        def _(event):
            self._scroll_by(len(self.plan.rows))

        @kb.add("pageup")
        def _(event):
            self._scroll_by(-max(1, self._preview_height() - 1))

        @kb.add("pagedown")
        def _(event):
            self._scroll_by(max(1, self._preview_height() - 1))

        @kb.add(" ", filter=~on_text)
        def _(event):
            self._activate()

        @kb.add("enter")
        def _(event):
            if self.stop in ("editor", "reset", "cancel"):
                self._activate()
            else:
                self._accept()

        @kb.add("c-e")
        def _(event):
            self.edit_names()

        @kb.add("c-r")
        def _(event):
            self.reset()

        @kb.add("escape")
        @kb.add("c-c")
        def _(event):
            self.close()

        return kb
