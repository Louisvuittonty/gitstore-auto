import io
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from unittest.mock import Mock, mock_open, patch
from urllib.parse import parse_qs, urlsplit

import backup_gate as gate

ENV = dict(GITHUB_REPOSITORY="Louisvuittonty/gitstore-auto",
           GITHUB_REF_NAME="main", GITHUB_RUN_ID="99", GITHUB_OUTPUT="mock-output")
NOW = datetime.fromisoformat("2026-12-11T04:43:00+00:00")
NEW_DAY = "2026-12-10T16:00:00Z"


def run(run_id=1, **extra):
    return dict({"id": run_id, "status": "completed", "conclusion": "success",
                 "head_branch": "main", "event": "schedule"}, **extra)


def publish(stamp=NEW_DAY, **extra):
    return dict({"name": gate.DEPLOY_JOB, "status": "completed", "conclusion": "success",
                 "completed_at": stamp, "steps": [dict(name=gate.DEPLOY_STEP,
                                                       status="completed", conclusion="success")]},
                **extra)


def page(key, *rows, total=None):
    return {key: list(rows), "total_count": len(rows) if total is None else total}


class DecisionTests(unittest.TestCase):
    def decide(self, *responses, env=ENV, clock=lambda: NOW):
        api = Mock(side_effect=responses)
        result = gate.should_refresh(env, api=api, clock=clock)
        self.assertEqual(api.call_count, len(responses))
        return result, api

    def test_same_day_previous_day_run_and_dispatch(self):
        branch = "release/中文{branch}"
        result, api = self.decide(
            page("workflow_runs", run(event="workflow_dispatch", head_branch=branch,
                                      created_at="2026-12-10T15:59:00Z")),
            page("jobs", publish()), env=dict(ENV, GITHUB_REF_NAME=branch),
        )
        self.assertFalse(result)
        endpoint = urlsplit(api.call_args_list[0].args[0])
        self.assertEqual(endpoint.netloc, "")
        self.assertEqual(endpoint.path, f"repos/{ENV['GITHUB_REPOSITORY']}/actions/workflows/update.yml/runs")
        self.assertEqual(parse_qs(endpoint.query), {
            "branch": [branch], "status": ["completed"], "per_page": [str(gate.RUN_LIMIT)],
            "created": [">=2026-12-09T16:00:00Z"],
        })
        self.assertEqual(api.call_args.args[0],
                         f"repos/{ENV['GITHUB_REPOSITORY']}/actions/runs/1/jobs?filter=all&per_page={gate.JOB_LIMIT}")

    def test_shanghai_date_boundary_uses_job_completion(self):
        for stamp, refresh in [("2026-12-10T15:59:59.999999Z", True),
                               (NEW_DAY, False), ("2026-12-11T00:00:00+08:00", False)]:
            with self.subTest(stamp=stamp):
                result, _ = self.decide(page("workflow_runs", run()), page("jobs", publish(stamp)))
                self.assertIs(result, refresh)

    def test_midnight_during_query_does_not_suppress_next_day(self):
        clock = Mock(side_effect=[NOW, datetime.fromisoformat("2026-12-11T16:00:00+00:00")])
        result, _ = self.decide(page("workflow_runs", run()), page("jobs", publish()), clock=clock)
        self.assertTrue(result)

    def test_successful_run_without_real_publish(self):
        for jobs in [[], [publish(name="other")], [publish(None, conclusion="skipped")],
                     [publish(steps=[dict(name=gate.DEPLOY_STEP, status="completed", conclusion="skipped")])],
                     [publish(conclusion="failure")], [publish(status="in_progress")]]:
            with self.subTest(jobs=jobs):
                result, _ = self.decide(page("workflow_runs", run()), page("jobs", *jobs))
                self.assertTrue(result)

    def test_run_exclusions_do_not_query_jobs(self):
        result, _ = self.decide(page("workflow_runs", run(99), run(2, status="in_progress"),
                                     run(3, head_branch="other"), run(4, event="push")))
        self.assertTrue(result)

    def test_actual_publish_in_completed_run_even_if_another_job_failed(self):
        result, _ = self.decide(page("workflow_runs", run(conclusion="failure")),
                                page("jobs", publish(conclusion="skipped"), publish()))
        self.assertFalse(result)

    def test_invalid_context_is_not_sent_to_gh(self):
        for key, value in [("GITHUB_REPOSITORY", "https://example.com/org/repo"),
                           ("GITHUB_REPOSITORY", "owner/.."), ("GITHUB_RUN_ID", "1/jobs"),
                           ("GITHUB_REF_NAME", "中" * 100), ("GITHUB_REF_NAME", "main\n")]:
            with self.subTest(key=key, value=value):
                api = Mock()
                with self.assertRaises(gate.Unverified):
                    gate.should_refresh(dict(ENV, **{key: value}), api=api, clock=lambda: NOW)
                api.assert_not_called()

    def test_invalid_or_future_completion_is_not_evidence(self):
        for stamp in [None, "2026-12-11T00:00:00", "2026-13-11T00:00:00Z",
                      "2026-12-11T00:00:00+07:60", "2026-12-11T18:00:00Z"]:
            with self.subTest(stamp=stamp), self.assertRaises(gate.Unverified):
                self.decide(page("workflow_runs", run()), page("jobs", publish(stamp)))

    def output(self, **api_result):
        log, output = io.StringIO(), mock_open()
        with (
            patch.dict(gate.os.environ, ENV),
            patch.object(gate, "github_api", **api_result),
            patch.object(gate, "utc_now", return_value=NOW),
            patch("builtins.open", output),
            redirect_stderr(log),
        ):
            self.assertEqual(gate.main(), 0)
        output.assert_called_once_with(ENV["GITHUB_OUTPUT"], "a", encoding="utf-8")
        return output(), log.getvalue()

    def test_no_publish_emits_one_true_without_warning(self):
        output, log = self.output(return_value=page("workflow_runs"))
        output.write.assert_called_once_with("should_refresh=true\n")
        self.assertEqual(log, "")

    def test_verified_publish_emits_one_false(self):
        output, log = self.output(side_effect=[page("workflow_runs", run()), page("jobs", publish())])
        output.write.assert_called_once_with("should_refresh=false\n")
        self.assertEqual(log, "")

    def test_errors_invalid_shape_or_truncation_fail_open(self):
        for result in [dict(side_effect=gate.Unverified("private details")), dict(return_value=[]),
                       dict(return_value=page("workflow_runs", total=13)),
                       dict(side_effect=[page("workflow_runs", run()), page("jobs", total=21)])]:
            with self.subTest(result=result):
                output, log = self.output(**result)
                output.write.assert_called_once_with("should_refresh=true\n")
                self.assertEqual(log, gate.WARNING + "\n")


class TransportTests(unittest.TestCase):
    ENDPOINT = "repos/owner/repo/actions/workflows/update.yml/runs?per_page=12"

    def transport(self, program, timeout=2):
        popen = subprocess.Popen
        log = io.StringIO()

        def fake(command, **kwargs):
            self.assertEqual(command, ["gh", "api", "--hostname", "github.com", "--method", "GET", self.ENDPOINT])
            self.assertNotIn("GH_DEBUG", kwargs["env"])
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            return popen([sys.executable, "-B", "-c", program], **kwargs)

        with patch.object(gate.subprocess, "Popen", side_effect=fake), redirect_stderr(log):
            try:
                return gate.github_api(self.ENDPOINT, time.monotonic() + timeout)
            finally:
                self.assertEqual(log.getvalue(), "")

    def test_gh_json_over_bounded_pipe(self):
        self.assertEqual(self.transport('print("{}")'), {})

    def test_gh_error_invalid_json_and_oversized_body(self):
        for program in ['import sys; print("private", file=sys.stderr); sys.exit(22)',
                        'print("invalid")', f'print("x" * {gate.MAX_BODY + 1})']:
            with self.subTest(program=program), self.assertRaises(gate.Unverified):
                self.transport(program)

    def test_gh_deadline(self):
        with self.assertRaises(gate.Unverified):
            self.transport("import time; time.sleep(10)", timeout=0.1)


if __name__ == "__main__":
    unittest.main()
