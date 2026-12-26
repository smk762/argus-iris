"""``vramstoker``: run the broker or a node agent.

``bench`` measures a model through a running broker, as a lease client (ADR-0032).

``serve`` calls ``argus_cortex.settings.apply()`` for the token names the config gives, and no others; the agent never
reads the suite file. The command is also installed as ``argus-iris``, its name before the rename (ADR-0033).
"""

from __future__ import annotations

import os
from pathlib import Path

from vramstoker import legacy

try:
    import typer
except ModuleNotFoundError as exc:
    if exc.name != "typer":
        raise
    raise SystemExit(
        "The vramstoker command needs the cli extra: "
        "pip install 'vramstoker[server,cli]' (broker) or 'vramstoker[agent,cli]' (node agent)"
    ) from None

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="VRAM-aware GPU lease broker: share NVIDIA cards between GPU services.",
)


def _old_name_notices() -> None:
    """Say once, at start, which argus-iris names this process was given (the names, never a value)."""
    for line in legacy.notices():
        typer.echo(f"deprecated: {line}", err=True)


def _read_suite_file(names: set[str]) -> list[str]:
    """Copy *names*, and no others, from the suite file (``ARGUS_ENV_FILE``) into the environment where it sets none.
    Returns the names read, never a value."""
    from argus_cortex import settings  # noqa: PLC0415

    applied = settings.apply(names)
    # A broker.env written for argus-iris names its tokens IRIS_*: take those where the new name got nothing.
    old_names = {old for n in names if not os.environ.get(n, "").strip() and (old := legacy.old_env_name(n))}
    if old_names:
        applied += settings.apply(old_names)
        legacy.adopt_env()
    return applied


@app.command()
def serve(
    config: Path = typer.Option(None, "--config", "-c", envvar="VRAMSTOKER_CONFIG", help="Broker YAML config."),
    policy: Path = typer.Option(None, "--policy", envvar="VRAMSTOKER_POLICY", help="Residency policy YAML (optional)."),
    host: str = typer.Option("127.0.0.1", envvar="VRAMSTOKER_HOST"),
    port: int = typer.Option(8120, envvar="VRAMSTOKER_PORT"),
) -> None:
    """Run the broker."""
    import uvicorn  # noqa: PLC0415

    from vramstoker.broker.advertise import plan  # noqa: PLC0415
    from vramstoker.broker.config import load_config  # noqa: PLC0415
    from vramstoker.broker.policy import load_policy  # noqa: PLC0415
    from vramstoker.server.app import create_app  # noqa: PLC0415

    # The broker reads its tokens from the environment, by the names its config gives (caller_token_env,
    # agent_token_env, each service's token_env). Take those, and only those, from the suite file where the
    # environment sets none. The names are logged, never a value.
    cfg = load_config(config)
    names = {
        cfg.caller_token_env,
        cfg.agent_token_env,
        cfg.operator_token_env,
        *(s.token_env for s in cfg.services if s.token_env),
    }
    applied = _read_suite_file(names)
    _old_name_notices()
    if applied:
        typer.echo(f"suite settings: {', '.join(applied)} read from the suite file", err=True)
    uvicorn.run(create_app(cfg, policy=load_policy(policy), advertise=plan(host, port)), host=host, port=port)


@app.command()
def agent(
    host: str = typer.Option("127.0.0.1", envvar="VRAMSTOKER_AGENT_HOST"),
    port: int = typer.Option(9110, envvar="VRAMSTOKER_AGENT_PORT"),
) -> None:
    """Run vramstoker-agent on a GPU host. Configured by VRAMSTOKER_AGENT_* environment variables."""
    import uvicorn  # noqa: PLC0415

    from vramstoker.agent.app import AgentSettings, create_app  # noqa: PLC0415

    _old_name_notices()
    settings = AgentSettings.from_env()
    settings.port = port  # --port too, not only the variable: it is the port announced to the broker
    uvicorn.run(create_app(settings), host=host, port=port)


@app.command("agent-token")
def agent_token(
    token: str = typer.Argument(None, help="The agent token. Leave it out to read it from standard input."),
    file: Path = typer.Option(
        "/etc/vramstoker-agent/token", envvar="VRAMSTOKER_AGENT_TOKEN_FILE", help="Where the agent will read it."
    ),
) -> None:
    """Save the agent token to the file the agent reads (VRAMSTOKER_AGENT_TOKEN_FILE, ADR-0029), mode 600, so that it is not
    in the agent container's environment. Prints the path, never the token. Restart a running agent afterwards."""
    import sys  # noqa: PLC0415

    from vramstoker.token_file import MAX_BYTES, TokenFileRefused, write_token  # noqa: PLC0415

    if token == "PASTE-THE-AGENT-TOKEN":  # noqa: S105 - the pairing command's placeholder (ui/pair.js)
        typer.echo("not saved: put the broker's agent token in place of PASTE-THE-AGENT-TOKEN", err=True)
        raise typer.Exit(1)
    raw = token.encode() if token is not None else sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        write_token(file, raw)
    except (TokenFileRefused, OSError) as exc:
        typer.echo(f"not saved: {exc}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"agent token saved to {file}")


@app.command()
def token(
    config: Path = typer.Option(None, "--config", "-c", envvar="VRAMSTOKER_CONFIG", help="Broker YAML config."),
    operator: bool = typer.Option(False, "--operator", help="The operator token (the dashboard's Manage tab)."),
) -> None:
    """Print the caller token the broker generated (VRAMSTOKER_GENERATE_CALLER_TOKEN=1, ADR-0014), for the dashboard and
    for callers' ARGUS_GPU_BROKER_TOKEN; ``--operator`` prints the operator token instead. Run it where the broker
    runs: ``docker compose exec broker vramstoker token``."""
    from vramstoker.broker.caller_token import token_path  # noqa: PLC0415
    from vramstoker.broker.config import load_config  # noqa: PLC0415
    from vramstoker.token_file import TokenFileRefused, read_token  # noqa: PLC0415

    path = token_path(load_config(config), operator=operator)
    if path is None:
        typer.echo("no state directory (VRAMSTOKER_STATE_DIR), so no generated token", err=True)
        raise typer.Exit(1)
    try:
        value = read_token(path)
    except TokenFileRefused as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(1) from None
    if value is None:
        typer.echo(
            f"no generated token at {path}: the broker makes one at start only with VRAMSTOKER_GENERATE_CALLER_TOKEN=1 and "
            "no token set (a token file's or the environment's is used instead)",
            err=True,
        )
        raise typer.Exit(1)
    typer.echo(value)


@app.command()
def bench(
    service: str = typer.Argument(None, help="An Ollama service id. Leave out to list what can be benchmarked."),
    model: str = typer.Argument(None, help="A model that service has pulled."),
    broker: str = typer.Option("http://127.0.0.1:8120", "--broker", envvar="ARGUS_GPU_BROKER_URL"),
    config: Path = typer.Option(None, "--config", "-c", envvar="VRAMSTOKER_CONFIG", help="Broker YAML config."),
    as_json: bool = typer.Option(False, "--json", help="Print the report as JSON."),
) -> None:
    """Time a fixed text workload on one Ollama model: tokens per second, time to first token, VRAM and power.

    It takes a lease from the broker like any other caller, so it waits its turn, and it downloads nothing. The caller
    token is ARGUS_GPU_BROKER_TOKEN (or the name the config gives), from the environment or the file ARGUS_ENV_FILE
    names, else the one the broker generated (as ``vramstoker token`` prints). Run it where the
    service's address in ``GET /services`` can be reached: ``docker compose exec broker vramstoker bench``.
    """
    import asyncio  # noqa: PLC0415

    try:
        import httpx  # noqa: PLC0415
    except ModuleNotFoundError:
        typer.echo("bench needs the server extra: pip install 'vramstoker[server]'", err=True)
        raise typer.Exit(1) from None
    from vramstoker.bench import BenchError, BenchRequest, BenchView, run_bench, summary  # noqa: PLC0415

    async def listed(link: httpx.AsyncClient) -> None:
        view = BenchView.model_validate((await link.get("/bench")).raise_for_status().json())
        if not view.targets:
            typer.echo("nothing to benchmark: no Ollama service that is up has a pulled model", err=True)
            raise typer.Exit(1)
        for t in view.targets:
            typer.echo(f"{t.service} {t.model}  ({t.node}{', loaded' if t.loaded else ''})")

    async def main() -> None:
        token = _caller_token(config)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx.AsyncClient(base_url=broker.rstrip("/"), headers=headers) as link, httpx.AsyncClient() as svc:
            if not service or not model:
                return await listed(link)
            report = await run_bench(
                link, svc, BenchRequest(service=service, model=model), on_stage=lambda s: typer.echo(s, err=True)
            )
        typer.echo(report.model_dump_json(indent=2) if as_json else "\n".join(summary(report)))

    try:
        asyncio.run(main())
    except BenchError as exc:
        typer.echo(f"benchmark failed: {exc}", err=True)
        raise typer.Exit(1) from None
    except httpx.HTTPError as exc:
        typer.echo(f"the broker at {broker} did not answer: {exc}", err=True)
        raise typer.Exit(1) from None


def _caller_token(config: Path | None) -> str | None:
    """The caller token, by the name the config gives: the environment's, else the suite file's (ADR-0011 keeps a
    fleet broker's there, out of its environment), else the one the broker generated (ADR-0014) when this runs where
    the broker's state directory is."""
    from vramstoker.token_file import TokenFileRefused, read_token  # noqa: PLC0415

    name = "ARGUS_GPU_BROKER_TOKEN"
    try:
        from vramstoker.broker.caller_token import token_path  # noqa: PLC0415
        from vramstoker.broker.config import load_config  # noqa: PLC0415

        cfg = load_config(config)
        name = cfg.caller_token_env
        path = token_path(cfg)
        generated = read_token(path) if path is not None else None
    except (TokenFileRefused, OSError, ValueError, RuntimeError):  # no config here: the default name only
        generated = None
    _read_suite_file({name})
    return os.environ.get(name, "").strip() or generated


@app.command()
def check(
    config: Path = typer.Option(..., "--config", "-c", help="Broker YAML config to validate."),
    policy: Path = typer.Option(None, "--policy", help="Residency policy YAML to validate."),
    previous_config: Path = typer.Option(None, help="The config deployed now, to compare against."),
    previous_policy: Path = typer.Option(None, help="The policy deployed now, to compare against."),
) -> None:
    """Validate a config and policy with this release's code, without starting anything; print a JSON summary.

    With the files deployed now, ``approval`` lists what makes the change need a person to look at it (#65): another
    difference at all between the old and the new config or policy, as this release reads them (so a comment or a
    default spelled out is not one). Exits 1 when a new file does not load; a deployed file this release no longer
    reads cannot be compared, so it needs approval instead.
    """
    import json  # noqa: PLC0415

    from vramstoker.broker.config import load_config  # noqa: PLC0415
    from vramstoker.broker.policy import Policy, load_policy  # noqa: PLC0415

    def summary(cfg_path: Path, pol_path: Path | None) -> dict:
        cfg = load_config(cfg_path)
        pol = load_policy(pol_path) if pol_path else Policy()
        enforced = [r.model_dump(mode="json", exclude_none=True) for r in pol.residents if r.enforce]
        return {
            "admission": cfg.admission,
            "nodes": sorted(cfg.nodes),
            "enforced": enforced,
            "_config": cfg.model_dump(mode="json"),
            "_policy": pol.model_dump(mode="json"),
        }

    def changed(old: dict, new: dict) -> list[str]:
        return sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))

    try:
        new = summary(config, policy)
    except Exception as exc:  # noqa: BLE001 - any load failure is the answer, printed for the deploy log
        typer.echo(f"invalid: {exc}", err=True)
        raise typer.Exit(1) from exc
    approval: list[str] = []
    old = None
    unreadable = False
    if previous_config and previous_config.exists():
        # The deployed files were written for the release running now. One this release no longer reads (a removed
        # key, a policy file that was never written) must not block the deployment that replaces it.
        try:
            old = summary(previous_config, previous_policy if previous_policy and previous_policy.exists() else None)
        except Exception as exc:  # noqa: BLE001
            unreadable = True
            typer.echo(f"previous files do not load: {exc}", err=True)
    if unreadable:
        approval.append("the deployed config or policy does not load with this release: nothing to compare against")
    elif old is None:
        approval.append("no previous config to compare against")
    else:
        # Any difference needs a person (#65): rules are first-match, so even a reorder changes what governs a
        # resident, and config fields such as evict_by or lease_stall_reclaim let admission act. The first two lines
        # name the changes that matter most; the last two catch everything else.
        if new["admission"] != old["admission"]:
            approval.append(f"admission {old['admission']} -> {new['admission']}")
        approval += [
            f"enforced rule new or changed: {json.dumps(r['match'])}"
            for r in new["enforced"]
            if r not in old["enforced"]
        ]
        config_keys = [k for k in changed(old["_config"], new["_config"]) if k != "admission"]
        if config_keys:
            approval.append(f"config changed: {', '.join(config_keys)}")
        policy_keys = changed(old["_policy"], new["_policy"])
        if policy_keys:
            approval.append(f"policy changed: {', '.join(policy_keys)}")
    shown = {k: v for k, v in new.items() if not k.startswith("_")}
    typer.echo(json.dumps({**shown, "approval": approval}, indent=2))


@app.command()
def version() -> None:
    """Print the version."""
    import vramstoker  # noqa: PLC0415

    typer.echo(vramstoker.__version__)


if __name__ == "__main__":  # pragma: no cover
    app()
