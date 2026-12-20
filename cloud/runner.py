"""One authenticated job per ephemeral GitHub Actions runner."""
from __future__ import annotations

import base64
import copy
from datetime import date
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cloud.snapshot import MAX_ZIP, dated_rows, digest, pack, unpack
from cloud.daily import daily_ids

ID_RE = re.compile(r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
RETRYABLE_CODES = {"BUSY", "SERVICE_TEMPORARY"}
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}


class BridgeRequestError(RuntimeError):
    def __init__(self, message, code="CONNECTION_ERROR", action="", cause_code=None):
        super().__init__(message)
        self.code = code
        self.action = action
        self.cause_code = cause_code or code


def envelope(secret, payload, timestamp=None, nonce=None):
    stamp = int(time.time()) if timestamp is None else timestamp
    nonce = nonce or str(uuid.uuid4())
    encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).decode()
    signature = hmac.new(secret.encode(), f"{stamp}\n{nonce}\n{encoded}".encode(), hashlib.sha256).hexdigest()
    return {"timestamp": stamp, "nonce": nonce, "payload": encoded, "signature": signature}


class Bridge:
    def __init__(self, url, secret, job_id, execution):
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "script.google.com" or not re.fullmatch(r"/macros/s/[A-Za-z0-9_-]+/exec", parsed.path) or parsed.query:
            raise ValueError("BRIDGE_URL must be an Apps Script /exec URL")
        if len(secret) < 32 or not ID_RE.fullmatch(job_id):
            raise ValueError("Invalid bridge secret or job ID")
        self.url, self.secret, self.job_id, self.execution = url, secret, job_id, execution
        self.lease = None

    def call(self, action, **kwargs):
        payload = {"action": action, "job_id": self.job_id, "execution": self.execution, "lease": self.lease, **kwargs}
        # Only startup gets a longer recovery window. Never restart collection or DB edits.
        budget, attempts = (480, 12) if action == "claim" else (60, 3) if action == "startup_fail" else (210, 5)
        if action in {"daily_rescue", "daily_health", "daily_receipt"}:
            budget, attempts = 90, 3
        if action == "catalog_history":
            budget, attempts = 35, 1
        deadline = time.monotonic() + budget
        last_error = "클라우드 연결 응답이 없습니다."
        last_code = "CONNECTION_ERROR"
        for attempt in range(attempts):
            body = json.dumps(envelope(self.secret, payload)).encode()
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout = min(100 if action in {"claim", "commit"} else 20 if action == "startup_fail" else 40, remaining)
                with urlopen(Request(self.url, data=body, headers={"Content-Type": "application/json", "Accept": "application/json", "Cache-Control": "no-cache"}), timeout=timeout) as response:
                    value = json.load(response)
                if not isinstance(value, dict):
                    raise BridgeRequestError("클라우드 응답 형식이 올바르지 않습니다. [INVALID_RESPONSE]", "INVALID_RESPONSE", action)
                if not value.get("ok"):
                    code = str(value.get("code", "REQUEST_REJECTED"))
                    if not re.fullmatch(r"[A-Z_]{1,40}", code):
                        code = "REQUEST_REJECTED"
                    last_code = code
                    stage = value.get("stage", action)
                    if not isinstance(stage, str) or not re.fullmatch(r"[a-z_]{1,40}", stage):
                        stage = action
                    ref = value.get("reference", "")
                    ref = ref if isinstance(ref, str) and ID_RE.fullmatch(ref) else ""
                    last_error = f"{str(value.get('error', '클라우드 요청이 거절됐습니다.'))[:250]} [{code}; {stage}]"
                    if ref:
                        last_error += f" 참조: {ref}"
                    if code not in RETRYABLE_CODES or value.get("retryable") is not True:
                        raise BridgeRequestError(last_error, code, action)
                else:
                    return value["value"]
            except HTTPError as exc:
                failed_url = urlparse(exc.geturl())
                # Apps Script serves JSON through a one-time ContentService URL.
                expired_response = (exc.code == 404 and failed_url.scheme == "https"
                                    and failed_url.netloc == "script.googleusercontent.com"
                                    and failed_url.path == "/macros/echo")
                last_code = "RESPONSE_URL_EXPIRED" if expired_response else "HTTP_" + str(exc.code)
                last_error = f"Google 연결 HTTP 오류 [{exc.code}; {action}]"
                if exc.code not in RETRYABLE_HTTP and not expired_response:
                    raise BridgeRequestError(last_error, "HTTP_" + str(exc.code), action) from None
                if expired_response:
                    last_error = f"Google 임시 응답 주소를 다시 요청합니다. [{action}]"
            except URLError as exc:
                if isinstance(exc.reason, ssl.SSLError):
                    raise BridgeRequestError("보안 연결 인증서 확인에 실패했습니다. [TLS_ERROR]", "TLS_ERROR", action) from None
                last_error = f"네트워크 연결이 일시적으로 끊겼습니다. [{action}]"
                last_code = "NETWORK_ERROR"
            except (TimeoutError, json.JSONDecodeError, ConnectionError) as exc:
                last_code = "INVALID_JSON" if isinstance(exc, json.JSONDecodeError) else "TIMEOUT" if isinstance(exc, TimeoutError) else "CONNECTION_RESET"
                last_error = f"Google 응답이 지연되거나 불완전합니다. [{action}]"
            if attempt < attempts - 1:
                delay = min(30, 2 ** (attempt + 1))
                if deadline - time.monotonic() <= delay:
                    break
                print(f"Cloud connection retry {attempt + 1}/{attempts - 1} ({action}; {last_code}).", flush=True)
                time.sleep(delay)
        raise BridgeRequestError("자동 재연결 횟수/시간을 초과했습니다. " + last_error + f" [{last_code}]",
                                 "RETRY_EXHAUSTED", action, last_code)


def execute(bridge, manager, job, published_state=None):
    kind, payload = job["kind"], job["payload"]
    response = {}
    if kind == "business-refresh":
        from booking_store import now
        from naver_room_booking_upgraded import parse_date
        day = parse_date(payload.get("date", "")).isoformat()
        if bridge.call("progress", progress={"message": "저장 자료 영업 보정 재계산 중"})["stopRequested"]:
            raise RuntimeError("Job stopped before business refresh")
        state = manager.state()
        if payload.get("revision") != state["revision"]:
            raise ValueError("DB가 변경되었습니다. 새로고침 후 재계산해 주세요.")
        entries = [e for e in state["entries"] if not e["archived"]]
        valid = [e for e in entries if e.get("business_adjustment") and e["business_adjustment"]["date"] == day]
        closed = sum(e["business_adjustment"]["assumed_closed"] for e in valid)
        total = len(entries)
        dated = sum((e.get("result") or {}).get("date") == day for e in entries)
        missing = total - len(valid)
        response = {"date": day, "normal": len(valid), "assumed_closed": closed, "reviewed": total,
                    "selected_date_results": dated, "available_adjustments": len(valid), "missing_adjustments": missing}
        message = (f"영업 보정 재계산 완료 · 전체 {total}건 확인 · 최근 수집일이 {day}인 항목 {dated}건"
                   f" · 보정 자료 있음 {len(valid)}건, 없음 {missing}건 · 평일 미영업 추정 {closed}건")
        return response, {"state": "completed", "completed": total, "total": total, "normal": len(valid), "issues": 0,
                          "message": message, "logs": [{"time": now(), "text": message}]}
    if kind in {"apply", "archive", "hold", "room-rules", "approve-review"}:
        collect_after = kind == "apply" and payload.get("collect_after") and payload.get("review_edit") is not True
        if collect_after:
            from naver_room_booking_upgraded import parse_date
            parse_date(payload.get("date", ""))
        if bridge.call("progress", progress={"message": "DB 수정 준비 중"})["stopRequested"]:
            raise RuntimeError("Job stopped before DB update")
        method_name = {"room-rules": "set_rules", "approve-review": "approve_review"}.get(kind, kind)
        response = getattr(manager, method_name)(payload)
        if "backup" in response:
            response["backup"] = "Google Drive / 이전 스냅샷"
        if not collect_after:
            if kind in {"archive", "hold"} and payload.get("company_scope") is True:
                count = response["count"]
                action = "목록에서 삭제" if kind == "archive" else "수집 보류" if payload["held"] else "보류 해제"
                message = f"{response['companies']}개 업체 {count}개 분류 {action} 완료"
                return response, {"state": "completed", "message": message, "completed": count, "total": count}
            if kind == "apply" and payload.get("desk_batch") is True:
                count = len(response["saved_keys"])
                return response, {"state": "completed", "message": f"{count}개 분류 일괄 저장 완료",
                                  "completed": count, "total": count}
            return response, {"state": "completed", "message": "DB 수정 및 저장 완료", "completed": 1, "total": 1}
        kind = "collect"
        payload = {"date": payload["date"], "revision": response["revision"], "keys": response["keys"]}
    if kind not in {"collect", "scan", "discover", "verify", "catalog"}:
        raise ValueError("Unsupported job kind")
    manager.start(kind, payload, published_state=published_state, scheduled_date=job.get("scheduled_date"))
    try:
        while manager.busy():
            with manager.lock:
                progress = copy.deepcopy(manager.job)
            feedback = bridge.call("progress", progress=progress)
            if feedback["stopRequested"]:
                manager.stop.set()
            manager.worker.join(timeout=10)
    except Exception:
        manager.stop.set()
        manager.worker.join(timeout=90)
        raise
    if manager.job["state"] == "failed":
        if response.get("keys"):
            response["collection_failed"] = True
            progress = copy.deepcopy(manager.job)
            progress.update(state="issues", message="DB 수정 반영 완료 · 재수집 실패: " + manager.job["message"])
            return response, progress
        if manager.job.get("review_recollection", {}).get("completed", 0) > 0:
            progress = copy.deepcopy(manager.job)
            progress.update(state="issues", message="일부 재수집 완료 · 나머지 대기: " + manager.job["message"])
            return response, progress
        if manager.job.get("change_review"):
            bridge.call("progress", progress=copy.deepcopy(manager.job))
        raise RuntimeError(manager.job["message"])
    return response, copy.deepcopy(manager.job)


def backfill_catalogs(bridge, manager, claim):
    as_of = claim.get("catalog_history_as_of")
    job = claim["job"]
    if (not isinstance(as_of, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of)
            or job["kind"] != "catalog" or job["payload"].get("all") is not True):
        return
    record = manager.data.setdefault("weekly_catalog_backfill_v1", {"completed": []})
    if record.get("attempted_on") == as_of or len(record["completed"]) == 3:
        return
    record["attempted_on"] = as_of
    for week in (1, 2, 3):
        if week in record["completed"]:
            continue
        try:
            archive = bridge.call("catalog_history", week=week)
            if archive.get("stopRequested"):
                return True
            if archive.get("missing") is not True:
                encoded, checksum = archive["bundle"], archive["sha256"]
                if len(encoded) > 4 * ((MAX_ZIP + 2) // 3) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
                    raise ValueError("Invalid historical bundle metadata")
                with tempfile.TemporaryDirectory(prefix="camping-catalog-") as folder:
                    unpack(base64.b64decode(encoded, validate=True), folder, checksum)
                    workspace = Path(folder) / "백업" / "통합관리" / "workspace.json"
                    manager.ingest_catalog_history(json.loads(workspace.read_text(encoding="utf-8"))["catalogs"])
            record["completed"].append(week)
        except Exception:
            # Leave the slot open for another day. The current collection is independent.
            print("Historical room lookup deferred; proceeding with current collection.", flush=True)
            break
    manager.persist()


def master_signature(manager):
    """Fingerprint the room and price master separately from booking results and their queue."""
    metadata = {key: value for key, value in manager.store.meta.items()
                if key not in {"changed", "review_recollection_pending"} and value not in ({}, [])}
    ledger_fields = ("room_bindings", "catalog_unit_bindings", "catalog_reviews", "catalogs",
                     "catalog_evidence", "catalog_group_evidence", "weekly_catalog_backfill_v1")
    ledgers = {key: manager.data.get(key) or {} for key in ledger_fields}
    canonical = json.dumps([metadata, ledgers], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return digest(manager.store.db.read_bytes()), digest(canonical.encode("utf-8"))


def restore_schedule(job, job_id):
    """Older Google worker deployments omit scheduled_date on signed claims."""
    payload = job.get("payload") or {}
    if job.get("scheduled_date") or job.get("kind") != "collect" or payload.get("all") is not True:
        return
    day = payload.get("date")
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return
    if job_id in daily_ids(date.fromisoformat(day)):
        job["scheduled_date"] = day
        print("::warning::Google 수집 연결의 이전 버전에서 날짜별 작업 번호를 확인했습니다. 연결 배포 버전을 확인하세요.")


def check_dated_rows(bundle, day, progress):
    """Publish any partial data, but do not turn an incomplete date into a successful run."""
    counts = dated_rows(bundle, day)
    progress["daily_rows"] = counts
    if progress.get("state") not in {"completed", "issues"}:
        return
    if (progress.get("date") != day or not counts["targets"] or
            not (counts["recorded"] == counts["targets"] == progress.get("total"))):
        progress["state"] = "issues"
        progress["message"] = (f'{day} 화면과 이력의 날짜 확인 필요 · '
                               f'기록 {counts["recorded"]}개 / 대상 {counts["targets"]}개. 저장 자료는 유지합니다.')


def verify_daily_receipt(result, progress):
    """Only use a 'saved with issues' warning for a complete, reconciled set of rows."""
    total, done, normal, issues = (progress.get(k) for k in ("total", "completed", "normal", "issues"))
    valid = (all(type(n) is int and n >= 0 for n in (total, done, normal, issues))
             and total == done == normal + issues and normal > 0)
    if result.get("saved") is not True:
        raise BridgeRequestError("Drive 저장 여부를 확인하지 못했습니다.", "DAILY_INCOMPLETE", "commit")
    rows = progress.get("daily_rows")
    if rows is not None:
        if not valid or rows["date"] != progress.get("date") or not (rows["targets"] == rows["recorded"] == total):
            raise BridgeRequestError("당일 자료는 저장됐지만 처리 건수와 날짜별 이력을 대조해야 합니다.", "DAILY_INCOMPLETE", "commit")
        print(f'{rows["date"]} · 화면 및 이력에 날짜가 일치하는 항목 {rows["recorded"]}/{total}')
    if valid and progress.get("state") == "issues" and issues:
        print(f"::warning::Drive 저장 완료 · 전체 {total}개 처리 · 정상 {normal}개 · 점검 필요 {issues}개")
        return
    if not valid or result.get("daily_complete") is False or progress.get("state") != "completed" or issues:
        raise BridgeRequestError("당일 자료는 저장됐지만 처리 범위를 확인해야 합니다.", "DAILY_INCOMPLETE", "commit")


def run(bridge):
    from booking_manager import Manager
    try:
        claim = bridge.call("claim", startup_recovery=True)
    except BridgeRequestError as exc:
        # A lost claim response means the server may own a lease we never received.
        try:
            bridge.call("startup_fail", code=exc.cause_code)
        except Exception:
            print("Startup failure could not reach Drive; the cloud monitor will check this run.", flush=True)
        raise
    if claim.get("terminal"):
        if claim.get("saved") is True and claim.get("state") in {"completed", "issues"}:
            if claim.get("daily_complete") is False:
                raise BridgeRequestError("예약 수집 결과는 저장됐으며 점검이 필요한 항목이 있습니다.", "DAILY_INCOMPLETE", "claim")
            print("Job snapshot already saved; no collection repeated.")
            return
        raise BridgeRequestError("Job ended without a successful saved snapshot.", "JOB_NOT_COMPLETED", "claim")
    bridge.lease = claim["lease"]
    try:
        restore_schedule(claim["job"], getattr(bridge, "job_id", None))
        with tempfile.TemporaryDirectory(prefix="camping-job-") as temp:
            published_state = unpack(base64.b64decode(claim["bundle"], validate=True), temp, claim["sha256"])
            manager = Manager(temp)
            master_before = master_signature(manager) if claim["job"]["kind"] == "collect" else None
            # Persist the no-retry boundary before any browser or DB operation.
            if bridge.call("progress", progress={"state": "running", "message": "작업 시작 확인 · 수집 준비 중"})["stopRequested"]:
                raise RuntimeError("Job stopped before execution")
            if backfill_catalogs(bridge, manager, claim):
                raise RuntimeError("Job stopped before collection")
            response, progress = execute(bridge, manager, claim["job"], published_state)
            if progress.get("date_closed") and not progress.get("completed"):
                raise RuntimeError("한국 날짜가 바뀌어 새 예약 관측을 시작하지 않았습니다. 마지막 저장 결과를 유지합니다.")
            bridge.call("progress", progress={**progress, "message": "Google Drive에 결과 저장 중"})
            bundle = pack(manager)
            if master_before is not None and master_signature(manager) != master_before:
                raise RuntimeError("예약 수집 중 객실·단가 원장 변경이 감지되어 결과 저장을 중단했습니다.")
            if claim["job"].get("scheduled_date"):
                check_dated_rows(bundle, claim["job"]["scheduled_date"], progress)
            result = bridge.call("commit", bundle=base64.b64encode(bundle).decode(), sha256=digest(bundle), response=response, progress=progress)
            if not result.get("saved"):
                raise RuntimeError("Drive did not confirm the saved snapshot")
            if progress.get("state") not in {"completed", "issues"}:
                raise RuntimeError("Job stopped; partial snapshot saved but collection was not completed")
            print(f"Drive snapshot saved. Outcome: {progress['state']}; processed {progress.get('completed', 0)}/{progress.get('total', 0)}.")
    except Exception as exc:
        try:
            bridge.call("fail", message=str(exc)[:600])
        except Exception:
            pass
        raise
    if claim["job"].get("scheduled_date"):
        verify_daily_receipt(result, progress)
    elif result.get("daily_complete") is False:
        # The saved snapshot is authoritative. Surface the incomplete result without retrying or marking it unsaved.
        raise BridgeRequestError("예약 수집 결과는 저장됐으며 점검이 필요한 항목이 있습니다.", "DAILY_INCOMPLETE", "commit")


if __name__ == "__main__":
    try:
        run(Bridge(os.environ["BRIDGE_URL"], os.environ["BRIDGE_SECRET"], os.environ["JOB_ID"],
            os.environ.get("GITHUB_RUN_ID", "local") + ":" + os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
    except BridgeRequestError as exc:
        if exc.code == "DAILY_INCOMPLETE":
            print(f"::warning::{exc} 운영 화면에서 수집 기록을 확인해 주세요.", file=sys.stderr)
        else:
            print(f"Cloud connection failed [{exc.code}; {exc.action}; {exc.cause_code}]. Open the private web app for details.", file=sys.stderr)
        sys.exit(1)
    except Exception:
        # Avoid dumping URLs, request envelopes or local workbook content into Actions logs.
        print("Cloud job failed. Open the private web app job log for details.", file=sys.stderr)
        sys.exit(1)
