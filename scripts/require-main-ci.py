#!/usr/bin/env python3
"""Require successful main push CI for exact commits, with bounded wait for in-progress runs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Callable

REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
WORKFLOW_RE = re.compile(r'^[A-Za-z0-9_.-]+$')
BRANCH_RE = re.compile(r'^[A-Za-z0-9_./-]+$')
EVENT_RE = re.compile(r'^[a-z_]+$')
IN_PROGRESS_STATUSES = frozenset({'queued', 'in_progress', 'waiting', 'requested', 'pending'})
MAX_CONSECUTIVE_QUERY_ERRORS = 3


class GateError(RuntimeError):
    def __init__(self, reason: str, message: str, *, repository: str, commit: str,
                 status: str | None = None, conclusion: str | None = None,
                 run_id: int | None = None, run_url: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.repository = repository
        self.commit = commit
        self.status = status
        self.conclusion = conclusion
        self.run_id = run_id
        self.run_url = run_url


def parse_target(spec: str) -> tuple[str, str]:
    if ':' not in spec:
        raise ValueError(f'Invalid target specification (expected owner/repo:sha): {spec}')
    repository, commit = spec.rsplit(':', 1)
    if not REPO_RE.fullmatch(repository) or not SHA_RE.fullmatch(commit):
        raise ValueError(f'Invalid target repository or 40-char lowercase SHA: {spec}')
    return repository, commit


def sanitize_run_url(repository: str, raw_url: object, run_id: object) -> str | None:
    if isinstance(raw_url, str) and raw_url.startswith(f'https://github.com/{repository}/actions/runs/'):
        return raw_url
    if isinstance(run_id, int) and run_id > 0:
        return f'https://github.com/{repository}/actions/runs/{run_id}'
    return None


def query_workflow_runs(repository: str, commit: str, *, workflow: str, branch: str, event: str) -> list[dict]:
    endpoint = f'repos/{repository}/actions/workflows/{workflow}/runs'
    try:
        result = subprocess.run(
            [
                'gh', 'api', '--method', 'GET', endpoint,
                '-f', f'head_sha={commit}',
                '-f', f'branch={branch}',
                '-f', f'event={event}',
                '-f', 'per_page=20',
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        raise RuntimeError('gh_api_unavailable') from error
    if result.returncode != 0:
        raise RuntimeError(f'gh_api_exit_{result.returncode}')
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError('gh_api_invalid_json') from error
    runs = payload.get('workflow_runs')
    if not isinstance(runs, list):
        raise RuntimeError('gh_api_missing_workflow_runs')
    return [run for run in runs if isinstance(run, dict)]


def classify_runs(runs: list[dict], repository: str, commit: str, *, branch: str, event: str) -> dict:
    matching = [
        run for run in runs
        if run.get('head_sha') == commit
        and run.get('head_branch') == branch
        and run.get('event') == event
    ]
    for run in matching:
        if run.get('status') == 'completed' and run.get('conclusion') == 'success':
            run_id = run.get('id') if isinstance(run.get('id'), int) else None
            return {
                'state': 'success',
                'status': 'completed',
                'conclusion': 'success',
                'runId': run_id,
                'runUrl': sanitize_run_url(repository, run.get('html_url'), run_id),
            }
    for run in matching:
        status = run.get('status')
        if isinstance(status, str) and status in IN_PROGRESS_STATUSES:
            run_id = run.get('id') if isinstance(run.get('id'), int) else None
            return {
                'state': 'in_progress',
                'status': status,
                'conclusion': None,
                'runId': run_id,
                'runUrl': sanitize_run_url(repository, run.get('html_url'), run_id),
            }
    if matching:
        latest = matching[0]
        run_id = latest.get('id') if isinstance(latest.get('id'), int) else None
        status = latest.get('status') if isinstance(latest.get('status'), str) else 'unknown'
        conclusion = latest.get('conclusion') if isinstance(latest.get('conclusion'), str) else 'unknown'
        return {
            'state': 'failed',
            'status': status,
            'conclusion': conclusion,
            'runId': run_id,
            'runUrl': sanitize_run_url(repository, latest.get('html_url'), run_id),
        }
    return {
        'state': 'missing',
        'status': 'missing',
        'conclusion': None,
        'runId': None,
        'runUrl': None,
    }


def wait_for_target(
    repository: str,
    commit: str,
    *,
    workflow: str = 'ci.yml',
    branch: str = 'main',
    event: str = 'push',
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 15.0,
    missing_grace_seconds: float = 30.0,
    query: Callable[..., list[dict]] = query_workflow_runs,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda line: print(line, flush=True),
) -> dict:
    start = monotonic()
    deadline = start + max(0.0, timeout_seconds)
    missing_deadline = start + min(max(0.0, timeout_seconds), max(0.0, missing_grace_seconds))
    consecutive_errors = 0

    while True:
        now = monotonic()
        elapsed = int(max(0.0, now - start))
        try:
            runs = query(repository, commit, workflow=workflow, branch=branch, event=event)
            consecutive_errors = 0
        except RuntimeError as error:
            consecutive_errors += 1
            remaining = deadline - monotonic()
            if consecutive_errors >= MAX_CONSECUTIVE_QUERY_ERRORS or remaining <= 0:
                raise GateError(
                    'ci_query_failed',
                    f'[ci-gate] FAIL {repository}@{commit}: failed to query {workflow} runs ({error})',
                    repository=repository,
                    commit=commit,
                    status='query_error',
                ) from error
            delay = min(poll_interval_seconds, remaining)
            log(f'[ci-gate] RETRY {repository}@{commit[:7]}: query error ({error}), retrying in {int(delay)}s')
            if delay > 0:
                sleep(delay)
            continue

        verdict = classify_runs(runs, repository, commit, branch=branch, event=event)
        state = verdict['state']
        run_id = verdict['runId']
        run_url = verdict['runUrl']

        if state == 'success':
            url_part = f' ({run_url})' if run_url else ''
            log(f'[ci-gate] PASS {repository}@{commit[:7]}: {workflow} run #{run_id} succeeded{url_part}')
            return {
                'repository': repository,
                'commit': commit,
                'ok': True,
                'reason': 'ci_success',
                'status': 'completed',
                'conclusion': 'success',
                'runId': run_id,
                'runUrl': run_url,
                'elapsedSeconds': elapsed,
            }

        if state == 'failed':
            url_part = f' ({run_url})' if run_url else ''
            raise GateError(
                'ci_not_successful',
                f'[ci-gate] FAIL {repository}@{commit}: {workflow} run #{run_id} finished with conclusion={verdict["conclusion"]}{url_part}',
                repository=repository,
                commit=commit,
                status=verdict['status'],
                conclusion=verdict['conclusion'],
                run_id=run_id,
                run_url=run_url,
            )

        if state == 'in_progress':
            remaining = deadline - monotonic()
            if remaining <= 0:
                url_part = f' ({run_url})' if run_url else ''
                raise GateError(
                    'ci_timeout',
                    f'[ci-gate] FAIL {repository}@{commit}: timed out after {int(timeout_seconds)}s waiting for {workflow} run #{run_id} (status={verdict["status"]}){url_part}',
                    repository=repository,
                    commit=commit,
                    status=verdict['status'],
                    run_id=run_id,
                    run_url=run_url,
                )
            delay = min(poll_interval_seconds, remaining)
            url_part = f' ({run_url})' if run_url else ''
            log(f'[ci-gate] WAIT {repository}@{commit[:7]}: {workflow} run #{run_id} is {verdict["status"]} ({elapsed}s/{int(timeout_seconds)}s){url_part}')
            if delay > 0:
                sleep(delay)
            continue

        # state == 'missing'
        remaining = missing_deadline - monotonic()
        if remaining <= 0:
            raise GateError(
                'ci_run_missing',
                f'[ci-gate] FAIL {repository}@{commit}: no {event} {workflow} run found on branch {branch}',
                repository=repository,
                commit=commit,
                status='missing',
            )
        delay = min(poll_interval_seconds, remaining)
        log(f'[ci-gate] WAIT {repository}@{commit[:7]}: waiting for {event} {workflow} run on {branch} to appear ({elapsed}s/{int(missing_grace_seconds)}s)')
        if delay > 0:
            sleep(delay)


def append_step_summary(results: list[dict], summary_path: str | None) -> None:
    if not summary_path:
        return
    lines = [
        '### Main CI Gate',
        '',
        '| Repository | Commit | Result | Details |',
        '| --- | --- | --- | --- |',
    ]
    for entry in results:
        result_label = 'PASS' if entry['ok'] else f'FAIL (`{entry["reason"]}`)'
        detail = entry.get('conclusion') or entry.get('status') or ''
        run_url = entry.get('runUrl')
        run_id = entry.get('runId')
        if run_url and run_id:
            detail = f'{detail} ([run #{run_id}]({run_url}))'
        lines.append(f'| `{entry["repository"]}` | `{entry["commit"][:7]}` | {result_label} | {detail} |')
    lines.append('')
    with Path(summary_path).open('a', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', action='append', required=True,
                        help='Target repository and 40-char commit SHA as owner/repo:sha')
    parser.add_argument('--workflow', default='ci.yml')
    parser.add_argument('--branch', default='main')
    parser.add_argument('--event', default='push')
    parser.add_argument('--timeout-seconds', type=float, default=600.0)
    parser.add_argument('--poll-interval-seconds', type=float, default=15.0)
    parser.add_argument('--missing-grace-seconds', type=float, default=30.0)
    args = parser.parse_args(argv)

    if not WORKFLOW_RE.fullmatch(args.workflow):
        parser.error('Invalid workflow filename')
    if not BRANCH_RE.fullmatch(args.branch):
        parser.error('Invalid branch name')
    if not EVENT_RE.fullmatch(args.event):
        parser.error('Invalid event name')
    if args.timeout_seconds < 0 or args.poll_interval_seconds < 0 or args.missing_grace_seconds < 0:
        parser.error('Timeout and interval values must be non-negative')

    targets: list[tuple[str, str]] = []
    for raw_target in args.target:
        try:
            targets.append(parse_target(raw_target))
        except ValueError as error:
            parser.error(str(error))

    summary_entries: list[dict] = []
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    try:
        for repository, commit in targets:
            result = wait_for_target(
                repository,
                commit,
                workflow=args.workflow,
                branch=args.branch,
                event=args.event,
                timeout_seconds=args.timeout_seconds,
                poll_interval_seconds=args.poll_interval_seconds,
                missing_grace_seconds=args.missing_grace_seconds,
            )
            summary_entries.append(result)
    except GateError as error:
        summary_entries.append({
            'repository': error.repository,
            'commit': error.commit,
            'ok': False,
            'reason': error.reason,
            'status': error.status,
            'conclusion': error.conclusion,
            'runId': error.run_id,
            'runUrl': error.run_url,
        })
        print(str(error), file=sys.stderr, flush=True)
        append_step_summary(summary_entries, summary_path)
        return 1

    append_step_summary(summary_entries, summary_path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
