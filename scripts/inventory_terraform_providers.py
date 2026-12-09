#!/usr/bin/env python3
"""Inventory executed Terraform providers using the StepSecurity API (stdlib only)."""
import argparse
import concurrent.futures
import csv
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = 'https://agent.api.stepsecurity.io/v1/github'
MAX_BYTES = 128 * 1024 * 1024


class FetchError(Exception):
    """Safe error text: never include credentials, response bodies or signed URLs."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def parse_time(value):
    try:
        if value.isdigit():
            return int(value)
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        return int(parsed.timestamp())
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError('Use Unix seconds or an ISO timestamp with timezone')


def download_url_allowed(url):
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ''
    return (u.scheme == 'https' and not u.username and not u.password
            and u.port in (None, 443)
            and (host.endswith('.amazonaws.com') or host.endswith('.stepsecurity.io')))


class Client:
    def __init__(self, token):
        self.token = token.removeprefix('Bearer ').strip()

    def request(self, url, authenticated=True):
        # Separate requests prevent API credentials reaching object storage.
        headers = {'Accept': 'application/json'}
        if authenticated:
            if not url.startswith(API + '/'):
                raise FetchError('Invalid API URL')
            headers['Authorization'] = 'Bearer ' + self.token
        elif not download_url_allowed(url):
            raise FetchError('Unexpected process download host')
        for attempt in range(4):
            try:
                request = urllib.request.Request(url, headers=headers)
                # Neither request type follows redirects to an unvalidated host.
                with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
                    body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise FetchError('Response exceeds 128 MiB limit')
                return body
            except urllib.error.HTTPError as error:
                if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                    delay = error.headers.get('Retry-After', '')
                    time.sleep(min(int(delay), 60) if delay.isdigit() else 2 ** attempt)
                    continue
                raise FetchError(f'HTTP {error.code}') from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise FetchError('Network request failed after retries') from None

    def api(self, path, params=None, text=False):
        url = API + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        body = self.request(url)
        if text:
            value = body.decode().strip()
            return json.loads(value) if value.startswith('"') else value
        return json.loads(body)

    def processes(self, path, attempt):
        url = self.api(path + '/processevents', {'run_attempt': attempt}, text=True)
        envelope = json.loads(self.request(url, authenticated=False))
        payload = envelope.get('payload')
        if not isinstance(payload, dict) or any(not isinstance(e, dict) for e in payload.values()):
            raise FetchError('Invalid process payload')
        return payload


def list_runs(client, org, repo, start, end, runs, summary):
    """Populate runs incrementally so a failed listing still produces a partial report."""
    route = '/' + urllib.parse.quote(org, safe='')
    if repo:
        route += '/' + urllib.parse.quote(repo, safe='')
    route += '/actions/runs'
    token = None
    tokens = set()
    identities = set()
    while True:
        params = {'start_time': start, 'end_time': end, 'limit': 100}
        if token:
            params['next_token'] = token
        page = client.api(route, params)
        if not isinstance(page, dict) or not isinstance(page.get('workflow_runs'), list):
            raise FetchError('Invalid run-list response')
        summary['listing_pages'] += 1
        for run in page['workflow_runs']:
            identity = (run['repo'], str(run['id']))
            if identity not in identities:
                identities.add(identity)
                runs.append(run)
        print(f"Page {summary['listing_pages']}: {len(page['workflow_runs'])} runs; {len(runs)} unique", flush=True)
        token = page.get('next_token')
        if not token:
            if page.get('has_more'):
                raise FetchError('Run listing says has_more without a continuation token')
            summary['listing_complete'] = True
            return
        if token in tokens:
            raise FetchError('Repeated pagination token')
        tokens.add(token)
        # Empty pages can still carry a continuation token. Keep going.


def discover_repositories(client, org, repo, parallel, summary):
    """Baseline is a candidate-repository filter, never evidence of zero usage."""
    owner = '/' + urllib.parse.quote(org, safe='')
    if repo:
        repositories = [repo]
    else:
        data = client.api(owner + '/actions/security-summary', {'fields': 'repo'})
        if not isinstance(data, list):
            raise FetchError('Invalid repository-list response')
        repositories = sorted({row['Repo'] for row in data if row['Repo'] != '#all#'})
        if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', name) for name in repositories):
            raise FetchError('Invalid repository name in repository list')
    print(f'Checking {len(repositories)} repository baselines for registry.terraform.io:443', flush=True)

    def check(name):
        row = {'repo': name, 'status': 'no_match', 'error': ''}
        try:
            page, seen = 1, 0
            while True:
                response = client.api(owner + '/' + urllib.parse.quote(name, safe='') + '/baseline',
                                      {'search': 'registry.terraform.io', 'page': page, 'limit': 100})
                if not isinstance(response, dict):
                    raise FetchError('Invalid baseline response')
                baseline = response.get('data', response)
                if not isinstance(baseline, dict) or 'endpoints' not in baseline:
                    raise FetchError('Invalid baseline response')
                endpoints = baseline['endpoints']
                if endpoints is None:
                    endpoints = []
                if not isinstance(endpoints, list):
                    raise FetchError('Invalid baseline endpoints')
                if any(endpoint['endpoint'].lower() in ('registry.terraform.io:443', 'registry.terraform.io.:443') for endpoint in endpoints):
                    row['status'] = 'matched'
                    break
                seen += len(endpoints)
                total = response.get('total_endpoints', baseline.get('total_endpoints'))
                if total is None and 'data' not in response:
                    break  # Legacy unwrapped, unpaginated response.
                if not isinstance(total, int) or total < 0:
                    raise FetchError('Invalid baseline endpoint count')
                if seen >= total:
                    break
                if not endpoints:
                    raise FetchError('Baseline pagination stopped before total_endpoints')
                page += 1
        except (FetchError, ValueError, KeyError, TypeError, AttributeError) as error:
            row.update(status='error', error=str(error) if isinstance(error, FetchError) else 'Invalid baseline response')
        return row

    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
        for row in pool.map(check, repositories):
            summary['repository_discovery'].append(row)
            if row['status'] == 'matched':
                candidates.append(row['repo'])
                print(f"Baseline match: {row['repo']}", flush=True)
            elif row['status'] == 'error':
                summary['errors'].append(dict(row, stage='baseline'))
            count = len(summary['repository_discovery'])
            if count % 25 == 0:
                print(f'Checked {count}/{len(repositories)} baselines; {len(candidates)} matches', flush=True)
    summary['discovery_complete'] = not any(row['status'] == 'error' for row in summary['repository_discovery'])
    summary['candidate_repositories'] = candidates
    return candidates


def parse_provider(executable):
    path = executable.replace('\\', '/')
    name = path.rsplit('/', 1)[-1]
    match = re.fullmatch(r'terraform-provider-(.+?)_v(.+?)(?:_x\d+)?(?:\.exe)?', name)
    if not name.startswith('terraform-provider-'):
        return None
    result = dict(registry='', namespace='', provider='', version='', platform='', identity_source='filename')
    if match:
        result.update(provider=match[1], version=match[2])
    else:
        result['provider'] = name[len('terraform-provider-'):].removesuffix('.exe')
    full = re.search(r'/(?:providers|plugins)/([^/]+)/([^/]+)/([^/]+)/([^/]+)/([^/]+)/terraform-provider-', path)
    if full:
        result.update(zip(('registry', 'namespace', 'provider', 'version', 'platform'), full.groups()))
        result['identity_source'] = 'executable_path'
    else:
        legacy = re.search(r'/plugins/([^/]+)/terraform-provider-', path)
        if legacy:
            result['platform'] = legacy[1]
    return result


def inspect_run(client, org, run):
    repo = run['repo'].split('/')[-1]
    rid = str(run['id'])
    route = '/' + '/'.join(urllib.parse.quote(str(x), safe='') for x in (org, repo)) + '/actions/runs/' + urllib.parse.quote(rid, safe='')
    base = {'owner': org, 'repo': repo, 'run_id': rid}
    result = {'jobs': [], 'executions': [], 'errors': []}
    try:
        detail = client.api(route)
        attempt = detail['run_attempt']
        if not isinstance(detail.get('jobs'), list) or int(attempt) < 1:
            raise FetchError('Invalid run-detail response')
        base.update(run_attempt=attempt, workflow=detail.get('path', ''), run_url=detail.get('html_url', ''))
        result['run_attempt'] = attempt
        result['run_status'] = detail.get('status', '')
        for job in detail['jobs']:
            job_base = dict(base, job_id=str(job['id']), job_name=job.get('name', ''))
            coverage = dict(job_base, status='no_telemetry', process_records=0, error='')
            result['jobs'].append(coverage)
            if not job.get('has_raw_process_events'):
                continue
            try:
                payload = client.processes(route + '/jobs/' + str(job['id']), attempt)
                coverage.update(status='downloaded', process_records=len(payload))
                for pid, event in payload.items():
                    exe = event.get('exe', '')
                    provider = parse_provider(exe)
                    if provider is None:
                        continue
                    parent = payload.get(str(event.get('ppid')), {})
                    args = parent.get('arguments') or []
                    command = next((a for a in args if a in ('init', 'validate', 'plan', 'apply', 'show', 'providers', 'refresh', 'destroy', 'import', 'test')), '')
                    result['executions'].append(dict(job_base, **provider, pid=str(pid),
                        ppid=event.get('ppid', ''), timestamp=event.get('timestamp', ''), exe=exe,
                        parent_exe=parent.get('exe', ''), parent_command=command))
            except (FetchError, ValueError, KeyError, TypeError, AttributeError) as error:
                coverage.update(status='error', error=str(error) if isinstance(error, FetchError) else 'Invalid process payload')
                result['errors'].append(dict(job_base, stage='process_events', error=coverage['error']))
    except (FetchError, ValueError, KeyError, TypeError, AttributeError) as error:
        safe = str(error) if isinstance(error, FetchError) else 'Invalid API response'
        result['errors'].append(dict(base, stage='run_detail', error=safe))
    return result


def write_csv(path, rows, fields):
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            # Prevent spreadsheet formula execution in untrusted job/path fields.
            writer.writerow({key: ("'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r', '\n')) else value) for key, value in row.items()})


def write_reports(output, executions, jobs, summary):
    output.mkdir(parents=True, exist_ok=True)
    identity = ('registry', 'namespace', 'provider', 'version', 'platform', 'identity_source')
    groups = {}
    for event in executions:
        key = tuple(event[k] for k in identity)
        groups.setdefault(key, []).append(event)
    inventory = []
    for key, events in sorted(groups.items()):
        times = sorted(e['timestamp'] for e in events if e['timestamp'])
        inventory.append(dict(zip(identity, key), process_records=len(events),
            run_count=len({(e['owner'], e['repo'], e['run_id'], e['run_attempt']) for e in events}),
            job_count=len({(e['owner'], e['repo'], e['run_id'], e['run_attempt'], e['job_id']) for e in events}),
            first_seen=times[0] if times else '', last_seen=times[-1] if times else ''))
    write_csv(output / 'terraform_providers.csv', inventory, list(identity) + ['process_records', 'run_count', 'job_count', 'first_seen', 'last_seen'])
    fields = ['owner', 'repo', 'workflow', 'run_id', 'run_attempt', 'run_url', 'job_id', 'job_name']
    write_csv(output / 'terraform_provider_executions.csv', executions, fields + list(identity) + ['pid', 'ppid', 'timestamp', 'exe', 'parent_exe', 'parent_command'])
    write_csv(output / 'job_coverage.csv', jobs, fields + ['status', 'process_records', 'error'])
    summary.update(jobs=len(jobs), jobs_downloaded=sum(j['status'] == 'downloaded' for j in jobs),
        jobs_without_telemetry=sum(j['status'] == 'no_telemetry' for j in jobs),
        process_records=sum(j['process_records'] for j in jobs), provider_process_records=len(executions),
        unique_provider_versions=len(inventory))
    write_csv(output / 'repository_discovery.csv', summary.get('repository_discovery', []), ['repo', 'status', 'error'])
    summary['processing_complete'] = summary['listing_complete'] and summary.get('discovery_complete', True) and not summary['errors']
    summary['telemetry_complete'] = (summary['processing_complete'] and not summary['jobs_without_telemetry']
                                     and not summary['runs_not_completed'])
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--org', required=True)
    parser.add_argument('--repo', help='Optional repository name without owner')
    parser.add_argument('--full-scan', action='store_true', help='Inspect all recorded runs without baseline filtering')
    parser.add_argument('--hours', type=float, default=48)
    parser.add_argument('--start-time', type=parse_time)
    parser.add_argument('--end-time', type=parse_time)
    parser.add_argument('--parallel', type=int, default=5)
    parser.add_argument('--output-dir', type=Path, default=Path('terraform-provider-inventory'))
    args = parser.parse_args(argv)
    token = os.environ.get('STEPSECURITY_API_KEY', '').strip()
    if not token:
        parser.error('Set STEPSECURITY_API_KEY (workflow secret: API_KEY)')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.org) or (args.repo and not re.fullmatch(r'[A-Za-z0-9_.-]+', args.repo)):
        parser.error('Invalid organization or repository name')
    if not 1 <= args.parallel <= 20 or not 0 < args.hours < 90 * 24:
        parser.error('--parallel must be 1–20; --hours must be positive and less than 2160')
    now = int(time.time())
    end = args.end_time if args.end_time is not None else now
    start = args.start_time if args.start_time is not None else end - int(args.hours * 3600)
    if not 0 <= start < end <= now or start <= now - 90 * 86400 + 60:
        parser.error('Choose a past window shorter than 90 days (with a 60-second boundary margin)')
    summary = dict(organization=args.org, repository=args.repo, start_utc=utc(start), end_utc=utc(end),
        time_filter='run creation time', attempt_scope='latest returned attempt, pinned for job downloads',
        scan_mode='full' if args.full_scan else 'baseline', scope_limited_by_baseline=not args.full_scan,
        baseline_endpoint=None if args.full_scan else 'registry.terraform.io:443',
        discovery_complete=args.full_scan, repository_discovery=[], candidate_repositories=[],
        listing_pages=0, listing_complete=False, listed_runs=0, inspected_runs=0, runs_not_completed=0, errors=[])
    runs, jobs, executions = [], [], []
    client = Client(token)
    print(f"Window: {summary['start_utc']} through {summary['end_utc']}", flush=True)
    targets = [args.repo] if args.full_scan else []
    if not args.full_scan:
        try:
            targets = discover_repositories(client, args.org, args.repo, args.parallel, summary)
        except (FetchError, ValueError, KeyError, TypeError) as error:
            summary['errors'].append({'stage': 'repository_discovery', 'error': str(error) if isinstance(error, FetchError) else 'Invalid repository-list response'})
        print(f'Fast mode: {len(targets)} candidate repositories; coverage is limited by baseline matches', flush=True)
    listing_ok = True
    for target in targets:
        print(f"Listing runs: {args.org}/{target or '[all repositories]'}", flush=True)
        try:
            list_runs(client, args.org, target, start, end, runs, summary)
        except (FetchError, ValueError, KeyError, TypeError) as error:
            listing_ok = False
            summary['errors'].append({'stage': 'listing', 'repo': target, 'error': str(error) if isinstance(error, FetchError) else 'Invalid listing response'})
    summary['listing_complete'] = listing_ok and summary['discovery_complete']
    summary['listed_runs'] = len(runs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        # Process every listed run in the selected repositories, regardless of per-run network traffic.
        for result in pool.map(lambda r: inspect_run(client, args.org, r), runs):
            jobs.extend(result['jobs'])
            executions.extend(result['executions'])
            summary['errors'].extend(result['errors'])
            summary['inspected_runs'] += 1
            summary['runs_not_completed'] += result.get('run_status', '') not in ('completed', '')
            if summary['inspected_runs'] % 25 == 0:
                print(f"Inspected {summary['inspected_runs']}/{len(runs)} runs; {len(executions)} provider process records", flush=True)
    write_reports(args.output_dir, executions, jobs, summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('errors', 'repository_discovery')}, indent=2))
    print(f"Reports: {args.output_dir}")
    return 0 if summary['processing_complete'] else 1


if __name__ == '__main__':
    sys.exit(main())
