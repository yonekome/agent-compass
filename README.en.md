# Agent Compass v0.1.0 Alpha

The Python package version is `0.1.0a0` (v0.1.0 Alpha), licensed under the [MIT License](LICENSE).

[Japanese README](README.md) · [English specification](SPEC.en.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

Agent Compass is a local tool for checking AI quotas, recommending how to handle work, and recording approved delegation outcomes, timing, and quality in SQLite. Delegation is optional. The Router offers advice and never launches a delegate. Quota savings have not been demonstrated.

| Provider | Quota observations | Analysis and direct editing |
| --- | --- | --- |
| Codex | Supported; default main AI | No delegate adapter |
| Antigravity | Uses observations returned by its official CLI | Supported |
| GitHub Copilot | Uses available monthly AIC and account data | Supported |
| OpenCode | Free quota balance and reset time unavailable | Pinned, temporarily free model only; excluded from Router recommendations |

## Features

- Review cached quota observations for multiple AI providers.
- Get advisory recommendations based on the task, how easily it can be reviewed, and available quota.
- Delegate approved work and record reported usage, cost, timings, and a human or main-AI quality rating.
- Use checks designed to help prevent additional charges. Select the main AI, routing mode, and delegates per project.
- Use the CLI, TUI, or MCP. The CLI and TUI are Japanese-first. [Synthetic TUI example](DEMO_TUI.md)

## Install and set up

Use Python 3.11 or later and `pipx`. Run the following from the Agent Compass source directory, or pass the path to a built wheel in place of `.`. Install any Provider CLI you plan to use and sign in through that CLI when required.

```sh
pipx install .
agent-compass --version
```

If the command is missing, run `pipx ensurepath` and reopen your terminal. In the project you want to configure, preview the initial setup:

```sh
agent-compass setup --main-provider codex --mode savings --delegates antigravity,copilot --mcp
```

Review the proposed changes, then repeat the command with `--apply --approve SHA256`, using the hash shown in the preview. Omit `--mcp` for CLI-only use. Use `--delegates none` to disable all delegates, or `--db PATH` to reuse a measurement database. With `--mcp`, an existing Agent Compass registration and its database are preserved.

The setup preview detects installed CLIs on PATH. Run `agent-compass setup --check-auth` to explicitly check available sign-in evidence through quota queries. OpenCode authentication is unverified by this check.

## Use the CLI, MCP, and TUI

Replace `PATH` below with the database path shown by `setup`. See the [Router specification](SPEC.en.md#advisory-router) for the task JSON format.

| Task | Command |
| --- | --- |
| Read saved quota, settings, and recent activity | `agent-compass status --cached --db PATH` |
| Explicitly refresh quota | `agent-compass quota --provider codex --db PATH` |
| Ask for a recommendation | `agent-compass route TASK.json --db PATH` |
| Inspect delegation history and quality | `agent-compass history --db PATH` |
| Inspect effective settings and their sources | `agent-compass config show` |
| Review and approve an analysis in a terminal | `agent-compass analyze review --db PATH < request.json` |

By default, `quota` queries Codex and Antigravity. Select Copilot or OpenCode explicitly with `--provider`. Use `status --json` and `config show --json` for scripts. `route` and `deploy` return JSON. See the [analysis specification](SPEC.en.md#analysis-of-approved-materials) for the request format. Without a terminal, use `analyze preview` and, after user approval, `analyze run --db PATH --approve SHA256` with the same input.

`setup --mcp` can add a project-specific entry under `.codex/config.toml` exposing `quota`, `metrics`, and `route`. Check `/mcp` in a new Codex session. Opt in separately to analysis or direct editing and require client approval on each execution. [Analysis](SPEC.en.md#analysis-of-approved-materials) · [Direct editing](SPEC.en.md#direct-editing-from-codex)

Use `agent-compass tui --db PATH` for the terminal dashboard. Press `1`–`4` for Home, Quota, History, and Settings, or `q` to quit. The TUI reads cached data at startup. On the quota screen, select a Provider and press `r` to fetch new data. On the settings screen, use the arrow keys and press Enter to save the next value. SSH needs an interactive UTF-8 terminal. Use `--ascii-bars` if block characters do not render.

## Update, roll back, or uninstall

To update a package install, use `pipx install --force .` from the updated source, or give the new wheel path. For pinned Git runtimes, use `deploy status`, then preview `deploy install` or `deploy rollback` with the target commit before adding `--apply`. Pass `--repo PATH` if needed. Deployment refuses to replace a runtime that it cannot match to the Git history.

`pipx uninstall agent-compass` leaves measurements, preferences, Provider CLIs, and sign-in data intact. The project MCP entry also remains. If you no longer need it, remove only the `mcp_servers.agent_compass` entry and its nested settings from the relevant project’s `.codex/config.toml`, then verify with `/mcp` in a new session.

## Known Alpha limitations

- OpenCode uses only `opencode/deepseek-v4.1-flash-free`. Availability is temporary; the first live analysis attempt hit a usage limit. Balance and reset time are unknown. Agent Compass does not switch models or rerun a failed request. Provider CLI internal retry behavior is outside that control.
- Standard Codex CLI connectivity worked in the verified environment. Some Codex Remote sessions did not expose the project MCP tools. The cause is unconfirmed; the CLI is the fallback.
- Provider permissions do not create an OS isolation boundary. Keep credentials and material that requires strict isolation out of delegation.
- Non-Codex main AI settings and routing are implemented, but live end-to-end use is unverified. Main-client token telemetry and billing enforcement for non-Codex main AI use are not supported.
- Provider metrics vary. Unknown values stay unknown. Differences between quota observations do not establish per-task consumption or savings.

Run the development suite with `python3 -B -m unittest discover -s tests -v`. See the [specification](SPEC.en.md) for current behavior and historical experiments.
