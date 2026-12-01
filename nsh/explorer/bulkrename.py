"""Bulk rename: a rule turns many names into new ones, the plan is checked, and
only a conflict-free plan is carried out.

The rule follows Total Commander's Multi-Rename Tool, the most complete of the
file managers' bulk renamers: a *name mask* and an *extension mask* rebuild
each name from tokens, then an optional find / replace edits the result, then
an optional case change. A counter numbers the items in listing order.

Mask tokens (ranges look like Python slices: 0-based, a negative position
counts from the end -- but the last index IS included, so ``[N2:5]`` is five
minus two plus one = four characters, and ``-1`` is the last character)::

    [N]          the old name without its extension
    [E]          the old extension, without the dot
    [N2]         one character: the one at index 2 (the third); [N-1] the last
    [N2:5]       indexes 2, 3, 4 and 5        [N:2] the first three
    [N2:]        from index 2 to the end      [N-3:] the last three
    [N0:-4]      everything but the last three (the same ranges work on [E])
    [C]          the counter: start / step / digits come from the rule
    [C10+5:3]    a counter with its own start 10, step 5 and 3 digits
    [[  ]]       a literal [ or ]

Anything else in a mask is copied as is. Directories have no extension: the
extension mask does not apply to them, so changing every ``.jpeg`` to ``.jpg``
never touches a folder that happens to be selected too.

Find / replace is literal unless *regex* is on (then ``\\1`` / ``\\g<name>`` in
the replacement insert groups). Every match is replaced; an empty replacement
deletes the match. It applies to the name only, unless *include extension* is
on.

:func:`execute` never overwrites anything. Every name first moves to a unique
temporary name and only then to its target, so a batch may swap names
(``a`` <-> ``b``) or rotate them, and a case-only change (``IMG.JPG`` ->
``img.jpg``) works on case-insensitive file systems too.
"""
import os
import re
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

CASES = ("keep", "lower", "UPPER", "Title")

# Windows and (by default) macOS compare names without regard to case: there,
# "A.txt" and "a.txt" are one name, so two rows may not end up as both.
CASE_INSENSITIVE = os.name == "nt" or sys.platform == "darwin"

_WINDOWS_BAD = set('<>:"/\\|?*')
_WINDOWS_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
                     | {f"COM{i}" for i in range(1, 10)}
                     | {f"LPT{i}" for i in range(1, 10)})

_TOKEN = re.compile(
    r"\[\[|\]\]"
    r"|\[(?P<part>[NE])(?:(?P<start>-?\d+)?(?P<colon>:)(?P<end>-?\d*)"
    r"|(?P<index>-?\d+))?\]"
    r"|\[C(?P<cstart>-?\d+)?(?:\+(?P<cstep>-?\d+))?(?::(?P<cdigits>\d+))?\]")

TEMP_PREFIX = ".nsh-rename-"


class RuleError(ValueError):
    """The rule itself is unusable (a bad regular expression, for example)."""


@dataclass
class Rule:
    name_mask: str = "[N]"
    ext_mask: str = "[E]"
    find: str = ""
    replace: str = ""
    regex: bool = False
    case_sensitive: bool = False
    include_ext: bool = False   # find / replace sees "name.ext", not only "name"
    name_case: str = "keep"
    ext_case: str = "keep"
    start: int = 1
    step: int = 1
    digits: int = 0             # 0: just wide enough for the largest number


@dataclass
class Row:
    path: Path
    new: str
    error: str = ""             # why this row cannot be renamed ("" if it can)

    @property
    def old(self):
        return self.path.name

    @property
    def changed(self):
        return self.new != self.path.name


@dataclass
class Plan:
    rows: List[Row]
    error: str = ""             # a rule-level problem: then nothing applies

    @property
    def changes(self):
        return [row for row in self.rows if row.changed]

    @property
    def conflicts(self):
        return [row for row in self.rows if row.error]

    @property
    def ready(self):
        """True when applying the plan would rename something and break nothing."""
        return not self.error and not self.conflicts and bool(self.changes)


@dataclass
class Result:
    done: List[Tuple[Path, Path]] = field(default_factory=list)  # (old, new)
    errors: List[str] = field(default_factory=list)


# -- building names ------------------------------------------------------------
def split_name(name, is_dir=False):
    """``(stem, extension)`` with the extension's dot dropped.

    Only the last dot counts (``a.tar.gz`` -> ``a.tar`` + ``gz``). A leading dot
    (``.bashrc``), a trailing one (``notes.``) and directories have no
    extension, so rebuilding ``stem`` + ``.`` + ``ext`` always gives the name
    back."""
    if is_dir:
        return name, ""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or not ext:
        return name, ""
    return stem, ext


def join_name(stem, ext):
    return f"{stem}.{ext}" if ext else stem


def _slice(text, start, colon, end, index):
    """``text[start:end]`` with the end index included (``-1`` is the last
    character); ``[N2]`` (``index``) is one character, empty when out of
    range."""
    if index is not None:
        i = int(index)
        return text[i] if -len(text) <= i < len(text) else ""
    if not colon:
        return text
    first = int(start) if start else None
    last = int(end) + 1 if end else None  # inclusive; -1 + 1 = 0 means "to the end"
    return text[first:last or None]


def _counter_digits(start, step, count, digits):
    if digits > 0:
        return digits
    last = start + step * max(0, count - 1)
    return max(len(str(abs(start))), len(str(abs(last))))


def _format_counter(value, digits):
    sign = "-" if value < 0 else ""
    return sign + str(abs(value)).zfill(digits)


def expand_mask(mask, stem, ext, index, count, rule):
    """``mask`` with its tokens replaced, for the ``index``-th of ``count``
    items (the counter's position)."""
    def token(match):
        text = match.group(0)
        if text == "[[":
            return "["
        if text == "]]":
            return "]"
        part = match.group("part")
        if part:
            return _slice(stem if part == "N" else ext, match.group("start"),
                          match.group("colon"), match.group("end"),
                          match.group("index"))
        start = int(match.group("cstart")) if match.group("cstart") else rule.start
        step = int(match.group("cstep")) if match.group("cstep") else rule.step
        digits = int(match.group("cdigits")) if match.group("cdigits") else rule.digits
        digits = _counter_digits(start, step, count, digits)
        return _format_counter(start + step * index, digits)
    return _TOKEN.sub(token, mask)


def change_case(text, case):
    if case == "lower":
        return text.lower()
    if case == "UPPER":
        return text.upper()
    if case == "Title":
        # str.title() would make "it's" "It'S"; only a letter after a word
        # break (start, space, _ - . or an opening bracket) is raised
        return re.sub(r"(^|[\s_\-.(\[{])(\w)",
                      lambda m: m.group(1) + m.group(2).upper(), text.lower())
    return text


def compile_find(rule):
    """The find pattern, ``None`` with nothing to find. Raises RuleError."""
    if not rule.find:
        return None
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    source = rule.find if rule.regex else re.escape(rule.find)
    try:
        return re.compile(source, flags)
    except re.error as exc:
        raise RuleError(f"regex: {exc}") from None


def _replace(pattern, rule, text):
    if pattern is None:
        return text
    if not rule.regex:
        # a function, so a "\" in a literal replacement is never an escape
        return pattern.sub(lambda _m: rule.replace, text)
    try:
        return pattern.sub(rule.replace, text)
    except (re.error, IndexError) as exc:
        raise RuleError(f"replace: {exc}") from None


def new_names(names, dirs, rule):
    """The names ``rule`` makes of ``names`` (``dirs[i]``: is it a directory).

    Order matters: it is the counter's order. Raises RuleError."""
    pattern = compile_find(rule)
    count = len(names)
    out = []
    for index, (name, is_dir) in enumerate(zip(names, dirs)):
        stem, ext = split_name(name, is_dir)
        new_stem = expand_mask(rule.name_mask, stem, ext, index, count, rule)
        new_ext = ("" if is_dir
                   else expand_mask(rule.ext_mask, stem, ext, index, count, rule))
        if pattern is not None:
            if rule.include_ext:
                new_stem, new_ext = split_name(
                    _replace(pattern, rule, join_name(new_stem, new_ext)), is_dir)
            else:
                new_stem = _replace(pattern, rule, new_stem)
        out.append(join_name(change_case(new_stem, rule.name_case),
                             change_case(new_ext, rule.ext_case)))
    return out


# -- checking ------------------------------------------------------------------
def name_problem(name, windows=None):
    """Why ``name`` cannot be a file name here ("" when it can)."""
    windows = os.name == "nt" if windows is None else windows
    if not name:
        return "empty name"
    if name in (".", ".."):
        return "not a valid name"
    if "/" in name or "\0" in name:
        return "contains /"
    if windows:
        bad = sorted({c for c in name if c in _WINDOWS_BAD or ord(c) < 32})
        if bad:
            shown = " ".join(c if c.isprintable() else repr(c) for c in bad)
            return f"invalid character: {shown}"
        if name[-1] in " .":
            return "ends with a space or dot"
        if name.split(".")[0].rstrip().upper() in _WINDOWS_RESERVED:
            return "reserved name"
    return ""


def _fold(name):
    return name.casefold() if CASE_INSENSITIVE else name


def check(paths, names, windows=None, exists=None):
    """Rows pairing ``paths`` with their ``names``, each carrying the reason it
    cannot be renamed (if any): a source that is gone, a bad name, two rows
    ending up as one name, or a name already taken by something outside the
    batch.

    ``exists(path)`` answers "is this name taken" (``os.path.lexists`` by
    default; the dialog passes a cached directory listing so a keystroke does
    not cost a stat per row)."""
    exists = exists or os.path.lexists
    rows = [Row(Path(path), name) for path, name in zip(paths, names)]
    for row in rows:
        if row.changed:
            row.error = ("no longer exists" if not exists(row.path)
                         else name_problem(row.new, windows))
    # rows that leave the same folder with the same name
    targets = defaultdict(list)
    for row in rows:
        targets[(row.path.parent, _fold(row.new))].append(row)
    for group in targets.values():
        if len(group) > 1:
            for row in group:
                if row.changed and not row.error:
                    others = [r.old for r in group if r is not row]
                    row.error = f"same new name as {others[0]}"
    # names the batch frees up: a row may take one of those (a swap, a
    # rotation, or its own name in another case)
    leaving = {(row.path.parent, _fold(row.old)) for row in rows if row.changed}
    for row in rows:
        if row.changed and not row.error:
            if (row.path.parent, _fold(row.new)) in leaving:
                continue
            if exists(row.path.parent / row.new):
                row.error = "already exists"
    return rows


def build_plan(paths, rule, names=None, dirs=None, windows=None, exists=None):
    """Check what ``rule`` would do to ``paths``.

    ``names`` replaces the names the rule starts from (the editor's output);
    ``dirs`` says which paths are directories (looked up when omitted)."""
    paths = [Path(p) for p in paths]
    names = list(names) if names is not None else [p.name for p in paths]
    dirs = list(dirs) if dirs is not None else [p.is_dir() for p in paths]
    try:
        result = new_names(names, dirs, rule)
    except RuleError as exc:
        return Plan([Row(p, p.name) for p in paths], error=str(exc))
    return Plan(check(paths, result, windows, exists))


def listing_exists(paths):
    """An ``exists`` for :func:`check` backed by one listing per folder.

    Names are compared the way the file system does (without case on Windows
    and macOS); a folder that cannot be listed falls back to a real lookup."""
    listings = {}
    for parent in {Path(p).parent for p in paths}:
        try:
            listings[parent] = {_fold(name) for name in os.listdir(parent)}
        except OSError:
            pass

    def exists(path):
        names = listings.get(path.parent)
        if names is None:
            return os.path.lexists(path)
        return _fold(path.name) in names
    return exists


def read_edited_names(text, count):
    """The names an editor round-trip returned, one per line.

    Trailing blank lines are dropped (editors add a final newline). The lines
    must still pair up with the ``count`` items, or nothing can be matched:
    raises RuleError then."""
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) != count:
        raise RuleError(f"the editor returned {len(lines)} line(s) for "
                        f"{count} item(s) — keep one name per line")
    return lines


# -- carrying it out -----------------------------------------------------------
def _temp_path(parent):
    while True:
        candidate = parent / f"{TEMP_PREFIX}{uuid.uuid4().hex[:12]}"
        if not os.path.lexists(candidate):
            return candidate


def _restore(row, temp, errors):
    """Put a row whose rename failed back under its old name (or, if that has
    been taken meanwhile, a unique variant of it)."""
    back = row.path
    if os.path.lexists(back):
        stem, ext = split_name(row.old)
        n = 2
        while os.path.lexists(back):
            back = row.path.parent / join_name(f"{stem} ({n})", ext)
            n += 1
    try:
        os.rename(temp, back)
        if back != row.path:
            errors.append(f"{row.old}: kept as {back.name}")
    except OSError as exc:
        errors.append(f"{row.old}: left as {temp.name} ({exc.strerror or exc})")


def _error(name, exc):
    return f"{name}: {getattr(exc, 'strerror', None) or exc}"


def execute(plan: Plan, rows: Optional[Sequence[Row]] = None) -> Result:
    """Rename every changed row of ``plan`` (``rows`` limits it to some).

    Deeper paths go first, so renaming a folder never pulls the ground from
    under a selected file inside it. At each depth all rows move to unique
    temporary names, then to their targets. A failure in the first step puts
    that depth's rows back and stops; a failure in the second leaves the
    others renamed and puts the failed row back."""
    result = Result()
    todo = [row for row in (plan.rows if rows is None else rows) if row.changed]
    by_depth = defaultdict(list)
    for row in todo:
        by_depth[len(row.path.parts)].append(row)
    renamed = []  # (old, new) of folders, to fix up paths found under them
    for depth in sorted(by_depth, reverse=True):
        moved = []
        failed = False
        for row in by_depth[depth]:
            temp = _temp_path(row.path.parent)
            try:
                os.rename(row.path, temp)
            except OSError as exc:
                result.errors.append(_error(row.old, exc))
                failed = True
                break
            moved.append((row, temp))
        if failed:
            for row, temp in reversed(moved):
                _restore(row, temp, result.errors)
            break
        for row, temp in moved:
            target = row.path.parent / row.new
            if os.path.lexists(target):  # appeared since the plan was checked
                result.errors.append(f"{row.new}: already exists")
                _restore(row, temp, result.errors)
                continue
            try:
                os.rename(temp, target)
            except OSError as exc:
                result.errors.append(_error(row.new, exc))
                _restore(row, temp, result.errors)
                continue
            result.done.append((row.path, target))
            renamed.append((row.path, target))
    # report final locations: a file renamed inside a folder renamed later
    # now lives under the folder's new name
    fixed = []
    for old, new in result.done:
        for folder_old, folder_new in renamed:
            if folder_old in new.parents:
                new = folder_new / new.relative_to(folder_old)
        fixed.append((old, new))
    result.done = fixed
    return result
