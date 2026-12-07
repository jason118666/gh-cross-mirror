import base64
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import mirror_to_gitcode as mirror


class APITests(unittest.TestCase):
    def test_only_404_means_missing(self):
        api = mirror.API("https://example.test", "secret")
        for status in (401, 403, 418, 429):
            with self.subTest(status=status), patch.object(mirror.time, "sleep"), patch.object(
                mirror, "urlopen", side_effect=HTTPError("", status, "", {}, io.BytesIO())
            ) as request:
                with self.assertRaises(mirror.StopRun):
                    api.request("/repo", missing_ok=True)
                self.assertEqual(request.call_count, 1)
        with patch.object(mirror.time, "sleep"), patch.object(
            mirror, "urlopen", side_effect=HTTPError("", 404, "", {}, io.BytesIO())
        ):
            self.assertIsNone(api.request("/repo", missing_ok=True))

    def test_creation_is_not_retried(self):
        with patch.object(mirror.time, "sleep"), patch.object(
            mirror, "urlopen", side_effect=HTTPError("", 503, "", {}, io.BytesIO())
        ) as request:
            with self.assertRaises(RuntimeError):
                mirror.API("https://example.test", "secret").request("/repo", "POST", {})
            self.assertEqual(request.call_count, 1)

    def test_creation_error_preserves_reason_without_credentials(self):
        payload = {"message": "path has already been taken", "errors": {"path": ["taken"]},
                   "error": "Bearer other-secret https://example.test/?token=url-secret api-secret env-secret",
                   "request": {"password": "must-not-print"}}
        error = HTTPError("", 400, "", {}, io.BytesIO(json.dumps(payload).encode()))
        with patch.dict(os.environ, {"GH_PAT": "env-secret"}), patch.object(mirror.time, "sleep"), patch.object(
            mirror, "urlopen", side_effect=error
        ) as request:
            with self.assertRaises(mirror.APIError) as caught:
                mirror.API("https://example.test", "api-secret").request(
                    "/user/repos?access_token=query-secret", "POST", {"name": "demo"}
                )
        message = str(caught.exception)
        self.assertIn("POST /user/repos", message)
        self.assertIn("path has already been taken", message)
        self.assertIn('"path": ["taken"]', message)
        for secret in ("api-secret", "env-secret", "other-secret", "url-secret", "query-secret", "must-not-print"):
            self.assertNotIn(secret, message)
        self.assertEqual(request.call_count, 1)

    def test_invalid_or_large_error_body_keeps_status(self):
        for body in (b"", b"<html>gateway failure</html>", b"[]", b'{"message":"' + b"x" * 20000):
            with self.subTest(body=body[:30]), patch.object(mirror.time, "sleep"), patch.object(
                mirror, "urlopen", side_effect=HTTPError("", 400, "", {}, io.BytesIO(body))
            ):
                with self.assertRaisesRegex(mirror.APIError, "HTTP 400"):
                    mirror.API("https://example.test", "secret").request("/user/repos", "POST", {})

    def test_pagination(self):
        api = mirror.API("https://example.test", "secret")
        with patch.object(api, "request", side_effect=[[{}] * 100, [{"name": "last"}]]) as request:
            self.assertEqual(len(list(api.pages("/repos?type=owner"))), 101)
            self.assertIn("&per_page=100&page=2", request.call_args.args[0])

    def test_target_ownership_and_visibility(self):
        source = "https://github.com/alice/demo"
        target = {"homepage": source, "description": mirror.MARKER + source, "private": False}
        mirror.check_target(target, source, False)
        with self.assertRaises(RuntimeError):
            mirror.check_target(target, source, True)
        with self.assertRaises(RuntimeError):
            mirror.check_target({**target, "description": "unrelated"}, source, False)
        with self.assertRaises(RuntimeError):
            mirror.check_target({**target, "private": "false"}, source, False)

    def test_dry_run_includes_forks_without_writing(self):
        repos = [{"id": index, "owner": {"login": "alice"}, "name": name, "private": False, "fork": fork}
                 for index, (name, fork) in enumerate((("original", False), ("forked", True)))]
        calls = []

        def request(api, path, method="GET", data=None, missing_ok=False):
            calls.append((path, method))
            return {"login": "alice"} if path == "/user" else None

        with patch.dict(os.environ, {"GH_OWNER": "alice", "GC_NAMESPACE": "alice",
                                    "GC_TOKEN": "secret", "DRY_RUN": "true"}, clear=True), patch.object(
            mirror.API, "request", request
        ), patch.object(mirror.API, "pages", lambda api, path: iter(repos if "github" in api.base else [])), patch.object(mirror, "git") as git:
            self.assertEqual(mirror.run(), 0)
            self.assertFalse(any(path.startswith("/repos/alice/") for path, _ in calls))
            self.assertTrue(all(method == "GET" for _, method in calls))
            git.assert_not_called()

    def test_create_limit_and_private_visibility_gate(self):
        for private in (False, True):
            with self.subTest(private=private):
                repos = [{"id": index, "owner": {"login": "alice"}, "name": name,
                          "private": private, "fork": False} for index, name in enumerate(("one", "two"))]
                created = {}

                def request(api, path, method="GET", data=None, missing_ok=False):
                    if path == "/user":
                        return {"login": "alice"}
                    if method == "POST":
                        created[data["name"]] = data
                        return data
                    name = path.rsplit("/", 1)[-1]
                    if name not in created:
                        return None
                    # 模拟平台错误地把私有仓库创建为公开，必须阻止代码上传。
                    return {**created[name], "private": False}

                variables = {"GH_OWNER": "alice", "GC_NAMESPACE": "alice", "GC_TOKEN": "secret",
                             "GH_PAT": "secret", "DRY_RUN": "false", "MAX_NEW_REPOS": "1",
                             "INCLUDE_PRIVATE": str(private).lower()}
                with patch.dict(os.environ, variables, clear=True), patch.object(mirror.API, "request", request), patch.object(
                    mirror.API, "pages", lambda api, path: iter(repos if "github" in api.base else [])
                ), patch.object(mirror, "git"), patch.object(mirror.time, "sleep"), patch.object(
                    mirror, "sync_repo", return_value="synced"
                ) as sync:
                    self.assertEqual(mirror.run(), 1 if private else 0)
                    self.assertEqual(list(created), ["one"])
                    self.assertEqual(created["one"]["public"], 0 if private else 1)
                    self.assertEqual(sync.call_count, 0 if private else 1)


class NameMapTests(unittest.TestCase):
    def test_numeric_identity_cannot_match_another_repo_or_mixed_markers(self):
        source = "https://github.com/alice/demo-vps"
        identity = "https://api.github.com/repositories/1"
        target = {"homepage": identity, "description": mirror.MARKER + identity, "private": False}
        mirror.check_target(target, source, False, identity)
        for updates in ({"homepage": "https://api.github.com/repositories/2"},
                        {"description": mirror.MARKER + source}, {"private": True}):
            with self.subTest(updates=updates), self.assertRaises(RuntimeError):
                mirror.check_target({**target, **updates}, source, False, identity)
        with self.assertRaises(RuntimeError):
            mirror.check_target(target, source, False)

    def test_invalid_files_and_colliding_paths_are_rejected(self):
        repos = [{"name": "source"}, {"name": "existing"}]
        for raw in ('bad json', '[]', '{"source":null}', '{"source":"../bad"}',
                    '{"source":"existing"}', '{"source":"EXISTING"}',
                    '{"source":"one","SOURCE":"two"}'):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temporary:
                mapping = Path(temporary) / "repo-name-map.json"
                mapping.write_text(raw, encoding="utf-8")
                with patch.object(mirror, "NAME_MAP_FILE", mapping), self.assertRaises(ValueError):
                    mirror.repo_name_map(repos)
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            mirror, "NAME_MAP_FILE", Path(temporary) / "missing.json"
        ), self.assertRaises(ValueError):
            mirror.repo_name_map(repos)

    def test_creation_uses_alias_and_numeric_identity_without_changing_source(self):
        repo = {"id": 1, "owner": {"login": "alice"}, "name": "demo-vps", "private": False}
        source = "https://github.com/alice/demo-vps"
        identity = "https://api.github.com/repositories/1"
        calls = []

        def request(api, path, method="GET", data=None, missing_ok=False):
            calls.append((path, method, data))
            if path == "/user":
                return {"login": "alice"}
            if method == "POST":
                return data
            self.assertEqual(path, "/repos/alice/demo")
            return {"homepage": identity, "description": mirror.MARKER + identity, "private": False}

        with tempfile.TemporaryDirectory() as temporary:
            mapping = Path(temporary) / "repo-name-map.json"
            mapping.write_text('{"demo-vps":"demo"}', encoding="utf-8")
            with patch.object(mirror, "NAME_MAP_FILE", mapping), patch.dict(
                os.environ, {"GH_OWNER": "alice", "GC_NAMESPACE": "alice", "GC_TOKEN": "secret",
                             "DRY_RUN": "false"}, clear=True
            ), patch.object(mirror.API, "request", request), patch.object(
                mirror.API, "pages", lambda api, path: iter([repo] if "github" in api.base else [])
            ), patch.object(mirror, "git"), patch.object(mirror.time, "sleep"), patch.object(
                mirror, "sync_repo", return_value="synced"
            ) as sync, patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(mirror.run(), 0)
                payload = next(data for _, method, data in calls if method == "POST")
                self.assertEqual((payload["name"], payload["path"]), ("demo", "demo"))
                self.assertEqual(payload["homepage"], identity)
                self.assertEqual(payload["description"], mirror.MARKER + identity)
                self.assertEqual(sync.call_args.args[:2], (source + ".git", "https://gitcode.com/alice/demo.git"))


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.variables = {"GH_OWNER": "alice", "GC_NAMESPACE": "alice", "GC_TOKEN": "secret",
                          "DRY_RUN": "false", "MAX_SYNC_REPOS": "2"}
        self.repos = [{"id": i, "owner": {"login": "alice"}, "name": f"repo{i}",
                       "private": False, "fork": True, "pushed_at": "first", "updated_at": "first",
                       "default_branch": "main"} for i in range(3)]
        self.targets = [{"id": i + 10, "full_name": f"alice/repo{i}", "private": False,
                         "homepage": f"https://github.com/alice/repo{i}",
                         "description": mirror.MARKER + f"https://github.com/alice/repo{i}"}
                        for i in range(3)]
        with patch.dict(os.environ, {}, clear=True):
            self.state = mirror.SyncState("alice", "alice")
        self.requests = []
        self.details = {}

    def execute(self, effect=None):
        def request(api, path, method="GET", data=None, missing_ok=False):
            self.requests.append((api.base, path, method))
            if path == "/user":
                return {"login": "alice"}
            if path.startswith("/repos/alice/"):
                name = path.rsplit("/", 1)[-1]
                if name in self.details:
                    return self.details[name]
                return next(row for row in self.targets if row["full_name"] == "alice/" + name)
            raise AssertionError(f"不应逐仓查询：{path}")

        with patch.dict(os.environ, self.variables, clear=True), patch.object(
            mirror, "SyncState", return_value=self.state
        ), patch.object(mirror.API, "request", request), patch.object(
            mirror.API, "pages", lambda api, path: iter(self.repos if "github" in api.base else self.targets)
        ), patch.object(mirror, "git"), patch.object(
            mirror, "sync_repo", side_effect=effect, return_value="synced"
        ) as sync:
            code = mirror.run()
            self.synced_targets = [call.args[1] for call in sync.call_args_list]
            return code, [call.args[0] for call in sync.call_args_list]

    def test_mapped_target_uses_original_source_and_resumes_without_recreating(self):
        self.repos = self.repos[:1]
        self.targets = [{**self.targets[0], "full_name": "alice/backup"}]
        # 列表信息不完整时，详情也必须查映射后的路径。
        self.details["backup"] = dict(self.targets[0])
        self.targets[0].update({"homepage": "", "description": None})
        with tempfile.TemporaryDirectory() as temporary:
            mapping = Path(temporary) / "repo-name-map.json"
            mapping.write_text('{"repo0":"backup"}', encoding="utf-8")
            with patch.object(mirror, "NAME_MAP_FILE", mapping), patch("sys.stdout", new=io.StringIO()) as output:
                code, sources = self.execute()
                self.assertEqual(code, 0)
                self.assertEqual(sources, ["https://github.com/alice/repo0.git"])
                self.assertEqual(self.synced_targets, ["https://gitcode.com/alice/backup.git"])
                self.assertIn("repo0 → backup", output.getvalue())
                self.assertTrue(any(path == "/repos/alice/backup" for _, path, _ in self.requests))
                self.assertEqual(self.execute(), (0, []))

    def test_mapped_target_still_rejects_unmanaged_or_wrong_visibility(self):
        self.repos = self.repos[:1]
        self.targets = [{**self.targets[0], "full_name": "alice/backup"}]
        with tempfile.TemporaryDirectory() as temporary:
            mapping = Path(temporary) / "repo-name-map.json"
            mapping.write_text('{"repo0":"backup"}', encoding="utf-8")
            with patch.object(mirror, "NAME_MAP_FILE", mapping):
                for updates in ({"description": "unrelated"}, {"private": True}):
                    with self.subTest(updates=updates), patch("sys.stdout", new=io.StringIO()):
                        original = dict(self.targets[0])
                        self.targets[0].update(updates)
                        self.assertEqual(self.execute(), (1, []))
                        self.targets[0] = original

    def test_numeric_mapped_target_allows_preview_sync_and_unchanged_skip(self):
        self.repos = self.repos[:1]
        identity = "https://api.github.com/repositories/0"
        self.targets = [{**self.targets[0], "full_name": "alice/backup", "homepage": identity,
                         "description": mirror.MARKER + identity}]
        with tempfile.TemporaryDirectory() as temporary:
            mapping = Path(temporary) / "repo-name-map.json"
            mapping.write_text('{"repo0":"backup"}', encoding="utf-8")
            with patch.object(mirror, "NAME_MAP_FILE", mapping), patch("sys.stdout", new=io.StringIO()):
                self.variables["DRY_RUN"] = "true"
                self.assertEqual(self.execute(), (0, []))
                self.assertEqual(self.state.data["repos"], {})
                self.variables["DRY_RUN"] = "false"
                self.assertEqual(self.execute(), (0, ["https://github.com/alice/repo0.git"]))
                self.assertEqual(self.synced_targets, ["https://gitcode.com/alice/backup.git"])
                self.assertEqual(self.execute(), (0, []))

    def test_batch_resumes_and_unchanged_repos_skip_git(self):
        self.assertEqual(len(self.execute()[1]), 2)
        self.assertEqual(self.execute()[1], ["https://github.com/alice/repo2.git"])
        self.assertEqual(self.execute()[1], [])
        self.assertEqual(len(self.state.data["repos"]), 3)
        self.assertTrue(all(path == "/user" for _, path, _ in self.requests))

    def test_only_changed_repo_is_selected(self):
        self.variables["MAX_SYNC_REPOS"] = "10"
        self.execute()
        self.repos[1]["pushed_at"] = "second"
        self.assertEqual(self.execute()[1], ["https://github.com/alice/repo1.git"])

    def test_failed_work_remains_pending_and_does_not_starve_other_work(self):
        code, urls = self.execute([RuntimeError("test failure"), "synced"])
        self.assertEqual(code, 1)
        self.assertTrue(self.state.data["repos"]["0"]["pending"])
        self.assertNotIn("source", self.state.data["repos"]["0"])
        code, urls = self.execute()
        self.assertEqual(urls[0], "https://github.com/alice/repo2.git")
        self.assertFalse(self.state.data["repos"]["0"]["pending"])

    def test_periodic_audit_catches_changes_without_timestamp_update(self):
        self.variables["MAX_SYNC_REPOS"] = "10"
        self.execute()
        self.state.data["repos"]["1"]["checked"] = 1
        self.assertEqual(self.execute()[1], ["https://github.com/alice/repo1.git"])

    def test_missing_source_preserves_target_and_state(self):
        self.execute()
        self.repos = []
        self.assertEqual(self.execute()[1], [])
        self.assertEqual(len(self.targets), 3)
        self.assertEqual(len(self.state.data["repos"]), 2)

    def test_dry_run_does_not_advance_checkpoint(self):
        self.variables["DRY_RUN"] = "true"
        self.assertEqual(self.execute()[1], [])
        self.assertEqual(self.state.data["repos"], {})

    def test_target_recreation_forces_validation(self):
        self.execute()
        self.repos = self.repos[:1]
        self.targets[0]["id"] = 999
        self.targets[0]["description"] = "unrelated"
        code, urls = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(urls, [])

    def test_incomplete_list_values_use_details_once_then_skip(self):
        self.repos = self.repos[:1]
        self.details["repo0"] = dict(self.targets[0])
        self.targets[0].update({"homepage": "", "description": None})
        code, urls = self.execute()
        self.assertEqual(code, 0)
        self.assertEqual(urls, ["https://github.com/alice/repo0.git"])
        self.assertEqual(sum(path == "/repos/alice/repo0" for _, path, _ in self.requests), 1)
        self.assertEqual(self.execute()[1], [])
        self.assertEqual(sum(path == "/repos/alice/repo0" for _, path, _ in self.requests), 1)

    def test_list_and_details_both_unmanaged_are_never_adopted(self):
        self.repos = self.repos[:1]
        self.targets[0].update({"homepage": "", "description": None})
        code, urls = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(urls, [])
        self.assertTrue(self.state.data["repos"]["0"]["pending"])

    def test_details_visibility_mismatch_still_blocks_private_upload(self):
        self.repos = self.repos[:1]
        self.repos[0]["private"] = True
        self.variables.update({"INCLUDE_PRIVATE": "true", "GH_PAT": "secret"})
        code, urls = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(urls, [])

    def test_time_budget_defers_and_saves(self):
        with patch.object(self.state, "save") as save:
            code, urls = self.execute(mirror.BudgetReached("time budget"))
            self.assertEqual(code, 0)
            self.assertEqual(len(urls), 1)
            save.assert_called_once()
        self.assertTrue(self.state.data["repos"]["0"]["pending"])

    def test_limit_failure_still_checkpoints_completed_work(self):
        with patch.object(self.state, "save") as save:
            with self.assertRaises(mirror.StopRun):
                self.execute(["synced", mirror.StopRun("rate limited")])
            save.assert_called_once()
        self.assertFalse(self.state.data["repos"]["0"]["pending"])
        self.assertTrue(self.state.data["repos"]["1"]["pending"])

    def test_ten_thousand_repos_use_pages_instead_of_detail_requests(self):
        count = 10000
        sources = [{**self.repos[0], "id": i, "name": f"repo{i:05d}"} for i in range(count)]
        targets = [{**self.targets[0], "id": i, "full_name": f"alice/repo{i:05d}",
                    "homepage": f"https://github.com/alice/repo{i:05d}",
                    "description": mirror.MARKER + f"https://github.com/alice/repo{i:05d}"}
                   for i in range(count)]
        calls = []

        def request(api, path, method="GET", data=None, missing_ok=False):
            calls.append((api.base, path))
            if path == "/user":
                return {"login": "alice"}
            self.assertIn("per_page=100", path)
            page = int(path.rsplit("page=", 1)[-1])
            rows = sources if "github" in api.base else targets
            return rows[(page - 1) * 100:page * 100]

        with patch.dict(os.environ, self.variables, clear=True), patch.object(
            mirror, "SyncState", return_value=self.state
        ), patch.object(mirror.API, "request", request), patch.object(mirror, "git"), patch.object(
            mirror, "sync_repo", return_value="synced"
        ) as sync, patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(mirror.run(), 0)
        self.assertEqual(sum("github" in base for base, _ in calls), 101)
        self.assertEqual(sum("gitcode" in base for base, _ in calls), 102)
        self.assertEqual(sync.call_count, 2)

    def test_audits_get_a_slot_among_continuous_changes(self):
        repos = [{**self.repos[0], "id": i, "name": f"repo{i}"} for i in range(6)]
        targets = {r["name"]: {**self.targets[0], "id": r["id"]} for r in repos}
        last = repos[-1]
        records = {str(last["id"]): {"source": mirror.source_fingerprint(last),
                   "target": mirror.target_fingerprint(targets[last["name"]]), "checked": 1}}
        queue, _ = mirror.candidates(repos, targets, records, 10 * 86400)
        self.assertEqual(queue[4][0]["id"], last["id"])
        self.assertTrue(queue[4][1])

    def enable_upstream(self):
        self.repos = self.repos[:1]
        self.variables.update({"SYNC_FORKS": "true", "GH_PAT": "test-token"})

    def test_upstream_is_checked_even_when_our_fork_has_no_changes(self):
        self.repos = self.repos[:1]
        self.execute()
        self.enable_upstream()
        with patch.object(mirror, "sync_fork", return_value=(self.repos[0], False)) as upstream:
            code, urls = self.execute()
        upstream.assert_called_once()
        self.assertEqual(code, 0)
        self.assertEqual(urls, [])
        self.assertFalse(self.state.data["repos"]["0"]["pending"])

    def test_upstream_update_is_mirrored_in_the_same_run(self):
        self.repos = self.repos[:1]
        self.execute()
        self.enable_upstream()
        refreshed = {**self.repos[0], "pushed_at": "new-upstream-commit"}
        with patch.object(mirror, "sync_fork", return_value=(refreshed, True)):
            code, urls = self.execute()
        self.assertEqual(code, 0)
        self.assertEqual(urls, ["https://github.com/alice/repo0.git"])
        self.assertEqual(self.state.data["repos"]["0"]["source"], mirror.source_fingerprint(refreshed))

    def test_upstream_update_forces_mirror_even_if_timestamp_is_not_refreshed_yet(self):
        self.repos = self.repos[:1]
        self.execute()
        self.enable_upstream()
        with patch.object(mirror, "sync_fork", return_value=(self.repos[0], True)):
            self.assertEqual(len(self.execute()[1]), 1)

    def test_upstream_conflict_is_red_and_does_not_mirror(self):
        self.enable_upstream()
        with tempfile.TemporaryDirectory() as temporary:
            summary = Path(temporary) / "summary.md"
            self.variables["GITHUB_STEP_SUMMARY"] = str(summary)
            with patch.object(mirror, "sync_fork", side_effect=RuntimeError("上游同步冲突")):
                code, urls = self.execute()
            report = summary.read_text(encoding="utf-8")
        self.assertEqual(code, 1)
        self.assertEqual(urls, [])
        self.assertTrue(self.state.data["repos"]["0"]["pending"])
        self.assertIn("结果：失败", report)
        self.assertIn("上游失败 1", report)
        self.assertIn("GitCode：未完成", report)

    def test_upstream_preview_performs_no_write(self):
        self.enable_upstream()
        self.variables["DRY_RUN"] = "true"
        with patch.object(mirror, "sync_fork") as upstream:
            code, urls = self.execute()
        upstream.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(urls, [])
        self.assertEqual(self.state.data["repos"], {})

    def test_fork_periodic_audit_is_not_lost_by_upstream_noop_optimization(self):
        self.repos = self.repos[:1]
        self.execute()
        self.enable_upstream()
        self.state.data["repos"]["0"]["checked"] = 1
        with patch.object(mirror, "sync_fork", return_value=(self.repos[0], False)):
            self.assertEqual(len(self.execute()[1]), 1)

    def test_original_and_archived_repos_are_not_upstream_written(self):
        self.enable_upstream()
        for fields in ({"fork": False}, {"archived": True}):
            self.state.data["repos"].clear()
            self.repos[0].update({"fork": True, "archived": False})
            self.repos[0].update(fields)
            with patch.object(mirror, "sync_fork") as upstream:
                self.execute()
            upstream.assert_not_called()

    def test_upstream_success_but_gitcode_failure_is_not_reported_as_success(self):
        self.repos = self.repos[:1]
        self.execute()
        old_source = self.state.data["repos"]["0"]["source"]
        self.enable_upstream()
        refreshed = {**self.repos[0], "pushed_at": "upstream-new"}
        with tempfile.TemporaryDirectory() as temporary:
            summary = Path(temporary) / "summary.md"
            self.variables["GITHUB_STEP_SUMMARY"] = str(summary)
            with patch.object(mirror, "sync_fork", return_value=(refreshed, True)):
                code, _ = self.execute(RuntimeError("GitCode push failed"))
            report = summary.read_text(encoding="utf-8")
        self.assertEqual(code, 1)
        self.assertIn("结果：失败", report)
        self.assertIn("上游更新 1", report)
        self.assertIn("上游失败 0", report)
        self.assertIn("GitCode：未完成", report)
        self.assertEqual(self.state.data["repos"]["0"]["source"], old_source)
        self.assertTrue(self.state.data["repos"]["0"]["pending"])

    def test_fork_becoming_private_is_not_uploaded_to_public_target(self):
        self.enable_upstream()
        with patch.object(mirror, "sync_fork", return_value=({**self.repos[0], "private": True}, True)):
            code, urls = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(urls, [])

    def test_upstream_requires_pat_before_any_mutation(self):
        self.variables["SYNC_FORKS"] = "true"
        with patch.dict(os.environ, self.variables, clear=True), patch.object(mirror.API, "request") as request:
            with self.assertRaisesRegex(ValueError, "GH_PAT"):
                mirror.run()
            request.assert_not_called()


class GitLabTests(unittest.TestCase):
    def setUp(self):
        self.variables = {
            "GH_OWNER": "alice", "GH_PAT": "github-secret", "SYNC_FORKS": "true",
            "GL_NAMESPACE": "backup", "GL_TOKEN": "gitlab-secret", "DRY_RUN": "false",
            "SOURCE_WINS_REPOS": "own",
        }
        self.repos = [
            {"id": index, "name": name, "owner": {"login": "alice"}, "fork": name == "fork",
             "default_branch": "main", "private": False, "pushed_at": "first"}
            for index, name in enumerate(("fork", "own"))
        ]
        self.projects = {
            repo["name"]: {
                "id": repo["id"] + 100, "path_with_namespace": "backup/" + repo["name"],
                "description": f"{mirror.MARKER}https://github.com/alice/{repo['name']}",
                "visibility": "public",
            } for repo in self.repos
        }
        with patch.dict(os.environ, {}, clear=True):
            self.state = mirror.SyncState("alice", "backup", branch=mirror.GITLAB_STATE_BRANCH)
        self.conflict = True
        self.events = []

    def execute(self):
        def request(api, path, method="GET", data=None):
            self.events.append((api.base, path, method, data))
            if path == "/user":
                return {"login": "alice"} if "github" in api.base else {"username": "backup"}
            if path == "/repos/alice/fork/merge-upstream" and method == "POST":
                self.assertEqual(data, {"branch": "main"})
                if self.conflict:
                    raise mirror.APIError(method, 409)
                return {"merge_type": "merge"}
            if path == "/repos/alice/fork" and method == "GET":
                return {**self.repos[0], "pushed_at": "merged"}
            if path.startswith("/projects/backup%2F") and method == "GET":
                return self.projects[path.split("%2F")[1]]
            if path == "/projects" and method == "POST":
                name = data["path"]
                self.projects[name] = {
                    "id": 200, "path_with_namespace": "backup/" + name,
                    "description": data["description"], "visibility": data["visibility"],
                }
                return self.projects[name]
            self.fail(f"Unexpected request: {api.base} {method} {path}")

        def pages(api, path):
            if "github" in api.base:
                return iter(self.repos)
            self.assertEqual(path, "/projects?owned=true")
            return iter(self.projects.values())

        def backup(source, target, env, source_wins):
            self.assertFalse(source_wins)
            self.assertEqual(env["DESTINATION_HOST"], "gitlab.com")
            self.events.append((source, target, "push", None))
            return "已同步"

        with patch.dict(os.environ, self.variables, clear=True), patch.object(
            mirror, "SyncState", return_value=self.state
        ) as state, patch.object(mirror.API, "request", request), patch.object(
            mirror.API, "pages", pages
        ), patch.object(mirror, "git"), patch.object(
            mirror, "sync_repo", side_effect=backup
        ), patch.object(mirror.time, "sleep"), patch("sys.stdout", new=io.StringIO()) as output:
            code = mirror.run(gitlab=True)
            state.assert_called_once_with("alice", "backup", branch="mirror-state-gitlab")
            return code, output.getvalue()

    def test_conflict_warns_and_other_projects_sync_then_fork_retries(self):
        self.variables["GITHUB_ACTIONS"] = "true"
        code, output = self.execute()
        self.assertEqual(code, 0)
        self.assertIn("::warning::fork", output)
        self.assertIn("上游冲突待解决 1", output)
        self.assertTrue(self.state.data["repos"]["0"]["pending"])
        self.assertEqual([event[1] for event in self.events if event[2] == "push"],
                         ["https://gitlab.com/backup/own.git"])
        self.events.clear()
        self.conflict = False
        self.assertEqual(self.execute()[0], 0)
        self.assertLess(next(i for i, event in enumerate(self.events) if event[2] == "POST"),
                        next(i for i, event in enumerate(self.events) if event[2] == "push"))
        self.assertEqual([event[1] for event in self.events if event[2] == "push"],
                         ["https://gitlab.com/backup/fork.git"])
        self.assertFalse(self.state.data["repos"]["0"]["pending"])

    def test_preview_writes_nothing_then_missing_private_project_is_created(self):
        self.repos = self.repos[1:]
        self.repos[0]["private"] = True
        self.projects.clear()
        self.variables.update(DRY_RUN="true", INCLUDE_PRIVATE="true")
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.state.data["repos"], {})
        self.assertTrue(all(event[2] == "GET" for event in self.events))
        self.variables["DRY_RUN"] = "false"
        self.assertEqual(self.execute()[0], 0)
        create = next(event[3] for event in self.events if event[2] == "POST")
        self.assertEqual(create["visibility"], "private")
        self.assertFalse(create["initialize_with_readme"])
        self.assertEqual(self.events[-1][2], "push")

    def test_existing_projects_require_expected_path_marker_and_visibility(self):
        self.repos = self.repos[1:]
        original = self.projects["own"]
        for changed in ({"description": None}, {"visibility": "internal"},
                        {"visibility": "private"}):
            with self.subTest(changed=changed):
                self.projects["own"] = {**original, **changed}
                self.assertEqual(self.execute()[0], 1)
                self.assertTrue(all(event[2] == "GET" for event in self.events))
        self.projects["own"] = {**original, "path_with_namespace": "other/own"}
        with patch.object(mirror.API, "request", return_value=self.projects["own"]):
            with self.assertRaisesRegex(RuntimeError, "项目路径不匹配"):
                mirror.get_gitlab_target(mirror.API("https://gitlab.com/api/v4", ""), "backup", "own")

    def test_control_repository_push_excludes_gitlab_progress_and_skips_pipelines(self):
        source = "https://github.com/alice/control.git"
        target = "https://gitlab.com/backup/control.git"
        with patch.object(mirror, "refs", side_effect=[
            {"refs/heads/main": "a", "refs/heads/mirror-state-gitlab": "b"}, {}
        ]), patch.object(mirror, "git") as git:
            mirror.sync_repo(source, target, {"GITHUB_REPOSITORY": "alice/control"})
        push = git.call_args.args[0][2:]
        self.assertEqual(push, ["push", "--atomic", "-o", "ci.no_pipeline", target,
                                "refs/heads/main:refs/heads/main"])


class ForkAPITests(unittest.TestCase):
    def setUp(self):
        self.gh = mirror.API("https://api.github.com", "secret")
        self.repo = {"id": 7, "name": "demo", "owner": {"login": "alice"},
                     "default_branch": "release/main", "private": False, "fork": True}

    def test_safe_default_branch_merge_and_metadata_refresh(self):
        refreshed = {**self.repo, "pushed_at": "new"}
        with patch.object(self.gh, "request", side_effect=[{"merge_type": "fast-forward"}, refreshed]) as request:
            result, updated = mirror.sync_fork(self.gh, "alice", self.repo)
        self.assertTrue(updated)
        self.assertEqual(result, refreshed)
        self.assertEqual(request.call_args_list[0].args,
                         ("/repos/alice/demo/merge-upstream", "POST", {"branch": "release/main"}))
        self.assertEqual(request.call_args_list[1].args, ("/repos/alice/demo",))

    def test_already_current_needs_no_extra_metadata_query(self):
        with patch.object(self.gh, "request", return_value={"merge_type": "none"}) as request:
            result, updated = mirror.sync_fork(self.gh, "alice", self.repo)
        self.assertFalse(updated)
        self.assertEqual(result, self.repo)
        self.assertEqual(request.call_count, 1)

    def test_conflict_and_other_errors_are_not_forced_or_retried(self):
        for status in (409, 422, 404):
            with self.subTest(status=status), patch.object(
                self.gh, "request", side_effect=mirror.APIError("POST", status)
            ) as request:
                with self.assertRaises(RuntimeError):
                    mirror.sync_fork(self.gh, "alice", self.repo)
                self.assertEqual(request.call_count, 1)

    def test_rate_limit_or_permission_failure_stops_run(self):
        with patch.object(self.gh, "request", side_effect=mirror.StopRun("403")):
            with self.assertRaises(mirror.StopRun):
                mirror.sync_fork(self.gh, "alice", self.repo)

    def test_invalid_response_or_changed_identity_blocks_mirroring(self):
        for replies in ([{}], [{"merge_type": "fast-forward"}, {**self.repo, "id": 999}]):
            with self.subTest(replies=replies), patch.object(self.gh, "request", side_effect=replies):
                with self.assertRaises(RuntimeError):
                    mirror.sync_fork(self.gh, "alice", self.repo)


class StateTests(unittest.TestCase):
    def encoded(self, data):
        return {"sha": "old-sha", "encoding": "base64",
                "content": base64.b64encode(json.dumps(data).encode()).decode()}

    def test_initialization_publishes_complete_branch_last(self):
        replies = [None, None, {"sha": "tree", "tree": [{"sha": "blob"}]},
                   {"sha": "commit"}, {"ref": "refs/heads/mirror-state"}]
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/control"}, clear=True), patch.object(
            mirror.API, "request", side_effect=replies
        ) as request:
            state = mirror.SyncState("alice", "alice")
            self.assertEqual(request.call_count, 2)  # 预览只读取，不初始化。
            state.data["repos"]["1"] = {"name": "demo"}
            state.save()
            self.assertEqual(request.call_args.args[0], "/repos/alice/control/git/refs")
            self.assertEqual(request.call_args.args[2]["sha"], "commit")
            self.assertEqual(state.sha, "blob")
            state.save()
            self.assertEqual(request.call_count, 5)

    def test_load_and_save_use_sha_for_conflict_protection(self):
        data = {"version": 1, "owner": "alice", "namespace": "alice", "repos": {}}
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/control"}, clear=True), patch.object(
            mirror.API, "request", side_effect=[self.encoded(data), {"content": {"sha": "new-sha"}}]
        ) as request:
            state = mirror.SyncState("alice", "alice")
            state.data["repos"]["1"] = {"pending": True}
            state.save()
            payload = request.call_args.args[2]
            self.assertEqual(payload["sha"], "old-sha")
            self.assertEqual(payload["branch"], "mirror-state")
            self.assertEqual(state.sha, "new-sha")

    def test_wrong_context_or_existing_unmanaged_branch_is_rejected(self):
        wrong = {"version": 1, "owner": "other", "namespace": "alice", "repos": {}}
        for replies in ([self.encoded(wrong)], [None, {"ref": "exists"}]):
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/control"}, clear=True), patch.object(
                mirror.API, "request", side_effect=replies
            ), self.assertRaises(ValueError):
                mirror.SyncState("alice", "alice")

    def test_large_state_uses_blob_fallback(self):
        data = {"version": 1, "owner": "alice", "namespace": "alice", "repos": {}}
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/control"}, clear=True), patch.object(
            mirror.API, "request", side_effect=[{"sha": "large", "encoding": "none"}, self.encoded(data)]
        ) as request:
            mirror.SyncState("alice", "alice")
            self.assertEqual(request.call_args.args[0], "/repos/alice/control/git/blobs/large")

    def test_failed_save_does_not_claim_checkpoint_was_persisted(self):
        data = {"version": 1, "owner": "alice", "namespace": "alice", "repos": {}}
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/control"}, clear=True), patch.object(
            mirror.API, "request", side_effect=[self.encoded(data), RuntimeError("conflict")]
        ):
            state = mirror.SyncState("alice", "alice")
            before = state.original
            state.data["repos"]["1"] = {"pending": True}
            with self.assertRaises(RuntimeError):
                state.save()
            self.assertEqual(state.original, before)

    def test_target_list_filters_other_namespaces(self):
        rows = [{"full_name": "alice/demo"}, {"full_name": "org/demo"}]
        self.assertEqual(list(mirror.target_index(rows, "alice")), ["demo"])

    def test_malformed_target_list_is_not_treated_as_missing_repositories(self):
        with self.assertRaises(RuntimeError):
            mirror.target_index([{"name": "demo"}], "alice")


class GitErrorTests(unittest.TestCase):
    def test_operation_and_reason_are_reported_without_remote_secrets(self):
        cases = [
            (["ls-remote", "https://example.test/repo"], "Authentication failed", "ls-remote", "认证失败"),
            (["clone", "--bare", "source", "repo.git"], "Could not resolve host", "clone", "网络连接"),
            (["-C", "repo.git", "lfs", "fetch", "--all", "origin"],
             "Object does not exist on the server", "lfs fetch", "对象或资源不存在"),
            (["-C", "repo.git", "lfs", "push", "--all", "target"],
             "quota exceeded", "lfs push", "配额"),
            (["-C", "repo.git", "push", "--atomic", "target"], "non-fast-forward", "push", "不是快进"),
            (["push", "target"], "tag (already exists)", "push", "同名标签"),
            (["push", "target"], "does not support --atomic push", "push", "不支持原子"),
            (["push", "target"], "protected branch hook declined", "push", "保护规则"),
            (["push", "target"], "unrecognized failure", "push", "未识别"),
        ]
        for args, detail, operation, reason in cases:
            with self.subTest(detail=detail):
                error = subprocess.CalledProcessError(
                    1, ["git", *args], output="secret-token",
                    stderr=detail + " https://user:secret-token@example.test/repo?token=secret-token",
                )
                with patch.object(mirror.subprocess, "run", side_effect=error), self.assertRaises(RuntimeError) as caught:
                    mirror.git(args, {})
                message = str(caught.exception)
                self.assertIn(f"Git {operation} 失败", message)
                self.assertIn(reason, message)
                self.assertNotIn("secret-token", message)
                self.assertNotIn("example.test", message)


class GitIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.target = self.root / "target.git"
        self.env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
        self.cmd("init", "-b", "main", str(self.source))
        self.cmd("init", "--bare", str(self.target))
        self.cmd("-C", str(self.source), "config", "user.email", "test@example.test")
        self.cmd("-C", str(self.source), "config", "user.name", "Test")
        (self.source / "README").write_text("first", encoding="utf-8")
        self.cmd("-C", str(self.source), "add", ".")
        self.cmd("-C", str(self.source), "commit", "-m", "first")
        self.cmd("-C", str(self.source), "branch", "feature")
        self.cmd("-C", str(self.source), "tag", "v1")

    def cmd(self, *args):
        return subprocess.run(["git", *args], check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", env=self.env).stdout

    def sync(self, source_wins=False):
        return mirror.sync_repo(self.source.as_uri(), self.target.as_uri(), self.env, source_wins=source_wins)

    def test_branches_tags_idempotency_and_no_deletion(self):
        self.sync()
        self.assertEqual(mirror.refs(str(self.source), self.env), mirror.refs(str(self.target), self.env))
        with patch.object(mirror, "git", wraps=mirror.git) as git:
            self.assertIn("跳过", self.sync())
            self.assertFalse(any(call.args[0][0] == "clone" for call in git.call_args_list))
        self.cmd("-C", str(self.source), "branch", "-D", "feature")
        self.sync()
        self.assertIn("refs/heads/feature", mirror.refs(str(self.target), self.env))

    def test_rewritten_history_is_rejected_atomically(self):
        self.sync()
        before = mirror.refs(str(self.target), self.env)
        self.cmd("-C", str(self.source), "commit", "--amend", "-m", "rewritten")
        self.cmd("-C", str(self.source), "tag", "v2")
        with self.assertRaisesRegex(RuntimeError, "不是快进"):
            self.sync()
        self.assertEqual(mirror.refs(str(self.target), self.env), before)

    def test_source_wins_replaces_rewritten_branches_and_tags_without_deletion(self):
        self.sync()
        self.cmd("-C", str(self.target), "branch", "target-only", "main")
        self.cmd("-C", str(self.source), "commit", "--amend", "-m", "rewritten")
        self.cmd("-C", str(self.source), "tag", "-f", "v1")
        self.assertIn("以 GitHub 为准", self.sync(source_wins=True))
        target_refs = mirror.refs(str(self.target), self.env)
        for ref, sha in mirror.refs(str(self.source), self.env).items():
            self.assertEqual(target_refs[ref], sha)
        self.assertIn("refs/heads/target-only", target_refs)

    def test_source_wins_rejects_concurrent_target_changes_atomically(self):
        self.sync()
        self.cmd("-C", str(self.source), "commit", "--amend", "-m", "rewritten")
        self.cmd("-C", str(self.source), "tag", "v2")
        original_git = mirror.git
        concurrent_refs = {}

        def concurrent_push(args, env):
            if "--atomic" in args:
                # 模拟核对完成后，其他人在目标分支写入新的提交。
                self.cmd("-C", str(self.source), "commit", "--allow-empty", "-m", "concurrent")
                self.cmd("-C", str(self.source), "push", "--force", str(self.target), "main")
                concurrent_refs.update(mirror.refs(str(self.target), self.env))
            return original_git(args, env)

        with patch.object(mirror, "git", side_effect=concurrent_push):
            with self.assertRaisesRegex(RuntimeError, "核对后发生变化"):
                self.sync(source_wins=True)
        self.assertEqual(mirror.refs(str(self.target), self.env), concurrent_refs)
        self.assertNotIn("refs/tags/v2", concurrent_refs)

    def test_lfs_objects_are_transferred(self):
        self.cmd("-C", str(self.source), "lfs", "install", "--local")
        self.cmd("-C", str(self.source), "lfs", "track", "*.bin")
        payload = b"test-lfs-payload\x00" * 100
        (self.source / "asset.bin").write_bytes(payload)
        self.cmd("-C", str(self.source), "add", ".")
        self.cmd("-C", str(self.source), "commit", "-m", "LFS asset")
        self.sync()
        checkout = self.root / "checkout"
        self.cmd("clone", "-b", "main", self.target.as_uri(), str(checkout))
        self.cmd("-C", str(checkout), "lfs", "pull")
        self.assertEqual((checkout / "asset.bin").read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
