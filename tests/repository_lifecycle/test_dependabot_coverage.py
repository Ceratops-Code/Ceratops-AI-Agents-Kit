"""Behavior checks for Dependabot manifest classification and coverage."""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "ceratops-repo-lifecycle" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "skills/sections/scripts"))

from github_contract_engine.collectors.local_repository import (  # noqa: E402
    collect_local_repository,
    read_renovate_configuration,
)
from github_contract_engine.collectors.repository import (  # noqa: E402
    collect_dependency_coverage,
    collect_repository,
)
from github_contract_engine.compare_states import compare_states  # noqa: E402
from github_contract_engine.github_api import ApiResult  # noqa: E402
from github_contract_engine.remediations import apply_remediations  # noqa: E402


class DependabotCoverageTests(unittest.TestCase):
    def test_generated_tooling_uses_contract_ruff_target(self):
        import tomllib

        from ceratops_repo_compatibility_engine.python_tool_configuration import (
            project_text,
        )
        from ceratops_repo_compatibility_engine.repository_validation_contract import (
            load_validation_contract,
        )

        template = SCRIPTS.parent / "references/templates/validation-pyproject.toml.tmpl"
        ruff_policy = load_validation_contract()["ruff_policy"]
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            for _ in range(2):
                project = tomllib.loads(project_text(root, template))
                # The lint target does not raise the application's Python minimum.
                self.assertEqual(project["project"]["requires-python"], ">=3.11")
                self.assertEqual(
                    project["tool"]["ruff"]["target-version"],
                    ruff_policy["target-version"],
                )

    def test_release_attestation_consumer_commands_include_docs_and_scripts(self):
        for name, text in [("README.md", "gh release verify-asset v1.0 ./setup.exe"),
                           ("scripts/install.py", "gh release verify v1.0"),
                           (".github/workflows/check.yml", "run: gh attestation verify setup.exe")]:
            with self.subTest(path=name):
                facts = self.facts({name: text}, [])
                self.assertTrue(facts["workflows"]["verification_command_detected"])
        facts = self.facts({"README.md": "Download the release asset."}, [])
        self.assertFalse(facts["workflows"]["verification_command_detected"])

    def test_language_coverage_uses_owned_files_and_ignores_dependency_trees(self):
        from ceratops_repo_compatibility_engine.repository_validation_contract import (
            load_validation_contract,
        )
        from ceratops_repo_compatibility_engine.validate_ceratops_compatibility import (
            _validation_coverage_errors,
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            (root / ".gitignore").write_text("generated/\n", encoding="utf-8")
            for relative in ["node_modules/vendor/setup.sh", ".venv/lib/vendor/build.sln",
                             "code/asar/node_modules/vendor/build.sln", "generated/setup.sh"]:
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("fixture", encoding="utf-8")
            subprocess.run(["git", "add", "code/asar/node_modules/vendor/build.sln"], cwd=root, check=True)
            contract = load_validation_contract()
            sdlc = {"version": 6, "repository": {"actions": {}}, "deliverables": {}}
            for _ in range(2):
                self.assertEqual(_validation_coverage_errors(root, sdlc, contract), [])
            (root / "owned.sh").write_text("echo owned\n", encoding="utf-8")
            self.assertTrue(any("shell-source" in error or "shellcheck" in error
                                for error in _validation_coverage_errors(root, sdlc, contract)))

    def test_secret_pattern_keeps_tokens_but_rejects_word_fragments(self):
        contract = json.loads((SCRIPTS.parent / "references/contracts/code-repo-deterministic-contract.json").read_text())
        rule = next(rule for rule in contract["checks"] if rule["id"] == "content.local_secret_pattern_scan")
        patterns = [re.compile(pattern) for pattern in rule["collection"]["regex_patterns"]]
        for text in ["disk-" + "x" * 30, "cross-task-" + "x" * 30, "long-task-" + "x" * 30]:
            self.assertFalse(any(pattern.search(text) for pattern in patterns))
        for text in ["sk-" + "x" * 30, 'token="sk-' + "x" * 30 + '"']:
            self.assertTrue(any(pattern.search(text) for pattern in patterns))

    def test_dependabot_ecosystems_distinguish_uv_and_pip_manifests(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "demo"\n',
                encoding="utf-8",
            )

            # These are compiler pins. Adding a pin alone must not schedule a package job.
            (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.80.0"\n')
            (root / "global.json").write_text('{"sdk":{"version":"10.0.100"}}')
            pip_only = collect_local_repository(temporary_directory, [])
            self.assertEqual(
                pip_only["dependabot"]["ecosystems"],
                {"pip": ["pyproject.toml"]},
            )

            (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            uv_only = collect_local_repository(temporary_directory, [])
            self.assertEqual(
                uv_only["dependabot"]["ecosystems"],
                {"uv": ["pyproject.toml", "uv.lock"]},
            )

            (root / "requirements-dev.txt").write_text(
                "pytest\n",
                encoding="utf-8",
            )
            mixed = collect_local_repository(temporary_directory, [])
            self.assertEqual(
                mixed["dependabot"]["ecosystems"],
                {
                    "pip": ["requirements-dev.txt"],
                    "uv": ["pyproject.toml", "uv.lock"],
                },
            )

    def facts(self, files, updates):
        """Collect real fixture files; TemporaryDirectory owns cleanup on exit."""
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            for relative, content in files.items():
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            config = root / ".github/dependabot.yml"
            config.parent.mkdir(exist_ok=True)
            config.write_text(updates if isinstance(updates, str) else json.dumps({
                "version": 2, "updates": updates,
            }), encoding="utf-8")
            return collect_local_repository(str(root), [])

    @staticmethod
    def entry(ecosystem, **locations):
        return {"package-ecosystem": ecosystem, "schedule": {
            "interval": "cron", "cronjob": "0 6 * * *", "timezone": "Asia/Jerusalem",
        }, **locations}

    def coverage(self, files, updates):
        return collect_dependency_coverage(self.facts(files, updates), "main")

    def test_wrong_pip_root_leaves_nested_manifest_uncovered(self):
        facts = self.coverage({"tools/demo/pyproject.toml": "[project]\nname='demo'"}, [
            self.entry("pip", directory="/"),
        ])
        self.assertEqual(facts["missing_ecosystems"], [])
        self.assertEqual(facts["missing_manifest_directories"], ["pip: /tools/demo"])
        self.assertEqual(facts["unmatched_configured_directories"], ["pip: /"])

    def test_directories_globs_are_anchored_case_sensitive_and_depth_sensitive(self):
        files = {name + "/requirements.txt": "pytest" for name in [
            "tools/a", "tools/deep/b", "Tools/c", ".hidden."
        ]}
        cases = [
            (["/tools/*"], ["pip: /.hidden.", "pip: /Tools/c", "pip: /tools/deep/b"]),
            (["/tools/**", "/Tools/c", "/.hidden./"], []),
        ]
        for directories, expected in cases:
            with self.subTest(directories=directories):
                # Windows merges case-only directory names and strips trailing dots.
                # Supply the repository's POSIX inventory directly for these cases.
                facts = collect_dependency_coverage({
                    "files": list(files),
                    "dependabot": {"config_path": ".github/dependabot.yml", "ecosystems": {"pip": list(files)}},
                    "texts": {".github/dependabot.yml": json.dumps({"version": 2, "updates": [
                        self.entry("pip", directories=directories),
                    ]})},
                })
                self.assertEqual(facts["missing_manifest_directories"], expected)
                self.assertEqual(facts["config_errors"], [])

    def test_multiple_entries_union_their_directory_coverage(self):
        facts = self.coverage({"a/requirements.txt": "x", "b/requirements.txt": "y"}, [
            self.entry("pip", directory="/a"), self.entry("pip", directory="/b"),
        ])
        self.assertEqual(facts["missing_manifest_directories"], [])

    def test_comments_and_other_target_branches_do_not_prove_coverage(self):
        config = "# package-ecosystem: pip\n" + json.dumps({"version": 2, "updates": [
            self.entry("npm", directory="/"),
            self.entry("pip", directory="/", **{"target-branch": "legacy"}),
        ]})
        facts = self.coverage({"requirements.txt": "pytest"}, config)
        self.assertEqual(facts["missing_ecosystems"], ["pip"])
        self.assertEqual(facts["missing_manifest_directories"], ["pip: /"])
        self.assertEqual(facts["uncovered_manifests"], [("pip", "requirements.txt")])
        security_only = self.entry("cargo", directory="/tools/helper", **{"open-pull-requests-limit": 0})
        facts = self.coverage({"tools/helper/Cargo.toml": ""}, [security_only])
        self.assertEqual(facts["uncovered_manifests"], [("cargo", "tools/helper/Cargo.toml")])

    def test_invalid_yaml_and_directory_shapes_fail_closed(self):
        cases = ["updates: [", "[]", {"directory": "tools"},
                 {"directory": "/tools/../a"}, {"directory": "/tools/*"},
                 {"directories": "/tools"}, {"directories": []},
                 {"directory": "/", "directories": ["/"]},
                 {"directory": "/tools\\a"}]
        for case in cases:
            with self.subTest(case=case):
                updates = [self.entry("pip", **case)] if isinstance(case, dict) else case
                facts = self.coverage({"requirements.txt": "pytest"}, updates)
                self.assertTrue(facts["config_errors"])
                self.assertEqual(facts["missing_manifest_directories"], ["pip: /"])

    def test_every_update_requires_its_own_schedule(self):
        files = {"requirements.txt": "x", "package.json": "{}"}
        first = self.entry("pip", directory="/")
        second = self.entry("npm", directory="/", **{"open-pull-requests-limit": 0})
        self.assertEqual(self.coverage(files, [first, second])["schedule_errors"], [])
        expected = second.pop("schedule")
        for schedule in (None, {"interval": "weekly"}, {**expected, "cronjob": "0 6 * * 1-5"},
                         {**expected, "timezone": "UTC"}, {**expected, "day": "monday"}):
            with self.subTest(schedule=schedule):
                job = {**second, "schedule": schedule} if schedule else second
                errors = self.coverage(files, [first, job])["schedule_errors"]
                self.assertEqual(len(errors), 1)
                self.assertIn("updates[2]", errors[0])
                self.assertIn("Asia/Jerusalem", errors[0])
        grouped = json.dumps({"version": 2, "updates": [first],
                              "multi-ecosystem-groups": {"infra": {"schedule": {"interval": "daily"}}}})
        self.assertIn("multi-ecosystem-groups.infra", self.coverage(files, grouped)["schedule_errors"][0])

    def test_github_actions_root_covers_workflow_directory(self):
        facts = self.coverage({".github/workflows/ci.yml": "name: CI"}, [
            self.entry("github-actions", directory="/"),
        ])
        self.assertEqual(facts["missing_manifest_directories"], [])
        self.assertEqual(facts["unmatched_configured_directories"], [])

    def test_uv_and_pip_directories_remain_separate(self):
        facts = self.coverage({"scripts/uv.lock": "version = 1", "scripts/pyproject.toml": "[project]",
                               "tools/demo/pyproject.toml": "[project]"}, [
            self.entry("uv", directory="/scripts"), self.entry("pip", directory="/tools/demo"),
        ])
        self.assertEqual(facts["missing_manifest_directories"], [])
        self.assertEqual(facts["missing_ecosystems"], [])

    def test_uv_workspace_owns_members_but_not_excluded_projects(self):
        local = self.facts({"uv.lock": "version = 1", "pyproject.toml":
                           '[tool.uv.workspace]\nmembers=["packages/*"]\nexclude=["packages/standalone"]',
                           "packages/member/pyproject.toml": "[project]",
                           "packages/standalone/pyproject.toml": "[project]"}, [
            self.entry("uv", directory="/"), self.entry("pip", directory="/packages/standalone"),
        ])
        self.assertIn("packages/member/pyproject.toml", local["dependabot"]["ecosystems"]["uv"])
        self.assertEqual(local["dependabot"]["ecosystems"]["pip"], ["packages/standalone/pyproject.toml"])
        self.assertEqual(collect_dependency_coverage(local)["missing_manifest_directories"], [])

        sibling = self.facts({"scripts/uv.lock": "", "scripts/pyproject.toml":
            '[tool.uv.workspace]\nmembers=["../mcp-servers/*", "../../outside/*"]\nexclude=["../mcp-servers/skipped"]',
            "mcp-servers/search/pyproject.toml": "", "mcp-servers/skipped/pyproject.toml": "",
            "elsewhere/pyproject.toml": ""}, [self.entry("uv", directory="/scripts")])
        self.assertEqual(collect_dependency_coverage(sibling)["uncovered_manifests"],
                         [("pip", "elsewhere/pyproject.toml"), ("pip", "mcp-servers/skipped/pyproject.toml")])

    def test_npm_and_pnpm_workspaces_do_not_cover_unrelated_nested_packages(self):
        for extra in [{"package.json": '{"workspaces":["packages/*"]}'},
                      {"package.json": "{}", "pnpm-workspace.yaml": "packages: ['packages/*']"}]:
            with self.subTest(extra=extra):
                facts = self.coverage({**extra, "packages/member/package.json": "{}",
                                       "unrelated/package.json": "{}"}, [self.entry("npm", directory="/")])
                self.assertEqual(facts["missing_manifest_directories"], ["npm: /unrelated"])

    def test_cargo_workspace_members_share_root_coverage(self):
        facts = self.coverage({"Cargo.toml": '[workspace]\nmembers=["crates/*"]',
                               "crates/demo/Cargo.toml": "[package]"}, [self.entry("cargo", directory="/")])
        self.assertEqual(facts["missing_manifest_directories"], [])

    def test_gradle_and_maven_only_follow_declared_subprojects(self):
        cases = [
            ("gradle", {"build.gradle.kts": "", "settings.gradle.kts": 'include(":app")',
                        "app/build.gradle.kts": "", "unrelated/build.gradle.kts": ""}),
            ("maven", {"pom.xml": '<project xmlns="urn:maven"><modules><module>app</module></modules></project>',
                       "app/pom.xml": "<project/>", "unrelated/pom.xml": "<project/>"}),
        ]
        for ecosystem, files in cases:
            with self.subTest(ecosystem=ecosystem):
                facts = self.coverage(files, [self.entry(ecosystem, directory="/")])
                self.assertEqual(facts["missing_manifest_directories"], [ecosystem + ": /unrelated"])

    def test_nuget_solution_covers_referenced_project(self):
        facts = self.coverage({"demo.sln": 'Project("guid") = "Demo", "src\\Demo.csproj", "guid"',
                               "src/Demo.csproj": "<Project/>"}, [self.entry("nuget", directory="/")])
        self.assertEqual(facts["missing_manifest_directories"], [])

    def test_repository_health_reports_dependabot_settings(self):
        local = self.facts({"tools/demo/requirements.txt": "pytest"}, [self.entry("pip", directory="/")])
        contract = json.loads((SCRIPTS.parent / "references/contracts/code-repo-deterministic-contract.json").read_text())
        rule = next(rule for rule in contract["checks"] if rule["id"] == "security.dependabot_config_file")
        repository = collect_repository({}, {"owner": "example", "repo": "demo", "default_branch": "main"}, local, [])
        result = compare_states({"repo": {"archived": False}, "repository": repository}, {"rules": [rule], "contracts": []})
        self.assertTrue(any(finding["path"].endswith("/missing_manifest_directories")
                            and finding["level"] == "WARN" for finding in result["findings"]))

        # The working copy has a /tools pip job. The hosted policy has a /scripts
        # uv job whose member lives beside it, and a second project it does not own.
        source = "github_contract_engine.collectors.repository"
        config_source = "github_contract_engine.collectors.local_repository"
        entry = {**self.entry("uv", directory="/scripts"), "target-branch": "integ"}
        config = json.dumps({"version": 2, "updates": [entry]})
        remote_settings: dict[str, Any] = {"data": {"repository": {"db1": {"text": config}}}}
        paths = ["scripts/pyproject.toml", "scripts/uv.lock", "mcp-servers/search/pyproject.toml",
                 "excluded/pyproject.toml", "unused/Cargo.toml"]
        graph = {"tree": [{"path": name, "sha": str(i), "type": "blob"} for i, name in enumerate(paths)]}
        groups = {"pep621": [paths[0], paths[3]]}
        listing = "## Detected Dependencies\n" + "".join(
            f"<details><summary>{kind} (2)</summary>\n<blockquote>\n"
            + "".join(f"<details><summary>{manifest} (1)</summary>\n\n - \x60dependency\x60\n</details>\n" for manifest in members)
            + "</blockquote>\n</details>\n" for kind, members in groups.items())
        issue = {"title": "Dependency Dashboard", "user": {"login": "renovate[bot]"}, "body": listing}
        workspace = {"data": {"repository": {"f0": {"text": "[project]"}, "f1": {
            "text": '[tool.uv.workspace]\nmembers=["../mcp-servers/*"]'}}}}
        parameters = {"owner": "example", "repo": "demo", "default_branch": "main"}
        with (
            patch(config_source + ".run_gh_graphql", return_value=ApiResult(True, "POST", "graphql", remote_settings)) as jobs,
            patch(source + ".run_gh_graphql", return_value=ApiResult(True, "POST", "graphql", workspace)) as declarations,
            patch(source + ".run_gh_api") as api,
        ):
            for _ in range(2):
                api.side_effect = [ApiResult(True, "GET", "issues", [issue]), ApiResult(True, "GET", "tree", graph)]
                facts = collect_repository({}, parameters, local, [rule])["content"]["dependency_updates"]
                self.assertEqual(facts["configured_ecosystems"], ["uv"])
                self.assertEqual(facts["uncovered_manifests"], [("pip", paths[3])])
                self.assertEqual(facts["missing_manifest_directories"], ["pip: /excluded"])
                self.assertEqual(facts["ecosystems"], ["pip", "uv"])
            self.assertIn("HEAD:.github/dependabot.yaml", jobs.call_args.args[0])
            self.assertEqual(api.call_args.args[1], "/repos/example/demo/git/trees/main?recursive=1")
            self.assertIn('object(oid:"0")', declarations.call_args.args[0])
            self.assertNotIn("Cargo.toml", str(facts))
            api.side_effect = [ApiResult(True, "GET", "issues", [issue]), ApiResult(False, "GET", "tree", message="read denied")]
            failed = collect_repository({}, parameters, local, [rule])["content"]["dependency_updates"]
            self.assertTrue(any("read denied" in error for error in failed["policy_errors"]))
            self.assertEqual(failed["uncovered_manifests"], [])
            api.side_effect = [ApiResult(True, "GET", "issues", [])]
            quiet = collect_repository({}, parameters, local, [rule])["content"]["dependency_updates"]
            self.assertEqual(quiet["uncovered_manifests"], [])
            self.assertEqual(quiet["unmatched_configured_directories"], [])
            api.side_effect = [ApiResult(True, "GET", "issues", [issue])]
            remote_settings["data"]["repository"]["db1"]["isTruncated"] = True
            incomplete = collect_repository({}, parameters, local, [rule])["content"]["dependency_updates"]
            self.assertFalse(incomplete["requires_dependabot"])
            self.assertEqual(incomplete["uncovered_manifests"], [])
            self.assertTrue(any("complete" in error for error in incomplete["policy_errors"]))
            api.reset_mock()
            ambiguous = collect_dependency_coverage(None, "main", repository="example/demo", issues=[issue],
                configuration={"effective_settings": {"baseBranchPatterns": ["main", "integ"]}},
                dependabot_files={".github/dependabot.yaml": config})
            self.assertTrue(ambiguous["read_errors"])
            self.assertEqual(ambiguous["uncovered_manifests"], [])
            api.assert_not_called()

        contract_path = SCRIPTS.parent / "references/contracts/github-repo-deterministic-contract.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        rule = next(
            rule for rule in contract["checks"]
            if rule["id"] == "security.dependabot_security_updates_enabled"
        )
        disabled = {"enabled": False, "paused": False}
        for name, fork, archived, ok, body, level, kind in (
            ("demo", False, False, True, {"enabled": True}, "PASS", None),
            ("demo", False, False, True, disabled, "ERROR", None),
            ("AuTopsy", True, False, True, disabled, "ERROR", None),
            ("AuTopsy", True, False, True, {"enabled": True}, "PASS", None),
            ("mirror", True, False, True, disabled, "ERROR", None),
            ("mirror", True, False, True, {"enabled": True}, "PASS", None),
            ("AuTopsy", True, True, True, disabled, "SKIP", None),
            ("AuTopsy", True, False, True, {}, "ERROR", "collection_error"),
            ("AuTopsy", True, False, False, {"message": "Forbidden"}, "ERROR", "collection_error"),
        ):
            with self.subTest(name=name, fork=fork, archived=archived, ok=ok, body=body):
                parameters = {"owner": "Ceratops-Code", "repo": name, "default_branch": "main"}
                slug = f"/repos/Ceratops-Code/{name}"
                endpoint = f"{slug}/automated-security-fixes"
                response = ApiResult(ok, "GET", endpoint, body, status=200 if ok else 403)
                repo = {"archived": archived, "fork": fork}
                repository = collect_repository({
                    ("GET", slug): ApiResult(True, "GET", slug, repo),
                    ("GET", endpoint): response,
                }, parameters, local, [rule])
                observed = {
                    "repo": repo,
                    "repository": repository,
                    "api": {rule["id"]: response.state()},
                }
                desired = {"rules": [{**rule, "endpoint": endpoint}], "contracts": [contract], "parameters": parameters}
                findings = compare_states(observed, desired)["findings"]
                self.assertEqual([(row["level"], row.get("kind")) for row in findings], [(level, kind)])
                with patch("github_contract_engine.remediations.repository.run_gh_api") as request:
                    apply_remediations(desired, findings)
                    if level == "ERROR" and kind is None:
                        request.assert_called_once_with("PUT", endpoint)
                    else:
                        request.assert_not_called()

    def test_version_updates_target_release_and_security_only_entries_use_main(self):
        from filelock import FileLock

        from tests.support.repositories import prepare_linked_worktree, run_git

        module = "github_contract_engine.collectors.local_repository"
        declaration = {"extends": ["github>owner/policy"], "includePaths": ["scripts/**"]}
        effective = {**declaration, "baseBranchPatterns": ["integ"], "schedule": ["at any time"],
                     "enabledManagers": ["npm"], "vulnerabilityAlerts": {"enabled": False},
                     "osvVulnerabilityAlerts": False, "dependencyDashboard": {"enabled": True}}
        events = [
            {"msg": "Repository config", "fileName": "renovate.json5", "config": declaration},
            {"msg": "Resolved shallow config, without merging internal presets", "visitedPresets": declaration["extends"]},
            {"msg": "Full resolved config and hostRules including presets", "config": effective, "hostRules": [{"password": "not-returned"}]},
            {"msg": "Extracted dependencies", "packageFiles": {"npm": [{"packageFile": "scripts/package.json", "deps": [
                {"depType": "engines", "depName": "node", "currentValue": ">=24 <25", "datasource": "node-version"},
            ]}]}},
        ]
        with tempfile.TemporaryDirectory() as temporary, patch.object(os, "environ", {**os.environ, "RENOVATE_GITHUB_COM_TOKEN": "fixture-preset-token"}):
            linked = pathlib.Path(temporary) / "topic"
            linked.mkdir()
            prepare_linked_worktree(linked)
            git_args = ["rev-parse", "--path-format=absolute", "--git-common-dir", "--absolute-git-dir"]
            linked_dirs = run_git(linked, *git_args)
            self.assertEqual(linked_dirs.returncode, 0, linked_dirs.stderr)
            common, private = map(pathlib.Path, linked_dirs.stdout.splitlines())
            root = common.parent
            cache = run_git(root, *git_args)
            self.assertEqual(cache.returncode, 0, cache.stderr)
            config = root / "renovate.json5"
            config.write_text('// JSON5 belongs to Renovate\n{extends: ["github>owner/policy"],}', encoding="utf-8")
            successful = subprocess.CompletedProcess(["renovate"], 0, "\n".join(json.dumps(event) for event in events), "")
            with patch(module + ".shutil.which", return_value="npm"), patch(module + ".subprocess.run", side_effect=[cache, successful] * 2) as command:
                first = read_renovate_configuration(root)
                second = read_renovate_configuration(root)
            self.assertEqual(command.call_args_list[0].args[0], ["git", *git_args])
            self.assertEqual(first, second)
            self.assertEqual(first["status"], "ok")
            self.assertEqual(first["declarations"]["renovate.json5"], declaration)
            self.assertEqual(first["effective_settings"]["baseBranchPatterns"], ["integ"])
            self.assertEqual(first["dependency_files"], ["scripts/package.json"])
            self.assertEqual(first["dependencies"][0]["depName"], "node")
            self.assertNotIn("not-returned", json.dumps(first))
            self.assertIn("--platform=local", command.call_args.args[0])
            self.assertIn("--dry-run=extract", command.call_args.args[0])
            self.assertIn("--allow-scripts=false", command.call_args.args[0])
            self.assertEqual(command.call_args.kwargs["env"]["RENOVATE_BINARY_SOURCE"], "global")
            self.assertEqual(command.call_args.kwargs["env"]["RENOVATE_GITHUB_COM_TOKEN"], "fixture-preset-token")
            self.assertNotIn("fixture-preset-token", json.dumps(first))
            with patch.object(os, "environ", {**os.environ, "RENOVATE_GITHUB_COM_TOKEN": "", "GH_TOKEN": "", "GITHUB_TOKEN": ""}), \
                    patch(module + ".shutil.which", return_value="tool"), \
                    patch(module + ".subprocess.run", side_effect=[cache,
                        subprocess.CompletedProcess(["gh"], 0, "private-preset-token\n", ""), successful] * 2) as authenticated:
                for _ in range(2):
                    authenticated_result = read_renovate_configuration(root)
                    self.assertEqual(authenticated_result["status"], "ok")
                    self.assertNotIn("private-preset-token", json.dumps(authenticated_result))
                self.assertEqual(authenticated.call_args.kwargs["env"]["RENOVATE_GITHUB_COM_TOKEN"], "private-preset-token")
                self.assertEqual(authenticated.call_args_list[1].args[0][1:], ["auth", "token", "--hostname", "github.com"])
            self.assertEqual(config.read_text(), '// JSON5 belongs to Renovate\n{extends: ["github>owner/policy"],}')
            cache_root = common / "ceratops/renovate-cache"
            global_config = cache_root / "primary/global-config.json"
            self.assertTrue(global_config.is_file())
            linked_config = linked / config.name
            linked_config.write_bytes(config.read_bytes())
            linked_cache = cache_root / "worktree-topic"
            private_contents = set(private.rglob("*"))
            with patch(module + ".shutil.which", return_value="npm"), patch(
                module + ".subprocess.run", side_effect=[linked_dirs, successful, cache, successful],
            ) as switch_checkouts:
                self.assertEqual(read_renovate_configuration(linked)["status"], "ok")
                git_call, native_call = switch_checkouts.call_args_list
                self.assertEqual(git_call.args[0], ["git", *git_args])
                self.assertEqual(git_call.kwargs["cwd"], linked.resolve())
                self.assertEqual(native_call.kwargs["env"]["RENOVATE_CONFIG_FILE"], (linked_cache / "global-config.json").as_posix())
                self.assertEqual(native_call.kwargs["env"]["RENOVATE_BASE_DIR"], linked_cache.as_posix())
                self.assertEqual(native_call.kwargs["env"]["RENOVATE_CACHE_DIR"], (linked_cache / "cache").as_posix())
                self.assertEqual(read_renovate_configuration(root)["status"], "ok")
            self.assertTrue((linked_cache / "global-config.json").is_file())
            self.assertEqual(set(private.rglob("*")), private_contents)
            unrelated = cache_root / "unrelated"
            unrelated.mkdir()
            linked_config.unlink()
            removed = run_git(root, "worktree", "remove", str(linked))
            self.assertEqual(removed.returncode, 0, removed.stderr)
            with patch(module + ".shutil.which", return_value="npm"), patch(
                module + ".subprocess.run", side_effect=[cache, successful] * 2,
            ):
                with FileLock(str(linked_cache / "configuration.lock")):
                    self.assertEqual(read_renovate_configuration(root)["status"], "ok")
                    self.assertTrue(linked_cache.is_dir())
                self.assertEqual(read_renovate_configuration(root)["status"], "ok")
            self.assertFalse(linked_cache.exists())
            self.assertTrue(unrelated.is_dir())
            for boundary in ("before_replace", "after_replace"):
                global_config.unlink(missing_ok=True)
                error = OSError("interrupted config publication")
                with patch(module + ".shutil.which", return_value="npm"), patch(
                    module + ".subprocess.run", side_effect=[cache, error],
                ), patch(module + ".os.replace", wraps=os.replace, side_effect=error if boundary == "before_replace" else None):
                    interrupted = read_renovate_configuration(root)
                self.assertEqual(interrupted["status"], "blocked")
                self.assertIn("interrupted config publication", str(interrupted))
                self.assertEqual(global_config.exists(), boundary == "after_replace")
                self.assertFalse(global_config.with_name(".global-config.tmp").exists())
                with patch(module + ".shutil.which", return_value="npm"), patch(module + ".subprocess.run", side_effect=[cache, successful]):
                    self.assertEqual(read_renovate_configuration(root)["status"], "ok")
            for problem in (OSError("git could not start"), subprocess.TimeoutExpired(["git"], 30, stderr="timed out")):
                with patch(module + ".shutil.which", return_value="npm"), patch(module + ".subprocess.run", side_effect=problem):
                    failed_cache = read_renovate_configuration(root)
                self.assertEqual(failed_cache["status"], "blocked")
                self.assertTrue(failed_cache["command_failure"]["command"])
            failures = [
                subprocess.CompletedProcess(["renovate"], 1, "preset cannot load", "native failure"),
                subprocess.CompletedProcess(["renovate"], 0, "{}", ""),
                subprocess.CompletedProcess(["renovate"], 0, "\n".join(json.dumps(event) for event in events[1:]), ""),
                subprocess.CompletedProcess(["renovate"], 0, successful.stdout + '\n' + json.dumps({"level": 50, "msg": "extraction failed"}), ""),
                subprocess.CompletedProcess(["renovate"], 0, successful.stdout + '\n' + json.dumps({
                    "level": 40, "msg": "Repository has invalid config", "err": {"validationError": "Private preset access denied"}}), ""),
                subprocess.TimeoutExpired(["renovate"], 180, output="partial output", stderr="lookup failed"),
            ]
            for failure in failures:
                with self.subTest(failure=type(failure).__name__), patch(module + ".shutil.which", return_value="npm"), patch(module + ".subprocess.run", side_effect=[cache, failure, cache, successful]):
                    failed = read_renovate_configuration(root)
                    self.assertEqual(failed["status"], "blocked")
                    self.assertTrue(failed["errors"])
                    self.assertIn("--dry-run=extract", failed["command_failure"]["command"])
                    self.assertIn("stderr", failed["command_failure"])
                    self.assertEqual(read_renovate_configuration(root)["status"], "ok")
            with patch(module + ".read_renovate_configuration", return_value=first):
                local = self.facts({"renovate.json5": config.read_text(), "requirements.txt": "pytest"}, [])
            self.assertEqual(local["renovate"], first)
            observed = collect_repository({}, {"owner": "example", "repo": "demo", "default_branch": "main"}, local, [])
            self.assertEqual(observed["content"]["dependency_updates"]["renovate"], first)

        owned = {**first, "config_paths": ["renovate.json"], "declarations": {"renovate.json": {
            "includePaths": ["scripts/**"], "forkProcessing": "enabled",
        }}}
        local_scope = {"files": ["scripts/package.json", "upstream/package.json", "native/conanfile.py"],
                       "renovate": owned, "dependabot": {"ecosystems": {"npm": ["scripts/package.json", "upstream/package.json"]}}}
        scoped = collect_dependency_coverage(local_scope, is_fork=True)
        self.assertEqual(scoped["owned_files"], ["scripts/package.json"])
        self.assertTrue(scoped["ownership_known"])
        self.assertEqual(scoped["uncovered_dependency_sources"], [])
        self.assertEqual(scoped["policy_errors"], [])
        self.assertEqual(scoped["schedule_errors"], [])
        limited = {**owned, "effective_settings": {**effective, "schedule": ["on monday"]}}
        drift = collect_dependency_coverage({**local_scope, "renovate": limited}, is_fork=True)
        self.assertIn("at any time", drift["schedule_errors"][0])
        limited = {**owned, "effective_settings": {**effective, "packageRules": [{"enabled": True}, {"schedule": ["on friday"]}]}}
        drift = collect_dependency_coverage({**local_scope, "renovate": limited}, is_fork=True)
        self.assertEqual(drift["schedule_errors"], ["renovate.json: packageRules[2] restricts the Renovate schedule"])
        for scope in [[], "scripts/**", ["!upstream/**"], ["../outside"]]:
            broken = {**owned, "declarations": {"renovate.json": {"forkProcessing": "enabled", "includePaths": scope}}}
            scoped = collect_dependency_coverage({**local_scope, "renovate": broken}, is_fork=True)
            self.assertFalse(scoped["ownership_known"])
            self.assertTrue(scoped["policy_errors"])
        manual = collect_dependency_coverage({"files": ["native/conanfile.py"], "renovate": {"status": "not_configured"}})
        self.assertEqual(manual["uncovered_dependency_sources"], ["native/conanfile.py"])
        config_only = collect_dependency_coverage({"files": ["default.json"], "renovate": {"status": "not_configured"}})
        self.assertEqual(config_only["config_errors"], [])
        self.assertEqual(config_only["policy_errors"], [])

        # A central-only installation uses the owner policy whether a local
        # config exists or not. An ignored local file may even be malformed.
        import base64
        from types import SimpleNamespace

        shared = {"requireConfig": "ignored", "enabledManagers": ["pyenv"], "packageRules": [{"matchManagers": ["pyenv"], "enabled": True}]}
        response = SimpleNamespace(ok=True, data={"content": base64.b64encode(json.dumps(shared).encode()).decode()})
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            (root / ".python-version").write_text("3.13.4")
            subprocess.run(["git", "add", ".python-version"], cwd=root, check=True)
            with patch(module + ".run_gh_api", return_value=response), patch(module + ".subprocess.run") as probe:
                for local_present in (False, True):
                    if local_present:
                        (root / "renovate.json").write_text("this is deliberately invalid")
                    central = read_renovate_configuration(root, repository="RomanOstr/example", is_fork=False)
                    self.assertEqual(central["status"], "ok", central["errors"])
                    self.assertEqual(central["ignored_local_configs"], ["renovate.json"] if local_present else [])
                    self.assertTrue(central["central_only"])
                    self.assertEqual(central["mode"], "hosted")
                    self.assertEqual(collect_dependency_coverage({"files": [".python-version"], "renovate": central})["uncovered_dependency_sources"], [])
                probe.assert_not_called()

        version_entry = self.entry("pip", directory="/")
        security_entry = {**version_entry, "open-pull-requests-limit": 0}
        files = {"requirements.txt": "pytest"}
        facts = self.coverage(files, [version_entry])
        self.assertEqual(len(facts["version_update_target_errors"]), 1)
        facts = self.coverage(files, [
            {**version_entry, "target-branch": "integ"}, security_entry,
        ])
        self.assertEqual(facts["version_update_target_errors"], [])
        self.assertEqual(facts["missing_manifest_directories"], [])

    def test_native_renovate_dependency_coverage(self):
        """Run the pinned dependency readers on staged files in a local Git repository."""
        with tempfile.TemporaryDirectory() as temporary:
            native = pathlib.Path(temporary)
            subprocess.run(["git", "init", "--quiet", str(native)], check=True)
            config = native / "renovate.json5"
            config.write_text('{extends: ["config:recommended"], schedule: ["at any time"], enabledManagers: ["npm", "rust-toolchain", "cargo", "conan"],}', encoding="utf-8")
            (native / "package.json").write_text(json.dumps({"name": "native-reader-test", "private": True, "engines": {"node": ">=24 <25"}, "dependencies": {"is-number": "7.0.0"}}), encoding="utf-8")
            (native / "rust-toolchain.toml").write_text('[toolchain]\nchannel="1.87.0"\n', encoding="utf-8")
            (native / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n[dependencies]\nserde="1.0.0"\n', encoding="utf-8")
            (native / "conanfile.py").write_text('from conan import ConanFile\nclass Project(ConanFile):\n    def requirements(self):\n        self.requires("ffmpeg/8.1.2")\n        self.requires("zlib/1.3.1")\n', encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=native, check=True)
            for _ in range(2):
                actual = read_renovate_configuration(native)
                self.assertEqual(actual["status"], "ok", actual["errors"])
                self.assertEqual(actual["effective_settings"]["schedule"], ["at any time"])
                discovered = {(dep["manager"], dep.get("depName")) for dep in actual["dependencies"]}
                self.assertTrue({("npm", "node"), ("npm", "is-number"), ("rust-toolchain", "rust"),
                                 ("cargo", "serde"), ("conan", "ffmpeg"), ("conan", "zlib")} <= discovered, discovered)
            config.write_text('{extends: ["not-a-real-preset-for-this-test"],}', encoding="utf-8")
            failed = read_renovate_configuration(native)
            self.assertEqual(failed["status"], "blocked")
            self.assertTrue(failed["errors"])

        # The weekly review can read the ignored config paths directly on
        # GitHub even when this machine has no checkout for the repository.
        import base64
        from types import SimpleNamespace

        module = "github_contract_engine.collectors.local_repository"
        policy: dict[str, object] = {"requireConfig": "ignored", "baseBranchPatterns": ["integ"], "schedule": ["at any time"]}
        inherited = SimpleNamespace(ok=True, data={"content": base64.b64encode(json.dumps(policy).encode()).decode()})
        remote = {"f0": {"__typename": "Blob"}, "f13": {"__typename": "Blob", "text": '{"renovate":{"extends":["ignored"]}}'}}
        response = SimpleNamespace(ok=True, data={"data": {"repository": remote}})
        with patch(module + ".run_gh_api", return_value=inherited), patch(module + ".run_gh_graphql", return_value=response) as files, patch(module + ".subprocess.run") as local:
            first = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True)
            self.assertEqual(first["ignored_local_configs"], ["renovate.json", "package.json"])
            self.assertEqual(first["effective_settings"], {"baseBranchPatterns": ["integ"], "schedule": ["at any time"]})
            self.assertEqual(first["status"], "ok")
            self.assertIn('object(expression: "HEAD:renovate.json") { __typename }', files.call_args.args[0])
            defaults: dict[str, dict[str, object]] = {
                "new-default": {"managerFilePatterns": ["project.new"]},
                "new-opt-in": {"managerFilePatterns": []},
                "disabled-default": {"enabled": False, "managerFilePatterns": ["project.disabled"]},
            }
            remote["db0"] = {"text": "version: 2\nupdates:\n- {package-ecosystem: cargo, directory: /, target-branch: integ, schedule: {interval: weekly}}\n- {package-ecosystem: npm, directory: /, open-pull-requests-limit: 0, schedule: {interval: weekly}}"}
            settings: dict[str, str] = {}
            active = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True,
                                                 manager_defaults=defaults, dependabot_files=settings)
            self.assertEqual(active["inactive_managers"], ["disabled-default", "new-opt-in"])
            self.assertEqual(settings, {".github/dependabot.yml": remote["db0"]["text"]})
            self.assertNotIn("updates:", json.dumps(active))
            policy.update({"disabled-default": {"enabled": True}, "new-opt-in": {"managerFilePatterns": ["*.new"]},
                           "packageRules": [{"matchManagers": ["cargo"], "schedule": ["on monday"]}]})
            inherited.data["content"] = base64.b64encode(json.dumps(policy).encode()).decode()
            active = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True, manager_defaults=defaults)
            self.assertEqual(active["inactive_managers"], [])
            issues = collect_dependency_coverage({"files": [], "renovate": active})["schedule_errors"]
            self.assertEqual(issues, ["Ceratops-Code/renovate-config/org-inherited-config.json: packageRules[1] restricts the Renovate schedule"])
            policy["enabledManagers"] = ["new-opt-in", "disabled-default"]
            inherited.data["content"] = base64.b64encode(json.dumps(policy).encode()).decode()
            remote["db0"]["text"] = "invalid: ["
            active = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True,
                                                 manager_defaults=defaults, dependabot_files=settings)
            self.assertEqual(active["inactive_managers"], ["new-default"])
            self.assertEqual(settings[".github/dependabot.yml"], "invalid: [")
            self.assertTrue(collect_dependency_coverage(None, repository="Ceratops-Code/AuTopsy", configuration=active,
                            dependabot_files=settings, issues=[])["config_errors"])
            policy["enabledManagers"] = "invalid"
            inherited.data["content"] = base64.b64encode(json.dumps(policy).encode()).decode()
            bad_settings = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True, manager_defaults=defaults)
            self.assertIn("unexpected format", bad_settings["manager_coverage_error"])
            remote.clear()
            second = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True)
            self.assertEqual(second["ignored_local_configs"], [])
            self.assertEqual(second["effective_settings"], first["effective_settings"])
            files.return_value = SimpleNamespace(ok=False, message="GitHub access denied")
            denied = read_renovate_configuration(None, repository="Ceratops-Code/AuTopsy", is_fork=True)
            self.assertEqual(denied["errors"], ["GitHub access denied"])
            local.assert_not_called()
