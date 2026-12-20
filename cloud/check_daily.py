"""Audit collection runs. Only the production schedule can request same-day recovery."""

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import re
import time as clock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from cloud.daily import daily_ids
from cloud.runner import Bridge, BridgeRequestError


SEOUL = ZoneInfo('Asia/Seoul')
CHECK_TIMES = {'request': time(22, 25), 'completion': time(23, 17)}
ACTIVE_STATUSES = {'queued', 'in_progress', 'waiting', 'requested', 'pending'}
PRODUCTION_REPO = 'hwarim371-ops/day'
COMPLETION_CRON = '17 14 * * *'


def check_date(now, phase):
    local = now.astimezone(SEOUL)
    # Use the latest occurrence of this check, even when the runner starts after midnight.
    days_late = int(local.time() < CHECK_TIMES[phase])
    return local.date() - timedelta(days=days_late)


def run_titles(day):
    return {f'Camping job {job}' for job in daily_ids(day)}


def scheduled_check(now, cron):
    """Use the actual runner clock, not the nominal firing time of a delayed cron."""
    local = now.astimezone(SEOUL)
    if local.hour == 21 and cron != COMPLETION_CRON:
        return local.date(), 'health'
    if time(22, 10) <= local.time() < time(23, 35):
        return local.date(), 'request'
    if local.time() >= time(23, 35) or local.hour == 0 or cron == COMPLETION_CRON:
        return check_date(now, 'completion'), 'completion'
    return None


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
    runs, expected = [], None
    # GitHub limits a filtered workflow-run search to 1,000 results.
    for page in range(1, 11):
        query = urlencode({'event': 'workflow_dispatch', 'created': created, 'per_page': 100, 'page': page})
        request = Request(f'{url}?{query}', headers=headers)
        with urlopen(request, timeout=20) as response:
            data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get('workflow_runs'), list):
                raise ValueError('실행 목록 응답 형식 오류')
            count = data.get('total_count')
            if (type(count) is not int or count < 0 or expected not in (None, count)
                    or not all(isinstance(item, dict) for item in data['workflow_runs'])):
                raise ValueError('실행 목록 건수 또는 형식 확인 필요')
            expected = count
            if expected > 1000:
                raise ValueError('실행 목록 검색 한도 초과')
            runs.extend(data['workflow_runs'])
            if 'rel="next"' not in response.headers.get('Link', ''):
                if len(runs) != expected:
                    raise ValueError('실행 목록 일부 누락 또는 조회 중 변경')
                return runs
    raise ValueError('실행 목록 페이지 한도 초과')


def assess(runs, day, phase):
    titles = run_titles(day)
    matches = [run for run in runs if run.get('display_title') in titles]
    if not matches:
        if any(not isinstance(run.get('display_title'), str)
               or not re.fullmatch(r'Camping job [a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', run['display_title'])
               for run in runs):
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


def production_schedule(env):
    return (env.get('GITHUB_EVENT_NAME') == 'schedule' and env.get('GITHUB_REF') == 'refs/heads/main'
            and env.get('GITHUB_REPOSITORY') == PRODUCTION_REPO)


def request_recovery(day, env, *, action='daily_rescue'):
    # Read-only checks never use a real job id, even with an older bridge.
    # The Apps Script verifies the signature, Seoul date, lock, saved state and lease.
    try:
        job = '00000000-0000-0000-0000-000000000000' if action != 'daily_rescue' else daily_ids(day)[0]
        bridge = Bridge(env['BRIDGE_URL'], env['BRIDGE_SECRET'], job,
                        env['GITHUB_RUN_ID'] + ':' + env['GITHUB_RUN_ATTEMPT'])
        reply = bridge.call(action, date=day.isoformat())
    except BridgeRequestError as exc:
        if exc.code in {'JOB_NOT_FOUND', 'INVALID_ACTION'}:
            return 'error', 'Google 수집 연결 배포가 당일 복구를 지원하지 않습니다. 운영 앱과 수집기 배포 버전을 확인하세요.'
        return 'error', f'Google 자동 수집 연결을 확인하지 못했습니다. [{exc.code}]'
    except (KeyError, ValueError, TypeError):
        return 'error', 'Google 수집 연결 설정 또는 응답을 확인해 주세요.'
    if not isinstance(reply, dict) or reply.get('date') != day.isoformat():
        return 'error', 'Google 응답의 기준 날짜를 확인할 수 없습니다.'
    reason = reply.get('reason')
    if not isinstance(reason, str):
        return 'error', 'Google 자동 수집 확인 응답이 올바르지 않습니다.'
    if action == 'daily_receipt':
        total, normal, issues = (reply.get(k) for k in ('total','normal','issues'))
        if (all(type(n) is int and 0 <= n <= 100000 for n in (total, normal, issues))
                and normal > 0 and total == normal + issues and reason == ('issues' if issues else 'saved')):
            return ('warning' if issues else None), f'Drive 결과·이력 저장 확인 · 전체 {total}개, 정상 {normal}개, 점검 필요 {issues}개'
        return 'error', 'GitHub 실행은 성공했지만 Drive 게시 기록, 결과 파일 또는 처리 건수를 확인할 수 없습니다.'
    if action == 'daily_health':
        if reason == 'ready':
            return None, 'Google 기본·예비 타이머와 당일 복구 연결 등록 확인. 수집 실행 전입니다.'
        return 'error', 'Google 수집 설정의 기본·예비 타이머와 당일 복구 등록 상태를 확인하세요.'
    if reason == 'submitted':
        return None, '당일 누락 복구를 요청했습니다.'
    if reason == 'manual':
        return 'warning', '당일 22시 이후 전체 수동 수집 결과가 이미 저장되어 자동 복구를 건너뛰었습니다.'
    if reason == 'existing':
        return None, '기존 Google 작업을 유지했습니다.'
    notices = {
        'busy': '다른 작업 진행 중', 'no_targets': '수집 대상 없음', 'expired': '당일 복구 시간 경과',
        'missing_record': '접수 표시와 작업 기록 불일치', 'unreadable': '기존 작업 확인 불가',
        'disabled': '소유자의 자동 수집 설정 확인 필요', 'uncertain': 'GitHub 접수 여부 불명',
    }
    return 'error', '복구 중지 · ' + notices.get(reason, 'Google 작업 확인 필요')


def audit(day, phase, env, *, scheduled=False):
    def read():
        return fetch_runs(env['GITHUB_API_URL'], env['GITHUB_REPOSITORY'], env['GH_TOKEN'], day)

    if phase == 'health':
        if not scheduled or not production_schedule(env):
            return 'error', '사전 점검은 운영 예약 실행에서만 가능합니다.'
        return request_recovery(day, env, action='daily_health')
    runs = read()
    verdict = assess(runs, day, phase)
    if scheduled and phase == 'completion' and verdict[0] is None and production_schedule(env):
        return request_recovery(day, env, action='daily_receipt')
    if not scheduled or phase != 'request' or verdict[0] != 'warning':
        return verdict
    # A failed or cancelled run is already a real request. Never launch it again here.
    if any(run.get('display_title') in run_titles(day) for run in runs):
        return verdict
    if any(run.get('status') != 'completed' for run in runs):
        return 'error', '종료 여부가 불명확한 다른 작업이 있어 자동 복구를 보류합니다.'
    if not production_schedule(env) or scheduled_check(datetime.now(timezone.utc), '') != (day, 'request'):
        return 'error', '자동 복구의 실행 조건이 일치하지 않아 조회만 했습니다.'
    severity, message = request_recovery(day, env)
    if severity:
        return severity, message
    # A POST acknowledgement alone is not evidence that a workflow started.
    for pause in (2, 5, 10):
        clock.sleep(pause)
        result = assess(read(), day, 'request')
        if result[0] is None:
            return 'warning', message + ' ' + result[1]
    return 'error', message + ' GitHub 수집 실행이 아직 확인되지 않습니다. 중복 요청은 하지 않습니다.'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', required=True, choices=[*CHECK_TIMES, 'auto'])
    parser.add_argument('--date', type=date.fromisoformat, help='예약 수집의 한국 날짜 (YYYY-MM-DD)')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    scheduled = args.phase == 'auto'
    if scheduled:
        if args.date or os.environ.get('GITHUB_EVENT_NAME') != 'schedule':
            parser.error('자동 복구는 예약 실행 전용입니다.')
        target = scheduled_check(now, os.environ.get('CHECK_CRON', ''))
        if not target:
            print(f'{now.astimezone(SEOUL):%Y-%m-%d %H:%M} KST · 당일 복구 시간 외. 수집 요청 없음.')
            return 0
        day, phase = target
    else:
        day, phase = args.date or check_date(now, args.phase), args.phase
    try:
        severity, result = audit(day, phase, os.environ, scheduled=scheduled)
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
