---
status: accepted
date: 2026-12-16
deciders: [smk762]
supersedes: []
superseded-by: []
amends: [15]  # ADR-0015's "vramstoker sends an operator's entry no agent token" no longer keeps a generated token from the operator
tags: [security, auth, agent, dashboard, home-assistant]
---

# 0019. An operator pairs an agent with one command, which holds a generated agent token and never one set by hand

## Context and problem

A GPU machine joins vramstoker by running an agent that announces itself (`POST /nodes`), and that needs the agent token on
both sides. A standalone broker and the Home Assistant add-on generate their caller and operator tokens (ADR-0014) but
had no agent token, so they refused every announcement. The dashboard listed env vars to fill in by hand, and under
ingress it gave Home Assistant's address as the broker's. #158 asks for a single command to copy.

## Decision drivers

- One copy and one paste on the GPU machine, for someone who installed vramstoker from Home Assistant (#153).
- No caller or operator token in the command, and no token at all unless the user chooses it (#158).
- Nothing changes for a broker nobody pairs an agent with (#153, "Constraint").
- A secret an operator already shares between agents must not become readable over HTTP.

## Considered options

1. **Make the agent token when an operator asks for the command.** Chosen.
2. **Generate it at start, beside the other two.** Rejected: every standalone broker would open `POST /nodes` and begin
   sending a new token to its configured agents, whether or not anyone wants a second machine.
3. **A one-time pairing code** exchanged for the token. Better, since a copied command would go stale, but it needs a
   second secret, its expiry and an agent that stores what it was given. Deferred.
4. **Show whichever agent token the broker has.** Rejected: production's is in a broker-only file so that it is not
   readable (ADR-0011).

## Decision

`POST /operator/pairing` needs the operator token and answers `{source, token}`, uncached:

- With `VRAMSTOKER_GENERATE_CALLER_TOKEN=1`, a state directory and no agent token, the broker makes one in
  `<state_dir>/agent-token` (mode 600, the same checks as ADR-0014) and uses it at once. Later starts read it.
- A token the broker generated is returned. One from the environment or a token file is not: `source` is
  `environment` and `token` is null. The page then asks for it to be pasted.
- On a broker that generates its tokens, what decides is the value, not where this start read it: the token in use is
  `generated` when it equals the one in `<state_dir>/agent-token`, so a generated token stays `generated` across
  restarts. That file is the broker's own. A token someone writes there by hand counts as generated and is returned,
  so a token that must stay unreadable goes in the environment or the token file, never there.
- 409 when the broker has no token and may not make one, or has `register_nodes: false`.

The Connect tab builds the command from a node name, the broker's address and that token. Both fields are checked
against patterns that allow no shell syntax. The address is the one the page was opened at. On localhost it is left
empty, and under ingress it is the page's host at port 8120. Both cases say what to open.

## What this changes in earlier records

- **Amends ADR-0015.** ADR-0015 keeps the agent token from any host an operator names, so the operator token never
  reaches it. Here the operator token reads a token the broker generated. What ADR-0015 still guarantees: an operator
  entry is sent no agent token, and a node an agent announced keeps its name. What it no longer guarantees: that
  holding the operator token keeps you from the agent token, when that token was generated. ADR-0015 says so where it
  states the rule.
- **Leaves ADR-0011 as it is.** A token from the environment or a broker-only file is never returned (`token` is null),
  so production's token stays unreadable over HTTP. Only a token the broker made itself, in its own state directory, is
  returned.

## Consequences

- Good: adding a GPU machine to a standalone broker or the add-on takes one command and no broker restart.
- Bad: whoever holds the operator token can now read a generated agent token. ADR-0015 withholds the agent token from a
  host an operator names, and for a generated token that no longer keeps it from the operator. The agent's own
  allowlist still decides which containers it touches (ADR-0004), and the command allows none.
- Bad: the token is in the GPU machine's shell history. It was also in `docker inspect` there until ADR-0029, which
  made the command two lines.
- Bad: one agent token is shared by every agent, so replacing it means pairing them all again.

## When to revisit

When agents get a credential each, or the management interface adds logins (ADR-0014).

## Sources

- ADR-0004, ADR-0011, ADR-0012, ADR-0014, ADR-0015, ADR-0017; #153, #158.
- `src/vramstoker/broker/caller_token.py` (`pairing_token`), `src/vramstoker/ui/pair.js`, `tests/test_pairing.py`.
