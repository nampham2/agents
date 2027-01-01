# agents

Cross-host research plugins for agents: `research` runs long work in a persistent project
workspace; `autoresearch` runs optimization campaigns that score agent-written changes with a
pinned evaluator and promotes only verified improvements.

## Install through a marketplace

Each host installs the plugins through its own mechanism. Do not install a plugin
by symlinking or treating the repository root as a single plugin.

Claude Code: add the marketplace directly from GitHub; no clone is required.

```bash
claude plugin marketplace add nampham2/agents
claude plugin install research@agents
claude plugin install autoresearch@agents
```

Confirm with `claude plugin list`. The `research` plugin installs two skills, `research:project`
and `research:retro`; the `autoresearch` plugin installs `autoresearch:autoresearch` and puts the
`autoresearch` command on `PATH`.

Pi: install the repository as a Pi package.

```bash
pi install git:github.com/nampham2/agents
```

Confirm with `pi list`. Pi exposes the skills as `/skill:project`, `/skill:retro` and
`/skill:autoresearch`. Pi does not add the plugin `bin` directory to `PATH`; each skill runs the
launcher beside its own `SKILL.md`.

### Autoresearch usage

The `autoresearch` skill carries the protocol: an agent that loads it can run a campaign as the
operator or act as a campaign worker. Outside a session the CLI works the same way, from `PATH`
where the plugin's `bin/` is on it, otherwise through the launcher at
`plugins/autoresearch/skills/autoresearch/scripts/autoresearch`.

1. Pick a workspace outside the target checkout: `export AUTORESEARCH_WORKSPACE=~/autoresearch`
   (or pass `--workspace PATH`).
2. Commit an evaluation profile in the target repository at `.autoresearch/profiles/<name>.yaml`.
3. Write a contract and start:

```bash
autoresearch init --contract bundle.yaml --repo /path/to/repo
autoresearch run --campaign <campaign id>
autoresearch status --campaign <campaign id>
autoresearch report --campaign <campaign id> --format markdown --write
```

Profiles, contracts, budgets, policies, the asynchronous command backend, segments, retros and
recovery are described in
[`references/operator.md`](plugins/autoresearch/skills/autoresearch/references/operator.md); the
design and its implementation status are in [`docs/autoresearch/design.md`](docs/autoresearch/design.md).

## Python

The research and autoresearch launchers need Python 3.11 or later. They need no virtual environment. Each launcher
uses the newest of `python3.14` down to `python3.11` on `PATH`, then `python3`. If none qualifies,
it runs through [`uv`](https://docs.astral.sh/uv/) (`uv run --python ">=3.11"`), which fetches a
Python once. Without either, it exits with a message that names both fixes. Stock macOS `python3`
is 3.9.6, below the floor: install a newer Python (`brew install python`) or `uv`.

## Development from a clone

```bash
git clone https://github.com/nampham2/agents.git
cd agents
uv sync --dev
```

For live Claude development without an installed cache, run `claude --plugin-dir plugins/research`
(or `plugins/autoresearch`).

Claude permits only one source for a marketplace name, and removing a marketplace also removes the
plugins installed from it. Switch a local `agents` marketplace back to GitHub with:

```bash
claude plugin marketplace remove agents
claude plugin marketplace add nampham2/agents
claude plugin install research@agents
```

## Versioning and updates

`pyproject.toml` owns the release version. `uv.lock`, both Claude Code manifests and `package.json`
must use exactly the same SemVer; CI enforces this contract. The release history is in
[CHANGES.md](CHANGES.md).

Claude Code caches installed plugins by version. After publishing a version bump:

```bash
claude plugin marketplace update agents
claude plugin update research@agents
claude plugin update autoresearch@agents
```

Restart Claude Code to apply the update.

## Checks

```bash
uv run pytest -q
uv run ruff check .
uv run ty check .
uv lock --check
```
