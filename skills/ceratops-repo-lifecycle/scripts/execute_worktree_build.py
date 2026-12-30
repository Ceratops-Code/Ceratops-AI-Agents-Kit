"""Run source preparation, declared checks/builds and accepted receipt completion.

The common Build operation owns version/source identities and assembles receipts
from the actual command outputs. Independent task worktrees remain unlocked;
primary/release calls use the shared release lock. Completed records and scoped
retention make repeated calls finish only missing effects.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import replace
from graphlib import CycleError, TopologicalSorter
from typing import Any

import complete_artifact_builds
import retain_artifact_versions
import sdlc_results
import store_artifacts
import tomlkit
from github_pr_workflow.command import release_lock_module
from read_check_environment import _substitute_command_parameters, read_command_version


def _git(root: pathlib.Path, *arguments: str, input: str | None = None, raw_output: bool = False):
    return release_lock_module().run_protected_command(
        ['git', '--literal-pathspecs', '-C', str(root), *arguments],
        cwd=root, capture_output=True, encoding=None if raw_output else 'utf-8', check=False, input=input,
    )


def _require_command(result: Any, *, root: pathlib.Path) -> None:
    if result.returncode:
        error = store_artifacts.OperationError('Build preparation command failed.')
        error.__dict__['payload'] = {'command_failure': release_lock_module().command_failure_details(result, target=root)}
        raise error


def read_declared_version(root: pathlib.Path, declaration: Mapping[str, Any], *, reference: str) -> str | None:
    """Read a member or bundle's declared source without changing any files.

    Repository commands print one complete version. Receipt-only declarations
    read this checkout's completed Git records, never another checkout's store.
    """
    source = declaration['version']
    if source.get('mode') == 'receipt-only':
        from packaging.version import Version

        key = (sdlc_results.artifact_storage_key(bundle=reference.removeprefix('repository.release-bundles.'))
               if reference.startswith('repository.release-bundles.')
               else sdlc_results.artifact_storage_key(deliverable=reference))
        records = sdlc_results.select_build_check_summaries(root, unit=key)
        return max((item['receipt']['identity']['version'] for item in records), key=Version, default=None)
    if 'file' in source:
        path = (root / source['file']).resolve()
        if not path.is_relative_to(root.resolve()):
            raise store_artifacts.OperationError(f'{reference}: version file escapes the checkout.')
        raw = path.read_bytes()
        value = json.loads(raw) if path.suffix == '.json' else tomlkit.parse(raw.decode('utf-8'))
        for part in source['field'].split('.'):
            if not isinstance(value, Mapping) or part not in value:
                raise store_artifacts.OperationError(f"{reference}: missing version field {source['field']}.")
            value = value[part]
    else:
        observation = read_command_version(root, source['read'], run=release_lock_module().run_protected_command)
        if observation['version'] is not None:
            return observation['version']
        message = observation['error']
        detail = {key: observation[key] for key in ('command', 'target', 'stdout', 'stderr')}
        detail['returncode'] = observation['exit_code']
        error = store_artifacts.OperationError(f'{reference}: {message}')
        error.__dict__['payload'] = {'command_failure': {**detail, 'error': message}}
        raise error
    # Native metadata may use an integer, four components or a vendor suffix.
    # Reading/writing the declaration must not impose the artifact allocator's
    # release numbering on repositories whose builders own another format.
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise store_artifacts.OperationError(f'{reference}: version source must return one version without whitespace.')
    return value


def write_declared_version(root: pathlib.Path, declaration: Mapping[str, Any], version: str, *, reference: str) -> list[str]:
    """Write the chosen version through its declared owner and return owned paths.

    Native file replacement leaves the previous complete file readable on
    interruption. This writer owns its one adjacent .in_process file, removes
    any unfinished replacement on its next write, and removes it after success.
    Repository write commands must set the desired version on repeated calls,
    including every declared companion file after a partially completed call.
    Receipt-only versions are written by the existing receipt/tag completer.
    """
    if not isinstance(version, str) or not version or any(char.isspace() for char in version):
        raise store_artifacts.OperationError(f'{reference}: expected one version without whitespace, got {version!r}.')
    source = declaration['version']
    if source.get('mode') == 'receipt-only':
        return []
    if 'file' in source:
        path = (root / source['file']).resolve()
        if not path.is_relative_to(root.resolve()):
            raise store_artifacts.OperationError(f'{reference}: version file escapes the checkout.')
        raw = path.read_bytes()
        document = json.loads(raw) if path.suffix == '.json' else tomlkit.parse(raw.decode('utf-8'))
        section = document
        parts = source['field'].split('.')
        for part in parts[:-1]:
            if not isinstance(section, MutableMapping) or part not in section:
                raise store_artifacts.OperationError(f"{reference}: missing version field {source['field']}.")
            section = section[part]
        if not isinstance(section, MutableMapping) or parts[-1] not in section:
            raise store_artifacts.OperationError(f"{reference}: missing version field {source['field']}.")
        replacement: str | int = version
        if isinstance(section[parts[-1]], int) and not isinstance(section[parts[-1]], bool):
            if not version.isdecimal():
                raise store_artifacts.OperationError(f'{reference}: the declared native field requires an integer version.')
            replacement = int(version)
        temporary = path.with_name('.' + path.name + '.in_process')
        temporary.unlink(missing_ok=True)
        if section[parts[-1]] != replacement:
            section[parts[-1]] = replacement
            text = json.dumps(document, indent=2, ensure_ascii=False) + '\n' if path.suffix == '.json' else tomlkit.dumps(document)
            if b'\r\n' in raw:
                text = text.replace('\r\n', '\n').replace('\n', '\r\n')
            try:
                with temporary.open('xb') as stream:
                    stream.write(text.encode('utf-8'))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        paths = [source['file']]
    else:
        argv = _substitute_command_parameters(source['write'], {
            'version': version, 'python': sys.executable, 'repo_root': str(root),
        }, error_type=store_artifacts.OperationError)
        result = release_lock_module().run_protected_command(argv, cwd=root, capture_output=True, text=True, check=False)
        _require_command(result, root=root)
        paths = list(source['files'])
    observed = read_declared_version(root, declaration, reference=reference)
    if observed != version:
        raise store_artifacts.OperationError(f'{reference}: version writer returned {observed!r}; expected {version!r}.')
    return paths


def _commit_source(root: pathlib.Path, paths: Sequence[str], *,
                   allocations: Mapping[str, store_artifacts.ArtifactVersionAllocation], source_commit: str) -> str:
    """Commit only the caller's paths; unrelated staged/unstaged files stay intact."""
    if paths:
        # Read Git's changed paths once per index/worktree view. Source names
        # stay in memory; Git receives the changed names through standard input.
        owned = set(paths)
        changed_paths = set()
        for flags in ((), ('--cached',)):
            changed = _git(root, 'diff', *flags, '--name-only', '--no-renames', '-z', 'HEAD', '--')
            _require_command(changed, root=root)
            changed_paths.update(changed.stdout.split('\0'))
        untracked = _git(root, 'ls-files', '--others', '--exclude-standard', '-z')
        _require_command(untracked, root=root)
        changed_paths.update(untracked.stdout.split('\0'))
        changed_paths.intersection_update(owned)
        indexed = _git(root, 'ls-files', '-z')
        _require_command(indexed, root=root)
        # A staged deletion has no index entry left for `git add`; retain it
        # in the commit pathspec without trying to stage the missing file again.
        indexed_paths = set(indexed.stdout.split('\0'))
        stage_paths = sorted(path for path in changed_paths if (root / path).exists() or path in indexed_paths)
        if stage_paths:
            _require_command(_git(root, 'add', '--pathspec-from-file=-', '--pathspec-file-nul',
                                  input=''.join(path + '\0' for path in stage_paths)), root=root)
        changed = _git(root, 'diff', '--cached', '--name-only', '--no-renames', '-z', '--')
        _require_command(changed, root=root)
        commit_paths = sorted(owned.intersection(changed.stdout.split('\0')))
        if commit_paths:
            from git_branch_operations import SHIP_TASK_BRANCH

            owner = next(iter(allocations), '')
            allocation = allocations.get(owner)
            if allocation is not None and allocation.branch == SHIP_TASK_BRANCH:
                # Before Git exposes the native version change, bind the exact
                # staged tree to its parent in the worktree's pending build.
                # The builder replaces this with its actual source commit and
                # output. Receipt completion retires the same entry.
                from retain_check_results import CurrentCheckResults

                tree = _git(root, 'write-tree')
                _require_command(tree, root=root)
                operation = owner + '.actions.build'
                CurrentCheckResults(root).put('pending-build', operation, {'target': allocation.required_targets[0]}, {
                    'operation': operation, 'version': allocation.version, 'source_parent': source_commit,
                    'source_tree': tree.stdout.strip(), 'source_attempt': allocation.attempt_id,
                })
            message = 'Prepare MCP deployment versions'
            if allocation is not None:
                message = (f'Prepare {allocation.release_bundle} {allocation.version}\n\n'
                           f'Ceratops-Source-Build: {allocation.release_bundle}/{allocation.version} {allocation.attempt_id}')
            _require_command(_git(root, 'commit', '--only', '--no-gpg-sign', '-m', message,
                                  '--pathspec-from-file=-', '--pathspec-file-nul',
                                  input=''.join(path + '\0' for path in commit_paths)), root=root)
    head = _git(root, 'rev-parse', 'HEAD')
    _require_command(head, root=root)
    return head.stdout.strip()


def prepare_package_versions(root, contract, declarations, versions, *, targets, artifact_inputs, qualification_level,
                             build_references, explicit_versions, source_commit, deployment_versions=None,
                             contract_path=None):
    """Prepare all selected versions and consumed inputs before any check.

    Return the allocations and the source commit they belong to.
    The caller supplies the selected builders in producer-first order. Changes
    to shared files can reach a builder anywhere in that order. Each new owner
    feeds its own consumers and receives just one allocation across all targets.
    Native manifests identify local consumers; packaging parses requirements and
    uv owns dependency resolution. Only exact pins bound to the selected local
    project move with it. Independent older consumers and compatible ranges keep
    their declarations. All owned source changes enter one Git commit after locks
    resolve. Exceptions restore pre-call metadata unless that commit completed;
    a fresh call derives missing work from source, locks and artifact identities.
    Each metadata writer owns one adjacent .in_process file and removes it on
    completion; no execution checkpoint or private dependency solver is created.
    """
    import fnmatch

    import repository_operation as operations
    from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
        deliverable_source_files,
    )
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    deployment_versions = deployment_versions or {}
    if not build_references and not deployment_versions:
        return {}, source_commit
    common = _git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    _require_command(common, root=root)
    repository = pathlib.Path(common.stdout.strip()).parent.name
    products = {f'deliverables.{kind}.{name}': product
                for kind, members in contract.get('deliverables', {}).items() for name, product in members.items()}
    projects = {}
    manifests = set()
    for reference, product in products.items():
        candidate = root / product.get('project', str(pathlib.PurePosixPath(product['root-dir']) / 'pyproject.toml'))
        if candidate.is_dir():
            candidate /= 'pyproject.toml'
        if candidate.name == 'pyproject.toml' and candidate.is_file():
            projects[reference] = candidate.resolve()
            manifests.add(candidate.resolve())
    for tool in contract.get('repository', {}).get('tools', {}).values():
        source = tool.get('version-from', {})
        if isinstance(source, Mapping) and str(source.get('file', '')).endswith('pyproject.toml'):
            manifests.add((root / source['file']).resolve())
    # A shared runtime can be declared by a package's dependency-project, or
    # by a command's native uv --project argument. Both are metadata ownership.
    for action in operations.operation_entries(contract).values():
        for step in action.get('steps', []):
            argv = step.get('run', [])
            if argv and pathlib.PurePath(argv[0]).stem == 'uv' and '--project' in argv:
                index = argv.index('--project') + 1
                if index < len(argv) and '{' not in argv[index]:
                    path = (root / argv[index] / 'pyproject.toml').resolve()
                    if path.is_file():
                        manifests.add(path)
    documents = {}
    pending = list(manifests)
    while pending:
        path = pending.pop()
        if path in documents:
            continue
        if not path.is_relative_to(root) or not path.is_file():
            raise store_artifacts.OperationError(f'Package preparation needs a project manifest inside the checkout: {path}')
        document = tomlkit.parse(path.read_text(encoding='utf-8'))
        documents[path] = document
        workspace = document.get('tool', {}).get('uv', {}).get('workspace', {})
        for pattern in workspace.get('members', []):
            for member in path.parent.glob(pattern):
                relative = pathlib.PurePath(os.path.relpath(member, path.parent)).as_posix()
                if not any(fnmatch.fnmatchcase(relative, excluded) for excluded in workspace.get('exclude', [])):
                    pending.append((member / 'pyproject.toml').resolve())
        shared = document.get('tool', {}).get('ceratops', {}).get('dependency-project')
        if shared:
            pending.append((path.parent / shared / 'pyproject.toml').resolve())
    # uv workspaces share their root lock, including when the root sits beside
    # its members and is named through dependency-project.
    lock_owners = {}
    for path, document in documents.items():
        shared = document.get('tool', {}).get('ceratops', {}).get('dependency-project')
        owner = (path.parent / shared).resolve() if shared else path.parent
        for workspace, settings in documents.items():
            members = settings.get('tool', {}).get('uv', {}).get('workspace', {})
            relative = pathlib.PurePath(os.path.relpath(path.parent, workspace.parent)).as_posix()
            if (any(fnmatch.fnmatchcase(relative, pattern) for pattern in members.get('members', []))
                    and not any(fnmatch.fnmatchcase(relative, pattern) for pattern in members.get('exclude', []))):
                owner = workspace.parent
                break
        lock_owners[path] = owner
    paths_by_reference = {}
    for reference in versions:
        product = declarations[reference]
        source = product['version']
        paths = ([source['file']] if 'file' in source else list(source.get('files', [])))
        bundle = reference.removeprefix('repository.release-bundles.') if reference.startswith('repository.') else None
        if bundle is None:
            paths = deliverable_source_files(root, product, include_deleted=True)
        # The receipt reads its source declaration from this committed file.
        # Include current tool/command edits in the same source commit as code.
        paths.append((root / (contract_path or operations.DEFAULT_CONTRACT)).relative_to(root).as_posix())
        paths_by_reference[reference] = tuple(sorted(set(paths)))
    packages = {}
    for reference in versions:
        path = projects.get(reference)
        if path is None:
            continue
        project = documents[path].get('project', {})
        if not project.get('name') or not project.get('version'):
            continue
        previous = {str(project['version'])}
        committed = _git(root, 'show', source_commit + ':' + path.relative_to(root).as_posix())
        if committed.returncode == 0:
            previous.add(str(tomlkit.parse(committed.stdout).get('project', {}).get('version', '')))
        packages[canonicalize_name(project['name'])] = (reference, path, previous)
    linked_requirements = []
    for path, document in documents.items():
        uv = document.get('tool', {}).get('uv', {})
        source_map = {canonicalize_name(name): value for name, value in uv.get('sources', {}).items()}
        owners = [ref for ref, manifest in projects.items() if manifest == path]
        required = {ref for owner in owners for ref in products[owner].get('build-after', [])}
        required.update(ref for owner in owners for ref in products[owner].get('actions', {}).get('build', {}).get('uses-artifacts', []))
        groups: list[tuple[tuple[str, ...], Any]] = [
            (('project', 'dependencies'), document.get('project', {}).get('dependencies', []))]
        groups.extend((('project', 'optional-dependencies', name), group)
                      for name, group in document.get('project', {}).get('optional-dependencies', {}).items())
        groups.extend((('dependency-groups', name), group) for name, group in document.get('dependency-groups', {}).items())
        groups.extend((('tool', 'uv', name), uv.get(name, []))
                      for name in ('dev-dependencies', 'constraint-dependencies', 'override-dependencies'))
        for location, group in groups:
            for index, text in enumerate(group):
                if not isinstance(text, str):
                    continue  # Native dependency-group inclusion is owned by uv.
                requirement = Requirement(text)
                package = packages.get(canonicalize_name(requirement.name))
                if package is None:
                    continue
                reference, package_path, previous = package
                sources = source_map.get(canonicalize_name(requirement.name), [])
                if isinstance(sources, Mapping):
                    sources = [sources]
                linked = (reference in required or location[-1] in {'constraint-dependencies', 'override-dependencies'}
                          and lock_owners[path] == lock_owners[package_path]) or any(isinstance(source, Mapping) and (
                    source.get('workspace') is True and lock_owners[path] == lock_owners[package_path]
                    or isinstance(source.get('path'), str) and (path.parent / source['path']).resolve() == package_path.parent)
                    for source in sources)
                if not linked:
                    continue
                linked_requirements.append((path, location, index, text, requirement, reference, previous))
    required = set(build_references)
    # Deploy-only servers own a native version but have no builder, target,
    # artifact allocation or receipt. Their pins may use an already built wheel.
    server_paths = {projects[ref] for ref in deployment_versions}
    allocations: dict[str, store_artifacts.ArtifactVersionAllocation] = {}
    while True:
        missing_choices = {ref for ref in required - build_references - explicit_versions
                           if Version(versions[ref]).pre is None}
        if missing_choices:
            error = store_artifacts.OperationError('Linked metadata also changes packages that need a version decision.')
            error.__dict__['payload'] = {'status': 'version_decision_required', 'source_commit': source_commit,
                'version_decisions': [{'reference': ref, 'current_version': versions[ref],
                                      'reason': 'A declared source file or consumed artifact will change.'} for ref in sorted(missing_choices)],
                'completed_operations': [], 'answer_schema': {'version_source_commit': source_commit,
                    'version_choices': {ref: {'version': '<recommended complete version>'} for ref in sorted(missing_choices)}}}
            raise error
        for reference in sorted(required - allocations.keys()):
            bundle = reference.removeprefix('repository.release-bundles.') if reference.startswith('repository.') else None
            allocations[reference] = store_artifacts.allocate_artifact_version(root, repository=repository,
                release_bundle=sdlc_results.artifact_storage_key(bundle=bundle) if bundle else sdlc_results.artifact_storage_key(deliverable=reference),
                version=versions[reference], required_targets=targets[reference], declared_input_paths=paths_by_reference[reference],
                qualification_level=qualification_level)
        edits: dict[pathlib.Path, list[tuple[tuple[str, ...], int, str]]] = {}
        conflicts = []
        lock_roots = {lock_owners[projects[reference]] for reference in allocations if reference in projects}
        lock_roots.update(lock_owners[path] for path in server_paths)
        for path, location, index, text, requirement, reference, previous in linked_requirements:
            server_pin = path in server_paths and location == ('project', 'dependencies')
            if reference in allocations or server_pin:
                version = allocations[reference].version if reference in allocations else versions[reference]
                lock_roots.add(lock_owners[path])
                specifications = list(requirement.specifier)
                if (len(specifications) == 1 and specifications[0].operator == '=='
                        and (specifications[0].version in previous or server_pin)
                        and location[-1] not in {'constraint-dependencies', 'override-dependencies'}):
                    if specifications[0].version != version:
                        before, separator, marker = text.partition(';')
                        changed = re.sub(r'==\s*' + re.escape(specifications[0].version) + r'(?![\w.+-])',
                                         '==' + version, before, count=1) + separator + marker
                        edits.setdefault(path, []).append((location, index, changed))
                elif not requirement.url and not requirement.specifier.contains(Version(version), prereleases=True):
                    conflicts.append({'reference': reference, 'file': path.relative_to(root).as_posix(),
                        'requirement': text, 'requested_version': version})
        # A compatible range with no lock edit leaves the manifest alone.
        changed_metadata = {root / name for reference in allocations for name in (
            [declarations[reference]['version']['file']] if 'file' in declarations[reference]['version']
            else declarations[reference]['version'].get('files', []))}
        changed_metadata.update(edits)
        changed_metadata.update(server_paths)
        locks = {directory / 'uv.lock' for directory in lock_roots if (directory / 'uv.lock').is_file()}
        changed_metadata.update(locks)
        changed_names = {path.relative_to(root).as_posix() for path in changed_metadata}
        required.update(ref for ref, names in paths_by_reference.items() if not changed_names.isdisjoint(names))
        # Follow the new identities through the whole selected build graph.
        # Scheduling prerequisites and files used only by checks stay out.
        for consumer, suppliers in artifact_inputs.items():
            if not required.isdisjoint(suppliers):
                required.add(consumer)
        if required == allocations.keys():
            break
    if conflicts:
        error = store_artifacts.OperationError('Linked package requirements conflict with the requested versions.')
        error.__dict__['payload'] = {'status': 'version_decision_required', 'source_commit': source_commit,
            'version_decisions': conflicts, 'completed_operations': [],
            'answer_schema': {'version_source_commit': source_commit,
                'version_choices': {row['reference']: {'version': '<compatible complete version>'} for row in conflicts}}}
        raise error
    metadata = changed_metadata
    original = {path: path.read_bytes() for path in metadata}
    committed = False
    try:
        for reference, allocation in allocations.items():
            write_declared_version(root, declarations[reference], allocation.version, reference=reference)
        for reference, version in deployment_versions.items():
            write_declared_version(root, declarations[reference], version, reference=reference)
        for path, changes in edits.items():
            raw = path.read_bytes()
            document = tomlkit.parse(raw.decode('utf-8'))
            for location, index, value in changes:
                section: Any = document
                for part in location:
                    section = section[part]
                section[index] = value
            content = tomlkit.dumps(document)
            if b'\r\n' in raw:
                content = content.replace('\r\n', '\n').replace('\n', '\r\n')
            temporary = path.with_name('.' + path.name + '.in_process')
            temporary.unlink(missing_ok=True)
            if content.encode('utf-8') != raw:
                with temporary.open('xb') as stream:
                    stream.write(content.encode('utf-8'))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
        for lock in sorted(locks):
            argv = ['uv', 'lock', '--project', str(lock.parent)]
            _require_command(release_lock_module().run_protected_command(argv, cwd=root,
                capture_output=True, text=True, check=False), root=root)
        owned = {name for paths in paths_by_reference.values() for name in paths}
        owned.update(path.relative_to(root).as_posix() for path in metadata)
        commit = _commit_source(root, sorted(owned), allocations=allocations, source_commit=source_commit)
        committed = True
        for reference, allocation in list(allocations.items()):
            if not isinstance(allocation, store_artifacts.ArtifactVersionTransaction):
                allocations[reference] = store_artifacts.bind_artifact_inputs(allocation, pre_test_commit=commit)
        return allocations, commit
    finally:
        current = _git(root, 'rev-parse', 'HEAD')
        # An interruption just after Git commits must retain that consistent
        # source. Before commit, restore only metadata owned by this call.
        restore = not committed and current.returncode == 0 and current.stdout.strip() == source_commit
        for path, raw in original.items():
            temporary = path.with_name('.' + path.name + '.in_process')
            temporary.unlink(missing_ok=True)
            if restore and (not path.exists() or path.read_bytes() != raw):
                with temporary.open('xb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)


def _summaries(value: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Collect the normal executor's actual outcomes, including reused results."""
    found = []
    if isinstance(value.get('check_summary'), Mapping):
        summary = value['check_summary']
        if (value.get('operation', '').endswith('.actions.build')
                and not value.get('build_tag') and not value.get('prepared_receipt')):
            # Builder-local names may repeat in other packages. Preserve each
            # returned result identity and qualify its check by the owning action.
            summary = {**summary, 'checks': [
                {**check, 'id': value['operation'] + '.checks.' + check['id']}
                for check in summary['checks']]}
        found.append(summary)
    for item in value.get('results', []):
        found.extend(_summaries(item))
    return found


def _finish(transaction, prepared=None, *, report_directory=None, completed=None) -> dict[str, Any]:
    """A completed tag is sufficient to finish missed retention on a fresh call."""
    import repository_operation as operations

    completed = completed or complete_artifact_builds.complete_versioned_artifacts(transaction, prepared)
    result = {
        'status': 'completed', 'version': transaction.version,
        'pre_test_commit': transaction.pre_test_commit,
        'final_commit': completed.final_commit, 'tag': completed.tag,
        'build_receipts': [str(path) for path in completed.build_receipts],
        'artifact_receipts': [str(path) for path in completed.artifact_receipts],
    }
    maintenance: list[str] = []
    for target in transaction.required_targets:
        try:
            selected = sdlc_results.read_artifact_receipt_chain(
                transaction.repo_root, tag=completed.tag, expected={
                    **sdlc_results.artifact_identity(transaction.repository, transaction.release_bundle, transaction.version, target),
                },
            )
            retained = store_artifacts.retain_completed_artifacts(
                transaction.repo_root, unit=transaction.release_bundle, target=target,
                pool='beta-stable' if transaction.branch == 'integ' else 'worktree',
                approved=retain_artifact_versions.RetentionVersion(selected),
            )
            maintenance.extend(f'{path}: {cause}' for path, cause in retained.deferred.items())
        except (OSError, ValueError, store_artifacts.OperationError, sdlc_results.StepResultError) as exc:
            maintenance.append(f'{target}: {exc}')
    if maintenance:
        result['maintenance_errors'] = maintenance
    operations.remove_resolved_failures(
        result, report_directory=report_directory, repo_root=transaction.repo_root,
        action='build', resolved_failures=(f'worktree-build:{transaction.release_bundle}',),
    )
    return result


def execute_build(
    repo_root: pathlib.Path, requests: Sequence[Any], contract_path: pathlib.Path | None = None, *,
    context="skill", artifacts=None, qualification_level="alpha", expected_commit=None,
    validation_operations=None, report_directory=None, diagnostic_owner=None,
    successful_results=(), confirm_stopped=False, prepare_only=False, include_checks=True,
    wait_seconds=60, test_context=None, delivery_baseline=None, run_delivery=True,
    bundles: Sequence[str] = (), version_choices: Mapping[str, Mapping[str, str]] | None = None,
    version_source_commit: str | None = None,
    compare_builds_from: str | None = None, prepare_environment: bool = False,
    promotion_parameters: Mapping[str, str] | None = None,
    deferred_installs: Sequence[str] = (),
    check_answers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one fresh build/delivery request against source read under its lock.

    Callers pass action requests, never an unlocked prepared snapshot. Promotion
    supplies its accepted commit and check results; nested entry uses its existing
    native ownership. A failure retains completed work and returns diagnostics.
    """
    import repository_operation as operations
    import reuse_operation_checks
    from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
        deliverable_source_files,
    )
    from github_pr_workflow.command import CommandError, report_failure
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    from run_build_operations import (
        build_dependencies,
        build_operation_context,
        execute_sdlc_operations,
        prepare_build_operations,
        recorded_build,
    )

    root = pathlib.Path(repo_root).resolve()
    requested_operations = [item.operation for item in requests]
    finished: list[dict[str, Any]] = []
    result: dict[str, Any] = {}
    standalone_deploy = run_delivery and any(operations.operation_category(name) == "deploy-local" for name in requested_operations)
    if standalone_deploy and (diagnostic_owner is None or diagnostic_owner[1] == "operation"):
        diagnostic_owner = (diagnostic_owner[0] if diagnostic_owner else root, "deploy")
    try:
        with build_operation_context(root, confirm_stopped=confirm_stopped, wait_seconds=wait_seconds):
            declaration = operations.read_repository_contract(root, contract_path)
            entries = operations.operation_entries(declaration)
            bundle_declarations = declaration.get('repository', {}).get('release-bundles', {})
            requests = list(requests)
            optional_builds: set[str] = set()
            build_decisions: dict[str, Any] = {}
            if compare_builds_from is not None and not requests and not bundles:
                optional_builds = {name for name in entries if name.endswith(".actions.build")}
                requests = [operations.OperationRequest(name, parameters_if_declared=promotion_parameters)
                            for name in sorted(optional_builds)]
            bundle_targets = dict.fromkeys(
                {**(request.parameters_if_declared or {}), **(request.parameters or {})}.get('target', 'native')
                for request in requests
            ) or {(promotion_parameters or {}).get('target', 'native'): None}
            for name in dict.fromkeys(bundles):
                if name not in bundle_declarations:
                    raise operations.OperationError(f'Unknown release bundle: {name}')
                for member in bundle_declarations[name]['members']:
                    location = member + '.actions.build'
                    for target in bundle_targets:
                        if not any(request.operation == location and
                                   {**(request.parameters_if_declared or {}), **(request.parameters or {})}.get('target', 'native') == target
                                   for request in requests):
                            requests.append(operations.OperationRequest(location, parameters_if_declared={
                                **(promotion_parameters or {}), 'target': target}))
            # A post-Ship MCP install also consumes the versions prepared here.
            # Delivery stays deferred until the accepted candidate is shipped.
            requests.extend(operations.OperationRequest(name, parameters_if_declared=promotion_parameters)
                            for name in deferred_installs if name.startswith('deliverables.mcp-servers.')
                            and name in entries and not run_delivery)
            requested_operations = [item.operation for item in requests]
            if run_delivery and requests and all(
                    request.operation.endswith(".actions.deploy") and operations.DEPLOY_ARTIFACT_INPUTS.intersection(
                        entries.get(request.operation, {}).get("parameters", [])) for request in requests):
                # Standalone Deploy consumes an explicit accepted version. It is
                # never a request for prerequisite builds or source/test checks.
                installs = operations.prepare_operations(root, requests, contract_path, context=context, artifacts=artifacts)
                if expected_commit is not None:
                    operations.require_clean_commit(root, expected_commit)
                if prepare_only:
                    return {"status": "prepared", "operations": requested_operations}
                result = operations.execute_prepared_operations(installs, report_directory=report_directory,
                    diagnostic_owner=diagnostic_owner, successful_results=successful_results)
                return result
            reuse_operation_checks.artifact_inputs(root, artifacts or {})
            if not requests and include_checks:
                requests = [operations.OperationRequest(name, parameters_if_declared=promotion_parameters)
                            for name in operations.validation_operations(root, (), validation_operations, contract_path)
                            if name.startswith("repository.") or name in (validation_operations or ())]
            if prepare_environment and "repository.actions.bootstrap" in entries:
                requests.insert(0, operations.OperationRequest("repository.actions.bootstrap", parameters_if_declared=promotion_parameters))
            groups: dict[str | None, list[Any]] = {}
            for request in requests:
                parameters = {**(request.parameters_if_declared or {}), **(request.parameters or {})}
                groups.setdefault(parameters.get("target", "native"), []).append(request)
            # Prepare every target before the first effect. Artifact maps remain
            # target-local so a second target cannot borrow the first's files.
            batches = [(target, prepare_build_operations(
                root, group, contract_path, context=context, artifacts=artifacts,
                qualification_level=qualification_level, validation_operations=validation_operations,
                include_checks=include_checks,
                optional_builds=optional_builds, source_base=compare_builds_from, build_decisions=build_decisions,
                promotion_parameters=promotion_parameters,
            )) for target, group in groups.items()]
            if promotion_parameters:
                # Each prepared action retains only the names its declaration accepts.
                # A parameter belonging solely to an unselected action is a caller error.
                unused = set(promotion_parameters).difference(
                    name for _, batch in batches for item in batch for name, _value in item.parameters)
                # Ship runs selected installers after synchronization. Their
                # declared inputs are still part of this promotion request.
                for name in deferred_installs:
                    if name in entries:
                        unused.difference_update(operations._collect_operation_parameters(
                            entries[name], operations.OperationRequest(name, parameters_if_declared=promotion_parameters)))
                if unused:
                    raise operations.OperationError("No selected SDLC action declares: " + ", ".join(sorted(unused)))
            # Explicit supplier files suppress their build operation. Read their
            # existing acceptance before effects and retain it for the consumer's
            # receipt; do not invent a supplier build that never ran here.
            supplied_results = []
            supplied_references = {reference for _, batch in batches for item in batch
                                   if item.result_schema == "ceratops-builder-output"
                                   for reference in item.artifact_references if reference in (artifacts or {})}
            for reference in sorted(supplied_references):
                paths = [(root / path).resolve() for path in artifacts[reference]]
                store = store_artifacts._artifact_store_path(root)
                receipt_paths = {next((parent / "artifact-receipt.json" for parent in path.parents
                                      if parent.is_relative_to(store) and (parent / "artifact-receipt.json").is_file()), None)
                                 for path in paths}
                if len(receipt_paths) != 1 or None in receipt_paths:
                    raise operations.OperationError(f"Supplied files for {reference} require one completed artifact receipt.")
                accepted = sdlc_results.read_artifact_receipt_chain(root, artifact_receipt_path=receipt_paths.pop())
                supplier_receipt = accepted.build_receipt.value
                if supplier_receipt.get("commandsAndSettings", {}).get("operation") != reference + ".actions.build":
                    raise operations.OperationError(f"Supplied receipt does not belong to {reference}.")
                if not set(paths).issubset({path.resolve() for path in accepted.artifacts}):
                    raise operations.OperationError(f"Supplied files are not recorded outputs of {reference}.")
                supplied_results.append({
                    "operation": reference + ".actions.build", "status": "completed",
                    "artifact_identity": supplier_receipt["identity"], "artifact_records": supplier_receipt["artifacts"],
                    "build_result_commit": accepted.final_commit,
                    "artifacts": {reference: [str(path) for path in accepted.artifacts]},
                    "step_results": [{"step": "supplied-build", "result": supplier_receipt}],
                })
            if prepare_only:
                return {"status": "prepared", "operations": requested_operations,
                        "prerequisites": operations._combined_prerequisites([item for _, batch in batches for item in batch])}
            if expected_commit is not None:
                operations.require_clean_commit(root, expected_commit)
            # The model decides version intent before this call writes versions
            # or starts builders. Reuse is evaluated with the existing comparer;
            # its accepted results are passed to the scheduler, not hashed again.
            version_choices = dict(version_choices or {})
            builders: dict[str, operations.PreparedOperation] = {}
            for _, batch in batches:
                for item in batch:
                    if item.result_schema == 'ceratops-builder-output':
                        builders.setdefault(item.operation.rsplit('.actions.', 1)[0], item)
            # Every target uses the same declared dependencies. Order the selected
            # producers once, leaving externally supplied packages outside the plan.
            dependencies = {ref: sorted(build_dependencies(item) & builders.keys()) for ref, item in builders.items()}
            try:
                build_order = tuple(TopologicalSorter(dependencies).static_order())
            except CycleError as exc:
                raise operations.OperationError('Build dependency cycle prevents version preparation.') from exc
            artifact_inputs = {ref: builders[ref].artifact_references for ref in build_order}
            owners = {ref: declaration['deliverables'][ref.split('.')[1]][ref.split('.')[2]] for ref in build_order}
            owners.update({'repository.release-bundles.' + name: bundle_declarations[name] for name in bundles})
            # The MCP installer registers project.version even when only its
            # supplier has an SDLC Build. Compare the selected servers with
            # integ before changing either side of the linked requirement.
            deployments: dict[str, dict[str, Any]] = {}
            for _, batch in batches:
                for item in batch:
                    if (compare_builds_from is None or item.category != 'deploy-local'
                            or not item.mcp_source or item.no_op_reason):
                        continue
                    reference = item.operation.rsplit('.actions.', 1)[0]
                    path = pathlib.PurePosixPath(item.mcp_source, 'pyproject.toml').as_posix()
                    if reference in owners or not (root / path).is_file():
                        continue
                    product = declaration['deliverables']['mcp-servers'][reference.split('.')[2]]
                    manifest = (root / path).resolve()
                    if not manifest.is_relative_to(root):
                        raise operations.OperationError(f'{reference}: server version file escapes the checkout.')
                    document = tomlkit.parse(manifest.read_text(encoding='utf-8'))
                    project = document.get('project', {})
                    if not project.get('version'):
                        continue
                    previous = _git(root, 'ls-tree', '--name-only', compare_builds_from, '--', path)
                    _require_command(previous, root=root)
                    previous_version = None
                    if previous.stdout:
                        previous = _git(root, 'show', compare_builds_from + ':' + path)
                        _require_command(previous, root=root)
                        previous_version = tomlkit.parse(previous.stdout).get('project', {}).get('version')
                    # A server introduced on this task has no integ version.
                    # Keep its original proposal as the base on an answered retry.
                    initial_version = previous_version or str(project['version'])
                    if not previous_version and version_source_commit and reference in version_choices:
                        initial = _git(root, 'show', version_source_commit + ':' + path)
                        _require_command(initial, root=root)
                        initial_version = tomlkit.parse(initial.stdout)['project']['version']
                    inputs = list(product.get('additional-source-files', []))
                    shared = document.get('tool', {}).get('ceratops', {}).get('dependency-project')
                    if shared:
                        workspace = (root / item.mcp_source / shared).resolve().relative_to(root)
                        inputs.extend((workspace / name).as_posix() for name in ('uv.lock', 'pyproject.toml'))
                    owners[reference] = {**product, 'additional-source-files': inputs,
                        'version': {'file': path, 'field': 'project.version'}}
                    requirements = {canonicalize_name(req.name): req for req in map(Requirement, project.get('dependencies', []))}
                    wheels = {}
                    for name, package in item.mcp_package_records().items():
                        artifact = package.get('artifact', {})
                        if artifact.get('type') != 'python-wheel':
                            continue
                        requirement = requirements.get(canonicalize_name(artifact['distribution']))
                        if requirement is not None:
                            wheels['deliverables.packages.' + name] = requirement
                    deployments[reference] = {'previous_version': previous_version, 'base_version': initial_version, 'wheels': wheels,
                        'current_version': str(project['version']), 'source_base': compare_builds_from}
            declared_owners = {f'deliverables.{kind}.{name}' for kind, products in declaration.get('deliverables', {}).items()
                               for name, product in products.items() if 'version' in product}
            declared_owners.update(deployments)
            declared_owners.update('repository.release-bundles.' + name for name in bundle_declarations)
            if set(version_choices) - declared_owners:
                raise operations.OperationError('Version choices name undeclared products: ' + ', '.join(sorted(set(version_choices) - declared_owners)))
            # Promote/Ship may pass the complete decision into several phases.
            # Each phase writes versions only for the products it needs.
            version_choices = {reference: choice for reference, choice in version_choices.items() if reference in owners}
            current_commit = operations.repository_commit(root)
            selected_versions = {}
            current_versions = {}
            incompatible_versions = {}
            for reference, product in owners.items():
                member = builders.get(reference)
                if reference in deployments:
                    current = deployments[reference]['current_version']
                else:
                    current = member.current_version if member is not None else read_declared_version(root, product, reference=reference)
                current_versions[reference] = current
                choice = version_choices.get(reference)
                if choice is not None:
                    if reference in deployments:
                        if (not isinstance(choice, Mapping) or set(choice) != {'bump', 'reason'}
                                or choice['bump'] not in {'major', 'minor', 'patch'}
                                or not isinstance(choice['reason'], str) or not choice['reason'].strip()):
                            raise operations.OperationError(f'{reference}: supply a patch, minor or major bump and compatibility reason.')
                    elif (not isinstance(choice, Mapping) or set(choice) - {'version', 'bump', 'base_version'}
                            or ('version' in choice) == ('bump' in choice)):
                        raise operations.OperationError(f'{reference}: supply version or bump, with optional base_version for a bump.')
                    if 'version' in choice:
                        version = choice['version']
                    else:
                        base = choice.get('base_version', current)
                        if reference in deployments:
                            # Retrying a prepared source must select the same
                            # version, even if the server manifest already moved.
                            base = deployments[reference]['base_version']
                        if base is None:
                            raise operations.OperationError(f'{reference}: the first build requires an exact version.')
                        numbers = list(Version(base).release)
                        if len(numbers) != 3 or choice['bump'] not in {'keep-base', 'patch', 'minor', 'major'}:
                            raise operations.OperationError(f'{reference}: unsupported version bump.')
                        if choice['bump'] != 'keep-base':
                            position = {'major': 0, 'minor': 1, 'patch': 2}[choice['bump']]
                            numbers[position] += 1
                            numbers[position + 1:] = [0] * (2 - position)
                        version = '.'.join(map(str, numbers))
                        if reference not in deployments:
                            version += {'alpha': 'a1', 'beta': 'b1', 'rc': 'rc1'}.get(qualification_level, '')
                    if not isinstance(version, str) or not store_artifacts.FULL_VERSION_RE.fullmatch(version):
                        raise operations.OperationError(f'{reference}: unsupported requested version {version!r}.')
                    selected_versions[reference] = version
                elif member is not None and member.version_explicit:
                    selected_versions[reference] = dict(member.parameters)['version']
                elif current:
                    selected_versions[reference] = store_artifacts._version_classification(
                        current, qualification_level=qualification_level)[0]
                if reference in selected_versions:
                    version = selected_versions[reference]
                    levels = ('alpha', 'beta', 'rc', 'final')
                    if levels.index(sdlc_results.build_qualification(version)) < levels.index(qualification_level):
                        incompatible_versions[reference] = version
            version_paths = {path for product in owners.values() for path in (
                [product['version']['file']] if 'file' in product['version'] else product['version'].get('files', []))}
            stale_choice = False
            if version_source_commit is not None and version_source_commit != current_commit:
                ancestor = _git(root, 'merge-base', '--is-ancestor', version_source_commit, 'HEAD')
                if ancestor.returncode not in (0, 1):
                    _require_command(ancestor, root=root)
                changes = _git(root, 'diff', '--name-only', '-z', version_source_commit, 'HEAD', '--')
                _require_command(changes, root=root)
                # Own version preparation and receipt commits are direct target
                # state, so retrying the same answer can finish interrupted work.
                stale_choice = bool(ancestor.returncode or any(path and path not in version_paths
                    and path != sdlc_results.REPOSITORY_CHECK_SUMMARY_PATH
                    and not path.startswith(('.ceratops/build/', '.ceratops/results/'))
                    for path in changes.stdout.split('\0')))
                if stale_choice and ancestor.returncode == 0:
                    # A source-preparation commit includes linked pins, native
                    # locks and the source the model already reviewed. Its Git
                    # identity is authoritative source state, not a recovery log.
                    prepared_versions: set[str] = set()
                    for reference in owners:
                        key = (sdlc_results.artifact_storage_key(bundle=reference.removeprefix('repository.release-bundles.'))
                               if reference.startswith('repository.release-bundles.')
                               else sdlc_results.artifact_storage_key(deliverable=reference))
                        prepared_versions.update(key + '/' + value for value in (
                            current_versions.get(reference), selected_versions.get(reference)) if value)
                    history = _git(root, 'log', '--format=%H%x00%B%x00', version_source_commit + '..HEAD')
                    _require_command(history, root=root)
                    fields = history.stdout.rstrip('\n\0').split('\0')
                    stale_choice = False
                    for commit, message in zip(fields[::2], fields[1::2], strict=True):
                        marker = re.search(r'^Ceratops-Source-Build: (\S+) \S+$', message, re.MULTILINE)
                        if marker and marker[1] in prepared_versions:
                            continue
                        changed = _git(root, 'diff-tree', '--no-commit-id', '--name-only', '--no-renames',
                                       '-r', '-z', commit.strip(), '--')
                        _require_command(changed, root=root)
                        if any(path and path not in version_paths and path != sdlc_results.REPOSITORY_CHECK_SUMMARY_PATH and not path.startswith(
                                ('.ceratops/build/', '.ceratops/results/')) for path in changed.stdout.split('\0')):
                            stale_choice = True
                            break
            comparisons = {}
            build_targets: dict[str, list[str]] = {}
            accepted_members: dict[tuple[str, str | None], dict[str, Any]] = {}
            needs_decision = set(incompatible_versions)
            rebuilt: set[str] = set()
            adjusted_batches = []
            for target, batch in batches:
                adjusted = []
                selected = {}
                for item in batch:
                    reference = item.operation.rsplit('.actions.', 1)[0]
                    if item.result_schema == 'ceratops-builder-output':
                        if reference in version_choices and not stale_choice and reference not in incompatible_versions:
                            parameters = {**dict(item.parameters), 'version': selected_versions[reference]}
                            prepared_choice = operations.prepare_operations(root, [operations.OperationRequest(item.operation, parameters)],
                                contract_path, context=context, artifacts=artifacts, defer_build_parameters=True)[0]
                            item = replace(prepared_choice, qualification_level=item.qualification_level,
                                current_version=item.current_version, version_explicit=True)
                        item = replace(item, build_target=target or dict(item.parameters).get('target', 'native'))
                        selected[reference] = item
                        build_targets.setdefault(reference, []).append(item.build_target or 'native')
                    adjusted.append(item)
                adjusted_batches.append((target, adjusted))
                available = dict(artifacts or {})
                for reference in build_order:
                    if reference not in selected:
                        continue
                    item = selected[reference]
                    consumed = artifact_inputs[reference]
                    if rebuilt.isdisjoint(consumed):
                        comparison = recorded_build(item.with_artifacts(available), {
                            ref: available[ref] for ref in consumed if ref in available},
                            supplier_results=[*supplied_results, *(value for (_, built_target), value in accepted_members.items()
                                               if built_target == item.build_target)])
                        comparisons[(reference, item.build_target)] = comparison
                        accepted = comparison['result']
                        if accepted is not None:
                            available.update(accepted['artifacts'])
                            accepted_members[(reference, item.build_target)] = accepted
                            continue
                    rebuilt.add(reference)
                    if item.deferred_parameters:
                        operations._collect_operation_parameters(entries[item.operation],
                            operations.OperationRequest(item.operation, parameters=dict(item.parameters)))
                    if stale_choice or (not item.version_explicit and
                            (not item.current_version or Version(item.current_version).pre is None)):
                        needs_decision.add(reference)
            batches = adjusted_batches
            deployment_versions: dict[str, str] = {}
            if deployments and compare_builds_from is not None:
                changes = _git(root, 'diff', '--name-only', '--no-renames', '-z', compare_builds_from, '--')
                untracked = _git(root, 'ls-files', '--others', '--exclude-standard', '-z')
                _require_command(changes, root=root)
                _require_command(untracked, root=root)
                changed_paths = set(changes.stdout.split('\0')) | set(untracked.stdout.split('\0'))
                for reference, server in deployments.items():
                    product = owners[reference]
                    sources = set(deliverable_source_files(root, product, include_deleted=True))
                    sources.update(deliverable_source_files(root, product, commit=compare_builds_from))
                    server['sources'] = sources
                    wheel_changes = {}
                    for supplier, pin in server['wheels'].items():
                        if supplier not in selected_versions:
                            continue
                        wheel_version = selected_versions[supplier]
                        if supplier in rebuilt or str(pin.specifier) != '==' + wheel_version:
                            wheel_changes[supplier] = {'requirement': str(pin), 'current_version': current_versions[supplier],
                                'selected_version': None if supplier in needs_decision else wheel_version,
                                'rebuild_reasons': [reason for (ref, _), facts in comparisons.items()
                                    if ref == supplier for reason in facts['rebuild_reasons']]}
                    server['wheel_changes'] = wheel_changes
                    if not wheel_changes and not sources.intersection(changed_paths):
                        continue
                    if (stale_choice or reference not in version_choices
                            or Version(selected_versions[reference]) < Version(server['current_version'])):
                        needs_decision.add(reference)
                    elif wheel_changes or selected_versions[reference] != current_versions[reference]:
                        deployment_versions[reference] = selected_versions[reference]
            for name in dict.fromkeys(bundles):
                reference = 'repository.release-bundles.' + name
                current = current_versions[reference]
                if reference not in version_choices and (not current or Version(current).pre is None):
                    previous_builds = sdlc_results.select_build_check_summaries(root, unit=sdlc_results.artifact_storage_key(bundle=name))
                    unchanged = bool(previous_builds) and not (set(bundle_declarations[name]['members']) & rebuilt)
                    if unchanged:
                        unchanged = all({member['deliverable'] for member in record['receipt']['members']}
                            == set(bundle_declarations[name]['members']) for record in previous_builds)
                    if not unchanged:
                        needs_decision.add(reference)
                if stale_choice:
                    needs_decision.add(reference)
            if needs_decision:
                questions = []
                for reference in sorted(needs_decision):
                    key = (sdlc_results.artifact_storage_key(bundle=reference.removeprefix('repository.release-bundles.'))
                           if reference.startswith('repository.release-bundles.')
                           else sdlc_results.artifact_storage_key(deliverable=reference))
                    deployment = deployments.get(reference)
                    previous_builds = [] if deployment else sdlc_results.select_build_check_summaries(root, qualification_level='final', unit=key)
                    release = max(previous_builds, key=lambda record: Version(record['receipt']['identity']['version']), default=None)
                    related = (bundle_declarations[reference.removeprefix('repository.release-bundles.')]['members']
                               if reference.startswith('repository.release-bundles.') else [reference])
                    owned_paths = set(deployment['sources']) if deployment else set()
                    for member in deployment['wheel_changes'] if deployment else related:
                        product = declaration['deliverables'][member.split('.')[1]][member.split('.')[2]]
                        owned_paths.update(deliverable_source_files(root, product, include_deleted=True))
                        if deployment:
                            owned_paths.update(deliverable_source_files(root, product, commit=compare_builds_from))
                    source = owners[reference]['version']
                    paths = sorted(owned_paths | set([source['file']] if 'file' in source else source.get('files', []))
                                   | {str(contract_path or operations.DEFAULT_CONTRACT)})
                    if release:
                        paths = sorted(set(paths) | {item['path'] for item in release['receipt']['artifactInputs'] if item['root'] == 'git'})
                        if 'sourceDefinition' in release['receipt']:
                            paths = sorted(set(paths) | set(deliverable_source_files(root,
                                release['receipt']['sourceDefinition'], commit=release['receipt']['preTestCommit'])))
                    if deployment:
                        base = deployment['source_base']
                    elif release:
                        base = release['tag']
                    else:
                        empty = _git(root, 'hash-object', '-t', 'tree', '--stdin', input='')
                        _require_command(empty, root=root)
                        base = empty.stdout.strip()
                    files = _git(root, 'diff', '--name-status', '-z', '--no-renames', base, '--')
                    diff = _git(root, 'diff', '--no-ext-diff', '--no-color', '--no-renames', base, '--', raw_output=True)
                    _require_command(files, root=root)
                    _require_command(diff, root=root)
                    untracked = _git(root, 'ls-files', '--others', '--exclude-standard', '-z')
                    _require_command(untracked, root=root)
                    owned = set(paths)
                    fields = files.stdout.rstrip('\0').split('\0') if files.stdout else []
                    changed_files = list(zip(fields[::2], fields[1::2], strict=True))
                    # Both Git views use the same path order. Match patches to
                    # machine-readable names instead of parsing quoted headers.
                    patches = [part for part in re.split(rb'(?m)^(?=diff --git )', diff.stdout) if part]
                    owned_patches = [patch for (_, path), patch in zip(changed_files, patches, strict=True) if path in owned]
                    new_files = sorted(owned.intersection(name for name in untracked.stdout.split('\0') if name))
                    questions.append({'reference': reference, 'current_version': current_versions[reference],
                        'requested_version': incompatible_versions.get(reference),
                        'required_qualification': 'final' if deployment else qualification_level,
                        'previous_release': None if release is None else {'version': release['receipt']['identity']['version'], 'tag': release['tag']},
                        'changed_files': [status + '\t' + path for status, path in changed_files if path in owned]
                            + ['A\t' + name for name in new_files],
                        'diff': b''.join(owned_patches).decode('utf-8', errors='backslashreplace'),
                        'new_files': {name: (root / name).read_bytes().decode('utf-8', errors='backslashreplace')
                            for name in new_files},
                        'choices': ['keep-base', 'patch', 'minor', 'major', 'exact-version']})
                    if deployment:
                        questions[-1].update(choices=['patch', 'minor', 'major'],
                            previous_version=deployment['previous_version'], wheel_changes=deployment['wheel_changes'])
                return {'status': 'version_decision_required', 'source_commit': current_commit,
                    'message': ('Choose patch, minor or major with a compatibility reason for each MCP server. '
                                'Supply complete versions for the requested builds.' if needs_decision & deployments.keys()
                                else 'Recommend whether to bump and the exact version for each requested decision.'),
                    'version_decisions': questions, 'completed_operations': [], 'pending_operations': requested_operations,
                    'answer_schema': {'version_source_commit': current_commit,
                        'version_choices': {**({} if stale_choice else version_choices), **{ref: (
                            {'bump': '<patch|minor|major>', 'reason': '<compatibility reason>'}
                            if ref in deployments else {'version': '<recommended complete version>'})
                            for ref in sorted(needs_decision)}}}}
            result = {"status": "completed", "results": [], "completed_operations": [], "pending_operations": []}
            bundle_versions = {name: selected_versions['repository.release-bundles.' + name] for name in bundles}
            bundle_transactions = {}
            for name, version in bundle_versions.items():
                reference = 'repository.release-bundles.' + name
                product = bundle_declarations[name]
                key = sdlc_results.artifact_storage_key(bundle=name)
                targets = [target or 'native' for target, _ in batches]
                artifact_inputs[reference] = product['members']
                build_targets[reference] = targets
                unchanged = True
                for target in targets:
                    previous_builds = sdlc_results.select_build_check_summaries(root, unit=key, target=target,
                        qualification_level=qualification_level, require_package_level=True)
                    old = previous_builds[0]['receipt'] if previous_builds else None
                    unchanged = unchanged and old is not None and (
                        reference not in version_choices or old['identity']['version'] == version)
                    if old is not None:
                        unchanged = unchanged and {item['deliverable']: item['identity'] for item in old['members']} == {
                            member: accepted_members.get((member, target), {}).get('artifact_identity') for member in product['members']}
                if not unchanged:
                    rebuilt.add(reference)
            allocations, prepared_commit = prepare_package_versions(root, declaration, owners,
                {ref: version for ref, version in selected_versions.items() if ref not in deployments},
                deployment_versions=deployment_versions, artifact_inputs=artifact_inputs,
                source_commit=current_commit, targets=build_targets, qualification_level=qualification_level,
                build_references=rebuilt, contract_path=contract_path,
                explicit_versions={item.operation.rsplit('.actions.', 1)[0] for _, batch in batches
                                   for item in batch if item.version_explicit} | set(version_choices))
            # Preparation accounts for all selected sources and consumed artifacts.
            # Carry decisions for unaffected owners across its own metadata commit.
            # The executor still guards against an independent change to HEAD.
            build_context: dict[str, Any] = {
                "transactions": {}, "prepared": {}, "receipts": {}, "contract_path": contract_path,
                "targets": build_targets, "supplied_results": supplied_results, "allocations": allocations,
                "comparisons": {(ref + '.actions.build', target): {**facts, 'compared_commit': prepared_commit}
                                for (ref, target), facts in comparisons.items() if ref not in allocations},
            }
            for reference, allocation in allocations.items():
                if reference.startswith('repository.release-bundles.'):
                    name = reference.removeprefix('repository.release-bundles.')
                    bundle_transactions[name] = allocation
                    bundle_versions[name] = allocation.version
            # Keep each package's own results until every target can be finalized.
            receipt_inputs: dict[tuple[str, str], dict[str, Any]] = {}
            for target, prepared in batches:
                prepared = [replace(item, commit=prepared_commit or item.commit,
                                    build_target=target or dict(item.parameters).get("target", "native"),
                                    check_answers=check_answers,
                                    test_context=test_context if item.check_phase or item.category == "build" else item.test_context)
                            for item in prepared]
                result = execute_sdlc_operations(
                    prepared, report_directory=report_directory, diagnostic_owner=diagnostic_owner,
                    successful_results=(successful_results, finished), delivery_baseline=delivery_baseline,
                    build_context=build_context, run_delivery=False,
                )
                finished.append({"target": target, **result})
                outcomes = {value.get("operation"): value for value in result["results"]}
                suppliers = [value for value in result["results"]
                             if value.get("status") == "completed" and value.get("operation", "").endswith(".build")]
                for request in prepared:
                    if request.result_schema != "ceratops-builder-output":
                        continue
                    package_reference = request.operation.rsplit(".actions.", 1)[0]
                    package_key = (package_reference, request.build_target or "native")
                    item = build_context["prepared"].get(package_key)
                    if item is None or package_key in build_context["receipts"]:
                        continue
                    required = {check.operation: check for check in prepared if check.check_phase and (
                        check.operation.startswith(package_reference + ".actions.") or
                        (check.operation.startswith("repository.") and
                         (not check.artifact_references or package_reference in check.artifact_references)))}
                    if any(outcomes.get(name, {}).get("status") not in {"completed", "no_op"}
                           for name in [item.operation, *required]):
                        continue
                    produced = outcomes[item.operation]
                    checks = [outcomes[name] for name in required]
                    current = reuse_operation_checks.CheckResultStore(root).current
                    waiting = next((record for record in current.records("pending-build", target={"target": item.build_target})
                                    if record["operation"] == item.operation), None)
                    if waiting is not None and waiting.get("completed_checks") != checks:
                        # Save this selection before writing the receipt. A retry can
                        # keep the package and select new results for changed checks.
                        current.put("pending-build", item.operation, {"target": item.build_target},
                                    {**waiting, "completed_checks": checks})
                    receipt_inputs[package_key] = {
                        "prepared_operation": item, "command_result": produced,
                        "required_checks": required,
                        "completed_results": [*checks, *suppliers, *supplied_results],
                        "check_summaries": _summaries({"results": [produced, *checks]}),
                    }
                if result["status"] in operations.FAILED_STATUSES:
                    owner, action = diagnostic_owner or (root, "build")
                    result = report_failure(result, report_directory=report_directory,
                                            repo_root=owner, action=action,
                                            successful_results=(successful_results, finished))
                    break
                if result["status"] == "decision_required" or result.get("deferred_handoffs"):
                    break
            if result["status"] == "completed" and not result.get("deferred_handoffs"):
                pending: dict[str, tuple[store_artifacts.ArtifactVersionTransaction, list[complete_artifact_builds.PreparedBuildReceipt]]] = {}
                for package_key, transaction in build_context["transactions"].items():
                    item = build_context["prepared"][package_key]
                    receipt = build_context["receipts"].get(package_key)
                    if receipt is None:
                        receipt = complete_artifact_builds.prepare_versioned_build_receipt(
                            transaction, item.build_target, None, **receipt_inputs[package_key])
                    pending.setdefault(transaction.release_bundle, (transaction, []))[1].append(receipt)
                # A sibling tag can already exist after interrupted completion.
                # Finish its remaining retained copy and temporary-file cleanup.
                for batch in finished:
                    for produced in batch["results"]:
                        if not produced.get("build_tag"):
                            continue
                        receipt = next(step["result"] for step in produced["step_results"]
                                       if step.get("result", {}).get("schema") == sdlc_results.COMMITTED_BUILD_RECEIPT_SCHEMA)
                        identity = receipt["identity"]
                        key = sdlc_results.receipt_storage_key(identity)
                        temporary = store_artifacts._artifact_store_path(root, temporary=True) / key / identity["version"]
                        if key not in pending and temporary.is_dir():
                            transaction = complete_artifact_builds.read_artifact_build(
                                root, repository=identity["repository"], release_bundle=key,
                                version=identity["version"], required_targets=receipt["requiredTargets"])
                            pending[key] = (transaction, list(complete_artifact_builds.load_prepared_versioned_receipts(transaction)))
                # Bundle versions are explicit caller requests, independent of member
                # versions. Membership alone never starts an extra build or check.
                if bundle_versions:
                    contract = operations.read_repository_contract(root, contract_path)
                    bundle_declarations = contract.get("repository", {}).get("release-bundles", {})
                    for name in bundle_versions:
                        declaration = bundle_declarations.get(name)
                        if declaration is None:
                            raise operations.OperationError(f"Unknown release bundle: {name}")
                        bundle_key = sdlc_results.artifact_storage_key(bundle=name)
                        for batch in finished:
                            target = batch["target"] or "native"
                            members = []
                            for reference in declaration["members"]:
                                produced = next((value for value in batch["results"]
                                    if value.get("operation") == reference + ".actions.build"), None)
                                if produced is None:
                                    raise operations.OperationError(f"Bundle {name} requires a completed {reference} build.")
                                member_key = sdlc_results.artifact_storage_key(deliverable=reference)
                                if member_key in pending:
                                    prepared_receipt = next(value for value in pending[member_key][1]
                                                            if value.target == target)
                                    member_receipt = sdlc_results.parse_committed_build_receipt(prepared_receipt.raw).value
                                    receipt_record = {"root": "git", "path": prepared_receipt.receipt_path,
                                                      "size": len(prepared_receipt.raw), "sha256": prepared_receipt.sha256}
                                else:
                                    accepted = sdlc_results.read_artifact_receipt_chain(
                                        root, tag=produced["build_tag"], expected=produced["artifact_identity"])
                                    member_receipt = accepted.build_receipt.value
                                    receipt_record = accepted.artifact_receipt.value["buildReceipt"]
                                members.append({"deliverable": reference, "identity": member_receipt["identity"],
                                    "tag": member_receipt["tag"], "buildReceipt": receipt_record,
                                    "artifacts": member_receipt["artifacts"], "dependencies": member_receipt["dependencies"]})
                            previous = next((value for value in sdlc_results.select_build_check_summaries(
                                root, qualification_level=qualification_level, target=target, require_package_level=True)
                                if sdlc_results.receipt_storage_key(value["receipt"]["identity"]) == bundle_key), None)
                            if (name not in bundle_transactions and previous
                                    and previous["receipt"].get("members") == members):
                                identity = previous["receipt"]["identity"]
                                temporary = store_artifacts._artifact_store_path(root, temporary=True) / bundle_key / identity["version"]
                                if temporary.is_dir():
                                    transaction = complete_artifact_builds.read_artifact_build(
                                        root, repository=identity["repository"], release_bundle=bundle_key,
                                        version=identity["version"], required_targets=previous["receipt"]["requiredTargets"])
                                    pending[bundle_key] = (transaction, list(complete_artifact_builds.load_prepared_versioned_receipts(transaction)))
                                result.setdefault("bundles", []).append({"name": name, "target": target,
                                    "version": previous["receipt"]["identity"]["version"], "tag": previous["tag"], "decision": "reused"})
                                continue
                            transaction = bundle_transactions[name]
                            if not isinstance(transaction, store_artifacts.ArtifactVersionTransaction):
                                bundle_commit = operations.repository_commit(root)
                                if bundle_commit is None:
                                    raise operations.OperationError('Bundle completion requires its committed source.')
                                transaction = store_artifacts.bind_artifact_inputs(
                                    transaction, pre_test_commit=bundle_commit)
                                bundle_transactions[name] = transaction
                            receipt_path = transaction.receipt_path(target)
                            receipt = {
                                "schema": sdlc_results.COMMITTED_BUILD_RECEIPT_SCHEMA, "status": "passed",
                                "identity": sdlc_results.artifact_identity(transaction.repository, bundle_key, transaction.version, target, transaction.attempt_id),
                                "requiredTargets": list(transaction.required_targets), "preTestCommit": transaction.pre_test_commit,
                                "acceptance": {"operation": f"repository.release-bundles.{name}.build", "id": transaction.attempt_id},
                                "receiptPath": receipt_path, "members": members,
                                "artifactInputs": [], "checkInputs": [], "dependencies": [], "artifacts": [],
                                "sourceChecks": [], "artifactTests": [], "requiredChecks": [],
                                "committedResultPaths": [receipt_path],
                            }
                            if (root / receipt_path).is_file():
                                prepared_receipt = complete_artifact_builds.load_prepared_versioned_receipts(
                                    transaction, target=target)[0]
                                saved = sdlc_results.parse_committed_build_receipt(prepared_receipt.raw).value
                                if saved["members"] != members:
                                    raise operations.OperationError("Prepared bundle names a different member combination.")
                            else:
                                # Member receipts already keep each package's
                                # original test results. Combining those with
                                # today's repository checks would give one test
                                # several different input versions. The bundle
                                # references the members and saves only the
                                # checks from this bundle assembly here.
                                prepared_receipt = complete_artifact_builds.prepare_versioned_build_receipt(
                                    transaction, target, receipt, check_summaries=_summaries({"results": [
                                        value for value in batch["results"]
                                        if not value.get("operation", "").endswith(".actions.build")]}))
                            pending.setdefault(bundle_key, (transaction, []))[1].append(prepared_receipt)
                            result.setdefault("bundles", []).append({"name": name, "target": target,
                                "version": transaction.version, "tag": f"{bundle_key}/{transaction.version}", "decision": "built"})
                if pending:
                    pending_builds = list(pending.values())
                    transaction, receipts = pending_builds[-1]
                    completed = complete_artifact_builds.complete_versioned_artifacts(
                        transaction, receipts, related_builds=pending_builds[:-1])
                    result.update(final_commit=completed.final_commit, tag=completed.tag, version=transaction.version,
                                  build_receipts=[str(path) for path in completed.build_receipts])
                    for transaction, _ in pending_builds:
                        # Delivery receives retained files. The tested temporary
                        # copies have been removed after completion.
                        for batch in finished:
                            target = batch["target"] or "native"
                            if target not in transaction.required_targets:
                                continue
                            temporary = transaction.target_output(target)
                            retained = transaction.artifact_receipt(target).parent
                            # Both the batch and each producer return usable
                            # paths. Preserve receipt hashes and check identities;
                            # only the files' temporary location has changed.
                            for outcome in (batch, *batch["results"]):
                                if "artifacts" in outcome:
                                    outcome["artifacts"] = {
                                        reference: [str(retained / pathlib.Path(path).relative_to(temporary))
                                                    if pathlib.Path(path).is_relative_to(temporary) else path
                                                    for path in paths]
                                        for reference, paths in outcome["artifacts"].items()
                                    }
                        maintenance = _finish(transaction, report_directory=report_directory,
                                completed=replace(completed, tag=f"{transaction.release_bundle}/{transaction.version}"))
                        if maintenance.get("maintenance_errors"):
                            result.setdefault("maintenance_errors", []).extend(maintenance["maintenance_errors"])
                elif accepted_builds := [value for batch in finished for value in batch["results"] if value.get("build_tag")]:
                    last = accepted_builds[-1]
                    result.update(final_commit=last["build_result_commit"], tag=last["build_tag"])
                result["artifacts"] = {reference: paths for batch in finished
                                       for reference, paths in batch.get("artifacts", {}).items()}
                result["accepted_builds"] = [
                    {"operation": outcome["operation"], "identity": outcome["artifact_identity"],
                     "tag": sdlc_results.receipt_storage_key(outcome["artifact_identity"]) + "/" + outcome["artifact_identity"]["version"]}
                    for batch in finished for outcome in batch["results"]
                    if outcome.get("artifact_identity") and outcome.get("status") == "completed"
                ]
                if run_delivery:
                    for (_target, batch), built in zip(batches, finished, strict=True):
                        installs = [item for item in batch
                                    if item.category in {"deploy-local", "publish", "verify-publish"}]
                        if not installs:
                            continue
                        refreshed = operations.prepare_operations(
                            root, [operations.OperationRequest(item.operation, parameters=dict(item.parameters),
                                if_declared=item.no_op_reason == "operation_not_declared")
                                   for item in installs], contract_path, context=context,
                            artifacts=built["artifacts"], accepted_builds=result["accepted_builds"])
                        delivered = execute_sdlc_operations(
                            refreshed, report_directory=report_directory, diagnostic_owner=diagnostic_owner,
                            successful_results=finished, delivery_baseline=delivery_baseline)
                        result = {**result, **delivered, "build_results": [
                            value for batch in finished for value in batch["results"] if value["status"] != "no_op"]}
                        if delivered["status"] in operations.FAILED_STATUSES:
                            break
            if len(batches) > 1:
                result = {**result, "target_results": finished,
                          "pending_targets": [target for target, _ in batches[len(finished):]]}
            result["checks"] = [check for batch in finished for check in batch.get("checks", [])]
            if result["status"] == "completed" and not result.get("deferred_handoffs"):
                result["accepted_commit"] = operations.repository_commit(root)
            if build_decisions:
                result["build_decisions"] = build_decisions
            return result
    except (CommandError, operations.OperationError, OSError, ValueError) as exc:
        owner, action = diagnostic_owner or (root, "build")
        if getattr(exc, 'payload', {}).get('status') == 'version_decision_required':
            return {**getattr(exc, 'payload', {}), 'message': str(exc), 'pending_operations': requested_operations, 'results': finished}
        result = report_failure(
            {"status": "error", "message": str(exc), **getattr(exc, "payload", {}),
             "completed_operations": [name for batch in finished for name in batch["completed_operations"]],
             "pending_operations": [item.operation for item in requests], "results": finished},
            report_directory=report_directory, repo_root=owner, action=action,
            successful_results=(successful_results, finished),
        )
        if cleanup := getattr(exc, "cleanup_errors", None):
            result["cleanup_errors"] = cleanup
        return result
    finally:
        if (standalone_deploy and diagnostic_owner and diagnostic_owner[1] == "deploy"
                and sys.exc_info()[0] is None and result.get("status") == "completed"
                and any(outcome.get("status") == "completed" and operations.operation_category(outcome.get("operation", "")) == "deploy-local"
                        and (not outcome.get("handoff") or outcome.get("handoff_completed")) for outcome in result.get("results", []))):
            operations.remove_resolved_failures(result, report_directory=report_directory, repo_root=diagnostic_owner[0],
                                               action="deploy", action_finished=True)
