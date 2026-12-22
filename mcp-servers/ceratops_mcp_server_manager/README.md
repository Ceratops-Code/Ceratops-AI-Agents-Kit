# Ceratops MCP Server Manager

One deterministic engine installs exact local Python MCP server releases, updates
installed MCP servers, and inspects versions. CLI and stdio MCP use that same engine.
Repository installation selects an MCP server and reads its name and version from
`pyproject.toml`, then packages and installs that release through the CLI. It
makes no model/API calls and has no UI.

In this repository, `scripts/uv.lock` is the canonical dependency lock for the
manager and `mcp-servers/source_search_mcp/`. Each server declares the workspace
in its pyproject under `tool.ceratops.dependency-project`. Packaging exports
the selected product's dependencies to a temporary PEP 751 lock and removes
that export with its build scratch. Standalone projects may supply their own
uv or PEP 751 lock.
The initial repository bootstrap uses checkout code; installed skills always
use their installed code and pinned runtime.

## Layout and supported runtime

Manager source files live directly in
`mcp-servers/ceratops_mcp_server_manager/`, beside `pyproject.toml`. Hatch
maps these modules into the installed Python package; the standalone launcher
stays outside the wheel.

Editable source belongs in the MCP server's owning repository. Each MCP server
owns a separate directory under `%USERPROFILE%\.codex\mcp`, including its
packages, environments, version selection, registry, and locks. The
manager's directory is
`%USERPROFILE%\.codex\mcp\ceratops_mcp_server_manager`. The skill installer
separately owns skill deployment.

```text
%USERPROFILE%\.codex\mcp\<mcp-server-name>\
  bin\                              stable launcher for this MCP server
  artifacts\<version>\<manifest-sha256>\
  artifacts\<version>\.publish\       wheels and manifest awaiting publication
  versions\<version>\<instance>\environment\
  current.json                      selected complete installation
  registry.json                     exact version-to-manifest mapping
  staging\                          packaging scratch, removed on return
  cache\                            this MCP server's package/build cache
  locks\                            this MCP server's kernel-released locks
```

The manager and each server use separate Windows x64 CPython environments.
With source available, uv selects an installed Python in the target project's
directory. The manager's own project currently selects 3.14. A server that
requires 3.15 can use 3.15 on the same machine. Packaging uses that server's
Python for builds, lock markers and Windows wheel selection.

When only a registered release is available, the manager matches the installed
interpreters reported by uv against every wheel's `Requires-Python` and
compatibility tags. If no interpreter fits, the active server stays selected.
Keep the selected base interpreters and uv 0.12.10 or newer 0.12.x outside
the MCP store. Deployment never downloads Python or uv.

The source's single canonical `pylock.toml` or `uv.lock` records exact dependency
versions and artifact hashes. Native uv locks are exported with `uv export
--locked` only inside disposable packaging staging; packaging never refreshes
them or writes a second source lock. A stale lock or changed source inputs stop
registration. Wheels
are installed offline with uv's hash enforcement, followed by dependency and
package readiness checks. A manager update changes its wheel dependencies;
global Python and uv remain independently maintained prerequisites.
Lock refresh uses the exact patch version of the Python selected for the server.

## Source installation and use

From an active Ceratops-AI-Agents-Kit source checkout:

```powershell
uv run --project scripts --locked python scripts/deploy-mcp-server-manager.py
%USERPROFILE%\.codex\mcp\ceratops_mcp_server_manager\bin\ceratops_mcp_server_manager.cmd versions
```

The deployment script selects the source checkout's declared manager version,
reusing an exact selected release on retries. It validates global
prerequisites, builds and registers the source release, prepares the launchers,
and calls the same packaging and deployment code used after installation. It
provisions hash-locked Python libraries in temporary storage and removes that
storage on success or failure; no libraries need to be installed globally.
It changes no Codex configuration. An incompatible or missing prerequisite fails
before deployment writes installation files.

The manager's launcher template is copied into each server's own `bin` folder.
It starts the selected environment with explicit input, output, and error streams,
so hidden Windows processes retain the host's stdio connection. The launcher
holds its usage lease until that child exits and returns the child's exit status.
Manager source installation finds complete, selected server installations in
the manager-owned `%USERPROFILE%\.codex\mcp` root and brings only missing or
stale launcher files to that template. It ignores unrelated entries, unselected
directories, and links without following them. An invalid selected installation
stops the operation before packaging. A repeat after interruption keeps the
selected manager and server versions and changes only launcher files still
missing or stale.

To refresh one installed server later, run the selected manager's stable
launcher with `refresh-launcher <mcp-server-name>`. This does not rebuild or
reselect that server's environment; it also applies the two-version retention policy.

For a one-time move from a previous manager root, name that exact source
explicitly:

```powershell
uv run --project scripts --locked python scripts/deploy-mcp-server-manager.py --import-root <legacy-root>
```

The migration validates and imports only registered immutable artifacts, then
rebuilds each selected environment under the current root. It never copies an
old virtual environment or changes the legacy root, which remains available as
rollback state until it is deliberately removed.

| CLI command | MCP tool | Inputs |
| --- | --- | --- |
| `package --source <directory> [--lock]` | Not exposed | Reviewed MCP server source; optional lock refresh |
| `package --source <mcp-server-directory> --package-wheel <wheel> --package-lock <lockfile>` | Not exposed | Build only MCP server source; register its separate package wheel and locked dependencies |
| `install [--source <directory>] [--mcp-server-name <name>]` | Not exposed | Repository or MCP server source; defaults to the current directory |
| `install --source <mcp-server-directory> --package-wheel <wheel> --package-lock <lockfile>` | Not exposed | Build the MCP server and install it with the declared package wheel |
| Not exposed | `install` | `mcp_server_name`, `version` for an exact registered release |
| `update <mcp-server-name> <version>` | `update` | `mcp_server_name`, `version` |
| `refresh-launcher <mcp-server-name>` | Not exposed | One installed MCP server whose launcher should use the selected manager's template |
| `versions [mcp-server-name]` | `versions` | optional `mcp_server_name` |

Omitting a version-inspection name selects `ceratops_mcp_server_manager`.
Update requires an existing installation. MCP install and CLI/MCP update accept
an explicitly selected previous registered version through the same engine.
There is no separate rollback operation, automatic rollback subsystem,
`create-tool` endpoint, shell/script input, or installation/output path input.
Source directories accepted by CLI install and package are reviewed build
inputs. Install accepts no version override: it packages the selected source
release and activates exactly that name and version. A direct MCP server directory
needs no Git. Otherwise Git enumerates tracked and non-ignored untracked
`mcp-server.json` declarations below the selected directory. Multiple MCP
servers require `--mcp-server-name`; duplicate names, absent matches, and
failed queries stop before building. Ignored environments are excluded.

The manager does not read `.ceratops/sdlc/sdlc.yml`. Repository lifecycle hands
the
selected MCP server and any package prerequisite to `ceratops-mcp-server-lifecycle/install`.
That action builds and validates a declared package wheel, then passes its
wheel and canonical lockfile to the manager. The selected MCP server source
still determines its name and version; YAML does not supply a version override.

For example, from a repository root:

```powershell
%USERPROFILE%\.codex\mcp\ceratops_mcp_server_manager\bin\ceratops_mcp_server_manager.cmd install --mcp-server-name example_mcp_server
```

Public CLI and MCP results identify the MCP server with `mcp_server_name`. MCP returns
structured result data and a compact equivalent JSON text block.
CLI writes JSON to stdout and returns exit code 2 with a diagnostic on stderr
for a failed operation. `installed_version` is the selected next-launch
version. `running_version` is the responding manager process version; it is
null for other MCP servers because the manager does not supervise their processes.
Version inspection also returns available releases and the selected manifest
digest. `reconnection_required` reports a manager version difference.

## Development and release contracts

A source project declares `[project].name` and a static `[project].version`
in `pyproject.toml`, plus normal wheel packaging. Its `mcp-server.json`
declares only the readiness module:

```json
{
  "schema": 2,
  "module": "example_mcp_server"
}
```

The project name supplies both the MCP server and distribution names. It starts
with a lowercase letter, with single hyphens or underscores between
alphanumeric segments.
MCP server identities stay exact; distribution matching uses package-name
normalization. Release versions are exact numeric `major.minor.patch`
values. Module names use lowercase Python import components. Windows device
names, separators, traversal, malformed identities, and unknown fields fail
validation. Source metadata must remain stable during the build, and its name
and version must agree with the built wheel. A source-only MCP server keeps its
lock inside its MCP server directory. An MCP server with a separate package
dependency declares its exact version in `pyproject.toml` and supplies the
package's prebuilt wheel and canonical lockfile through the paired CLI flags.
The lockfile may be the package's `uv.lock` beside `pyproject.toml`, or an
existing PEP 751 lockfile. For `uv.lock`, the manager runs a locked export that
omits the package itself and development dependencies, then consumes the
temporary PEP 751 output inside its disposable staging transaction. It never
writes or replaces a package lockfile during installation.

Use a pinned maintained build backend. The module's fixed readiness invocation
is `python -I -B -m <module> --deployment-check`. It must return exactly:

```json
{
  "mcp_server_id": "example_mcp_server",
  "version": "1.0.0",
  "ready": true,
  "tools": {
    "inspect": {
      "input_schema": {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"]
      },
      "opaque_parameters": []
    }
  }
}
```

Readiness checks dependencies and necessary local prerequisites without
modifying user data. `tools` is the server-owned canonical contract for every
public tool input schema. An object parameter without published properties or a
typed `additionalProperties` schema is valid only when its parameter name is in
that tool's `opaque_parameters` list. During preflight, the manager starts the
installed candidate with `--mcp`, calls MCP `list_tools`, and requires its tool
set and input schemas to equal this canonical contract. Create and test MCP
servers in their owning development repositories; their lifecycle tests must
call the production server's actual `list_tools` and compare structured
parameters with the same canonical schemas. MCP server creation never runs
through this manager.

Newly packaged releases use manifest schema 2 and must include `tools` in the
readiness response. Previously registered, immutable schema-1 releases remain
usable: the original three-field response is accepted, while a schema-1
response that already includes `tools` still receives the schema comparison.
The three-field path does not require a tool-schema probe that those releases
were never built to provide.

After the manager's first installation, use its public launcher from any
directory; a Ceratops-AI-Agents-Kit checkout is not required:

```powershell
%USERPROFILE%\.codex\mcp\ceratops_mcp_server_manager\bin\ceratops_mcp_server_manager.cmd package --source <mcp-server-source> --lock
%USERPROFILE%\.codex\mcp\ceratops_mcp_server_manager\bin\ceratops_mcp_server_manager.cmd package --source <mcp-server-source>
```

The first command refreshes an existing native `uv.lock`, or writes a standard
`pylock.toml` when no native lock is selected, for review and commit. Having both
source lockfiles is rejected before packaging. The
second builds the wheel, fetches compatible hash-locked PyPI dependency wheels,
and gives each dependency artifact request a 300-second network timeout. It
installs the exact wheel set in a disposable isolated environment, and requires
the exact readiness response before registering one immutable local artifact
record. A failed preflight leaves the registry unchanged and its disposable
environment is removed. Packaging does not activate or retain that candidate.
Both commands are implemented inside the installed manager.
Packaging executes reviewed build code and downloads dependencies; it is an
explicit CLI capability, not an MCP operation or public-repository upload.
The source installer uses this same implementation for first installation and
manager updates, including upgrades from an older CLI. A package-backed MCP
server uses the paired package flags and still builds its own small MCP server
wheel from source. Other repository MCP servers use CLI install. Connections
already using the current gateway adopt new selected versions as described below.

Persistent records and the readiness response retain the schema-1
`mcp_server_id` field required by launchers and installed MCP servers. Its
value is the project name; it is not a separate identifier or source
declaration. The release manifest is a closed JSON object containing
`schema`, `mcp_server_id`, `version`, `distribution`, `module`, and
`wheels`. Each wheel has exactly a `filename` and `sha256`. The engine
validates every field, digest, wheel archive, and the MCP server's distribution
metadata before execution. All artifact paths are derived from validated
identities. Each MCP server's registry has only `schema`, its matching
`mcp_server_id`, and `versions`; its mapping is
`versions[version] = manifest_sha256`.
An existing identity/version cannot be reassigned to different artifact bytes.

Packaging creates `.publish` under the artifact version directory while it
holds the registry lock. The directory and copied files inherit the cache
parent's permissions on Windows. Packaging atomically renames the complete
folder to its manifest hash and then records that hash in the registry. A copy
or rename failure removes partial staging. A fresh packaging attempt or
maintenance pass clears abandoned staging under the same lock, including
before the first registry exists. If execution stops after publication, a
retry uses the complete artifact at its manifest path.
Use a new version for changed releases.

## Activation and self-update

The engine creates a unique candidate directory at its final immutable path,
installs its environment, checks dependencies, and runs readiness. Virtual
environments are never moved after creation. Only then does an atomic JSON
replacement of that MCP server's `current.json` select the candidate. This file
records the exact version and installation folder to launch. A failed candidate
is removed and the prior selection stays
intact. Per-MCP server operating-system locks serialize writes
and are released when the owning process exits, including a crash.

Self-update uses this same sequence. The current process completes its request
from its existing directory; its files are never overwritten. The stable
launcher reads its own `current.json` for each new CLI process. MCP launches
instead keep a dependency-free stdio gateway connected to the host. That
gateway reads the selection before dispatching every request, initializes a
replacement backend when required by the negotiated protocol, and routes new
requests to that selected environment. Requests already running finish in their
original backend; progress, cancellation and client callbacks stay with their
owning request. MCP protocol tasks retain their original backend and progress
tokens after the initial acknowledgement, until result retrieval or expiry.
The gateway assigns connection-local task IDs, routes task queries and
cancellation to their owner, and reads each owner for task listing. Terminal
status alone does not discard an unread result. Unknown or expired IDs fail
without dispatch to another version. An incompatible replacement reports an
error without silently
using an older version or replaying a request.
Every successful activation installs or refreshes that MCP server's stable launcher.
On Windows, its selection reads allow atomic replacement of `current.json`, so
the idle watcher cannot block an installer from switching versions.
The gateway advertises `capabilities.tools.listChanged = true`, including when
the initial version has no tools. Its existing one-second idle poll reads
`current.json` and sends `notifications/tools/list_changed` once per observed
selection change, without waiting for a tool call. Rewriting the same selection
does not send another notice. A later `tools/list` request starts or reuses the
newly selected server and returns its definitions; a version with no tools
returns an empty list. Child startup notices are suppressed until its first
list has completed, and notices from superseded children are ignored.

Replacement startup and definition errors include the selected version,
invocation, Python runtime, working directory, exit status, response evidence
and available stderr, with secrets redacted. A bad replacement does not trigger
a notification loop or silently supply an older version's definitions. It does
not interrupt calls or background tasks already running on older servers.

Codex's `[features]` setting `mcp_tool_list_changed = true` enables its existing
handling of these notifications. In an isolated test of `codex-cli 0.166.0`,
Codex recorded the change while idle and fetched `tools/list` on the next catalog
read. The next model request included the new definitions. With the flag false,
that request still contained the old definitions. These are separate checks:
seeing new server definitions alone does not prove what a model receives.
The test launches the installed backend directly, uses an isolated `CODEX_HOME`
and a local Responses endpoint, and exercises repeated selections during an
active tool call. It uses no desktop code or `EnableMcpServerRefresh` patch.
`tests/mcp_server_manager/test_server.py` contains this test; it skips when no
installed backend is available. `CERATOPS_TEST_CODEX_BINARY` can select its
executable explicitly.

Saving this setting or editing launcher source does not update a live chat.
The changed launcher must first be installed through the manager's existing
deployment/launcher-refresh operation, and the client must create an MCP
connection running that launcher with the setting loaded. No automatic desktop
restart, configuration reload or desktop patch is part of this launcher.

Once a
superseded backend has no pending requests, callbacks or unread tasks, it closes
that child's
input and lets it exit naturally. This preserves background work that continues
after returning a job ID. Each child's instance lease remains held until the
process actually exits; the gateway itself runs in global Python and pins no
versioned environment. Existing connections must reconnect once to load a
changed launcher; subsequent selections need no reconnect with a client that
handles tool-list notifications. CLI commands keep their
existing argument, stream and exit-code behavior.

Failed replacement handshakes accept no application requests and are stopped
if necessary. When the client disconnects, unanswered callbacks receive an
explicit connection-closed error so accepted calls can finish draining.

The gateway creates no files, checkpoints or logs. Its bounded in-memory queues
hold only active messages and at most 128 retained tasks. Task expiry uses the
server's creation time and TTL without extending it on polling; a null TTL lasts
until result retrieval or connection closure. Each child retains at most 64 KiB
of stderr for
failure details. At deployment startup and after a completed package or
activation, the manager retains the selected environment and the newest
complete different version. Older and duplicate live environments are deferred.
Repeated installation of the selected immutable release reuses that accepted
environment and repairs only launcher and retention state. Launcher refresh also
applies retention, so manager deployment updates all selected servers without
reinstalling them. Maintenance reports removed paths, deferred live paths, and
operation/target/error details for cleanup failures.

The package operation owns each `staging/package_*/uv-cache` and bootstrap owns
`staging/bootstrap_*/uv-cache`; their enclosing temporary directories are removed
on exit. Deployment owns `versions/<version>/<instance>/tmp/uv-cache`; it is
removed before activation or with a failed candidate. uv copies files into an
accepted environment, so those environments do not depend on cache lifetime.
No persistent per-server `cache` directory is produced. Old caches can be cleared
with uv's cache-clean operation after outstanding deployments stop. Incomplete
environments and unselected or orphaned packages receive a 24-hour recovery
window; after that they and any registry entries are removed. Reparse points and
unclassified paths are never cleanup targets.

## Codex registration and Forms boundary

The repository's `.codex/config.toml` registers only this service for trusted
development checkouts. It uses global `python`, the manager folder's installed
launcher, and `--mcp`, with the exact three-tool allowlist. It does not modify
the user global configuration or another project's configuration. Registration
alone does not prove the current Codex task has loaded the connection. Verify
callable MCP servers in that task separately; this setup does not restart the
desktop app.

Keep the restricted Forms agent in its separate restricted configuration,
without this service or shell/development capabilities. MCP stdio inherits
the launching host's authority and has no independent agent-role identity.
Do not launch Forms inside a development checkout that grants deployment.
A shared/global registration requires a verified Forms exclusion first.
The registry and reviewed package code are trusted development inputs;
readiness execution is not a sandbox for untrusted wheels.

## Validation

`tests/mcp_server_manager` covers the shared engine, CLI, actual SDK dispatch,
source selection, installation and packaging boundaries, checkout-independent
commands, failures, locks, path rejection, and self-update state. The
repository test runner selects it through `tests/test-impact.json`.
Development dependencies are declared in `scripts/pyproject.toml` and
resolved in `scripts/uv.lock`.

Unit tests use temporary wheel inputs and simulated deployment commands; they
do not install test versions of the manager. Real self-update and reconnection
are verified only during an explicitly requested manager update. Repository
validation does not change the installed manager or switch versions for tests.

Packaging uses [uv](https://docs.astral.sh/uv/pip/compile/) and the
[official Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk).
Codex's [MCP documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)
defines project configuration and MCP tool allowlists.
