# Contributing to vramstoker

Bug reports, ideas and pull requests are all welcome. If you are unsure about something, open an issue and ask.

## Reporting

- **Bugs and feature requests:** [open an issue](https://github.com/smk762/vramstoker/issues/new/choose). The bug
  template asks for your version, platform and the two `/health` outputs, which answer most questions.
- **Security problems:** report them privately through the Security tab, as [SECURITY.md](SECURITY.md) describes.
- **Platform reports are especially useful.** vramstoker is tested on Linux. If you run it on Windows (Docker Desktop or
  WSL 2), on an unusual GPU, or next to a service with no adapter (LM Studio, text-generation-webui), tell us what worked.

## Development

You need Python 3.12+, [uv](https://docs.astral.sh/uv/) and make.

```bash
git clone https://github.com/smk762/vramstoker && cd vramstoker
make install   # .venv with an editable install and the dev extras
make test      # pytest
make lint      # ruff check + ruff format --check
make format    # fix what lint can fix
```

Run one test with `uv run --no-sync pytest tests/test_x.py::test_name -q`. Tests need no GPU and no Docker.

`make ui-properties` lets [Bombadil](https://github.com/antithesishq/bombadil) click, type and sign in at random across
the dashboard for a minute per broker mode, checking its properties ([tests/bombadil/dashboard.spec.ts](tests/bombadil/dashboard.spec.ts))
in every state: one tab selected, badges that match their rows, no write button a broker would refuse, tokens never
shown. It needs Node and Chrome or Chromium (`CHROME=/path/to/chrome` if it is not on PATH). The broker it runs is
seeded with fake GPUs and services ([serve.py](tests/bombadil/serve.py)), so nothing leaves your machine.

To try a change on a real GPU, run the broker and agent from your checkout as in the README's quickstart, using
`uv run --no-sync vramstoker agent` and `uv run --no-sync vramstoker serve -c vramstoker.yaml`. Alternatively, run
`docker compose build` and set `VRAMSTOKER_TAG` to the image it builds.

Read [DESIGN.md](DESIGN.md) before changing admission, eviction or the residency policy. The decisions behind its rules
are in [docs/adr/](docs/adr/README.md), and the rules a test enforces are in [INVARIANTS.md](INVARIANTS.md). The
dashboard in `src/vramstoker/ui/` is plain HTML and ES modules with no build step. Don't edit `ui/brand/` or
`ui/vendor/`: they are copied from elsewhere. Refresh brand with `make brand-sync CORTEX=../argus-cortex`.

## Pull requests

- Branch from `dev` and open the PR against **`dev`**. `main` only receives releases.
- Keep a PR to one change. Add or update tests, and add a line under `[Unreleased]` in [CHANGELOG.md](CHANGELOG.md)
  for anything a user would notice.
- Add or change an environment variable in `src/vramstoker/declared.py`, then run `make env-example`.
- `make lint` and `make test` must pass. CI runs the same checks.
- Don't edit the version: it comes from git tags.
