"""The broker's generated caller and operator tokens, for an install with no token file (ADR-0014).

Every route that changes something needs the caller token, and is closed while it is unset (ADR-0013). A production
broker reads it from its broker-only file (ADR-0011). A standalone install has no such file, so with
``VRAMSTOKER_GENERATE_CALLER_TOKEN=1`` the broker makes one itself, the first time it starts. It makes the operator token
(``operator_token_env``, for the ``/operator`` routes that change vramstoker's own configuration) the same way, in
``<state_dir>/operator-token``:

* Only when the token's variable (``caller_token_env``) is unset or blank. A token from the environment or the env
  file always wins, and is never written anywhere.
* It is kept in ``<state_dir>/caller-token``, mode 0600, beside the registrations: the broker's own volume, so no host
  path needs a particular owner. A restart reads it back; deleting the file and restarting makes a new one.
* ``vramstoker token`` prints it (``--operator`` the operator token) (``docker compose exec broker vramstoker token``). The log says where it is, never
  what it is.

The agent token (``agent_token_env``) is made only when an operator asks for a pairing command
(``POST /operator/pairing``, :func:`pairing_token`, ADR-0019), in ``<state_dir>/agent-token``. A start reads it back and
never makes it, so a broker nobody paired an agent with has none and takes no announcements.

A file that another user owns, or that anyone else may read, is refused: the broker logs why and starts with the
routes closed, as with no token at all.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import tempfile
from pathlib import Path
from typing import Literal, NamedTuple

import structlog

from vramstoker.broker.config import BrokerConfig
from vramstoker.token_file import TokenFileRefused, read_token

log = structlog.get_logger(__name__)

GENERATE_ENV = "VRAMSTOKER_GENERATE_CALLER_TOKEN"
TOKEN_FILE = "caller-token"
OPERATOR_TOKEN_FILE = "operator-token"
AGENT_TOKEN_FILE = "agent-token"


class NoAgentToken(RuntimeError):
    """The broker has no agent token and may not make one, so no agent can announce itself to it."""


class PairingToken(NamedTuple):
    """The agent token for a pairing command. ``token`` is ``None`` when it came from the environment or a token file:
    that one is never shown."""

    source: Literal["generated", "environment"]
    token: str | None


def _state_file(config: BrokerConfig, name: str) -> Path | None:
    state_dir = os.environ.get("VRAMSTOKER_STATE_DIR") or config.state_dir
    return Path(state_dir) / name if state_dir else None


def token_path(config: BrokerConfig, *, operator: bool = False) -> Path | None:
    """Where a generated token lives: ``<state_dir>/caller-token`` (``operator-token``), or ``None`` with no state
    directory."""
    return _state_file(config, OPERATOR_TOKEN_FILE if operator else TOKEN_FILE)


def _create(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)  # atomic, never overwrites a file another start just made
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    return token


def ensure_caller_token(config: BrokerConfig) -> str | None:
    """Put the generated caller and operator tokens in the environment when the install asks for them and has none.

    Returns how the caller token was found: ``"generated"`` (a new file), ``"read"`` (the file from an earlier start),
    or ``None`` when nothing was done: generation is off, the variable is already set, there is no state directory, or
    the file was refused (logged). The operator token is handled the same way, independently. Values are never
    logged."""
    if os.environ.get(GENERATE_ENV) != "1":
        return None
    _ensure(config, config.operator_token_env, operator=True)
    _read_agent_token(config)
    return _ensure(config, config.caller_token_env, operator=False)


def _ensure(config: BrokerConfig, name: str, *, operator: bool) -> str | None:
    if os.environ.get(name, "").strip():
        return None
    path = token_path(config, operator=operator)
    if path is None:
        log.warning("token_not_generated", reason="no state directory (VRAMSTOKER_STATE_DIR)", variable=name)
        return None
    try:
        token = read_token(path)
        how = "read"
        if token is None:
            try:
                token, how = _create(path), "generated"
            except FileExistsError:  # made between our read and create: use that one
                token = read_token(path)
    except (TokenFileRefused, OSError) as exc:
        log.warning("generated_token_refused", path=str(path), reason=str(exc), variable=name)
        return None
    if token is None:
        return None
    os.environ[name] = token
    show = "vramstoker token --operator" if operator else "vramstoker token"
    log.info("generated_token", how=how, path=str(path), variable=name, read_it_with=show)
    return how


def _read_agent_token(config: BrokerConfig) -> None:
    """Put the agent token an earlier pairing made in the environment. Never makes one."""
    name = config.agent_token_env
    path = _state_file(config, AGENT_TOKEN_FILE)
    if path is None or os.environ.get(name, "").strip():
        return
    try:
        token = read_token(path)
    except TokenFileRefused as exc:
        log.warning("generated_token_refused", path=str(path), reason=str(exc), variable=name)
        return
    if token:
        os.environ[name] = token
        log.info("generated_token", how="read", path=str(path), variable=name)


def pairing_token(config: BrokerConfig) -> PairingToken:
    """The agent token to put in a pairing command, made now if this broker generates its tokens and has none.

    Only a token this broker generated is returned: one from the environment or a token file is the operator's own
    secret, held by agents already running, and is never shown. Raises :class:`NoAgentToken`."""
    name = config.agent_token_env
    path = _state_file(config, AGENT_TOKEN_FILE)
    current = os.environ.get(name, "").strip()
    generates = os.environ.get(GENERATE_ENV) == "1" and path is not None
    if not generates:
        if current:
            return PairingToken("environment", None)
        raise NoAgentToken(f"{name} is not set on the broker: set one, restart the broker, and give agents the same")
    try:
        stored = read_token(path)
        if current:
            same = stored is not None and secrets.compare_digest(stored.encode(), current.encode())
            return PairingToken("generated", stored) if same else PairingToken("environment", None)
        if stored is None:
            try:
                stored = _create(path)
                log.info("generated_token", how="generated", path=str(path), variable=name)
            except FileExistsError:  # made between our read and create: use that one
                stored = read_token(path)
    except (TokenFileRefused, OSError) as exc:
        if current:
            return PairingToken("environment", None)
        raise NoAgentToken(f"the broker could not make an agent token: {exc}") from exc
    if not stored:
        raise NoAgentToken("the broker could not make an agent token: try again")
    os.environ[name] = stored
    return PairingToken("generated", stored)
