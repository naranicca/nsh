"""One dialog for opening a network connection.

Everything a connection needs is on one screen: the protocol, the target
(``[user@]host[:port][/path]``), an optional jump host (SFTP) and the password.
Below them are the connections used before; moving over one fills the fields
and ``Enter`` connects at once. ``Enter`` in any field connects too, so the
usual case -- pick a past connection, press ``Enter`` -- is one keystroke.

Keys: Tab / S-Tab (or ↑↓) move between fields, ←→ / Space switch the protocol,
Enter connects, Delete forgets the highlighted past connection, Esc cancels.
"""
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import ConditionalContainer, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.widgets import Frame

from ..util.fields import TextField
from ..util.width import pad_to_width, text_width

PROTOCOL_LABELS = {"sftp": "SFTP (SSH)", "ftp": "FTP"}


class ConnectDialog:
    STOPS = ("protocol", "target", "jump", "password", "history", "ok", "cancel")
    LABEL_W = 12
    VISIBLE_HISTORY = 6

    HINTS = {
        "protocol": "←→ or Space switches SFTP / FTP",
        "target": "[user@]host[:port][/path]  ·  an ~/.ssh/config alias works too",
        "jump": "blank uses ProxyJump from ~/.ssh/config  ·  user@host[:port], "
                "comma-separated for a chain",
        "password": "blank uses your SSH key or agent  ·  FTP blank: anonymous",
        "history": "↑↓ pick  ·  Enter connects  ·  Delete forgets this entry",
        "ok": "Enter connects",
        "cancel": "close without connecting",
    }

    def __init__(self, app):
        self.app = app
        self.active = False
        self.protocol = "sftp"
        self.fields = {}
        self.history = []
        self.cursor = 0
        self.scroll = 0
        self.focus = "target"
        self.note = ""
        self._on_accept = None
        self._save_history = None
        self._reset_fields()

        self.control = FormattedTextControl(
            self._render, focusable=True, show_cursor=False,
            key_bindings=self._kb())
        window = Window(self.control,
                        width=lambda: Dimension.exact(self._width()),
                        height=lambda: Dimension.exact(self._height()),
                        style="class:dialog")
        self.container = ConditionalContainer(
            Frame(HSplit([window], style="class:dialog"),
                  title=lambda: "Connect"),
            filter=Condition(lambda: self.active))

    # -- opening / closing -----------------------------------------------------
    def _reset_fields(self):
        self.fields = {
            "target": TextField(placeholder="user@host:22/path"),
            "jump": TextField(placeholder="(from ~/.ssh/config)"),
            "password": TextField(mask="*", placeholder="(key / agent / anonymous)"),
        }

    def open(self, on_accept, history=(), save_history=None, protocol="sftp",
             target="", jump="", focus=None, note=""):
        """Show the dialog. ``on_accept(protocol, target, jump, password)``
        runs when the user connects; ``save_history(entries)`` when an entry
        is forgotten. The fields start as given (``protocol``/``target``/
        ``jump``) and the focus on ``focus`` (the target by default)."""
        self._on_accept = on_accept
        self._save_history = save_history
        self.history = [dict(entry) for entry in history]
        self.cursor = self.scroll = 0
        self._reset_fields()
        self.protocol = protocol if protocol in PROTOCOL_LABELS else "sftp"
        self.fields["target"].set(target or "")
        self.fields["jump"].set(jump or "")
        self.note = note
        self.active = True
        self.focus = focus if focus in self.STOPS else "target"
        if self.focus not in self._stops():
            self.focus = "target"

    def close(self):
        self.active = False
        self._on_accept = None
        self._save_history = None
        self.fields["password"].set("")  # never keep it around
        self.app._dialog_closed()

    def values(self):
        return (self.protocol, self.fields["target"].text.strip(),
                self.fields["jump"].text.strip() if self.protocol == "sftp" else "",
                self.fields["password"].text)

    def accept(self):
        protocol, target, jump, password = self.values()
        if not target:
            self.note = "enter a target, e.g. user@host:22/path"
            self.focus = "target"
            self._invalidate()
            return
        callback = self._on_accept
        self.close()
        if callback:
            callback(protocol, target, jump, password)

    # -- state -------------------------------------------------------------------
    def _stops(self):
        stops = list(self.STOPS)
        if self.protocol != "sftp":
            stops.remove("jump")  # FTP has no jump hosts
        if not self.history:
            stops.remove("history")
        return stops

    def _move_focus(self, delta):
        stops = self._stops()
        index = stops.index(self.focus) if self.focus in stops else 0
        self.set_focus(stops[(index + delta) % len(stops)])

    def set_focus(self, name):
        self.focus = name
        if name == "history":
            self.pick(self.cursor)
        self._invalidate()

    def set_protocol(self, protocol):
        self.protocol = protocol
        if self.focus not in self._stops():
            self.focus = "target"
        self._invalidate()

    def toggle_protocol(self):
        self.set_protocol("ftp" if self.protocol == "sftp" else "sftp")

    def pick(self, index):
        """Highlight a past connection and copy it into the fields."""
        if not self.history:
            return
        self.cursor = max(0, min(len(self.history) - 1, index))
        entry = self.history[self.cursor]
        self.protocol = entry["protocol"]
        self.fields["target"].set(entry["target"])
        self.fields["jump"].set(entry["jump"])
        self.fields["password"].set("")
        self.note = ""
        top = self.scroll
        if self.cursor < top:
            self.scroll = self.cursor
        elif self.cursor >= top + self.VISIBLE_HISTORY:
            self.scroll = self.cursor - self.VISIBLE_HISTORY + 1
        self._invalidate()

    def forget(self):
        if self.focus != "history" or not self.history:
            return
        del self.history[self.cursor]
        if self._save_history:
            self._save_history([dict(entry) for entry in self.history])
        if self.history:
            self.scroll = max(0, min(self.scroll, len(self.history) - self.VISIBLE_HISTORY))
            self.pick(min(self.cursor, len(self.history) - 1))
        else:
            self.focus = "target"
            self.scroll = 0
        self._invalidate()

    def _invalidate(self):
        invalidate = getattr(self.app, "invalidate", None)
        if invalidate:
            invalidate()

    def _changed(self):
        self.note = ""
        self._invalidate()

    # -- geometry / rendering ----------------------------------------------------
    def _screen(self):
        try:
            size = self.app.application.output.get_size()
            return size.columns, size.rows
        except Exception:  # noqa: BLE001 - no terminal (tests)
            return 120, 40

    def _width(self):
        columns, _rows = self._screen()
        return max(44, min(columns - 6, 84))

    def _history_rows(self):
        return max(1, min(len(self.history), self.VISIBLE_HISTORY))

    def _height(self):
        # protocol, target, jump, password, rule, history, rule, note/hint, buttons
        return 4 + 1 + self._history_rows() + 1 + 1 + 1

    def _handler(self, name, index=None):
        def handler(mouse_event):
            if mouse_event.event_type != MouseEventType.MOUSE_DOWN:
                return NotImplemented
            if name == "history":
                self.focus = "history"
                self.pick(index)
            elif name == "protocol":
                self.focus = "protocol"
                self.toggle_protocol()
            elif name == "ok":
                self.accept()
            elif name == "cancel":
                self.close()
            else:
                self.focus = name
            self._invalidate()
            return None
        return handler

    def _render(self):
        width = self._width()
        field_w = width - self.LABEL_W - 1
        out = []
        row_start = [0]

        def newline(last=False):
            used = sum(text_width(f[1]) for f in out[row_start[0]:])
            if used < width:
                out.append(("class:dialog", " " * (width - used)))
            if not last:
                out.append(("class:dialog", "\n"))
            row_start[0] = len(out)

        def label(text):
            return ("class:dialog.label", pad_to_width(" " + text, self.LABEL_W))

        # protocol
        style = ("class:dialog.button.focus" if self.focus == "protocol"
                 else "class:dialog.input")
        out += [label("Type"),
                (style, f"< {PROTOCOL_LABELS[self.protocol]:<10} >",
                 self._handler("protocol"))]
        newline()
        rows = [("target", "Target"), ("jump", "Jump host"), ("password", "Password")]
        for name, text in rows:
            if name == "jump" and self.protocol != "sftp":
                out += [label(text), ("class:dialog.dim", "(not used for FTP)")]
            else:
                out.append(label(text))
                handler = self._handler(name)
                out += [(s, t, handler) for s, t in
                        self.fields[name].fragments(field_w, self.focus == name)]
            newline()
        # history
        out.append(("class:dialog.dim", "─" * 2 + " recent "
                    + "─" * max(0, width - 10)))
        newline()
        if not self.history:
            out.append(("class:dialog.dim", " (no connections yet)"))
            newline()
        for row in range(self._history_rows() if self.history else 0):
            index = self.scroll + row
            if index >= len(self.history):
                newline()
                continue
            entry = self.history[index]
            text = f"{entry['protocol']:<5}{entry['target']}"
            if entry["jump"]:
                text += f"   via {entry['jump']}"
            current = index == self.cursor
            if current and self.focus == "history":
                style = "class:dialog.button.focus"
            else:
                style = "class:dialog.input" if current else "class:dialog"
            marker = "> " if current else "  "
            out.append((style, pad_to_width(" " + marker + text, width),
                        self._handler("history", index)))
            newline()
        out.append(("class:dialog.dim", "─" * width))
        newline()
        if self.note:
            out.append(("class:dialog.error", pad_to_width(" " + self.note, width)))
        else:
            out.append(("class:dialog.dim",
                        pad_to_width(" " + self.HINTS.get(self.focus, ""), width)))
        newline()
        buttons = []
        for name, text in (("ok", "Connect"), ("cancel", "Cancel")):
            style = ("class:dialog.button.focus" if self.focus == name
                     else "class:dialog.button")
            buttons += [(style, f"  {text}  ", self._handler(name)),
                        ("class:dialog", "   ")]
        used = sum(text_width(f[1]) for f in buttons)
        out.append(("class:dialog", " " * max(0, (width - used) // 2)))
        out += buttons
        newline(last=True)
        return out

    # -- keys ----------------------------------------------------------------------
    def _kb(self):
        kb = KeyBindings()
        on_text = Condition(lambda: self.focus in self.fields)
        on_history = Condition(lambda: self.focus == "history")
        on_protocol = Condition(lambda: self.focus == "protocol")

        def field():
            return self.fields[self.focus]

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

        @kb.add("left", filter=on_protocol)
        @kb.add("right", filter=on_protocol)
        @kb.add(" ", filter=on_protocol)
        def _(event):
            self.toggle_protocol()

        @kb.add(" ", filter=Condition(lambda: self.focus in ("ok", "cancel")))
        def _(event):
            self.accept() if self.focus == "ok" else self.close()

        @kb.add("tab")
        def _(event):
            self._move_focus(1)

        @kb.add("s-tab")
        def _(event):
            self._move_focus(-1)

        @kb.add("down", filter=~on_history)
        def _(event):
            self._move_focus(1)

        @kb.add("up", filter=~on_history)
        def _(event):
            self._move_focus(-1)

        # in the list ↑↓ move through the entries and leave it past either end
        @kb.add("down", filter=on_history)
        def _(event):
            if self.cursor >= len(self.history) - 1:
                self._move_focus(1)
            else:
                self.pick(self.cursor + 1)

        @kb.add("up", filter=on_history)
        def _(event):
            if self.cursor <= 0:
                self._move_focus(-1)
            else:
                self.pick(self.cursor - 1)

        @kb.add("delete", filter=on_history)
        def _(event):
            self.forget()

        @kb.add("enter")
        def _(event):
            if self.focus == "cancel":
                self.close()
            else:
                self.accept()

        @kb.add("escape")
        @kb.add("c-c")
        def _(event):
            self.close()

        return kb
