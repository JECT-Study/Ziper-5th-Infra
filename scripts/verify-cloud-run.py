#!/usr/bin/env python3
"""Verify private Cloud Run probes without logging the ID token or body."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

RETRYABLE_HTTP = frozenset((502, 503, 504))
RETRYABLE_ERRNO = frozenset((errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED,
                             errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ETIMEDOUT))


class Refused(ValueError):
    pass


@contextmanager
def request_deadline(seconds):
    """Bound DNS, TLS, headers and body together on the POSIX deployment runner."""
    if not hasattr(signal, 'setitimer'):
        raise Refused('posix_runner_required')

    def expired(signum, frame):
        raise TimeoutError(errno.ETIMEDOUT, 'Private health request deadline exceeded')

    previous_handler = signal.signal(signal.SIGALRM, expired)
    started = time.monotonic()
    previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL,
                             max(0.000001, previous_timer[0] - (time.monotonic() - started)),
                             previous_timer[1])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        response.close()
        raise Refused('redirect_rejected')


def origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.startswith('ziper-backup-')
            or not parsed.hostname.endswith('.run.app') or parsed.port or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise Refused('invalid_cloud_run_origin')
    return value.rstrip('/')


def classify_exception(path, error):
    if isinstance(error, Refused):
        reason = str(error) if str(error) in ('redirect_rejected', 'posix_runner_required') else 'private_health_request_failed'
        return {'path': path, 'ok': False, 'status': None, 'reason': reason, 'retryable': False}
    if isinstance(error, URLError):
        cause = error.reason
        if isinstance(cause, ssl.SSLError):
            return {'path': path, 'ok': False, 'status': None, 'reason': 'tls_error', 'retryable': False}
        if isinstance(cause, (TimeoutError, socket.timeout)):
            return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_timeout', 'retryable': True}
        if isinstance(cause, ConnectionError):
            return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_request_failed', 'retryable': True}
        if isinstance(cause, socket.gaierror):
            return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_request_failed',
                    'retryable': cause.errno == socket.EAI_AGAIN}
        if isinstance(cause, OSError):
            reason = 'private_health_timeout' if cause.errno == errno.ETIMEDOUT else 'private_health_request_failed'
            return {'path': path, 'ok': False, 'status': None, 'reason': reason,
                    'retryable': cause.errno in RETRYABLE_ERRNO}
        return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_request_failed', 'retryable': False}
    if isinstance(error, (TimeoutError, socket.timeout)):
        return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_timeout', 'retryable': True}
    if isinstance(error, (ConnectionError, IncompleteRead)):
        return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_request_failed', 'retryable': True}
    if isinstance(error, OSError):
        reason = 'private_health_timeout' if error.errno == errno.ETIMEDOUT else 'private_health_request_failed'
        return {'path': path, 'ok': False, 'status': None, 'reason': reason,
                'retryable': error.errno in RETRYABLE_ERRNO}
    return {'path': path, 'ok': False, 'status': None, 'reason': 'private_health_request_failed', 'retryable': False}


def probe(url, path, source, token, *, timeout=30, opener=None):
    request = Request(url + path, headers={'X-Serverless-Authorization': 'Bearer ' + token,
                                         'Accept': 'application/json', 'User-Agent': 'ziper-private-backup-verification',
                                         'Cache-Control': 'no-cache'})
    try:
        with request_deadline(timeout):
            try:
                response = (opener or build_opener(NoRedirect())).open(request, timeout=timeout)
            except HTTPError as error:
                error.close()
                return {'path': path, 'ok': False, 'status': error.code, 'reason': 'http_error',
                        'retryable': error.code in RETRYABLE_HTTP}
            with response:
                status = response.status
                if status != 200:
                    return {'path': path, 'ok': False, 'status': status, 'reason': 'http_error',
                            'retryable': status in RETRYABLE_HTTP}
                directives = [item.strip().lower() for item in response.headers.get('Cache-Control', '').split(',')]
                if ('no-store' not in directives or response.headers.get('Set-Cookie') is not None
                        or response.headers.get('CF-Cache-Status', '').upper() in ('HIT', 'STALE', 'UPDATING')
                        or response.headers.get_content_type() != 'application/json'
                        or response.headers.get('X-Ziper-Origin') != 'cloudrun'
                        or response.headers.get('X-Ziper-Release') != source):
                    return {'path': path, 'ok': False, 'status': status, 'reason': 'response_contract_invalid',
                            'retryable': False}
                body = response.read(4097)
                if len(body) > 4096:
                    return {'path': path, 'ok': False, 'status': status, 'reason': 'response_too_large',
                            'retryable': False}
                try:
                    valid = json.loads(body) == {'status': 'UP'}
                except (ValueError, UnicodeError):
                    valid = False
                if not valid:
                    return {'path': path, 'ok': False, 'status': status, 'reason': 'response_contract_invalid',
                            'retryable': False}
                return {'path': path, 'ok': True, 'status': status}
    except (Refused, URLError, TimeoutError, socket.timeout, ConnectionError, IncompleteRead, OSError, ValueError) as error:
        return classify_exception(path, error)


def verify(url, source, token, *, checks=3, interval=10, timeout=30, startup_timeout=0, retry_interval=5,
           check=None, now=None, sleep=None, progress=None):
    check = probe if check is None else check
    now = time.monotonic if now is None else now
    sleep = time.sleep if sleep is None else sleep
    started = now()
    deadline = started + startup_timeout if startup_timeout else None
    report = {'checkedAt': datetime.now(timezone.utc).isoformat(), 'sourceSha': source,
              'ok': False, 'samples': [], 'events': [], 'attempts': 0,
              'consecutiveSuccesses': 0, 'termination': 'running', 'elapsedSeconds': 0}

    def publish():
        report['elapsedSeconds'] = round(now() - started, 3)
        if progress:
            progress(report)

    def finish(termination, reason=None):
        report.update(termination=termination, elapsedSeconds=round(now() - started, 3))
        if reason:
            report['reason'] = reason
        publish()
        return report

    while deadline is None or now() < deadline:
        report['attempts'] += 1
        sample = []
        failure = None
        for path in ('/livez', '/readyz'):
            remaining = deadline - now() if deadline is not None else timeout
            if remaining <= 0:
                return finish('deadline', 'private_health_startup_deadline_exceeded')
            request_timeout = min(timeout, remaining)
            event = {'attempt': report['attempts'], 'path': path,
                     'elapsedSeconds': round(now() - started, 3),
                     'timeoutSeconds': round(request_timeout, 3), 'status': None,
                     'retryable': False, 'result': 'requesting'}
            report['events'].append(event)
            publish()
            try:
                result = check(url, path, source, token, timeout=request_timeout)
            except (Refused, URLError, TimeoutError, socket.timeout, ConnectionError, IncompleteRead, OSError, ValueError) as error:
                result = classify_exception(path, error)
            if result.get('ok'):
                sample.append({'path': result['path'], 'ok': True, 'status': result['status']})
                event.update(status=result['status'], retryable=False, result='healthy')
            else:
                retryable = bool(result.get('retryable', False))
                reason = result.get('reason', 'private_health_request_failed')
                failure = (reason, retryable)
                event.update(status=result.get('status'), retryable=retryable, result='failed', reason=reason)
            event['elapsedSeconds'] = round(now() - started, 3)
            publish()
            if failure:
                break
        if failure:
            reason, retryable = failure
            report['consecutiveSuccesses'] = 0
            report['samples'] = []
            if not retryable or deadline is None:
                return finish('non_retryable' if not retryable else 'fail_fast', reason)
        else:
            report['consecutiveSuccesses'] += 1
            report['samples'].append(sample)
            if report['consecutiveSuccesses'] == checks:
                report['ok'] = True
                return finish('healthy')
        if deadline is not None and now() >= deadline:
            return finish('deadline', 'private_health_startup_deadline_exceeded')
        delay = retry_interval if failure else interval
        if deadline is not None:
            delay = min(delay, max(0, deadline - now()))
        sleep(delay)
    return finish('deadline', 'private_health_startup_deadline_exceeded')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--checks', type=int, choices=range(1, 11), default=3)
    parser.add_argument('--interval', type=int, choices=range(1, 61), default=10)
    parser.add_argument('--timeout', type=int, choices=range(1, 121), default=30)
    parser.add_argument('--startup-timeout', type=int, choices=range(0, 601), default=0,
                        help='Total seconds for startup retries; 0 preserves fail-fast behavior')
    parser.add_argument('--retry-interval', type=int, choices=range(1, 61), default=5,
                        help='Seconds between retryable failures during startup')
    parser.add_argument('--output', type=Path, default=Path('dist/cloud-run-health.json'))
    args = parser.parse_args()
    token = os.environ.get('CLOUD_RUN_ID_TOKEN', '')
    try:
        args.url = origin(args.url)
        if not re.fullmatch('[a-f0-9]{40}', args.source) or len(token) < 32 or any(c.isspace() for c in token):
            raise Refused('invalid_health_configuration')
    except (ValueError, Refused):
        parser.error('Supply a valid backup origin, source SHA and private ID token environment')

    def save_progress(report):
        args.output.parent.mkdir(parents=True, exist_ok=True)
        pending = args.output.with_name(args.output.name + '.next')
        pending.write_text(json.dumps(report, indent=2) + '\n')
        pending.replace(args.output)

    report = verify(args.url, args.source, token, checks=args.checks, interval=args.interval,
                    timeout=args.timeout, startup_timeout=args.startup_timeout,
                    retry_interval=args.retry_interval, progress=save_progress)
    print(json.dumps(report))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
