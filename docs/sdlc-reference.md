# Editing an SDLC file

Use `.ceratops/sdlc/sdlc.yml` to describe the commands this checkout supports.
Start with a repository check. Add a deliverable only when there is something
to build, deploy or publish. The examples below are complete version 6 files.
The commands illustrate the argument format and assume the named programs
and project files exist.

## A repository with checks only

```yaml
version: 6
kind: ceratops-sdlc
repository:
  tools:
    python:
      executable: python
      version-from: {file: pyproject.toml, key: project.requires-python}
      version: {read: [python, --version]}
  actions:
    pre-build-checks:
      check-groups:
        policy:
          requires: {tools: [python]}
          steps:
            - run: [python, scripts/check_policy.py, --strict]
```

Here `repository.actions.pre-build-checks.check-groups.policy` names a single
operation. Selecting the phase runs its groups. A failed command stops the
operation. Reading the file alone runs none of the declared commands.

| Key at the top level | Value and effect |
| --- | --- |
| `version` | Required integer `6`. Selects the SDLC syntax. This number is independent of the product version and the result formats. |
| `kind` | Required literal `ceratops-sdlc`. Identifies the document. |
| `repository` | Required mapping. Declare `tools` and `actions` here. Optionally add `release-bundles`. |
| `deliverables` | Optional nonempty mapping of product groups. Omit for a repository with checks only. No build, deploy or publish operation is inferred. |

Keys are case sensitive. Use each key once. An unknown key is an error except
inside a free-form mapping such as handoff inputs. Use lower-case names
starting with a letter, then letters, digits and single separating hyphens.
MCP server names may also use underscores as separators. Use forward slashes
and checkout-relative paths without a drive, leading slash or `..` component.
Quote values such as `"true"` if the command needs a string.

## Tools and repository actions

`repository.tools` maps names to tool definitions. Use `{}` for no tools.
An action requests a tool by name. Its command still needs the executable
and arguments. A declaration does not install software or select a shell.

| Key under `repository.tools.<name>` | Value and effect |
| --- | --- |
| `executable` | Required nonempty program name or path identifying the command. |
| `version-from` | Optional required-version source. Omission means no version constraint declared here. |
| `version-from.file` | Required path to the project's version file, such as `.nvmrc`. Its contents supply the requirement. |
| `version-from.key` | Dotted field name with no spaces or empty components. Required for JSON, TOML, YAML, XML and INI manifests. Omit for a file containing just the value. |
| `version` | Optional mapping for observing the installed version. Omitting it leaves no custom probe. |
| `version.read` | Required nonempty argument list when `version` is present. The read-only command prints a version. It does not set the required version. |
| `includes` | Optional unique list of tool names supplied with this tool. No bundled tools are declared by default. |
| `platforms` | Optional nonempty unique list drawn from `windows`, `linux`, `macos`. Describes availability. Omission gives no platform restriction. It does not conditionally skip command steps. |

| Key under `repository.actions` | When to use it |
| --- | --- |
| `bootstrap` | Optional setup action. Omit if no setup command is needed. Use a portable launcher that resolves npm or pnpm before invoking it. |
| `test-selection` | Optional command action for selecting tests between revisions. Declare exactly `parameters: [base, head]` and use only run steps. Without it there is no repository selection command. |
| `pre-build-checks` | Required check phase. Runs repository checks before a build. This is also the entry point for a checks-only repository. |
| `post-build-checks` | Optional check phase after building. Omit if there are no such checks. |

## Actions, steps and groups

A check phase has one required key, `check-groups`, a nonempty mapping from
names to groups. Put the following fields on each group or directly on a
non-phase action. Do not put commands directly on a check phase.

| Key | Value, default and use |
| --- | --- |
| `requires` | Required mapping even for a handoff or a no-op. |
| `requires.tools` | Required unique list of names in `repository.tools`. Use `[]` when none are needed. |
| `steps` | A nonempty ordered list of step mappings. Required unless `no-op` is present. A run step and a handoff are separate entries. |
| `no-op` | Nonblank explanation instead of `steps`. Returns an advisory without starting a process. Use only where that operation can be manual. |
| `parameters` | Unique list of names starting with a lower-case letter, followed by lower-case letters, digits or underscores. Omission means no caller values. Required for test selection and deploy commands. See the deployment rules below. |
| `validation-tools` | Optional nonempty unique list of identifiers describing checks this action provides for repository coverage. It starts no extra programs. |
| `result-schema` | Optional format for structured output from the last run step. Without it, a plain command succeeds on exit code zero. See the formats below. |
| `uses-artifacts` | Optional unique list of deliverable references on a check group or build. Makes those files available to the command. Omission requests no extra files. A product's post-build check gets its own files automatically. |
| `result-reusal` | Optional on a check group with exactly one run step. Enables reuse of a saved pass. Without it the operation has no reusable command result. |

| Key under one step | Value and effect |
| --- | --- |
| `run` | Required for a command. A nonempty list of nonempty strings. The first starts the program. Each following string is one argument, even if it contains spaces. Use a shell explicitly for a pipe. |
| `cwd` | Optional working directory for a run step, relative to the checkout. Defaults to the checkout root. |
| `handoff` | Alternative to `run` and `cwd`. May occur once, as the last step. Asks another lifecycle to perform the operation. CI records the request as deferred. |
| `handoff.lifecycle`, `handoff.action` | Both required identifiers. Select the receiving lifecycle and its own action. An MCP deployment can request the MCP lifecycle's `install` action. |
| `handoff.inputs` | Required mapping of values for that lifecycle. Identify the declared `skill` or `mcp-server` by name. If supplied, `prerequisite-packages` must match the declared package prerequisites. |

For actions other than deploy, use a whole argument such as `"{base}"` for
a declared parameter. The runner can also supply `"{temporary_root}"` for
scratch space, `"{check_group}"` for a group name, `"{artifacts}"` for a JSON
file map and `"{build_receipt}"` for the final build command's receipt path.
Do not list those runtime paths as caller parameters.

## Reusing a check

```yaml
version: 6
kind: ceratops-sdlc
repository:
  tools:
    python: {executable: python}
    git: {executable: git}
  actions:
    pre-build-checks:
      check-groups:
        sources:
          requires: {tools: [python]}
          result-reusal:
            tracked-files: ["src/**/*.py", "src/*.py"]
            tracked-setup-files:
              - scripts/check.py
              - required: scripts/uv.lock
            tracked-env-variables: [CI]
            tracked-tools: [python]
          steps:
            - run: [python, scripts/check.py]
        scripts:
          requires: {tools: [git]}
          result-reusal:
            tracked-files:
              run: [git, ls-files, -z, --, "*.sh", ":(exclude)lib-src/**"]
            tracked-setup-files: [.shellcheckrc]
          steps:
            - run:
                - bash
                - -o
                - pipefail
                - -c
                - git ls-files -z -- '*.sh' ':(exclude)lib-src/**' | xargs -0 -r shellcheck --
```

| Key under `result-reusal` | Value and effect |
| --- | --- |
| `tracked-files` | Required. Use either a nonempty unique list of relative paths and patterns or an object with the single required key `run`. These files are the subject of the check. |
| `tracked-files.run` | Nonempty argument list executed from the checkout root. Write relative filenames separated and terminated by NUL bytes to standard output. Use standard error for diagnostics. The names are literal, including spaces and wildcard characters. |
| `tracked-setup-files` | Required nonempty unique list of patterns, paths and required file entries identifying the check's implementation, configuration and dependencies. |
| `tracked-setup-files[].required` | One literal path. This is the only key in a required file entry. A missing file blocks the check. An ordinary literal path instead records absence so later creation changes the inputs. |
| `tracked-env-variables` | Optional unique list of environment variable names. The runner compares fingerprints of their values. Defaults to no additional variables. |
| `tracked-tools` | Optional unique list of tool names whose observed versions affect reuse. Defaults to no extra tool observations. |
| `command-reports-results` | Optional boolean, default `false`. Ceratops records the command exit. Set `true` only for a runner that accepts Ceratops result arguments and writes its own structured check report. |

Patterns match tracked and new non-ignored files. A leading `**/` also
matches the root. A selector decides its own scope. The example uses Git's
index and excludes imported scripts. The selector does not feed the check
command. Repeat the selection there to check the same files.

Ceratops compares names and file contents before reusing a pass. A selector
error blocks the check. If the inputs change while it runs, the result
cannot become a pass for those inputs. An accepted build retains the evidence
from its original run.

## Products and their actions

Under `deliverables`, add any of the following mappings. Each mapping must
have at least one named entry. Omit groups the repository does not own.

| Group | Required actions per entry | Other allowed actions |
| --- | --- | --- |
| `packages` | `build` | `pre-build-checks`, `post-build-checks`, `deploy`, `publish`, `verify-publish` |
| `apps`, `mcp-servers` | `pre-build-checks`, `deploy` | `build`, `post-build-checks`, `publish`, `verify-publish` |
| `skills`, `hooks` | `pre-build-checks`, `deploy` | `build`, `post-build-checks` |

A reference has the form `deliverables.packages.editor`. Use the group and
name exactly as declared. For each product supply the following fields.

| Key under `deliverables.<group>.<name>` | Value and effect |
| --- | --- |
| `root-dir` | Required existing source directory. Use `.` for the checkout. The builder considers its files when deciding whether the product changed. |
| `additional-source-files` | Optional unique list of checkout-relative paths or patterns. Adds source inputs outside the root. Defaults to none. |
| `manifest` | Required path for apps and MCP servers only. Identifies the product manifest. It is not a command. |
| `project` | Project metadata path. Required for a Python wheel, otherwise optional. No project file is identified when omitted. |
| `build-after` | Required unique list of references to executable builds. Use `[]` for no prerequisites. Orders prerequisite builds. Use `uses-artifacts` where a command consumes their files. Cycles are errors. |
| `artifact` | Required for packages. Optional elsewhere. Describes the output to locate. Omit when there is no output declaration. |
| `version` | Required for a build returning `ceratops-builder-output`. Otherwise optional. Describes where Build reads and records the product version. |
| `actions` | Required mapping. Select operations from the group table. An omitted optional operation has no command. |

`build` makes a local output. `deploy` runs the local deployment.
`publish` sends an accepted output to the declared publication destination.
`verify-publish` checks that publication. Declaring one never adds another.
The check phases use the group syntax above. A skill must hand its source
check and deployment to `ceratops-skill-lifecycle`. An MCP server can run
a command or delegate to `ceratops-mcp-server-lifecycle`.

### Build outputs and settings

| Key | Value and effect |
| --- | --- |
| `artifact.type` | Required identifier for the output kind. `python-wheel` also requires `project` and `distribution`. |
| `artifact.distribution` | Required Python distribution identifier for a wheel. Otherwise optional with no implied name. |
| `artifact.output-directory` | Required checkout-relative directory containing the output. |
| `artifact.filename-pattern` | Required nonempty filename pattern, such as `editor-*.exe`. Do not include a directory, colon or path separator. |
| `actions.build.environment-variables` | Optional unique list of variable names affecting the output. Receipts keep fingerprints. Omission declares no additional variables. |
| `actions.build.checks` | Optional nonempty name-to-mapping list of checks the builder runs and reports internally. It schedules no extra commands. Omit if there are none. |
| `actions.build.checks.<name>.uses-artifacts` | Optional unique list of other products whose files that check needs. Use `{}` for a check with none. |
| `actions.build.result-commit-field` | Optional top-level JSON field name starting with a letter, then letters, digits or underscores. Use when the final command commits work. It must report success and identify the clean descendant now checked out. Without this setting the prepared revision must stay unchanged. |

If B lists A in `build-after`, Ceratops prepares A first. B keeps its accepted
version when its own inputs match. A changed artifact consumed by B's build or
an updated version pin in B's source can trigger a rebuild.

For a check that must run against a new A even when B is reused, declare
`uses-artifacts` on a pre-build or post-build check group. Checks inside
`actions.build.checks` run only with the builder. Reusing B preserves their
original results for the files they tested.

Choose `result-schema` only for a final command printing a complete structured
result. A zero exit with an invalid required report still fails.

| Action or group | Accepted `result-schema` |
| --- | --- |
| Pre-build or post-build group | `ceratops-repository-stage-result.v1` for a stage report |
| Build | `ceratops-builder-output` for builder outputs or `ceratops-build-result.v4` for a full build result |
| Deploy | `ceratops-deployment-result.v1` for a deployment report |

### Versions and releases

Choose exactly one form of `version` on a product or release bundle. All
fields in the chosen form are required. Version source files must exist
inside the checkout and be tracked by Git.

| Form | Fields and effect |
| --- | --- |
| Manifest | `file` is a JSON or TOML path. `field` is the dotted key Build reads and updates, such as `project.version`. |
| Commands | `read` prints one version. `write` sets it. Both are nonempty argument lists. Include a separate `"{version}"` argument in `write`. `files` lists the unique affected paths, at least one. |
| Receipt | `mode: receipt-only` keeps the version in the build record without writing a source version file. |

For an MCP server with Deploy and no Build, the installer uses
`project.version` in the server's `pyproject.toml`. When promotion selects
that server, it compares the server's sources with `integ` and checks which
local wheel the server pins. If the sources or wheel change, the version
decision includes the server. Supply a patch, minor or major bump with a
compatibility reason. Promote prepares the server version, wheel version
and exact dependency pin together before checks. The installer still rejects
different contents registered under the same server version.

`repository.release-bundles` is an optional nonempty mapping of bundle names.
Each requires `members`, a nonempty unique list of product references, and
`version`, one of the forms above. List products released together explicitly.
A prerequisite remains separate unless listed. Omit the mapping when no
products share release ownership.

## Deploying an accepted installer

```yaml
version: 6
kind: ceratops-sdlc
repository:
  tools:
    python: {executable: python}
  actions:
    pre-build-checks:
      check-groups:
        source:
          requires: {tools: [python]}
          steps:
            - run: [python, scripts/check.py]
deliverables:
  packages:
    editor:
      root-dir: src
      build-after: []
      artifact:
        type: installer
        output-directory: dist
        filename-pattern: "editor-*.exe"
      version: {mode: receipt-only}
      actions:
        build:
          requires: {tools: [python]}
          result-schema: ceratops-builder-output
          steps:
            - run: [python, scripts/build.py, --receipt, "{build_receipt}"]
        deploy:
          requires: {tools: []}
          parameters: [artifact_path, destination]
          steps:
            - run:
                - "{{parameters.artifact_path}}"
                - /VERYSILENT
                - "/DIR={{parameters.destination}}"
```

List every deploy command input once in `parameters`, including values
Ceratops supplies. Use `[]` for a command with no inputs. A pure handoff or
a no-op needs no parameter list. Ceratops expands tokens **inside** each
argument. A destination of `C:\My Apps\Editor` produces one argument
`/DIR=C:\My Apps\Editor`. No extra shell quoting is needed.

| Deploy parameter | Source |
| --- | --- |
| `artifact_path` | The accepted installer or single selected artifact. An ambiguous selection stops deployment. |
| `artifacts` | JSON mapping from product references to arrays of accepted file paths. |
| `artifact_receipt` | Path to the selected artifact receipt. |
| `installer_dependencies` | JSON array of installer dependency paths recorded for the selected build. |
| `version`, `tag`, `target` | Identify the selected build. Supply an exact version or tag for an independent artifact deployment. Specify the target if needed to distinguish builds. |
| `temporary_root` | Scratch directory supplied by Ceratops for this checkout. |
| Other names | Caller values such as `destination`, `device` or `adb_executable`. There is no implicit destination or device. |

For a combined build and deployment, the accepted build supplies its identity.
An independent deployment reads the requested build's receipt. If the product
delegates building to a prerequisite, identify a single artifact producer.
Missing parameters, a mismatched receipt or changed artifact bytes stop the
deployment before the command starts.
