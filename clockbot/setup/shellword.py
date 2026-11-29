"""Quote a path as one shell word for pasted commands (standard library only)."""
from __future__ import annotations

import os
import re
import shlex

_POSIX = os.name == "posix"
_SAFE_WORD = re.compile(r"[A-Za-z0-9_@%+=:,./-]+")
_SAFE_WORD_WINDOWS = re.compile(r"[A-Za-z0-9_@%+=:,./\\-]+")     # a backslash is a path separator there, an escape on POSIX

QUOTE_NOTE = ("  (The path is in single quotes because PowerShell would read a $ or a backtick in it inside double quotes. "
              "In cmd.exe, use double quotes instead, and write each '' inside the path as one '.)")


def powershell_expands(text: str, posix: bool | None = None) -> bool:
    """On Windows, inside double quotes PowerShell expands `$name` and reads a backtick as an escape; cmd.exe does neither."""
    is_posix = _POSIX if posix is None else posix
    return not is_posix and ("$" in text or "`" in text)


def shell_word(text: str, posix: bool | None = None) -> str:
    """`text` as one word of a shell line (a path with a space stays one word); unchanged when nothing needs quoting."""
    is_posix = _POSIX if posix is None else posix
    if (_SAFE_WORD if is_posix else _SAFE_WORD_WINDOWS).fullmatch(text):
        return text
    if is_posix:
        return shlex.quote(text)
    if powershell_expands(text, posix=False):
        return "'" + text.replace("'", "''") + "'"
    return '"' + text + '"'
