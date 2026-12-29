"""Git mode: a flat list of the repository's changed / untracked files.

Entered with Ctrl-G. Unlike the explorer it is not a directory tree — a change
in a subdirectory shows as its full path relative to the cwd (like ``git
status``). Up/Down move, Space multi-selects, and the preview pane shows the
file's diff. There is no parent/child navigation, so the left/right keys are
inert; jumping elsewhere (e.g. via a bookmark) leaves git mode automatically.
"""
import asyncio
import os
from pathlib import Path

from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import DynamicKeyBindings, KeyBindings
from prompt_toolkit.layout.containers import ScrollOffsets, Window
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseButton, MouseModifier

from .. import config
from ..util import hangul
from ..util.paths import norm
from ..util.widgets import WheelScrollControl, visible_slice
from ..util.width import text_width
from . import bulkrename, fileops, git, model
from .view import _git_action_label, _git_log_label


class GitEntry:
    __slots__ = ("path", "code", "rel", "deleted")

    def __init__(self, path, code, rel, deleted=False):
        self.path = path   # absolute Path (original case)
        self.code = code   # porcelain class: M / S / ? / C
        self.rel = rel     # display path, relative to the cwd
        self.deleted = deleted


class GitView:
    def __init__(self, app):
        self.app = app
        self.entries = []
        self.cursor = 0
        self._top = 0  # first rendered row (windowing); see util.widgets
        self.selected = set()  # set[Path] of marked entries (multi-select)

        # DynamicKeyBindings so a live config reload (rebuild_keys) can swap the
        # remapped action keys without restarting nsh
        self._kb = self._build_key_bindings()
        self.control = WheelScrollControl(
            lambda d: self.move(d * 3),  # mouse wheel moves the cursor
            on_click=self._on_mouse,     # click selects, double-click opens
            text=self._formatted_text,
            focusable=True,
            show_cursor=False,
            key_bindings=DynamicKeyBindings(lambda: self._kb),
            get_cursor_position=lambda: Point(0, self.cursor - self._top),
        )
        self.window = Window(
            self.control,
            scroll_offsets=ScrollOffsets(top=1, bottom=1),
            always_hide_cursor=True,
            style="class:explorer.file",
            width=Dimension(min=0, preferred=0, weight=1),
        )

    # -- data -----------------------------------------------------------------
    def load(self):
        """(Re)build the list from the app's git status, keeping cursor/selection."""
        gs = self.app.git_status
        prev = self.current()
        prev_path = prev.path if prev else None

        entries = []
        if gs and gs.is_repo:
            cwd = str(self.app.cwd)
            for abspath, code in gs.entries:
                try:
                    rel = os.path.relpath(str(abspath), cwd)
                except ValueError:  # e.g. a different drive on Windows
                    rel = str(abspath)
                entries.append(GitEntry(
                    abspath, code, rel.replace(os.sep, "/"),
                    deleted=norm(abspath) in gs.deleted_paths))
            # tracked changes first, untracked ('?') last; each group by path
            entries.sort(key=lambda e: (e.code == "?", e.rel))
        self.entries = entries

        self.selected &= {e.path for e in entries}  # drop vanished selections
        self.cursor = 0
        if prev_path is not None:
            for i, e in enumerate(entries):
                if e.path == prev_path:
                    self.cursor = i
                    break
        if self.cursor >= len(entries):
            self.cursor = max(0, len(entries) - 1)

    def on_status_changed(self):
        """Reload when fresh git status arrives, but only while git mode is up."""
        if self.app.mode == "git":
            self.load()

    def current(self):
        if 0 <= self.cursor < len(self.entries):
            return self.entries[self.cursor]
        return None

    def cursor_name_end_col(self):
        """The column just past the cursor row's path, so a popup can be offset
        right of it and keep the filename visible. Mirrors the row layout in
        _formatted_text: sel(2) + git symbol(1) + space(1), then the path width."""
        e = self.current()
        if e is None:
            return 0
        return 4 + text_width(e.rel)

    # -- rendering ------------------------------------------------------------
    @staticmethod
    def _cur(base, on):
        return (base + " reverse").strip() if on else base

    def _formatted_text(self):
        if not self.entries:
            return [("class:preview.dim", "  (no changes)")]
        self._top, end = visible_slice(
            self.window, len(self.entries), self.cursor, self._top)
        result = []
        for i in range(self._top, end):
            e = self.entries[i]
            on = i == self.cursor
            sel = e.path in self.selected
            mstyle = config.GIT_STYLE.get(e.code, "")
            symbol = "D" if e.deleted else config.GIT_SYMBOL.get(e.code, " ")
            name_style = "class:explorer.selected" if sel else "class:explorer.file"
            result += [
                (self._cur("class:explorer.selected" if sel else "", on),
                 "● " if sel else "  "),
                (self._cur(mstyle, on), symbol),
                # the space after the marker uses the name style (not the marker
                # style) so the marker colour doesn't bleed a cell under reverse
                (self._cur(name_style, on), f" {e.rel}"),
            ]
            if i != end - 1:
                result.append(("", "\n"))
        return result

    # -- navigation / selection ----------------------------------------------
    def move(self, delta):
        if not self.entries:
            return
        self.cursor = max(0, min(len(self.entries) - 1, self.cursor + delta))
        self.app.invalidate()

    def toggle_select(self):
        entry = self.current()
        if entry is None:
            return
        self._toggle_selection(entry)
        self.move(1)  # toggle-and-advance
        self.app.invalidate()

    def _toggle_selection(self, entry):
        if entry.path in self.selected:
            self.selected.discard(entry.path)
        else:
            self.selected.add(entry.path)

    def clear_selection(self):
        if self.selected:
            self.selected.clear()
            self.app.set_message("selection cleared")
            self.app.invalidate()

    def open(self):
        entry = self.current()
        if entry is not None:
            self.app.open_file(entry.path)

    def _on_mouse(self, mouse_event):
        """Click moves the cursor to the clicked change; Ctrl+click toggles its
        selection; a double-click opens it."""
        if self.app.consume_menu_click():
            return
        idx = self._top + mouse_event.position.y
        if not (0 <= idx < len(self.entries)):
            return
        self.app.application.layout.focus(self.control)
        self.cursor = idx
        if getattr(mouse_event, "button", None) == MouseButton.RIGHT:
            self.open_action_menu()
            return
        # Ctrl+click toggles this row's multi-selection (like Space), staying put
        if MouseModifier.CONTROL in getattr(mouse_event, "modifiers", frozenset()):
            self._toggle_selection(self.entries[idx])
        elif self.app.double_click(("git",), idx):
            self.open()
        self.app.invalidate()

    def refresh(self):
        asyncio.ensure_future(self.app.refresh_git())

    def _targets(self):
        """Paths an action acts on: the selection, else the cursor entry."""
        if self.selected:
            return [e.path for e in self.entries if e.path in self.selected]
        cur = self.current()
        return [cur.path] if cur else []

    # -- action menu (Tab) ----------------------------------------------------
    def open_action_menu(self):
        cur = self.current()
        gs = self.app.git_status
        items = []
        revert_item = None
        commit_paths = tuple(e.path for e in self.entries
                             if e.path in self.selected)
        resolve_target = cur
        if self.selected:
            resolve_target = (next((e for e in self.entries if e.path in self.selected), None)
                              if len(self.selected) == 1 else None)
        if resolve_target and resolve_target.code == "C":
            root = getattr(gs, "root", None) or self.app.cwd
            items.append(("Git: Resolve", lambda path=resolve_target.path:
                          self.app.preview.open_resolver(path, root)))
        # file-specific actions (only when the cursor is on / there is a selection)
        if self.selected:
            target = f"{len(self.selected)} selected"
            items.append(("Git: Stage / Unstage", self.git_stage))
            # revert is offered when the selection has tracked changes to discard
            revert_paths = tuple(e.path for e in self.entries
                                 if e.path in self.selected and e.code != "?")
            if revert_paths:
                revert_item = (
                    _git_action_label("Git: Revert", revert_paths),
                    lambda paths=revert_paths: self.git_revert(paths))
            # file ops on the whole selection; several files rename together
            if len(self.selected) > 1:
                items.append(("Bulk rename…         F2", self.rename_entry))
            items += [("Move to Trash        d", self.trash_entry),
                      ("Delete permanently   D", self.delete_entry)]
        elif cur is not None:
            target = cur.rel
            if cur.code == "?":
                if model.is_text_file(cur.path):
                    items.append(("Edit", self.edit))
                items.append(("Git: Add", self.git_stage))
            else:  # M / S / C
                if model.is_text_file(cur.path):
                    items.append(("Edit", self.edit))
                items.append(("Git: Stage / Unstage", self.git_stage))
            # the same file ops the explorer offers, with the same keys
            items += [("Rename               F2", self.rename_entry),
                      ("Move to Trash        d", self.trash_entry),
                      ("Delete permanently   D", self.delete_entry)]
        else:
            target = "repo"  # no changed files: still offer the repo-wide actions
        # repo-level actions, available even when there are no changed files
        if gs and gs.dirty:
            items.append((_git_action_label("Git: Commit", ()),
                          self.app.explorer.git_commit_all))
            if commit_paths:
                items.append((_git_action_label("Git: Commit", commit_paths),
                              self.app.explorer.git_commit))
            items.append((_git_action_label("Git: Revert", ()),
                          lambda: self.git_revert(())))
            if revert_item is not None:
                items.append(revert_item)
        # pull when there's an upstream; push when there are commits to push
        if gs and gs.can_pull:
            items.append(("Git: Pull", self.app.explorer.git_pull))
        if gs and gs.can_push:
            items.append(("Git: Push", self.app.explorer.git_push))
        if gs and gs.in_progress:  # a merge/rebase is mid-flight: resolve it
            items.append((f"Git: Continue {gs.in_progress}", self.app.explorer.git_continue))
            items.append((f"Git: Abort {gs.in_progress}", self.app.explorer.git_abort))
        if gs and gs.dirty:
            items.append(("Git: Stash", self.app.explorer.git_stash))
        if gs and gs.has_stash:
            items.append(("Git: Stashes…", self.app.explorer.git_stash_menu))
        if gs and gs.has_commits:
            log_paths = tuple(e.path for e in self.entries
                              if e.path in self.selected)
            items.append((_git_log_label(()),
                          lambda: self.app.open_log((self.app.cwd,))))
            if log_paths:
                items.append((_git_log_label(log_paths),
                              lambda paths=log_paths: self.app.open_log(paths)))
        items.append(("Git: Branches", self.app.explorer.git_branches))
        self.app.open_menu(f"Actions · {target}", items, at_cursor=True)

    def git_stage(self):
        targets = self._targets()
        if not targets:
            return

        async def do():
            gs = self.app.git_status
            for path in targets:
                await git.stage_toggle(path, gs, self.app.cwd)
            self.selected.clear()
            await self.app.refresh_git()
        asyncio.ensure_future(do())

    def git_revert(self, paths=None):
        # only tracked changes can be reverted (untracked files have no HEAD
        # version), so drop any "?" entries from the selection/cursor
        if paths is not None:
            if paths:
                targets = [e for e in self.entries if e.path in paths and e.code != "?"]
            else:
                targets = []  # empty means repository scope (./)
        elif self.selected:
            entries = [e for e in self.entries if e.path in self.selected]
            targets = [e for e in entries if e.code != "?"]
        else:
            cur = self.current()
            entries = [cur] if cur else []
            targets = [e for e in entries if e.code != "?"]
        if not targets and paths != ():
            self.app.set_message("nothing to revert")
            return
        if paths == ():
            label = "Revert '.'? Uncommitted changes will be lost."
            revert_paths = [Path(".")]
        else:
            n = len(targets)
            label = (f"Revert '{targets[0].rel}'? " if n == 1
                     else f"Revert {n} files? ") + "Uncommitted changes will be lost."
            revert_paths = [e.path for e in targets]
        self.app.confirm(label, lambda ok: self._do_revert(revert_paths, ok))

    def _do_revert(self, paths, ok):
        if not ok:
            self.app.set_message("revert cancelled")
            return

        async def do():
            done = 0
            for path in paths:
                rc, _ = await git.revert(path, self.app.cwd)
                if rc == 0:
                    done += 1
            self.selected.clear()
            self.app.set_message(f"reverted {done}/{len(paths)} file(s)")
            await self.app.refresh_git()
        asyncio.ensure_future(do())

    def edit(self):
        entry = self.current()
        if entry is not None:
            self.app.edit_file(entry.path)

    # -- file operations ------------------------------------------------------
    # The same rename / trash / delete the explorer offers, so a changed file
    # can be dealt with without leaving git mode. There is no inline editor in
    # this flat list, so rename goes through the input dialog; everything ends
    # in refresh_git(), which rebuilds this list from the new status.
    def rename_entry(self):
        if len(self.selected) > 1:
            self.bulk_rename()
            return
        entry = self.current()
        if entry is None:
            return
        name = entry.path.name
        self.app.open_input_dialog(
            "Rename", name, len(Path(name).stem),  # cursor before the extension
            lambda new: self._do_rename(entry, new))

    def bulk_rename(self):
        """Rename the selected files together (the explorer's bulk rename);
        rows from different folders each stay in their own folder."""
        targets = [path for path in self._targets() if os.path.lexists(path)]
        if not targets:
            self.app.set_message("nothing to rename — the selected files are gone")
            return
        self.app.open_bulk_rename(targets, self._bulk_rename_apply,
                                  root=Path(self.app.cwd))

    def _bulk_rename_apply(self, plan):
        result = bulkrename.execute(plan)
        n = len(result.done)
        self.app.set_message(f"renamed {n} item{'s' if n != 1 else ''}")
        self._show_operation_errors("Bulk rename", result.errors)
        self._after_file_op()

    def _do_rename(self, entry, name):
        name = name.strip()
        if not name or name == entry.path.name:
            self.app.set_message("rename cancelled")
            return
        try:
            target = fileops.rename(entry.path, name)
        except Exception as exc:  # noqa: BLE001
            self._show_operation_errors("Rename failed", [str(exc)])
            return
        self.app.set_message(f"renamed to: {target.name}")
        self._after_file_op()

    def trash_entry(self):
        targets = self._targets()
        if not targets:
            return
        if len(targets) == 1:
            label = f"Move '{targets[0].name}' to the Trash?"
        else:
            label = f"Move {len(targets)} items to the Trash?"
        self.app.confirm(label, lambda ok: self._do_trash(targets, ok))

    def delete_entry(self):
        targets = self._targets()
        if not targets:
            return
        if len(targets) == 1:
            label = f"Delete '{targets[0].name}'? This cannot be undone."
        else:
            label = f"Delete {len(targets)} items? This cannot be undone."
        self.app.confirm(label, lambda ok: self._do_delete(targets, ok))

    def _do_trash(self, targets, ok):
        if not ok:
            self.app.set_message("trash cancelled")
            return
        asyncio.ensure_future(self._remove_all(
            targets, fileops.trash, "moved {n} item(s) to Trash",
            "Move to Trash failed"))

    def _do_delete(self, targets, ok):
        if not ok:
            self.app.set_message("delete cancelled")
            return
        asyncio.ensure_future(self._remove_all(
            targets, fileops.delete, "deleted {n} item(s)", "Delete failed"))

    async def _remove_all(self, targets, op, done_message, error_title):
        done = 0
        errors = []
        for path in targets:
            try:
                await op(path)
                done += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{path.name}: {exc}")
        self.app.set_message(done_message.format(n=done))
        self._show_operation_errors(error_title, errors)
        self._after_file_op()

    def _after_file_op(self):
        """Drop the selection and rebuild the status list (this view reloads
        from it); the explorer's listing follows on its next refresh."""
        self.selected.clear()
        asyncio.ensure_future(self.app.refresh_git())

    def _show_operation_errors(self, title, errors):
        if not errors:
            return
        lines = [str(error) for error in errors]
        show_error = getattr(self.app, "show_error", None)
        if show_error:
            show_error(title, lines)
        else:
            self.app.set_message(lines[-1])

    # -- keys -----------------------------------------------------------------
    def rebuild_keys(self):
        """Rebuild the action-key bindings from the reloaded config (used live
        via the control's DynamicKeyBindings)."""
        self._kb = self._build_key_bindings()

    def _build_key_bindings(self):
        kb = KeyBindings()

        @kb.add("j")
        @kb.add("down")
        def _(event):
            self.move(1)

        @kb.add("k")
        @kb.add("up")
        def _(event):
            self.move(-1)

        @kb.add("pagedown")
        def _(event):
            self.move(10)

        @kb.add("pageup")
        def _(event):
            self.move(-10)

        @kb.add("g")
        @kb.add("home")
        def _(event):
            self.cursor = 0
            self.app.invalidate()

        @kb.add("G")
        @kb.add("end")
        def _(event):
            self.cursor = max(0, len(self.entries) - 1)
            self.app.invalidate()

        @kb.add("enter")
        def _(event):
            self.open()

        # There is no directory hierarchy here, so the "go up" keys are inert.
        @kb.add("left")
        @kb.add("h")
        @kb.add("backspace")
        def _(event):
            pass

        # Right (l) steps into the diff preview to scroll it; Esc returns.
        @kb.add("right")
        @kb.add("l")
        def _(event):
            self.app.focus_preview()

        # Configurable action keys (remappable via the [keys] section of nshrc);
        # an invalid key spec is skipped rather than fatal, as in the explorer.
        def bind(action, fn):
            key = self.app.keys.get(action)
            if not key:
                return
            try:
                kb.add(key)(lambda event: fn())
            except Exception:  # noqa: BLE001 - bad key spec in nshrc; skip it
                pass

        bind("select", self.toggle_select)
        bind("menu", self.open_action_menu)
        bind("command", lambda: self.app.switch_mode("shell"))
        bind("bookmark", lambda: self.app.open_bookmark_menu())
        bind("preview", lambda: self.app.toggle_preview())
        bind("refresh", self.refresh)
        bind("delete", self.delete_entry)
        bind("rename", self.rename_entry)
        bind("quit", self.app.exit)

        @kb.add("i")
        @kb.add("f2")
        def _(event):
            self.rename_entry()

        @kb.add("d")
        def _(event):
            self.trash_entry()

        @kb.add("D")
        def _(event):
            self.delete_entry()

        hangul.add_hangul_aliases(kb)  # let the keys work with the Korean IME on
        return kb
