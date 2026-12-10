"""Past network connections, kept in the UI state file.

Only the protocol, target and jump host are stored -- never a password.
Most recent first, one entry per distinct connection, at most ``LIMIT``.
"""
from ..util import state

KEY = "network_history"
LEGACY_KEY = "network_sftp_target"  # older versions stored just the last SFTP target
LIMIT = 20
PROTOCOLS = ("sftp", "ftp")


def _clean(entry):
    """A well-formed entry, or None for anything state.json mangled."""
    if not isinstance(entry, dict):
        return None
    protocol, target = entry.get("protocol"), entry.get("target")
    jump = entry.get("jump") or ""
    if (protocol not in PROTOCOLS or not isinstance(target, str)
            or not target.strip() or not isinstance(jump, str)):
        return None
    return {"protocol": protocol, "target": target.strip(), "jump": jump.strip()}


def load():
    """The saved connections, most recent first."""
    raw = state.get(KEY)
    entries = []
    if isinstance(raw, list):
        for item in raw:
            entry = _clean(item)
            if entry is not None and entry not in entries:
                entries.append(entry)
    elif raw is None:
        legacy = _clean({"protocol": "sftp", "target": state.get(LEGACY_KEY)})
        if legacy is not None:
            entries.append(legacy)
    return entries[:LIMIT]


def save(entries):
    state.set(KEY, [dict(entry) for entry in entries[:LIMIT]])


def remember(protocol, target, jump=None):
    """Put a successful connection first, dropping its earlier occurrence."""
    entry = _clean({"protocol": protocol, "target": target, "jump": jump})
    if entry is None:
        return
    save([entry] + [old for old in load() if old != entry])
