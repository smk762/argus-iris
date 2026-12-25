"""A file that holds one token: the broker's generated ones (ADR-0014) and the agent's (ADR-0029).

The file belongs to the user the process runs as and nobody else may read it (mode 600). Anything else is refused, so a
token that others could read or replace is never used.
"""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
from pathlib import Path

MAX_BYTES = 4096


class TokenFileRefused(RuntimeError):
    """The token file exists but is not one the broker may trust."""


def _one_token(raw: bytes, where: str) -> str:
    if len(raw) > MAX_BYTES:
        raise TokenFileRefused(f"{where} is too large to hold one token")
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise TokenFileRefused(f"{where} does not hold one token (not plain text)") from None
    if not token or any(c.isspace() for c in token):
        raise TokenFileRefused(f"{where} does not hold one token")
    return token


def read_token(path: Path) -> str | None:
    """The token in *path*, or ``None`` when there is no file. Raises :class:`TokenFileRefused` for a file that is
    not a regular file of this user's, readable by nobody else, holding one token."""
    try:
        # O_NONBLOCK: opening a FIFO with no writer would block before the regular-file check could refuse it.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TokenFileRefused(f"{path} cannot be opened: {exc.strerror}") from exc
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):  # before fdopen, which raises its own error for a directory
        os.close(fd)
        raise TokenFileRefused(f"{path} is not a regular file")
    with os.fdopen(fd, "rb") as fh:
        if st.st_uid != os.geteuid():
            raise TokenFileRefused(f"{path} belongs to uid {st.st_uid}, not this process's {os.geteuid()}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise TokenFileRefused(f"{path} is mode {stat.S_IMODE(st.st_mode):o}: others may read it (want 600)")
        raw = fh.read(MAX_BYTES + 1)
    return _one_token(raw, str(path))


def write_token(path: Path, raw: bytes) -> None:
    """Put the one token in *raw* at *path*, mode 600, replacing what is there in one step. Raises
    :class:`TokenFileRefused` when *raw* is not one token, and then writes nothing."""
    token = _one_token(raw, "the input")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")  # mode 600
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
