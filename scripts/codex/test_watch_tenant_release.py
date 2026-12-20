import subprocess
import unittest
from unittest.mock import patch

from scripts.codex import watch_tenant_release as observer


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.backend = observer.parse_target("backend", "12:2:" + "c" * 40)
        self.frontend = observer.parse_target("frontend", "34:1:" + "e" * 40)
        self.run = {
            "id": 12, "run_attempt": 2, "head_branch": "main", "head_sha": "c" * 40,
            "repository": {"full_name": "guswls3028-art/academy-backend"},
            "path": ".github/workflows/v1-build-and-push-latest.yml", "event": "push",
            "status": "in_progress",
        }

    def test_exact_candidate_required(self):
        for k, v in {
            "id": 11, "run_attempt": 1, "head_sha": "f" * 40, "head_branch": "feature",
            "repository": {"full_name": "other/academy-backend"}, "path": "other.yml",
            "event": "pull_request",
        }.items():
            with self.subTest(k=k), patch.object(observer, "get", return_value={**self.run, k: v}):
                with self.assertRaises(ValueError):
                    observer.inspect(self.backend)
        for raw in ["0:1:" + "a" * 40, "1:1:abc", "main:1:" + "a" * 40]:
            with self.assertRaises(ValueError):
                observer.parse_target("frontend", raw)

    def test_approval_event_never_approves(self):
        env = {"environment": {"name": "production"}, "current_user_can_approve": True}
        for items, expected in [
            ([env], "review-production"), ([], "inspect-wait"), ([env, env], "inspect-wait"),
            ([{**env, "current_user_can_approve": False}], "inspect-reviewer"),
            ([{**env, "environment": {"name": "preview"}}], "inspect-wait"),
        ]:
            with self.subTest(expected=expected), patch.object(
                observer, "get", side_effect=[{**self.run, "status": "waiting"}, items]
            ) as get:
                self.assertEqual(observer.inspect(self.backend), expected)
                self.assertEqual(get.call_count, 2)

    def test_return_on_first_action(self):
        for outcomes, code in [
            (["running", "running"], 1), (["running", "review-production"], 3),
            (["run-succeeded", "running"], 4), (["run-succeeded", "run-succeeded"], 0),
            (["review-production", "inspect-result"], 2),
        ]:
            with self.subTest(outcomes=outcomes), patch.object(
                observer, "inspect", side_effect=outcomes
            ), patch("builtins.print"):
                self.assertEqual(observer.watch([self.backend, self.frontend], 0), code)

    def test_failure_and_cancel_end_wait(self):
        for result in ["cancelled", "failure", "skipped", None]:
            with patch.object(observer, "get", return_value={
                **self.run, "status": "completed", "conclusion": result,
            }):
                self.assertEqual(observer.inspect(self.backend), "inspect-result")

    def test_wait_and_read_only_transport(self):
        with patch.object(observer, "inspect", side_effect=["running", "review-production"]), \
                patch.object(observer.time, "sleep") as sleep, patch("builtins.print"):
            self.assertEqual(observer.watch([self.backend], 60), 3)
            sleep.assert_called_once_with(30)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}")) as run:
            self.assertEqual(observer.get(self.backend.path), {})
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--method") + 1], "GET")
            self.assertEqual(args[-1], "repos/guswls3028-art/academy-backend/actions/runs/12")


if __name__ == "__main__":
    unittest.main()
