#!/usr/bin/env python3
"""Deploy the isolated Tokyo Cloud Run edge relay and its 5-minute Cloud Scheduler warm-up job.

Never targets ziper-production (protects ziper-backup's KRW 1,000 Cloud Run spend cap) and never
logs tokens, secrets, or raw upstream response bodies.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_PROJECT = 'ziper-edge-relay'
FORBIDDEN_PROJECTS = {'ziper-production'}
DEFAULT_REGION = 'asia-northeast1'
DEFAULT_SERVICE = 'ziper-edge-relay'
DEFAULT_RUNTIME_SA_NAME = 'ziper-relay-runtime'
DEFAULT_SCHEDULER_JOB = 'ziper-relay-warmup'
DEFAULT_UPSTREAM_ORIGIN = 'https://api-ziper.joonamin.dev'
DEFAULT_SCHEDULE = '*/5 * * * *'
DEFAULT_TIMEZONE = 'Asia/Seoul'
DEFAULT_MAX_INSTANCES = 2
HEALTHZ_PATH = '/_relay/healthz'

PROJECT_RE = re.compile(r'^[a-z][a-z0-9-]{4,28}[a-z0-9]$')
REGION_RE = re.compile(r'^[a-z0-9-]+$')
NAME_RE = re.compile(r'^[a-z][a-z0-9-]{1,61}[a-z0-9]$')
IMAGE_RE = re.compile(r'^[a-z0-9.-]+/[a-z0-9._/-]+(?:[:@][A-Za-z0-9._:-]+)$')
HEADER_RE = re.compile(r'^[A-Za-z0-9-]+$')
COLO_RE = re.compile(r'^[A-Z]{3}$')
PLACEMENT_RE = re.compile(r'^(?:remote|local)-[A-Z]{3}$')


class Refused(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_upstream_origin(raw):
    value = (raw or '').strip()
    parsed = urllib.parse.urlsplit(value)
    host = (parsed.hostname or '').lower()
    if (parsed.scheme != 'https' or not host or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or host.endswith('.invalid')):
        raise Refused('invalid_upstream_origin')
    return f'https://{parsed.netloc}'


def validate_config(args):
    project = (args.project or '').strip()
    if not PROJECT_RE.fullmatch(project) or project in FORBIDDEN_PROJECTS:
        raise Refused('invalid_or_forbidden_project')
    region = (args.region or '').strip()
    if not REGION_RE.fullmatch(region):
        raise Refused('invalid_region')
    service = (args.service or '').strip()
    if not NAME_RE.fullmatch(service):
        raise Refused('invalid_service_name')
    scheduler_job = (args.scheduler_job or '').strip()
    if not NAME_RE.fullmatch(scheduler_job):
        raise Refused('invalid_scheduler_job_name')
    image = (args.image or '').strip()
    if not IMAGE_RE.fullmatch(image) or f'/{project}/' not in image:
        raise Refused('invalid_or_cross_project_image')
    upstream = validate_upstream_origin(args.upstream_origin)
    if args.min_instances != 0:
        raise Refused('min_instances_must_be_zero')
    if args.max_instances < 1 or args.max_instances > 5:
        raise Refused('max_instances_out_of_bounds')
    if not (args.schedule or '').strip():
        raise Refused('invalid_schedule')
    client_ip_header = (args.client_ip_header or '').strip()
    proxy_secret_header = (args.proxy_secret_header or 'X-Ziper-Edge-Secret').strip()
    proxy_secret_ref = (args.proxy_secret_ref or '').strip()
    if client_ip_header:
        if not HEADER_RE.fullmatch(client_ip_header) or not HEADER_RE.fullmatch(proxy_secret_header):
            raise Refused('invalid_client_ip_header')
        if not proxy_secret_ref:
            raise Refused('proxy_secret_ref_required')
    return {
        'project': project,
        'region': region,
        'service': service,
        'schedulerJob': scheduler_job,
        'image': image,
        'upstreamOrigin': upstream,
        'minInstances': args.min_instances,
        'maxInstances': args.max_instances,
        'schedule': args.schedule.strip(),
        'timezone': args.timezone.strip() or DEFAULT_TIMEZONE,
        'clientIpHeader': client_ip_header,
        'proxySecretHeader': proxy_secret_header,
        'proxySecretRef': proxy_secret_ref,
        'runtimeSa': f'{DEFAULT_RUNTIME_SA_NAME}@{project}.iam.gserviceaccount.com',
    }


def run_gcloud(gcloud_args, *, project, missing=False, run=subprocess.run):
    cmd = ['gcloud', *gcloud_args, '--project', project, '--quiet', '--format=json']
    try:
        result = run(cmd, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise Refused('gcloud_command_failed') from None
    stderr = result.stderr.decode(errors='replace') if isinstance(result.stderr, bytes) else (result.stderr or '')
    if result.returncode != 0:
        if missing and any(marker in stderr for marker in ('NOT_FOUND', 'Cannot find', 'does not exist')):
            return None
        code = next(
            (c for c in ('PERMISSION_DENIED', 'UNAUTHENTICATED', 'NOT_FOUND', 'INVALID_ARGUMENT', 'FAILED_PRECONDITION')
             if re.search(r'\b' + c + r'\b', stderr)),
            'outcome_unknown',
        )
        raise Refused(f'gcloud_{"_".join(gcloud_args[:3])}_{code}')
    stdout = result.stdout.decode(errors='replace') if isinstance(result.stdout, bytes) else (result.stdout or '')
    if not stdout.strip():
        return {}
    try:
        return json.loads(stdout)
    except ValueError:
        return {}


def ensure_runtime_sa(cfg, *, run=subprocess.run):
    existing = run_gcloud(['iam', 'service-accounts', 'describe', cfg['runtimeSa']],
                          project=cfg['project'], missing=True, run=run)
    if existing is None:
        run_gcloud(
            ['iam', 'service-accounts', 'create', DEFAULT_RUNTIME_SA_NAME,
             '--display-name=Ziper Edge Relay Runtime'],
            project=cfg['project'], run=run,
        )


def build_deploy_args(cfg):
    env_pairs = [
        f"UPSTREAM_ORIGIN={cfg['upstreamOrigin']}",
        f"RELAY_REGION={cfg['region']}",
    ]
    if cfg['clientIpHeader']:
        env_pairs.append(f"RELAY_CLIENT_IP_HEADER={cfg['clientIpHeader']}")
        env_pairs.append(f"RELAY_PROXY_SECRET_HEADER={cfg['proxySecretHeader']}")
    args = [
        'run', 'deploy', cfg['service'],
        '--region', cfg['region'],
        '--image', cfg['image'],
        '--service-account', cfg['runtimeSa'],
        '--allow-unauthenticated',
        '--min-instances', str(cfg['minInstances']),
        '--max-instances', str(cfg['maxInstances']),
        '--cpu', '1',
        '--memory', '256Mi',
        '--concurrency', '80',
        '--no-cpu-boost',
        '--timeout', '30',
        '--set-env-vars', ','.join(env_pairs),
    ]
    if cfg['proxySecretRef']:
        args += ['--set-secrets', f"RELAY_PROXY_SECRET={cfg['proxySecretRef']}"]
    return args


def build_scheduler_args(cfg, service_url, *, exists):
    action = 'update' if exists else 'create'
    target_uri = service_url.rstrip('/') + HEALTHZ_PATH
    return [
        'scheduler', 'jobs', action, 'http', cfg['schedulerJob'],
        '--location', cfg['region'],
        '--schedule', cfg['schedule'],
        '--time-zone', cfg['timezone'],
        '--uri', target_uri,
        '--http-method', 'GET',
        '--attempt-deadline', '15s',
        '--max-retry-attempts', '0',
    ]


def verify_live_endpoints(service_url, expected_region, *, opener=None):
    http_opener = opener or urllib.request.build_opener(NoRedirect())

    def probe(path):
        req = urllib.request.Request(
            service_url.rstrip('/') + path,
            method='GET',
            headers={'Accept': 'application/json', 'User-Agent': 'ziper-relay-verification/1.0'},
        )
        try:
            with http_opener.open(req, timeout=15) as resp:
                resp.read(4096)
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, headers
        except urllib.error.HTTPError as err:
            err.close()
            return err.code, {}

    hz_status, hz_headers = probe(HEALTHZ_PATH)
    if hz_status != 200 or hz_headers.get('x-ziper-relay') != expected_region:
        raise Refused('relay_healthz_verification_failed')

    rz_status, rz_headers = probe('/readyz')
    if rz_status != 200 or rz_headers.get('x-ziper-relay') != expected_region:
        raise Refused('relay_readyz_verification_failed')

    cf_ray = rz_headers.get('cf-ray', '')
    colo = cf_ray.rsplit('-', 1)[-1] if '-' in cf_ray else ''
    cf_placement = rz_headers.get('cf-placement', '')
    return {
        'healthzStatus': hz_status,
        'readyzStatus': rz_status,
        'relayRegion': rz_headers.get('x-ziper-relay'),
        'cfRayColo': colo if COLO_RE.fullmatch(colo) else None,
        'cfPlacement': cf_placement if PLACEMENT_RE.fullmatch(cf_placement) else None,
    }


def deploy(cfg, *, run=subprocess.run, opener=None, skip_verify=False):
    ensure_runtime_sa(cfg, run=run)
    run_gcloud(build_deploy_args(cfg), project=cfg['project'], run=run)
    described = run_gcloud(['run', 'services', 'describe', cfg['service'], '--region', cfg['region']],
                           project=cfg['project'], run=run)
    service_url = ((described.get('status') or {}).get('url') or '').strip()
    if not service_url.startswith('https://'):
        raise Refused('missing_service_url')

    existing_job = run_gcloud(
        ['scheduler', 'jobs', 'describe', cfg['schedulerJob'], '--location', cfg['region']],
        project=cfg['project'], missing=True, run=run,
    )
    run_gcloud(build_scheduler_args(cfg, service_url, exists=existing_job is not None),
               project=cfg['project'], run=run)

    verification = None if skip_verify else verify_live_endpoints(service_url, cfg['region'], opener=opener)
    return {
        'deployedAt': datetime.now(timezone.utc).isoformat(),
        'project': cfg['project'],
        'region': cfg['region'],
        'service': cfg['service'],
        'serviceUrl': service_url,
        'upstreamOrigin': cfg['upstreamOrigin'],
        'minInstances': cfg['minInstances'],
        'maxInstances': cfg['maxInstances'],
        'warmupCron': {
            'job': cfg['schedulerJob'],
            'schedule': cfg['schedule'],
            'timezone': cfg['timezone'],
            'targetPath': HEALTHZ_PATH,
            'action': 'updated' if existing_job is not None else 'created',
        },
        'verification': verification,
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Deploy Tokyo Cloud Run edge relay + 5-min Cloud Scheduler warm-up.')
    parser.add_argument('--project', default=os.environ.get('RELAY_GCP_PROJECT', DEFAULT_PROJECT))
    parser.add_argument('--region', default=os.environ.get('RELAY_GCP_REGION', DEFAULT_REGION))
    parser.add_argument('--service', default=os.environ.get('RELAY_SERVICE_NAME', DEFAULT_SERVICE))
    parser.add_argument('--scheduler-job', default=os.environ.get('RELAY_SCHEDULER_JOB', DEFAULT_SCHEDULER_JOB))
    parser.add_argument('--image', required=True)
    parser.add_argument('--upstream-origin', default=os.environ.get('UPSTREAM_ORIGIN', DEFAULT_UPSTREAM_ORIGIN))
    parser.add_argument('--min-instances', type=int, default=0)
    parser.add_argument('--max-instances', type=int, default=DEFAULT_MAX_INSTANCES)
    parser.add_argument('--schedule', default=DEFAULT_SCHEDULE)
    parser.add_argument('--timezone', default=DEFAULT_TIMEZONE)
    parser.add_argument('--client-ip-header', default=os.environ.get('RELAY_CLIENT_IP_HEADER', ''))
    parser.add_argument('--proxy-secret-header', default=os.environ.get('RELAY_PROXY_SECRET_HEADER', 'X-Ziper-Edge-Secret'))
    parser.add_argument('--proxy-secret-ref', default=os.environ.get('RELAY_PROXY_SECRET_REF', ''))
    parser.add_argument('--skip-verify', action='store_true')
    parser.add_argument('--receipt', default='dist/tokyo-relay-deploy.json')
    return parser.parse_args(argv)


def main(argv=None):
    try:
        args = parse_args(argv)
        cfg = validate_config(args)
        receipt = deploy(cfg, skip_verify=args.skip_verify)
        out = Path(args.receipt)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(receipt))
        return 0
    except Refused as err:
        print(json.dumps({'result': 'failed', 'reason': str(err)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
