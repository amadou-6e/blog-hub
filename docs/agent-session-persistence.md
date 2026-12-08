# Agent session persistence

BlogHub stores agent work as a user-owned session linked to an optional article,
workspace, provider, and model. A session contains ordered messages, lifecycle
events, idempotent tool calls, approval decisions, checkpoints, and references
to generated patches, assets, files, or articles.

The lifecycle is:

`running` -> `waiting_for_input` / `waiting_for_approval` /
`waiting_for_resume` -> `completed` / `failed` / `canceled` / `expired`

On process startup, sessions left in `running` become `waiting_for_resume`. They
are never automatically replayed. Tool calls have a session-scoped idempotency
key and an atomic claim operation, preventing a recovered worker from executing
an already claimed call twice.
Claimed calls become `interrupted` after restart and require explicit
reconciliation. Pending, never-claimed calls remain claimable.

## API

The `/api/agent-sessions` resource supports creating, listing, inspecting,
resuming, canceling, archiving, exporting, and deleting sessions. Child routes
record messages, tool calls, approvals, checkpoints, and output references.
Every query is scoped to the authenticated user.

Article generation creates a session automatically and returns `sessionId`
alongside `jobId` and `articleId`. The brief and generated response survive
browser and process restarts.

## Retention and recovery

Sessions expire after 30 days by default. Startup cleanup deletes terminal
sessions older than `BLOGHUB_AGENT_SESSION_RETENTION_DAYS` (default: 90). Export
a session before archival or deletion when an audit record is required.

Session payloads are sanitized before serialization. Credential-shaped fields
and common authorization values are replaced with `[REDACTED]`. Provider
credentials remain exclusively in credential storage and are never copied into
messages, checkpoints, approvals, tool arguments, events, or outputs.

The Agent Anvil safe-errors package owns diagnostic redaction in the backend,
worker, and CLI runner. BlogHub keeps the existing session and auth response
shapes, login delivery fields, and lookup keys. An execution stream without a
confirmed result should be reconciled against the saved session and provider
before another action, and it is not automatically replayed.

The dependency is pinned by source revision in the backend and runner
requirements. The backend uses Python 3.13 and the runner uses Python 3.12.

## Installing the pinned diagnostic package

The pip requirement points to an exact Agent Anvil revision through GitHub's
archive API. Your installation identity needs read access to that repository.
For local pip or CI, configure an out-of-tree netrc entry for `api.github.com`
with that identity. Use the runner's secret mechanism to populate the file in
CI. The archive install uses pip and requires no Git checkout or submodules.

For Docker Compose builds from a private archive, set `BLOGHUB_GITHUB_NETRC`
to the absolute path of that out-of-tree netrc and select both Compose files:

```sh
COMPOSE_FILE=docker-compose.yml:docker-compose.private-source.yml python start.py
```

On Windows PowerShell, use `$env:COMPOSE_FILE = 'docker-compose.yml;docker-compose.private-source.yml'`
before calling `python start.py`. The overlay makes the file available as a
BuildKit secret only during dependency installation. Individual image builds
can pass the same file with `docker build --secret id=github_netrc,src=PATH`.
