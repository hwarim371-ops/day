"""Check the scheduled collection's GitHub Actions records without dispatching work."""

import argparse
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo


SEOUL = ZoneInfo('Asia/Seoul')
CHECK_TIMES = {'request': time(22, 25), 'completion': time(23, 17)}
ACTIVE_STATUSES = {'queued', 'in_progress', 'waiting', 'requested', 'pending'}


def check_date(now, phase):
    local = now.astimezone(SEOUL)
    # Use the latest occurrence of this check, even when the runner starts after midnight.
    days_late = int(local.time() < CHECK_TIMES[phase])
    return local.date() - timedelta(days=days_late)


def run_titles(day):
    def job_id(seed):
        return UUID(hex=sha256(seed.encode()).hexdigest()[:32])

    # The Apps Script uses the same seeds and formats the first 128 hash bits as a UUID.
    primary = job_id(f'daily-collection:{day.isoformat()}')
    retry = job_id(f'startup-retry:{primary}')
    return {f'Camping job {primary}', f'Camping job {retry}'}


def fetch_runs(api_url, repository, token, day):
    url = f'{api_url.rstrip("/")}/repos/{repository}/actions/workflows/collect.yml/runs'
    start = datetime.combine(day, time(22), SEOUL)
    end = datetime.combine(day + timedelta(days=1), time(), SEOUL) - timedelta(seconds=1)
    created = '..'.join(moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') for moment in (start, end))
    headers = {
        'Accept': 'application/vnd.github+json',
        'Authorization': f'Bearer {token}',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    runs = []
    # GitHub limits a filtered workflow-run search to 1,000 results.
    for page in range(1, 11):
        query = urlencode({'event': 'workflow_dispatch', 'created': created, 'per_page': 100, 'page': page})
        request = Request(f'{url}?{query}', headers=headers)
        with urlopen(request, timeout=20) as response:
            data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get('workflow_runs'), list):
                raise ValueError('실행 목록 응답 형식 오류')
            if data.get('total_count', 0) > 1000:
                raise ValueError('실행 목록 검색 한도 초과')
            runs.extend(data['workflow_runs'])
            if 'rel="next"' not in response.headers.get('Link', ''):
                return runs
    raise ValueError('실행 목록 페이지 한도 초과')


def assess(runs, day, phase):
    titles = run_titles(day)
    matches = [run for run in runs if run.get('display_title') in titles]
    if not matches:
        if any(not run.get('display_title') or (run.get('status') in ACTIVE_STATUSES
                and not run['display_title'].startswith('Camping job ')) for run in runs):
            return 'error', '실행 제목이 확정되지 않아 예약 수집 접수 여부를 확인할 수 없습니다.'
        if phase == 'request':
            return 'warning', '예약 수집 요청이 아직 확인되지 않습니다. 예비 타이머 동작과 최종 점검을 확인해 주세요.'
        return 'error', '예약 수집 요청 누락. 해당 날짜의 자동 수집 실행을 GitHub에서 찾지 못했습니다.'

    details = ', '.join(
        f'{run.get("html_url", "GitHub 실행")} [{run.get("conclusion") or run.get("status", "unknown")}]'
        for run in matches
    )
    succeeded = any(run.get('status') == 'completed' and run.get('conclusion') == 'success' for run in matches)
    active = any(run.get('status') in ACTIVE_STATUSES for run in matches)
    if phase == 'request':
        if not succeeded and not active:
            return 'warning', f'예약 수집 요청 확인. 실행이 성공 없이 종료됐습니다. {details}'
        return None, f'예약 수집 요청 확인. {details}'
    if succeeded:
        return None, f'예약 수집 GitHub 실행 성공. {details}'
    if active:
        return 'error', f'예약 수집 완료 지연. 점검 시각까지 실행이 완료되지 않았습니다. {details}'
    return 'error', f'예약 수집 실패, 중지 또는 일부 확인 필요. 운영 화면에서 저장 상태를 확인해 주세요. {details}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', required=True, choices=CHECK_TIMES)
    parser.add_argument('--date', type=date.fromisoformat, help='예약 수집의 한국 날짜 (YYYY-MM-DD)')
    args = parser.parse_args()
    day = args.date or check_date(datetime.now(timezone.utc), args.phase)
    try:
        runs = fetch_runs(os.environ['GITHUB_API_URL'], os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'], day)
        severity, result = assess(runs, day, args.phase)
    except HTTPError as error:
        severity, result = 'error', f'GitHub Actions 실행 기록 조회 실패 (HTTP {error.code}).'
    except (URLError, TimeoutError):
        severity, result = 'error', 'GitHub Actions 실행 기록 조회 중 네트워크 오류가 발생했습니다.'
    except json.JSONDecodeError:
        severity, result = 'error', 'GitHub Actions 실행 기록 응답을 해석할 수 없습니다.'
    except (KeyError, ValueError) as error:
        severity, result = 'error', f'GitHub Actions 실행 기록을 확인할 수 없습니다 ({error}).'

    message = f'{day.isoformat()} KST · {result}'
    if severity:
        escaped = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print(f'::{severity}::{escaped}')
    else:
        print(message)
    return int(severity == 'error')


if __name__ == '__main__':
    raise SystemExit(main())
