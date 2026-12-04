# Xingchi/OpenBot error procedures

Start with the error's exact code and the affected agent. The following commands
assume Linux/macOS unless marked Windows. Use the actual installation/project
path and agent working directory. Do not paste a key into a command, task note,
or message, and do not print key files, `auth.json`, or complete environments.

## Session reached 20 turns or its request limit

Codes: `session_turn_limit_exceeded`, `session_request_limit_exceeded`.

1. Let the updated stdio app-server bridge attempt its handoff. Look for the
   `Xingchi continuation:` diagnostic and subsequent tool/agent progress. Do not
   start a competing recovery while that turn is still active.
2. If it stops, check whether OpenBot launched the configured wrapper and
   whether the runtime includes `xingchi_appserver.py`. An already-running
   provider keeps its old code until restarted. Checkpoint affected agents
   before restarting the shared provider or application.
3. If the handoff budget is exhausted, a new session is still capped, or the
   history source cannot be read, stop retrying and investigate the reported
   error. A new ID cannot fix account quota or an unavailable provider.

For a terminal fallback in the **same working directory**:

```sh
xingchi-codex /inherit --list
xingchi-codex /inherit <physical-saved-session-id>
```

Use `xingchi-codex --astra /inherit ...` only if the affected task already uses
the Astra key. The terminal command creates a separate terminal chat; it does
not automatically reattach that chat to the OpenBot task. Coordinate ownership
before taking the task over there. It enables full access and approval policy
`never` by design; preserve the task's authorization boundaries.

To inspect a selected source without running inference:

```sh
xingchi-codex --inherit-history <physical-saved-session-id> --summary
```

The output is private task history: inspect it locally and redact before sharing.
Follow the returned `nextCursor` using `--cursor` when more history is needed.
`--continue` and `fork` copy history and may carry a history-based turn cap into
the next request. `/inherit` reads history on demand instead.

For recovery **inside OpenBot** when automatic handoff is unavailable, use
OpenBot's supported new-conversation controls for that agent. Retain the old
task/session and provide the continuation agent with the source ID, directory,
latest user objective, and completed-action checkpoint. Have it read actual
history using the command above, verify the worktree, then resume only unfinished
actions. Do not pretend a terminal slash command is an OpenBot control API.

## Missing key, wrong executable, or stale installation

Symptoms: `Missing environment variable: XINGCHI_API_KEY`, `API key missing`,
`codex not found`, missing runner/helper file, or OpenBot works differently from
the terminal.

```sh
command -v codex
codex --version
command -v xingchi-codex
xingchi
test -s "${XINGCHI_HOME:-$HOME/.xingchi}/upstream.key" && printf 'Sol key file exists\n'
```

File presence does not validate a key. The launcher reads the selected key at
runtime. OpenBot's Linux launcher must set `OPENBOT_CODEX_PATH` to
`~/.local/bin/xingchi-openbot-codex`; launching `/usr/bin/openbot` directly may
skip that wrapper. From the xingchi-codex repository:

```sh
python3 scripts/setup-openbot.py
python3 scripts/setup-openbot.py --apply
```

If the error returns after reboot, check the separate login entry at
`~/.config/autostart/openbot.desktop`. OpenBot can rewrite that entry with its
own binary path on startup. The updated setup repairs existing login entries
and writes the non-secret provider path to
`~/.config/environment.d/60-xingchi-openbot.conf` for systemd user sessions.
Apply it to the current user manager with `systemctl --user daemon-reload`,
then fully quit and reopen OpenBot through the wrapper. Verify that the new
OpenBot process has `OPENBOT_CODEX_PATH` set and its Codex child has the key;
print only presence checks, never key values. Shell-only exports do not fix
the desktop's login environment. Do not put the API key in environment.d.

The first command previews changes. Use `--apply` when the diagnosis identifies
this launcher problem. After coordinating a restart, open OpenBot using
`~/.local/bin/openbot` or the updated desktop entry. This setup is Linux-only.
Do not edit the OpenBot application bundle or its database.

If runtime helpers are missing/stale, use the updated local `install.sh` or
Windows `install.ps1`. Both install the bridge alongside the other helpers in
the launcher directory and `XINGCHI_HOME/bin`. The installers can also refresh
catalogs and integrations; use `XINGCHI_SKIP_INTEGRATIONS=1` when existing shared
skills/MCP settings must be preserved. Supply required keys through the existing
secure local mechanism; do not include their values in a pasted command.

## Authentication, balance, and access

| Error | Procedure |
| --- | --- |
| HTTP 401 / invalid or expired key | Verify selected group and key-file presence without printing it. Have the key owner replace the credential securely. Do not cycle sessions or credentials. |
| HTTP 403 / forbidden | Confirm account/model/provider access and endpoint. Escalate denied access to its owner; restarting cannot grant it. |
| Insufficient balance, `insufficient_quota`, exhausted daily/plan usage | Preserve the task and report the account limit/reset time if supplied. Wait for the reset or an owner decision. Do not switch paid groups or treat this as a conversation limit. |
| `client_not_allowed` | Route through the supported Codex CLI launcher. Do not replace it with a curl/SDK inference client or spoof client identity. |

## Transient network/service failures and HTTP 429

For 429, honor `Retry-After` or the supplied reset time. Otherwise use at most
three retries with increasing waits (for example 2, 5, 15 seconds plus jitter).
Check whether Codex/OpenBot already has a retry in progress before adding one.
For timeouts, disconnects, 502/503/504, or transport resets, first reconcile any
action that may have finished. Retry only the unfinished operation. If failures
continue, checkpoint and report the service problem rather than creating an
unbounded retry loop. Never start a second worker on a possibly active task.

## Models, payloads, and compaction

| Symptom | Procedure |
| --- | --- |
| `No models are available` / missing model choices | Refresh the selected group's catalog with the installer and reload the provider after checkpointing affected agents. |
| `model_not_found` / unsupported model | Verify the exact ID against that group's discovered catalog. Visibility alone does not establish access or text/tool support. Select a replacement only within the task's allowed model/cost choices. |
| HTTP 400 / `upstream_error` mentioning `custom_tool_call` | Use the updated catalog that disables experimental Code Mode `exec`. A saved session may replay unsupported items: continue through fresh-history inheritance, not repeated resume. Diagnose generic 400s from their actual message. |
| `Error running remote compact task` | Check the provider's `capabilities.remote_compaction = "unsupported"` setting installed by this project. Reload the updated runtime/config; it should compact via regular Responses requests. |
| `context_length_exceeded` / input too large | Reduce attachments/tool output and use compaction if supported. If compaction itself cannot run, checkpoint and inherit saved history on demand. Do not paste the full transcript into the next request. |
| `No connected db` | Check for an obsolete LiteLLM endpoint such as `127.0.0.1:4010`. Restore this project's direct provider configuration only after identifying the stale override. |

## Permissions, tools, and stalled agents

OpenBot can send per-agent settings that override launcher defaults. For agents
the user has authorized to run unattended, set their supported OpenBot permission
controls to **Full access** and **Always allow**. Do not automatically broaden
other agents' permissions or bypass explicit denials. Automatic session handoff
preserves observed settings; a permission error needs a permission diagnosis.

For MCP startup failures, inspect only the failing server's entry. Validate its
command, installed dependency, working directory, required environment-variable
names, and OAuth status. Fix missing local paths and authenticate through the
supported flow. Disable an optional broken server only if the task does not need
it. Do not disable every tool or expose tokens to make startup pass.

For a stopped app-server or stalled tool, check process liveness and the last
tool event. Interrupt only the affected turn using supported OpenBot controls.
Reconcile any running command before restarting the provider. Preserve the
latest physical thread ID so a replacement can inspect the correct history.

## Continuation pointer repair and rollback

Inspect only the affected public ID's file under
`${CODEX_HOME:-$HOME/.codex}/xingchi-continuations/`. It contains `threadId`, not
keys. Validate the target with local history before changing it. If corrupt or
missing its target, checkpoint and stop that agent, back up just this pointer,
and restore a verified physical ID. Do not delete all pointers or edit transcripts.

For diagnosis, `XINGCHI_AUTO_INHERIT=0` disables the bridge for newly launched
processes; unset it to restore automatic handoff. This also disables pointer
routing, so reconnect directly to the latest physical session when using this
temporary opt-out. Roll back a runtime with its matching helper set, rather than
mixing old runners and new modules. Coordinate any shared restart with Kenny.
