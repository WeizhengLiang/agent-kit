# Start workers

Workers run on one of two engines. The `build` row in the kit's `stack.toml` names the default engine.
The default is Claude Code (`claude -p` with Opus at `xhigh` effort). Add `--engine codex` to use Codex (`codex exec`).
Add `--fast` to one Codex launch to run it in fast mode (`-c service_tier="fast"`) when speed matters: it spends the Pro plan's allowance faster.
Claude launches refuse `--fast`, because Claude fast mode is billed as extra usage credits.
Codex workers and reviews use the newest model listed in the worker Codex home's `models_cache.json` (`model = "latest"`). Each launch passes it at once, and reviews, which read the home's `config.toml`, move to it when setup runs again.
A `--dry-run` line shows the model as `-c model="…"`, and each run's log and its PR's `Worker usage` line name it, followed by `fast mode` for a fast run.

1. Read the issues in the target repo. The launcher now checks active work and blockers before it starts any worker, and a `--dry-run` checks the same.
   Active work means issues with a running worker (as `workers/issue_check.py` finds it), an open PR that closes them, or another launch of the repo that is starting them.
   A PR that a launch opened also keeps its issue active until GitHub lists the PR as closing the issue or the PR closes, because GitHub can list a new PR late.
   The launcher refuses an issue whose `Blocked by` names an issue that is still open, and an issue that is active itself.
   It also refuses an issue whose Allowed paths overlap those of an active issue, even one already closed. An active issue reserves the Allowed paths of its current body and of the body its launch started from.
   An active issue that cannot be read or has no readable Allowed paths blocks every launch.
   `--allow-overlap` skips only the Allowed paths checks. The launcher names each refused issue, and then it starts none of the launch's issues.
   Launches of one repo read and check their issues one at a time and each claims its issues until it ends, so separate launches started together cannot both take overlapping paths.
   A `--dry-run` only reads these claims: it creates and removes no files, so it also works where the worker directories cannot be written.
   Only the kit-owner hub dispatches kit workers.
2. Set `checkout` to the local product checkout. Pass all parallel issue numbers to one launcher invocation.
   The launcher compares their globs. Sequence overlapping issues because concurrent workers could change the same files.
3. Replace the example numbers below with the approved issue numbers. Preview and start that group in the same shell.
   The launcher gives each worker a worktree, an empty `GH_CONFIG_DIR`, and the worker home of its engine.
   It refuses to start a worker when that home is not ready. It then prints the setup and login commands.
   At most `claude_max_workers` kit-started Claude runs go at once across all hubs. Other Claude runs wait for a slot.
   A Claude launch takes its slot before it creates the worktree. After the wait it checks the home, reads the issue, and checks active work and blockers again.
   When the issue's state or body changed during the wait, or active work or a blocker now refuses it, the launch stops with a message and creates no worktree.
   Launch it again to work from the current issue.
   Never copy credentials. The launcher publishes the PR using the coordinator's access.
4. Record the PID and log path. Read each worker report and the `Worker usage` line in its PR before deciding the outcome.
   A Claude run prints stream-json events to `logs/<n>.jsonl`. A background subagent or a scheduled reminder that wakes
   the run after a reply starts another result, so a run can end with several.
   The launcher saves every result text in order to `logs/<n>.result.md`, under `Result 1 of 3` headings and so on.
   The PR's worker report shows them all when they fit GitHub's 65,536-character PR body limit.
   Otherwise it shows the longest result and the last one, cut at the limit if needed, with a note.
   Then read the whole report in `logs/<n>.result.md`. The `Worker usage` line adds up the turns of all results.
   It takes tokens, cost and subagents from the last result, which covers the whole run.
   When any result failed, the launcher and autopilot fix rounds publish nothing.

```sh
set -e
set -- 12 15
python3 "$kit/workers/run_workers.py" --repo "$checkout" --dry-run "$@"
logs="${checkout}-wt/logs"
mkdir -p "$logs"
log=$(mktemp "$logs/dispatch.XXXXXX")
nohup python3 "$kit/workers/run_workers.py" --repo "$checkout" "$@" >"$log" 2>&1 </dev/null &
echo "$! $log"
```

## Prepare the worker homes

Run each setup once, and again after the pstack pin or the kit's worker settings change.
`stack.toml` names the homes: `worker_claude_home` and `worker_codex_home`.

```sh
cd "$kit" && uv run python workers/setup_claude_home.py
cd "$kit" && uv run python workers/setup_codex_home.py
```

Each setup prints a one-time login command. Give it to the owner, for example `CLAUDE_CONFIG_DIR=~/.claude-workers claude auth login`.
The two worker homes must be separate from each other and from the owner's `~/.claude` and `~/.codex`.
`new_hub.py --check` checks both homes, and each launch checks its engine's home.

The Claude home holds only the pinned pstack, the pstack model rule and the worker settings.
The settings set `syncClaudeAiSkills` to `false`, so workers load only pstack and Claude Code's own skills.
Otherwise the first logged-in run downloads the account's claude.ai skills to `skills/synced`, and the readiness check refuses the home.
The settings also set `syncClaudeAiPlugins` to `false`, which turns off claude.ai plugin sync for workers.
The model rule comes from `templates/claude-workers/pstack-models.md`.
Setup writes the whole `settings.json`. The readiness check refuses any other key, such as `env` or `hooks`.
Setup also refuses a home whose plugin folders link out of it.
The home must use its own claude.ai login. The kit removes API keys and other login overrides from every claude command.
A worker run gets only these launcher variables: `HOME`, `USER`, `LOGNAME`, `SHELL`, `PATH`, `TMPDIR`, `TERM`, `LANG`, `TZ`,
the locale categories such as `LC_ALL` and `LC_CTYPE`, the `XDG_*_HOME` folders and `UV_CACHE_DIR`.
Any other variable can carry a credential, for example Git settings such as an `http.extraHeader` in `GIT_CONFIG_COUNT`
or `GIT_CONFIG_PARAMETERS`, `SSH_AUTH_SOCK`, a token, or another `LC_` name such as `LC_TOKEN`.
A build tool that needs another variable gets no value for it. Setup and readiness commands keep the launcher's other variables.
Each run sets `CMUX_CLAUDE_HOOKS_DISABLED=1`, so cmux adds no notification hooks to worker runs.
The settings run Bash in the sandbox with network access and without permission prompts.
Sandboxed commands can write only to the worktree, the uv cache and the run's own temp folder.
Each Claude run (a launch, an autopilot fix round or a Claude review) sets `TMPDIR` and `CLAUDE_CODE_TMPDIR` to a new folder
`/tmp/ak-*` that only the user can open. Claude Code makes its own folder, `claude-<uid>`, inside it, and the sandbox lets the run's commands write there.
The run also sets `CLAUDE_TMPDIR` to that `claude-<uid>` folder: the open-source sandbox runtime gives sandboxed commands `$CLAUDE_TMPDIR` as `TMPDIR`,
and the run's commands see both set to the same folder.
A helper process in a session of its own holds the folder. The launcher passes the helper's pipe to the Claude run, as it passes the slot's lock.
The helper removes the folder once both the run and the launcher or autopilot job that started it have ended, in any way.
So the folder stays while the run goes on after its launcher alone is killed.
At its `--hours` deadline autopilot kills each job's process group with `SIGKILL`, Claude run included, and the helper still removes the folder.
The run frees its slot before its folder goes, so other hubs do not wait while a large folder is removed.
Without it every Claude session of the user shares `/tmp/claude-<uid>`, where one run could change another run's files.
Claude Code also gives sandboxed commands `/tmp/claude-<uid>` as `TMPDIR` when the path of the run's `claude-<uid>` folder is too long for Unix sockets.
Claude Code 2.1.349 gave them `/tmp/claude-<uid>` for `/private/tmp/agent-kit-run-<8 characters>/claude-<uid>`, 46 bytes.
So the folder sits directly in `/tmp` with a short name, 35 bytes with `claude-501`.
The sandbox also lets every run write `/tmp/claude`. No kit run keeps its temp files there.
The live probe runs one real worker with the launcher's command and environment. It records the `TMPDIR`, `CLAUDE_TMPDIR` and `CLAUDE_CODE_TMPDIR`
that the run's commands get, and the length of the path of the run's `claude-<uid>` folder.
It tries to change synthetic files in another run's temp folder, writes in its own and runs pytest there.
It passes only when the commands' `TMPDIR` is inside the run's own folder. It spends the worker Claude login's limit:
`AGENT_KIT_CLAUDE_TMP_PROBE=1 uv run pytest workers/test_setup_claude_home.py -k live_claude_run -s`.
The run adds the worktree with `--add-dir` and grants the uv cache as a sandbox write path.
The cache is not an added directory, so a `CLAUDE.md` that one build leaves there never reaches the next build.
The home settings grant no other directory.
The settings deny the commands that `hooks/codex-guard.rules` forbids.
They also deny reads of credential stores to Bash and to Claude's file tools:
`~/.ssh`, `~/.config/gh`, `~/.git-credentials`, `~/.config/git/credentials`, `~/.netrc`, the login keychain
(`~/Library/Keychains`), the owner's `~/.claude`, `~/.claude.json` and `~/.codex`, and the worker Codex home.
When the launcher sets `XDG_CONFIG_HOME` or `GH_CONFIG_DIR`, the rules also cover the git and gh stores there.
They also cover each file that a git `store` credential helper names with `--file`, for any host.
The kit knows three credential helpers: git's `store`, `osxkeychain` and `!gh auth git-credential`.
The keychain helper and gh keep logins in stores that the rules above deny.
Setup and the readiness check refuse any other helper, such as `netrc -f <file>`, `cache` or `manager`, because it can keep logins in a file of its own.
A refusal names the setting and the file or `command line` (git's name for the environment) that sets it.
It never shows the helper's value, which can hold a token.
Setup and the readiness check read git's settings outside any repository: the system and global files, the files they include and the environment.
They read them with the launcher's environment and with a worker run's, which lacks variables such as `GIT_CONFIG_GLOBAL`.
They leave out the legacy `GIT_CONFIG`, which changes what `git config` reads but not what `git fetch` uses.
The readiness check refuses a home set up before git named another store, and lists the missing deny rules.
git runs a helper through the shell, so the check removes quotes and backslashes and expands a `~` that starts a word.
It refuses a helper when the shell would do more, for example expand `$HOME` or run a function, and a helper that runs a git alias.
It also refuses a store whose file is a relative path or `--file=~/…`. Write a store as `store --file <absolute path>`.
Before each Claude run, the launcher and autopilot also read git's settings in the run's folder and in the checkout where the coordinator fetches.
There git adds the repository's `.git/config` and the files that conditional includes such as `includeIf "gitdir:…"` or `"onbranch:…"` name.
A linked worktree can match other includes than its checkout. The checkout's branch, such as `main`, can match an `onbranch:` include that the run's branch does not.
When either folder names a store that the home does not deny, the run stops with a message. A launch removes the worktree that it made.
Name such a store in git's global settings and run setup again, or remove it.
Run setup in the same environment as the launcher. Otherwise the readiness check refuses the home.
The keychain rule matters because `gh` keeps its token there.
Each Claude run loads only the home's settings (`--setting-sources user`).
A checkout's `.claude/settings.json` therefore cannot turn the sandbox off or add hooks.
The run loads the repository's own `CLAUDE.md`. It excludes the hub's `CLAUDE.md` and the other instruction files above the worktree.
The run carries `--name <worktree>`, so `workers/issue_check.py` sees it as active work.

The Codex home must not set `service_tier`, so a launch without `--fast` never uses fast mode. Setup removes the key.
Each Codex run also passes `-c service_tier="default"`, or `"fast"` with `--fast`, which outranks a trusted checkout's `.codex/config.toml`.

Setup writes two permission profiles to the Codex home and selects `agent-kit-worker` with `default_permissions`.
Each Codex worker run, a launch or an autopilot fix round, also passes `-c default_permissions="agent-kit-worker"`, which outranks a trusted checkout's `.codex/config.toml`.
That profile extends Codex's `:workspace` profile. It writes to the worktree, the uv cache (`--add-dir`) and the temp folders, keeps `.git`, `.agents`, `.codex` and `.aws` read-only in them, and has network.
Each Codex review passes `-c default_permissions="agent-kit-reviewer"`. That profile extends `:read-only` without network: the reviewer reads the PR checkout and writes nothing.
A review reads PR content that workers wrote. If it could read a credential, it could quote it in the review that autopilot posts on the PR.
Both profiles deny reads of the same credential stores as the Claude settings, with the worker Claude home in place of the worker Codex home.
They also deny the Codex home's `auth.json`. Runs keep reading the rest of that home, which holds pstack.
No Codex run passes `-s`/`--sandbox`. That flag, or `sandbox_mode` in any loaded config, makes Codex ignore every permission profile and use its older sandbox, which reads every file.
A `--dry-run` line shows the profile as `-c 'default_permissions="agent-kit-worker"'`.
Setup removes `sandbox_mode` from the home. It keeps `[sandbox_workspace_write]`, which only the older sandbox reads.
Setup also removes `developer_instructions`, where an earlier setup wrote a warning while workers ran in the older sandbox. Workers take their instructions from the brief.
Setup ends with the readiness check that each launch runs, so it fails on a home that a launch would refuse, for example before the worker login.
The readiness check refuses `sandbox_mode`, `developer_instructions`, a missing profile, a profile with a missing deny and a profile that setup does not write.

The live probe measures each read in a real `codex exec` run: one with the launcher's command and one under the profile that the review command selects.
A review reviews a diff, so the probe runs `codex exec` under the review profile instead of the review command itself.
Each run swaps its profile for a probe profile that extends it, denies a test folder and lets the probe write its results.
It uses only synthetic files, synthetic keychains and folder listings. The same synthetic items in a readable folder are controls that the run must read.
The worker run must also write the worktree and the uv cache and reach `pypi.org`. The review run must fail to write its checkout.
A read counts when the synthetic secret reaches stdout. A denial counts only with `Operation not permitted` on stderr. Any other result is inconclusive and fails the probe.
The keychain lookup and the read of the keychain file are separate items, so a lookup counts as denied only on its own denial.
It spends the worker Codex login's limit:
`AGENT_KIT_CODEX_READ_PROBE=1 uv run pytest workers/test_setup_codex_home.py -k live -s`.
`stack_check.py` requires `worker_claude_home` and `claude_max_workers` when a build row uses Claude Code.
It also requires the `build` and `build-option` rows to name different engines.
