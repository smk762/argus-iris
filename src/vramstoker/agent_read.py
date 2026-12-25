"""The token that reads an agent's ``/snapshot`` and can do nothing else (ADR-0024).

Derived from the agent token, so no host has a second secret to configure and the agent token itself does not cross the
network on every poll. The derivation is one way: whoever holds the read token cannot start or stop a container.
"""

from __future__ import annotations

import hashlib
import hmac

READ_TOKEN_ENV = "VRAMSTOKER_AGENT_READ_TOKEN"  # for a broker that may read agents and never act: the staging broker


def read_token(agent_token: str) -> str:
    return hmac.new(agent_token.encode(), b"argus-iris:agent-read:v1", hashlib.sha256).hexdigest()
