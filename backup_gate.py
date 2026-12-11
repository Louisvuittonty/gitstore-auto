"""Read-only publish check for the backup schedule; the workflow selects the cron."""

import json
import os
import re
import selectors
import subprocess
import sys
import time
from datetime import datetime, time as midnight, timedelta, timezone
from urllib.parse import urlencode

# The two cron entries are UTC times for a UTC+8 Beijing calendar.
BEIJING = timezone(timedelta(hours=8))
DEPLOY_JOB = "发布到 GitHub Pages"
DEPLOY_STEP = "部署 Pages"
RUN_LIMIT, JOB_LIMIT = 12, 20
REQUEST_SECONDS, GATE_SECONDS = 5, 20
MAX_BODY = 256 * 1024
WARNING = "::warning::Could not verify today's Pages publish; allowing backup refresh."
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class Unverified(Exception):
    """The available data did not allow a reliable check."""


def github_api(endpoint, gate_deadline):
    deadline = min(gate_deadline, time.monotonic() + REQUEST_SECONDS)
    if deadline <= time.monotonic():
        raise Unverified
    env = os.environ.copy()
    env.pop("GH_DEBUG", None)
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    command = ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint]
    try:
        with subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            try:
                data = bytearray()
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0 or not selector.select(left):
                            raise Unverified
                        chunk = os.read(proc.stdout.fileno(), min(16384, MAX_BODY + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > MAX_BODY:
                            raise Unverified
                if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                    raise Unverified
            finally:
                if proc.poll() is None:
                    proc.kill()
        return json.loads(data)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise Unverified from None


def page(data, key, limit):
    if not isinstance(data, dict):
        raise Unverified
    rows, total = data.get(key), data.get("total_count")
    if (not isinstance(rows, list) or type(total) is not int
            or not len(rows) <= min(limit, total)
            or not all(isinstance(row, dict) for row in rows)):
        raise Unverified
    return rows, total > len(rows)


def completed_at(job):
    value = job.get("completed_at")
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise Unverified
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Unverified from None


def succeeded(record):
    status, conclusion = record.get("status"), record.get("conclusion")
    if (not isinstance(status, str) or "conclusion" not in record
            or (conclusion is not None and not isinstance(conclusion, str))
            or (status == "completed" and conclusion is None)):
        raise Unverified
    return status == "completed" and conclusion == "success"


def utc_now():
    return datetime.now(timezone.utc)


def should_refresh(env, *, api=None, clock=None):
    clock = utc_now if clock is None else clock
    repo, branch, current = (env.get(k, "") for k in (
        "GITHUB_REPOSITORY", "GITHUB_REF_NAME", "GITHUB_RUN_ID",
    ))
    if (not REPOSITORY.fullmatch(repo) or repo.split("/", 1)[1] in {".", ".."}
            or not RUN_ID.fullmatch(current) or not 0 < len(branch) <= 255
            or len(branch.encode("utf-8")) > 255
            or any(ord(char) < 32 or ord(char) == 127 for char in branch)):
        raise Unverified
    current = int(current)
    since_day = clock().astimezone(BEIJING).date() - timedelta(days=1)
    since = datetime.combine(since_day, midnight.min, BEIJING).astimezone(timezone.utc)
    if api is None:
        deadline = time.monotonic() + GATE_SECONDS

        def api(endpoint):
            return github_api(endpoint, deadline)

    root = f"repos/{repo}/actions"
    query = urlencode({"branch": branch, "status": "completed", "per_page": RUN_LIMIT,
                       "created": ">=" + since.strftime("%Y-%m-%dT%H:%M:%SZ")})
    runs, incomplete = page(api(f"{root}/workflows/update.yml/runs?{query}"),
                            "workflow_runs", RUN_LIMIT)
    for run in runs:
        try:
            run_id, status, head, event = (run[k] for k in ("id", "status", "head_branch", "event"))
        except KeyError:
            raise Unverified from None
        if (type(run_id) is not int or not 0 < run_id < 10**20
                or not all(isinstance(v, str) for v in (status, head, event))):
            raise Unverified
        if (run_id == current or status != "completed" or head != branch
                or event not in {"schedule", "workflow_dispatch"}):
            continue
        # A prior attempt can have made a real publish even if the latest did not.
        jobs, truncated = page(api(f"{root}/runs/{run_id}/jobs?filter=all&per_page={JOB_LIMIT}"),
                               "jobs", JOB_LIMIT)
        incomplete |= truncated
        for job in jobs:
            if not isinstance(job.get("name"), str):
                raise Unverified
            if job["name"] != DEPLOY_JOB or not succeeded(job):
                continue
            finished = completed_at(job)
            steps = job.get("steps")
            if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
                raise Unverified
            if not any(step.get("name") == DEPLOY_STEP and succeeded(step) for step in steps):
                continue
            now = clock()
            if finished > now:
                raise Unverified
            today = datetime.combine(now.astimezone(BEIJING).date(), midnight.min, BEIJING)
            if finished >= today:
                return False
    if incomplete:
        raise Unverified
    return True


def main():
    try:
        refresh = should_refresh(os.environ)
    except (Unverified, UnicodeError):
        print(WARNING, file=sys.stderr)
        refresh = True
    try:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"should_refresh={'true' if refresh else 'false'}\n")
    except (KeyError, OSError, ValueError):
        print("::error::Could not write the backup gate output.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
