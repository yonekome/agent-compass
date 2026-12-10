# Agent Compass v0.1.0 Alpha specification and experiment record

The Python package version is `0.1.0a0` (v0.1.0 Alpha), licensed under the [MIT License](LICENSE).

> See the [current design (Japanese)](DESIGN.md) for the resumed development plan. This specification includes historical experiment records.

Initial environment: Ubuntu Server, Codex CLI 0.171.0 with ChatGPT Plus, Antigravity CLI 1.5.25 on the free tier, and `gemini-4-hydrogen-low` for delegation. Provider implementations own CLI interaction and normalization. Experiment comparisons consume common metrics.

## Current Alpha interfaces

See the [English README](README.en.md) for installation, operation, uninstallation, and known limitations. `setup` previews a database path, project settings, and optional project MCP registration and applies them after digest confirmation. It preserves an existing registration and its database. A new entry exposes only `quota`, `metrics`, and `route`.

`config show/set/reset` manages the main Provider, routing mode, and enabled delegate Providers per project. The canonical project path, rather than the measurement DB, determines the setting location. Explicit CLI or server flags take precedence over persisted preferences. The legacy shared routing mode is a read-only fallback. The default main AI is Codex. Delegating to the selected main Provider or to a disabled Provider is refused. MCP mode and delegate changes are read on relevant calls; changing the effective main Provider requires restarting MCP. Live operation with non-Codex main AIs remains unverified.

`status --cached` and the TUI can read stored observations and execution history. The TUI starts from cache, queries quota only on explicit refresh, and offers no delegation entry point.

Experiments and old environment descriptions that follow are historical records. Use this section, the current analysis, direct editing, and routing sections, and the README for supported behavior. No quota-saving effect has been established.

## Measurement

- Query Codex App Server with `account/rateLimits/read` for five-hour and weekly limits, reset times, and plan type. Read cumulative session tokens from JSONL `token_count` events. Subtract cached input from total input. Report reasoning output separately without adding it to output.
- Read Antigravity quota fractions without rounding from `agy usage --output-format json` at `command.data.groups[].buckets[].remaining_fraction`. Keep cache reads separate from uncached input. Difference cumulative usage, turn count, and duration within the same counter lifetime.
- Mark each value as measured, estimated, or unavailable. Preserve missing values and invalidate deltas when a counter decreases. Establish a fresh baseline when a process or session changes.
- Interpret quota deltas as account-level observations. Exclude pairs that cross a reset, change bucket identity, or show an increase in remaining quota. Concurrent sessions and delayed updates make quotas unsuitable as task-level token measurements.
- Count sent and received UTF-8 bytes including frame delimiters. Count request and terminal-response pairs as round trips. Use a monotonic clock for elapsed time and preserve provider-reported time separately. Public logs contain allowlisted metrics and omit account IDs, credentials, reset entitlement IDs, and raw CLI output. Metering uses no AI.

## Execution and comparison

Run Antigravity as a persistent subprocess with stream JSON in both directions. Serialize requests within a process and identify each turn by its terminal response. Record timeouts and exits without automatically resending an unconfirmed request. Expose ordinary and lightweight delegation through a Japanese CLI and a Codex MCP server. Ordinary delegation uses prose instructions and returns the result text. Lightweight delegation uses structured instructions and a short result.

Compare Codex alone, ordinary delegation, and lightweight delegation. Match the task, delegated model, workspace state, and scoring criteria across delegation modes. Vary the delegation format independently of fresh, restored, and persistent sessions. Use equivalent prior context when required and record its cost separately.

Usage-based charges require explicit consent. Automatic quota resets, a web UI, and automatic model selection are out of scope. Initial tasks on `~/infinity` are investigation-only and require verified file-system read-only enforcement before launch.

## Prior observations

| Session | Uncached input plus output | Cached input | Seconds |
| --- | ---: | ---: | ---: |
| Fresh | 9,835 | Unavailable | 1.93 |
| Restored | 2,305 | 7,755 | 6.70 |
| Persistent, second turn | 2,178 | 7,754 | 2.72 |

Each condition was measured once. The fresh session's cache figure was unavailable in the supplied results.

## Current implementation and verification

Run `python3 -m agent_compass quota [--provider all|codex|antigravity|copilot|opencode]` to show observation time, freshness, plan, remaining quota, and reset times. `all` retains its existing meaning of Codex plus Antigravity and does not implicitly add Copilot or OpenCode. OpenCode quota/reset for its free DeepSeek candidate are unavailable and remain unknown; routing excludes it without a fresh usable quota observation. Freshness measures local observation age, defaults to 300 seconds, and is configurable with `--max-age`. Provider-side update time and propagation delay remain unknown. The adapters preserve decimal precision. Antigravity's plan is unavailable when the quota response supplies no plan type.

The current persistent-session execution path is mock-only and starts in a private scratch directory. Session IDs and cumulative counters stay in memory. The session captures monotonic elapsed time and provider-reported duration separately. A timeout, process exit, malformed JSON, or an explicit quota-limit error closes the session without replaying the in-flight request. Requests supplying an external workspace are rejected before launch. Live CLI validation is limited to the standalone experiment below. The live quota-limit error payload remains unverified.

The host AppArmor audit log recorded Bubblewrap's transition into an unprivileged user-namespace profile followed by a denied write to `/proc/<pid>/uid_map`. With network isolation enabled, it also recorded a denial for `net_admin`. Host settings were left unchanged. The scratch directory provides a dedicated mock workspace. A filesystem read-only boundary for live execution still requires verification.

## Live CLI validation in a standalone fixture

- The user systemd manager accepted `ProtectSystem=strict`, `ReadOnlyPaths`, and `ReadWritePaths`, but a fixture write succeeded. A configuration including `BindReadOnlyPaths` and `PrivateUsers` failed with `226/NAMESPACE`. A system-manager deployment would require an administrator to configure a unit with a non-root `User=`, then repeat the fixture checks for read-only mounts and separate writable paths. A dedicated user would likewise require administrator-managed account creation and file ownership or permissions. Neither was provisioned.
- The experiment used a synthetic directory with Landlock ABI 4. Checks covered reads, denied writes, creation, deletion and renames, symlink targets, child-process inheritance, and a writable scratch control. The worker repeats the checks before executing the CLI and aborts on failure. It uses a temporary HOME and read access to one existing credential file in place. Landlock mediates filesystem operations and does not create a read-only mount. Some metadata operations fall outside this experiment's restrictions. Real project execution remains disabled.
- Antigravity 1.5.25 uses `--print=` with NDJSON, an input `event: "user"`, and a terminal `event: "result"` containing a nested `result` object. The first live inference returned a terminal frame whose metrics the old parser could not recover. After correction, one turn was measured in another fresh process. Two turns in the same process and cumulative differences passed in the mock. Live session continuity remains unverified.
- The measured turn used 10,654 uncached input tokens, 39 output tokens, and zero cache-read tokens. Python measured 5.207 seconds and the CLI reported 2.481 seconds. The response matched, the session ID was present, and stdin EOF produced exit status zero. Weekly remaining quota went from 95.7963228225708% to 94.79631781578064% with the same reset time. Another snapshot pair showed an increase, so quota deltas cannot be attributed to these turns alone given provider update delay and possible other usage.

## Delegation and communication measurement

`agent_compass.delegation.Delegation` accepts a provider factory parameterized by model and reasoning effort. Delegation tests use mocks. Normal delegation sends prose instructions and returns a detailed report with the conclusion, evidence, location references, and reproducible technical details. Explicit requests for confirmation or statements of failure set the work status. Lightweight delegation sends JSON with a work ID. Python adds the reporting format and shared constraints, preserving the first occurrence of identical constraints. A continued lightweight session refers to shared context acknowledged during setup.

The lightweight result contains the conclusion, evidence, state, and names of available detail sections. Important decisions and missing information use `escalate` with an explicit question. Full details are stored locally in a restricted per-work directory. `retrieve(work_id, sections)` returns only requested sections without inference. Invalid reports are marked failed and the original text is kept locally for review. Reports with duplicate JSON keys are rejected to prevent data loss. Rework requires an explicit submission with `rework_of`; errors do not trigger automatic replay.

Character counts use Unicode code points and byte counts use UTF-8 payload lengths. The caller size covers the plain instruction and acceptance criteria or their normalized JSON. The Python-added size is the difference between the rendered prompt and caller size. The provider prompt, provider reply, caller-facing result, and local detail requests and responses are measured individually. These are application payloads. Measuring outer stream framing is deferred. On a provider failure, an attempted prompt size does not imply successful delivery. Local retrievals and AI rework attempts have separate counts. Token counters preserve their measured, estimated, or unavailable status. An absent usage snapshot is represented by `None`. Wall-clock timing uses a monotonic clock. Details persist locally, while the current API instance holds metrics. `complete` is a reporting status. Benchmark comparisons use independent task scoring. Operational deliverable assessments are registered separately with `rate`.

| Condition | Delegation | Session |
| --- | --- | --- |
| A | Normal | Fresh |
| B | Normal | Continued |
| C | Lightweight | Fresh |
| D | Lightweight | Continued |

A and C open a fresh session for each task. B and D use independent sessions with identical explicit preparation prompts, whose costs are recorded separately. Supply the same `Model` and `Task` objects to fix model, effort, task, and acceptance criteria across conditions. MCP and live comparative benchmarks are deferred.

## Live two-turn verification

Two turns with `gemini-4-hydrogen-low` completed in a single process inside the Landlock synthetic fixture. Both responses matched, the session identifier stayed the same, and sending EOF to stdin yielded exit code zero. The temporary directory is cleaned up on scope exit.

| Turn | Uncached input delta | Output delta | Cache-read delta | Python elapsed (s) | CLI duration delta (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 10,635 | 39 | 0 | 7.383 | 3.708 |
| 2 | 2,170 | 39 | 8,586 | 2.601 | 2.600 |

Cumulative totals after turn two were 12,805 uncached input, 78 output, 8,586 cache-read tokens, and 6.308 seconds as reported by the CLI. The immediate before and after weekly quota readings were both 94.25607919692993%. These observations do not establish the quota cost of the turns.

## Connecting Codex over MCP

By default, the stdio server exposes five tools: `quota`, `session`, `delegate`, `details`, and `metrics`. Each connection owns its session and work handles. Opening B or D explicitly primes a new session; subsequent delegations reuse the returned handle. A and C use a fresh provider process for each task. Details are selected by section. Metrics are scoped to the current connection. Reports and details are marked as untrusted data and never interpreted as commands by the server. Failed work is never replayed automatically.

Register and remove the server in a separate experimental `CODEX_HOME`. Replace the path with a trusted Agent Compass checkout. Use a profile separate from daily work.

```sh
CODEX_HOME="$HOME/.codex-compass-lab" codex mcp add agent-compass -- \
  env PYTHONPATH=/absolute/path/to/agent-compass python3 -m agent_compass.mcp \
  --db "$HOME/.local/state/agent-compass/measurements.sqlite"
CODEX_HOME="$HOME/.codex-compass-lab" codex mcp list
CODEX_HOME="$HOME/.codex-compass-lab" codex mcp remove agent-compass
```

Start a separate Codex session under that profile. The default configuration permits quota and metrics access. To enable live delegation, first confirm the account uses the free tier and explicitly set `--fixture-turns N` when launching the server. The per-connection attempt budget includes priming and does not refund failed attempts. With this configuration, live delegation uses the existing Landlock-checked synthetic fixture. The fixture tools accept no real project path.

[Codex MCP guide](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [MCP stdio transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

### Quota and delegation history CLI

```sh
python3 -m agent_compass status --db measurements.sqlite
python3 -m agent_compass history --db measurements.sqlite --provider antigravity --limit 10
```

`status` and `history` open the measurement SQLite database specified at MCP startup in read-only mode. `status` queries provider quota, observation time, and reset time, and summarizes recorded normal delegations and direct edits: attempt count, execution success rate over determinable attempts, average elapsed time over attempts with recorded duration, and quality statistics. `--run` and `--connection` filter the summary. If `--db` is omitted, delegation records are reported as unavailable. `status --provider` selects the quota provider to query among `all`, `codex`, `antigravity`, and `copilot`; `all` remains Codex plus Antigravity and does not include Copilot. `status --delegate-provider copilot` filters recorded Copilot delegate activity independently of quota-provider selection.

`history` lists records in descending order of UTC recorded timestamp, defaulting to at most 20 entries. `--provider` filters by delegate provider and accepts `copilot` or `antigravity` for delegate records. `all` shows both, and `codex` returns no delegate records because Codex is the caller. Copilot model token breakdowns are shown separately from nano-AIU: model-level uncached input, cached input, cache-write input, output, and reasoning output are independent readings, while `nano_ai_units` is recorded as its own Copilot usage value. Both come from the CLI JSONL shutdown event when available. Uncached input is derived by subtracting cache reads and writes from total input when all three counters are usable. Missing model counters and missing nano-AIU are reported as unavailable. Monthly AIC deltas are account-level observations and remain separate from these execution counters. Token breakdowns for ordinary caller/delegate providers are shown separately without summing across providers, preserving measured, estimated, and unavailable status. Execution outcome indicates whether a normal delegation received a response from the provider, or, for a direct edit, whether it completed without a recorded failure. Deliverable quality is displayed independently of execution outcome, with the reviewer and any recorded rationale and rework count.

`rate --db PATH --work-id ID --rating RATING --reviewer REVIEWER` registers a quality rating for an existing delegated work item from the main AI (`main_ai`) or the user (`user`). Valid rating categories are `no_changes`, `minor_changes`, `major_changes`, `rejected`, and `unrated`. Optional `--reason` records an explicit summary of the rating rationale, and `--rework-count` records the number of rework iterations. Delegate self-reports and test results are not used to register ratings automatically.

On first registration, a quality-rating table is added and the latest rating per work ID is stored. Re-rating replaces the previous entry, including any omitted optional fields. Existing measurement rows remain readable as-is, and rows without a quality rating are displayed as unrated. In `status`, the rated count excludes `unrated`, while the unrated count is the sum of rows with no rating and rows explicitly rated `unrated`. The deliverable acceptance rate divides the sum of `no_changes`, `minor_changes`, and `major_changes` by the rated count, and the no-changes rate divides `no_changes` by the rated count. When the rated count is 0, both rates are displayed as unrated. Because evaluating quota savings requires sufficient comparative data with matched deliverable quality, current `status` output marks quota savings as unrated.

The `failure` field in `delegation` and `native_direct` measurement JSON records an allowed failure code or `null`, using the existing SQLite schema. Main failure categories include insufficient quota, timeout, malformed response, empty body, process error, and scope violation. Local attempt-budget exhaustion is distinguished from provider quota exhaustion. Even when a response is returned, a reason is recorded if the body or report format is invalid. If a failure is confirmed without sufficient evidence, `unknown` is recorded; historical rows without a recorded reason are not rewritten and are displayed as unavailable in `history`. Failure reasons never store instructions, response bodies, raw logs, or credentials. Operations rejected before a work ID is assigned are excluded from delegation history. Failures never trigger automatic retries or fallback.

### GitHub Copilot CLI integration

`copilot-check` checks for the CLI on `PATH`, reports its detected version, and displays the same account quota as `quota --provider copilot` and `status --provider copilot`. Agent Compass queries quota in an empty temporary directory. It starts ACP over stdio and checks the session's `available_commands_update`. It sends the informational `/usage` and `/user show` commands through `session/prompt` only when ACP advertises `usage` and `user`, respectively. An ACP request for client tools aborts the probe.

When ACP cannot supply the monthly limit and account host in a successful report, Agent Compass can use the interactive CLI on POSIX with Copilot CLI 1.0.123. In that version, ACP usage output may contain only session consumption. The interactive probe accepts folder trust only for the empty temporary directory and checks the built-in command completions before submitting `/usage` and `/user show`. These probes use informational commands only.

Monthly usage comes from the active account/provider section. A reported monthly limit and usage amount yield the remaining AIC and, for a positive limit, the remaining fraction. A reported plan usage percentage can supply the remaining fraction on its own. Session totals do not supply monthly quota. Preserve a relative reset such as `22 days` as CLI text. Report an exact reset time, a plan name, or any other field as unavailable when the CLI does not supply a usable value.

The public Copilot CLI cannot automatically verify that additional paid usage is disabled. Its `--max-ai-credits` option is a soft limit per response. After checking the GitHub billing setting, the user records the result locally with one of these commands.

```sh
python3 -m agent_compass billing confirm --provider copilot --account ACCOUNT
python3 -m agent_compass billing paid --provider copilot --account ACCOUNT
python3 -m agent_compass billing show --provider copilot
python3 -m agent_compass billing revoke --provider copilot
```

One owner-only JSON record per provider is stored under `$XDG_CONFIG_HOME/agent-compass/billing/` (default `~/.config/agent-compass/billing/`). A new registration replaces the previous account and state. These commands only manage the local record. The billing states are `automatic`, `user_confirmed`, `unverified`, and `paid_enabled`. The current Copilot adapter relies on `user_confirmed` for authorization.

Immediately before launching the edit, Agent Compass rechecks quota using the same executable and environment as the edit. It requires an authenticated `github.com` account that matches the local confirmation case-insensitively, a successful quota report, and a positive monthly AIC balance. Conflicting account names in the usage and identity output invalidate the identity. A usage percentage alone cannot establish a positive AIC balance. A missing or unreadable confirmation, enabled paid usage, failed or incomplete quota checks, and zero balance all prevent launch. Custom provider configuration also prevents launch. Provider-level refusals during an accepted direct attempt are recorded under its work ID. Git or scope preflight can reject the call before a work ID is assigned. The edit is never retried automatically.

### Analysis of approved materials

`analyze preview` reads a JSON request with `provider`, `instruction`, and a `materials` object mapping labels to inline text. Review the displayed Provider and full prompt with the user. Submit the same JSON with `analyze run --approve SHA256 --db PATH` after the user approves the run. The digest binds the Provider to the prompt and does not establish approval on its own.

With a terminal, `analyze review --db PATH` reads the JSON once, shows the full request and executes it once if the user types `yes`. An MCP server started with `--allow-analysis` exposes `analyze`. Omit `approved` for a preview, then pass the digest with the same request after user approval. Configure the client to prompt for each execution. The CLI and MCP routes use `task.analysis_only: true` to consider the availability of analysis on that entry point as well as quota and billing. The analysis result contains a conclusion, evidence and uncertainty. The existing measurement and quality rating commands use its work ID.

After approval, analysis tests the measurement write with a rollback and performs the provider checks. For OpenCode analysis, the official catalog must confirm that the pinned model is free before the CLI starts. The catalog request contains no submitted materials. Failures include a stable code and a short next action. Measurements include preparation and database check time, time through report processing, and the UTF-8 sizes of the prompt and any response text. The terminal workflow also measures approval wait. MCP retains its stdio frame measurements. These sizes describe local payloads. Provider network transfer sizes are unavailable.

Antigravity, Copilot, and OpenCode run in a temporary working directory with their standard permission controls, including restrictions on editing and shell execution. Provider controls do not guarantee that the CLI process cannot access unrelated host files. Strict isolation is outside the requirements for analysis delegation, and material that requires it is ineligible. OpenCode pins both the run model and title agent to `opencode/deepseek-v4.1-flash-free`; unavailable models fail without paid fallback. The official catalog currently describes it as temporarily free and its provider as zero-retention/no-training. Remaining free quota and reset time are unavailable, so the router does not recommend it. The CLI's reported token usage, cost, and duration are recorded when present; 429/free-limit responses are recorded as quota exhaustion.

### Direct editing from Codex

Enable direct editing only after the user separately approves delegation in the target Git worktree. Launch the server with both `--direct-project /absolute/path/to/project` and `--allow-project-edit`. Keep the measurement database outside the target tree. The project path is fixed at startup. The server then adds `direct_edit({"instruction":"Make the approved change"})` to its tool list.

Select Copilot or OpenCode explicitly at MCP startup with `--direct-provider copilot|opencode` or on the standalone CLI with `direct --provider copilot|opencode`. Both require `--allow-dirty` and explicit edit paths even in a clean worktree. The MCP server fixes the provider at startup and includes that provider in its `quota` results when selected for direct editing. Ordinary and lightweight delegation continue to use Antigravity. Provider permission controls are configured for the selected files, with shell and web tools denied. OpenCode's model remains pinned to the free DeepSeek candidate and does not fall back to paid models.

The default is one attempt per server process. Set `--direct-attempts` to a value from 1 to 20, for example `--direct-attempts 2` to allow two attempts. An accepted attempt counts even if it fails. Each job gets its own work ID. Retrieve its measurements with `metrics({"work_id":"WORK_ID"})`, substituting the returned ID. Each attempt checks quota and Git state, and the default requires a clean worktree. Obtain fresh approval before restarting the server. Failures trigger neither automatic replay nor fallback.

The user checks each instruction in the Codex approval UI. The startup budget only limits the number of attempts. Enable multiple attempts only with a client that can enforce per-call approval, since the server cannot verify an arbitrary MCP client's approval UI.

#### Working with uncommitted changes

Add `--allow-dirty` to the server launch arguments and supply repository-root-relative paths on every call, for example `direct_edit({"instruction":"Make the approved change","edit_files":["src/main.py"]})`. For example, start Copilot direct editing with `python3 -m agent_compass.mcp --db /absolute/path/measurements.sqlite --direct-project /absolute/path/to/project --allow-project-edit --allow-dirty --direct-provider copilot --direct-attempts 1`. The standalone `direct` command takes `--allow-dirty --edit-file src/main.py`, for example `python3 -m agent_compass direct --provider copilot --project /absolute/path/to/project --db /absolute/path/measurements.sqlite --allow-project-edit --allow-dirty --edit-file src/main.py "Make the approved change"`. Select existing tracked regular files whose paths are disjoint from staged, unstaged, and untracked changes. A subsequent delegation can proceed with an earlier job's changes present if its file scope is disjoint.

Before execution, Agent Compass captures HEAD, digests of the index and Git status, and the number of previously changed files. It stores this snapshot in SQLite with the attempt metrics. After execution, Agent Compass also compares the content and mode of the previously changed and selected files. The result's `changes` field describes the observed changes from this attempt. Modifications to pre-existing changes or outside the requested scope produce a `scope_violation` report. If a pre-existing change is modified again, line counts attributable to the delegation are unavailable. Changes to HEAD or the index also fail the attempt. The tool performs no automatic commit, stash, reset, or restoration.

The tool passes the file scope to the CLI and checks for violations after execution. It adds no OS-level write boundary. The comparison excludes ignored files, paths outside the repository, and changes reverted during execution. Keep Codex and other editors from making concurrent edits in the target worktree. A user reported successful invocation from the standard Codex client. Approval UI behavior and the effectiveness of the standard CLI sandbox remain unverified.

#### Checking the standard Codex client

Use a synthetic Git worktree and an experimental Codex profile separate from the real project. Choose a server name that does not conflict with existing registrations.

```sh
repo=/absolute/path/to/agent-compass
project=/absolute/path/to/approved-synthetic-repo
profile="$HOME/.codex-compass-direct-ui-lab"

CODEX_HOME="$profile" codex mcp add agent_compass_direct \
  --env "PYTHONPATH=$repo" --env "PATH=$PATH" -- \
  python3 -m agent_compass.mcp --db "$profile/measurements.sqlite" \
  --direct-project "$project" --allow-project-edit --direct-attempts 2

CODEX_HOME="$profile" codex mcp list

CODEX_HOME="$profile" codex -C "$project" \
  -c 'mcp_servers.agent_compass_direct.enabled_tools=["direct_edit","metrics"]' \
  -c 'mcp_servers.agent_compass_direct.tools.direct_edit.approval_mode="prompt"' \
  -c 'mcp_servers.agent_compass_direct.tool_timeout_sec=180'
```

Check the server and tools in Codex with `/mcp`. In a separately approved UI test, ask Codex to propose a direct edit for a synthetic task, inspect the tool name and instruction, and **deny** the call. Confirm that another instruction prompts again. Avoid persistent approval. Stop using the configuration if the prompt is missing or a denied call reaches the server. Obtain separate approval to test execution. Afterward, close the dedicated session and remove the registration with `CODEX_HOME="$profile" codex mcp remove agent_compass_direct`.

[Codex MCP guide](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [Approval and timeout configuration](https://learn.chatgpt.com/docs/config-file/config-reference)

#### Using direct editing on a small project

1. Choose a separately approved project and a dedicated Codex profile. Set `project` in the example above to the target Git root and keep the database outside it. Start with the default of one attempt. Use scoped `--allow-dirty` for Copilot or when delegating to Antigravity in a worktree with uncommitted changes. Check quota and confirm extra credits are disabled in the standard CLI, then check the tools with `/mcp`.
2. Have Codex implement tasks directly by default. Propose delegation only for independent work that is easy to verify and justifies the setup and review effort. Consult the Router as needed. State the reason and file scope before obtaining approval for each delegation. Keep the target worktree free of concurrent edits.
3. Record the decision to work directly, delegate, or hold, with a short reason. For delegated work, record the work ID, change summary, fixed test suite and its results, elapsed time, and setup, review, and rework effort. Record available quota by provider with the observation time, window, and reset information.

#### Developing Agent Compass itself

Check the baseline and target files with `git status --short`, `git rev-parse --verify HEAD`, and `git ls-files`. Direct editing requires a worktree with a user-confirmed baseline commit and tracked target files. Preserve existing changes.

Extract just the runtime package from the baseline commit into a directory outside the target tree. Load MCP from this pinned copy so edits to the target code are not loaded during the run. Keep the measurement database and Codex profile outside the target tree as well.

```bash
set -o pipefail
project="$HOME/agent-compass"   # Set this to the confirmed target Git root.
baseline=$(git -C "$project" rev-parse --verify HEAD) || exit 1
state=$(mktemp -d "${TMPDIR:-/tmp}/agent-compass-preview.XXXXXXXX") || exit 1
mkdir -p "$state/runtime" "$state/codex" || exit 1
git -C "$project" archive "$baseline" agent_compass | tar -xf - -C "$state/runtime" || exit 1
chmod -R a-w "$state/runtime" || exit 1

CODEX_HOME="$state/codex" codex mcp add agent_compass_selfdev \
  --env "PYTHONPATH=$state/runtime" --env "PATH=$PATH" -- \
  python3 -P -B -m agent_compass.mcp --db "$state/measurements.sqlite" \
  --direct-project "$project" --allow-project-edit --direct-attempts 1 --allow-dirty
CODEX_HOME="$state/codex" codex mcp list
CODEX_HOME="$state/codex" codex -C "$project" \
  -c 'mcp_servers.agent_compass_selfdev.enabled_tools=["quota","metrics","direct_edit"]' \
  -c 'mcp_servers.agent_compass_selfdev.tools.direct_edit.approval_mode="prompt"' \
  -c 'mcp_servers.agent_compass_selfdev.tool_timeout_sec=180'
```

Use the official login flow if the dedicated profile requires authentication. Begin by checking tool availability with `/mcp` and wait for the user to review the scope and instruction and approve delegation. Keep the MCP server, measurement, and provider implementations outside the initial edit scope. The separate runtime copy and its file modes provide no enforced write boundary against a CLI running as the same OS user. Codex handles work directly whenever the running MCP code and database require enforced protection.

For routine work, default to direct implementation by Codex. Propose Antigravity only for independent, verifiable work that justifies setup and review, consult the Router only when needed, and get approval for the stated reason and files. Review the change summary and test results, and inspect details when a problem arises.

Record the reasoning, outcome, test results, and setup, review, and rework effort. When available, include the work ID, elapsed time, per-provider token breakdown, quota observation and reset timestamps, and before-and-after quota readings. Evaluating efficiency requires more than comparing raw token counts across providers.

The first candidate is synchronizing this MCP section with the current direct-editing behavior. The scope is `SPEC.en.md` only, with a diff check and the existing tests. Codex decides at the time whether delegation is worthwhile.

## Persistent measurement and comparison

SQLite records internal work, experiment, and connection identifiers, conditions, model and effort, timestamps, token evidence and source, payload and frame bytes, round trips, elapsed time, rework, and the independent success judgement. The default stores no conversation text, raw frames, credentials, account identifiers, reset entitlement identifiers, or provider session identifiers. MCP details remain in memory for the connection. Opt in to local detail files with `--save-details`. Workload equality is checked with an experiment-salted digest of task inputs, acceptance criteria, and initial context.

MCP and Antigravity frame counts use observed UTF-8 bytes including line endings. The difference between wire bytes and semantic text includes JSON syntax, escaping, and auxiliary stream events. MCP initialization and tool definitions have separate records. Detail retrieval adds a measured MCP exchange and a local lookup, with no additional AI call. Frame bytes are never converted to model tokens. Query quota explicitly before and after a case. A same-window difference is an account-level estimate subject to delayed updates and concurrent use. Reset crossings and increases yield unavailable deltas.

A comparison `Plan` defines the common `Task`, `CommonContext`, caller model and effort, and delegate model and effort for S (Codex alone) and A–D. Pass the same experiment ID via `--run` and use a dedicated MCP connection with `--condition A`, and so on, for each delegated case. Retrieve the connection ID with `metrics`. After execution, call `Benchmark.record` with measured phases and an independent success judgement. Setup aggregates include MCP initialization, tool definitions, and provider priming. Caller phases cover solving in S or instruction generation in A–D, plus review and revision. Start the first Codex interval before relevant preparation and generation so that the model cost of seeing the MCP definitions can be included. Use `Phase.skipped_revision()` when no revision took place.

`CodexScope` requires an absolute path and session ID for a dedicated benchmark JSONL. Supply development session IDs as exclusions and use non-overlapping intervals. The collector does not scan session directories or ask a model to score. Display results with `python3 -m agent_compass.benchmark DB RUN_ID`. The legacy token comparison uses measured uncached input plus output. It requires a successful baseline `S` with a nonzero token count and a successful comparison case with the same workload, caller model, and caller effort. This benchmark metric can combine tokens from different models. Product efficiency reporting keeps provider measurements separate. Timings for nested phases are displayed separately.

This stage verified connection, persistence, and comparison through MCP using mocks and a stdio subprocess. The earlier Landlock live CLI exercise supplies evidence for the provider protocol. For fixture delegation, live inference through MCP and the real benchmark remain unverified. See the direct-editing section for the separate standard-client invocation report.

## Antigravity execution environment

MCP defaults to `--execution isolated`, using the existing Landlock fixture, temporary HOME and XDG directories, and read access to one existing credential file. Native requires both `--execution native` and `--allow-native-fixture`. The turn budget defaults to zero in both modes. Execution requires a positive budget and a successful quota check. A failure triggers neither a mode switch nor a replay.

Native runs from a newly created synthetic directory with normal CLI HOME, XDG and credential lookup. The child environment forwards selected path and locale variables and omits arbitrary API keys. It retains the CLI's plan mode and `--sandbox`. Native has no Landlock filesystem boundary. Normal CLI settings, plugins, and state persistence can apply. The operator must verify the free tier and use only synthetic inputs. There is no option to select a real project working directory.

Only launch arguments, working directory, and environment differ across modes. Delegation formats, persistent NDJSON, parsing, metering, and SQLite remain shared. Records identify the selected execution mode. Keep that mode fixed for comparative runs or assign separate experiment IDs. The standalone JSON and environment inheritance in agent-orchestrator a289fea were examined for comparison without copying source code.

Select `--transport ndjson|json` independently of the execution environment. Persistent NDJSON remains the default. Single-shot JSON passes `--print=<instruction>` in argv, closes stdin, and waits for one JSON object and natural process exit. Continued conditions B and D are rejected before launch. SQLite labels the transport and records the natural exit code, prompt argument bytes including its terminating NUL, and stdout bytes. Stderr stays separate and raw output is not persisted by default. Empty responses fail while retaining available token measurements. Use only synthetic inputs because other local processes may be able to view argv while the CLI runs.

## Full delegation experiment design

The next experiment evaluates independent task completion. Use a synthetic incident with a diagnostic report containing the cause, stage, evidence IDs, rejected alternatives, remediation, and verification. Keep inputs and acceptance criteria identical for S and D, with evaluation-only answers outside prompt and extraction code.

- **S** uses Codex to complete the report, then applies Python validation.
- **D** uses Antigravity Native single-shot JSON to finish the same report with the same validator and no Codex call. Count this as transfer of a complete task.
- **H** uses Antigravity to complete the report. After validation, Python passes only conclusions, evidence references, and open questions needed for a separate downstream task, such as writing a verification plan. The control for H uses Codex for both stages and is scored against the same final deliverables.

Validate required fields, values, and evidence IDs mechanically. Flag missing or conflicting evidence and judgements that require semantic review. Record manual review and rework separately. Do not trigger automatic replay or fallback. Compare only successful equivalent outputs and report token breakdowns, cache-inclusive totals, elapsed and review time, communication, and quota observations separately. Full delegation is most promising when work is independent, verification is cheap, and little context needs to cross the model boundary. Keep non-delegation available for small, deterministic, quota-constrained, or expensive-to-verify work. Native remains synthetic-only.

## Evidence-linked handoff

Complete delegation ends with its artifact. For a separate downstream task, a Python client can pass the work ID, status, report, required fields, and original evidence excerpts to `prepare_handoff`. A caller-supplied extractor defines the task schema. The shared code deduplicates identical values and evidence, retains original excerpts for cited IDs, and reports missing fields, unresolved evidence, conflicting values or sources, and unavailable detail sections. Source matching does not establish semantic validity. Findings remain marked for review, and a handoff starts no inference or rework.

MCP clients reuse `delegate` and request named sections through `details` only when needed. Local clients can use `Delegation.handoff` with the same detail retrieval path. No MCP tool definition is added. Task-specific rules remain outside the shared implementation and default measurement logging still excludes content.

## Next continued-session experiment

Use a synthetic camera timestamp incident with distinct reconnect and ordinary frame-reordering cases. Diagnose the issue from logs, traces, units, and a small C reference, then patch timestamp normalization and test reconnects, equal timestamps, normal frame ordering, and unit boundaries. Freeze artifacts, grading criteria, allowed patch scope, compiler, and tests before execution.

S completes investigation, patch, and test review in one Codex session. H uses another continuous Codex session for delegation decisions, MCP calls, review, patch, and testing, while the independent investigation is delegated in existing Native single-shot JSON on synthetic data. Record the main session lifetime separately from delegate transport. Both produce a diagnosis, patch, and test result. Record requested excerpts, missing evidence, verification time, and rework. Include all decision, setup, validation, and retrieval costs. Report model-specific token usage, uncached input plus output, cache-inclusive totals, transport, quality, and quota observations separately, retaining evidence classifications. Keep a no-delegation option when deterministic processing is sufficient or the task is too small, costly to verify, or quota-constrained.

## Advisory router

Run `python3 -m agent_compass route TASK.json` to recommend a local Python operation, direct main-agent work, complete delegation, handoff, or hold. The router is deterministic and starts no execution. It can use explicit quota observations or read existing MCP quota observations from SQLite using `--db PATH --run ID` and, when needed, `--connection ID`. The database is opened read-only.

The operator supplies safety, task size, context dependence, independence, verifiability, handoff cost, whether downstream model work is needed, and delegate availability and safe eligibility. Unknown facts may be omitted. Local deterministic work takes precedence. Direct work is preferred when main quota is healthy or the task does not suit delegation. Delegation candidates require an independent, verifiable large task with low handoff cost, a safe eligible delegate, and a usable delegate quota observation. Main-agent work after a handoff additionally requires positive main quota. The provisional reserve defaults to 10% of the lowest known remaining window and the observation age limit is 300 seconds. Neither is a cost or savings estimator.

A minimal task input is `{"task":{"safe":true,"mechanical":true}}`. The router uses the effective main Provider, excludes it and disabled delegates from delegation candidates, and requires current quota and billing evidence. OpenCode has no usable remaining quota observation and is excluded. `quota --db PATH` stores successful observations for later routing. The default mode is `balanced`; use `config set mode savings` to persist a project preference or `route --mode savings` to override one call.

## VM fixture backend (initial implementation record)

Opt in with `--execution vm --transport json --allow-vm-fixture --vm-identity ABSOLUTE_KEY --vm-known-hosts ABSOLUTE_KNOWN_HOSTS`. The default remains isolated NDJSON, with a zero turn budget. The fixed target is `agy@127.0.0.1:22222`. SSH exit 255 reports VM unavailable and can represent a stopped VM, authentication failure, or a host-key mismatch. No boot, fallback, replay, or continued session is supported.

Use a dedicated SSH key, a pinned host key, and an administrator-managed forced command with `restrict` on the guest key. Do not reuse the administrative key. SSH agent use, forwarding, and TTY allocation are disabled. The guest candidate accepts only the named protocol command and fixed operations from the non-root `agy` account. The bounded protocol transfers synthetic inputs as single-component names and Base64 contents, never as host paths. The guest stages new files without following symlinks, mounts them read-only with Bubblewrap, retains the CLI sandbox, and imposes an independent deadline and temporary directory cleanup.

Existing quota and token normalization is reused. VM mode reads quota in the guest. Wire counts are the JSON bytes passed through SSH, excluding encrypted transport overhead. Standard metrics do not persist credentials or input contents. Guest deployment, forced-command protection, nested sandbox compatibility, OAuth refresh, disconnect cleanup, and restricted egress remain acceptance checks. Public IPv4 HTTPS is still broadly reachable in the stated guest configuration, so VM use is limited to synthetic data.
