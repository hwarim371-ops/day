"""Loopback-only desktop workspace. The existing collector remains the parser."""
from __future__ import annotations

import argparse
import atexit
import copy
import json
import hashlib
import mimetypes
import booking_file_lock
import os
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
import unicodedata
from collections import Counter
import webbrowser
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen, Request

SUPPORT = Path(__file__).resolve().parent
sys.path.insert(0, str(SUPPORT / "python_packages"))
if (SUPPORT / "ms-playwright").exists():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(SUPPORT / "ms-playwright"))

import naver_room_booking_upgraded as core
from booking_store import Store, collectible_entries, atomic_json, read_json, clean_rooms, entry_key, fingerprint, exact_price, now, overlapping_rooms, validate_room_ownership
from booking_discovery import search_places, verify_place, place_id
from openpyxl import load_workbook, Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from room_classifier import (PARSER_VERSION, MANUAL_SCOPE_REASON, USER_EXCLUSION_REASON,
                             filtered_snapshot, partition, item_key, normalize, grouped_room_inventory)
from room_reconcile import exact_bindings, plan_changes, catalog_signature
from booking_matches import (annotate_room_matches, record_room_identities, annotate_catalog_matches,
                             exact_catalog_products, merge_catalog_proofs, confirmed_reservation_fact)
from booking_catalog_review import collect_catalog, project_catalog_review
from booking_catalog_source import catalog_merchant
from booking_detail import dated_item_url
from room_stays import booking_closed_label
from booking_group_matches import annotate_group_matches, ingest_group_catalogs
from booking_pricing import apply_catalog_rates, PRICE_ISSUE_LABELS, only_price_changed, pending_detail_reads
from booking_exclusive import exclusive_review, project_exclusive_offers
from booking_schedule import dated_zone_offers
from booking_selected_sales import replay_registered_sales, selected_day_sales
from booking_grouped_products import grouped_sale_products
from booking_business import POLICY, assess, desk_history, expected_room_count, valid_counts, valid_day, history_review_marker, observed_day_sales, recover_history_reviews, reviewed_histories, unique_dated_entries

VERSION = "2.23.3"
AUTO_REVIEW_COMPANIES = 8
AUTO_REVIEW_SECONDS = 180


def access_blocked(error):
    return any(word in str(error) for word in ("접근 제한", "접근을 제한", "접근이 제한"))


def room_type_observation(result):
    return (result.get("occupancy_scope") == "room_type" and result.get("inventory_verified") is True
            and result.get("occupancy_evidence") == "unknown" and result.get("missing") == 0
            and result.get("status") == "객실형 판매상태 확인 · 실물 객실 수 미확인")


def restore_booking_labels(result, catalog, expected):
    """Recheck only the same saved collection's individual dated booking cards."""
    if (not result or not catalog or result.get("inventory_verified") is not True or not result.get("checked_at")
            or result.get("checked_at") != catalog.get("checked_at") or result.get("superseded")
            or result.get("occupancy_scope") == "room_type" or result.get("group_offer_reviews")):
        return
    snapshot = catalog.get("snapshot") or {}
    day = valid_day(result.get("date"))
    if (not day or day == date.max or snapshot.get("checkin_date") != day.isoformat()
            or snapshot.get("listingStable") is not True or snapshot.get("occupancy_evidence") != "verified"):
        return
    items = {}
    for card in snapshot.get("roomCards") or []:
        key = item_key(card)
        items[key] = None if key in items else card
    checks = result.get("room_checks") or []
    updated = False
    for check in checks:
        key = check.get("identity_item_key")
        card = items.get(key)
        if (not card or not check.get("matched") or check.get("availability_state") != "closed"
                or check.get("sale_basis") or check.get("detail_availability") in {"conflict", "restricted"}
                or not dated_item_url(check.get("source_url"), key, day)):
            continue
        label = booking_closed_label(card, day)
        if label:
            check.update(sale_confirmed=True, sale_basis="booking_closed", source_status_labels=[label])
            updated = True
    if updated and expected and result.get("status") in {"정상", "예약마감 관측 · 실제 매진 미확인"}:
        fact = confirmed_reservation_fact(checks, day, expected)
        observed = result.get("raw_observation") or {}
        if fact and (not observed or (observed.get("closed"), observed.get("total")) == (fact["reserved"], fact["total"])):
            result["reservation_fact"] = fact
            result["booking_labels_revalidated"] = True
            if observed:
                result["raw_observation"] = {**observed, "confirmed_sold": fact["reserved"]}
            if result["status"] == "예약마감 관측 · 실제 매진 미확인":
                result["status"] = price_review_status(checks) if not result.get("pricing_verified") else "예약 완료 원본 확인 · 재집계 대기"


def needs_change_review(row):
    proposal, result = row.get("proposal") or {}, row.get("result") or {}
    closed = result.get("occupancy_evidence") == "closed" and result.get("status") == "휴장 확인"
    return bool(not row.get("archived") and (row.get("changed") or proposal.get("changed") or proposal.get("collection_review")
                or result and ((result.get("status") != "정상" and not closed)
                               or result.get("stale") and not result.get("legacy") and not result.get("parser_stale_only"))))


def change_review_kind(row):
    if not needs_change_review(row):
        return None
    p, result = row.get("proposal") or {}, row.get("result") or {}
    if "중복" in str(result.get("status", "")):
        return "inventory"
    if row.get("review_reason_type") == "inventory" and result.get("matched") and not p.get("error"):
        return "inventory"
    if p.get("error") or p.get("collection_review"):
        return "source"
    if p.get("added") or p.get("review") or p.get("verified_change"):
        return "inventory"
    return "source"


def review_diagnosis(row):
    result, proposal = row.get("result") or {}, row.get("proposal") or {}
    status = str(result.get("previous_status") if result.get("status") == "수정 저장 완료 · 재수집 대기" else result.get("status", ""))
    if not needs_change_review(row) and not row.get("review_recollection_pending"):
        return None, 0
    # An old catalogue or a grouped DB label does not establish today's source.
    if result.get("matched") == 0 and proposal.get("error"):
        return "source", result.get("missing", 0)
    if result.get("group_offer_reviews"):
        return "inventory", len(result["group_offer_reviews"])
    group_issue = exclusive_review(result.get("exclusive_offers") or [])
    if group_issue:
        return group_issue[:2]
    missing = result.get("missing") or 0
    diagnosis = result.get("diagnosis") or {}
    partial_list = (missing and result.get("matched") and not proposal.get("error")
                    and (diagnosis.get("missing") or diagnosis.get("inactive_new")))
    if (proposal.get("added") or proposal.get("review") or "중복" in status or partial_list
            or result.get("occupancy_scope") == "room_type" or row.get("room_inventory")):
        candidates = len(proposal.get("added", [])) + len(proposal.get("review", []))
        blocked = max(missing, candidates, len(row.get("room_inventory", [])))
        if result.get("occupancy_scope") == "room_type":
            blocked = max(blocked, result.get("matched", 0))
        return "inventory", blocked
    if "예약 상세" in status and not result.get("missing"):
        return "availability", sum(c.get("detail_availability") in {"restricted", "conflict"}
                                   for c in result.get("room_checks", []))
    if ((result.get("raw_observation") and not result.get("reservation_fact")) or "실제 매진 미확인" in status):
        return "availability", result.get("matched", 0)
    price_only = ("객실 금액" in status or "객실별 금액 검증" in status or "원본에 금액 미표시" in status
                  or "금액 범위·단위 미확인" in status)
    if price_only:
        return "pricing", sum(check.get("price_amount") is None for check in result.get("room_checks", []))
    return "source", result.get("missing", 0)


def price_review_status(checks):
    missing = [check for check in checks if check.get("price_amount") is None]
    incomplete = pending_detail_reads(missing)
    if incomplete:
        return f"객실 금액 미확인 {len(missing)}개 · 선택 날짜 상품 상세 재조회 필요 {incomplete}개"
    if missing and all(check.get("price_issue") == "closed_hidden" for check in missing):
        return f"마감 객실 {len(missing)}개 · 원본에 금액 미표시 · DB 금액 확인 필요"
    if missing and all(check.get("price_issue") in {"range", "duration", "unconfirmed"} for check in missing):
        return f"객실 {len(missing)}개 · 금액 범위·단위 미확인 · DB 금액 확인 필요"
    return f"객실 금액 미확인 {len(missing)}개 · DB 금액 확인 필요"


def review_proposal(proposal, rooms, *, manual=False, excluded=()):
    """Keep unsupported removals out of the editor, including saved older proposals."""
    if not proposal or not proposal.get("changed") or proposal.get("verified_change") or proposal.get("manual_new") or proposal.get("manual_new_review"):
        return proposal
    if proposal.get("before", rooms) != rooms:
        return proposal
    excluded_names = {normalize(card["title"]) for card in excluded}
    added = [name for name in proposal.get("added", []) if normalize(name) not in excluded_names]
    review = [item for item in proposal.get("review", []) if normalize(item.get("title")) not in excluded_names]
    if (added or review) and not manual:
        return proposal
    missing = proposal.get("removed") or proposal.get("source_missing") or []
    filtered = bool(proposal.get("added") or proposal.get("review"))
    if not (missing or filtered or manual or proposal.get("error") or proposal.get("proposed") == rooms):
        return proposal
    if missing:
        reason = f"예약 원본에서 기존 객실 {len(missing)}개 미확인 · 등록 목록 유지"
    elif filtered:
        reason = "비객실·중복 판매상품 제외 · 등록 목록 유지"
    else:
        reason = proposal.get("review_reason") or "예약 원본 재확인 필요"
    return {**proposal, "added": [], "removed": [], "review": [], "proposed": rooms, "changed": False,
            "safe": False, "verified_change": False, "collection_review": True, "review_reason": reason,
            "manual_missing" if manual else "source_missing": list(missing)}


def incomplete_catalog(snapshot):
    return (not snapshot.get("roomCards") or snapshot.get("listingStable") is False
            or snapshot.get("occupancy_evidence") in {"closed", "unknown"})


def label_legacy_exclusions(items, catalog_items):
    """Old manual proposals used the same reason for scope filtering and saved exclusions."""
    by_title = {}
    for card in catalog_items:
        title = card["title"]
        by_title[title] = None if title in by_title else card
    labeled = []
    for item in items:
        match = by_title.get(item.get("title"))
        if (match and not item.get("itemKey") and item.get("reason") == USER_EXCLUSION_REASON
                and match["mode"] != "exclude" and core.BOOKING_ITEM.fullmatch(match["itemKey"])):
            item = {**item, "itemKey": match["itemKey"], "reason": MANUAL_SCOPE_REASON}
        labeled.append(item)
    return labeled


def manual_name_key(value):
    name = normalize(unicodedata.normalize("NFKC", str(value or ""))).translate(str.maketrans("‐‑–−", "----"))
    dimensions = re.fullmatch(r"(.+?)[(\[]([0-9]+(?:\.[0-9]+)?)m[*×x]([0-9]+(?:\.[0-9]+)?)m[)\]]", name)
    if dimensions:
        unit = re.sub(r"(?<=\d)번$", "", dimensions[1])
        return f"{unit}({dimensions[2]}m×{dimensions[3]}m)"
    return name


def manual_products(snapshot):
    cards = snapshot.get("roomCards", [])
    identities = Counter(item_key(card) for card in cards)
    return {identity: card for card in partition(snapshot)["room"]
            if core.BOOKING_ITEM.fullmatch(identity := item_key(card)) and identities[identity] == 1
            and card.get("schemaVersion") == 3 and card.get("unitEvidence") and card.get("overnightEvidence")}


def manual_product_bindings(rooms, products):
    by_name = {}
    for identity, card in products.items():
        by_name.setdefault(manual_name_key(card["title"]), []).append(identity)
    names = Counter(map(manual_name_key, rooms))
    return {normalize(name): candidates[0] for name in rooms
            if (label := manual_name_key(name)) and names[label] == 1
            and len(candidates := by_name.get(label, [])) == 1}


def bound_rate_plans(entry, snapshot, bindings, groups):
    """Map a registered extra rate back to its registered room in a complete dated listing."""
    if (snapshot.get("listingStable") is not True or snapshot.get("occupancy_evidence") != "verified"
            or groups["review"] or not any(c.get("duplicateRoomItem") for c in groups["excluded"])):
        return {}
    products = {item_key(card): card for card in groups["room"]}
    offers = {item_key(card): card for card in groups["excluded"] if card.get("duplicateRoomItem")}
    registered = {bindings.get(normalize(name)): name for name in entry.rooms}
    if (None in registered or len(registered) != len(entry.rooms) or not products.keys() <= registered.keys()
            or registered.keys() - products.keys() - offers.keys()):
        return {}
    raw_ids = Counter(item_key(c) for c in snapshot["roomCards"])
    if any(raw_ids[key] != 1 for key in registered):
        return {}
    plans = {}
    for identity in registered.keys() & offers.keys():
        offer = offers[identity]
        room = offer["duplicateRoomItem"]
        if (room not in products or normalize(registered[identity]) != normalize(offer["title"])
                or normalize(registered[room]) != normalize(products[room]["title"])):
            return {}
        plans[registered[identity]] = registered[room]
    return plans


class Manager:
    def __init__(self, folder):
        self.store = Store(folder)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.state_path = self.store.home / "workspace.json"
        self.order_path = self.store.home / "list_order.json"
        self.data = read_json(self.state_path, {"results": {}, "proposals": {}, "discoveries": [], "jobs": []})
        self.data.setdefault("catalogs", {})
        self.data.setdefault("dated_sources", {})
        self.data.setdefault("room_bindings", {})
        self.data.setdefault("catalog_evidence", {})
        self.data.setdefault("catalog_group_evidence", {})
        if "catalog_unit_bindings" not in self.data:
            # 2.20 kept the matched official IDs in the most recent undated receipt.
            ledger = self.data["catalog_unit_bindings"] = {}
            for key, receipt in self.data.get("catalog_reviews", {}).items():
                if not receipt.get("verified") or not receipt.get("checked_at"):
                    continue
                merchant = catalog_merchant(receipt.get("source_url"))
                units = {}
                for row in receipt.get("rooms", []):
                    name, iid = normalize(row.get("room_name")), row.get("item_key") or ""
                    match = core.BOOKING_ITEM.fullmatch(iid)
                    if name and match and match[1] == merchant:
                        units[name] = {"item_key": iid, "checked_at": receipt["checked_at"]}
                if units:
                    ledger[key] = units
        if "history_reviews" not in self.data:
            legacy_entries = self.store.entries()[0] if self.data["jobs"] and self.store.db.exists() else []
            labels = {f"{e.major} / {e.sheet_title}": entry_key(e) for e in legacy_entries}
            self.data["history_reviews"] = recover_history_reviews(self.data["jobs"], labels)
        self.legacy = self.store.legacy_results()
        self.legacy_stamp = time.monotonic()
        self.job = {"state": "idle", "message": "대기 중", "completed": 0, "total": 0, "logs": []}
        for job in self.data["jobs"]:
            if job["state"] == "running":
                job.update(state="interrupted", message="프로그램 종료로 작업이 중단되었습니다.", finished_at=now())
        self.persist()

    def persist(self):
        with self.lock:
            # The current receipt is published in full. Keep historical detail once
            # under catalog_review so repeated AI checks fit in a Drive snapshot.
            for job in self.data["jobs"]:
                if job is self.job or job.get("kind") != "catalog":
                    continue
                audit = job.get("ai_review") or {}
                if "rows" in audit and audit["rows"] == (job.get("catalog_review") or {}).get("rows"):
                    job["ai_review"] = {k: v for k, v in audit.items() if k != "rows"}
            atomic_json(self.state_path, self.data)

    def busy(self):
        return bool(self.worker and self.worker.is_alive())

    def log(self, message):
        with self.lock:
            self.job["message"] = str(message)
            self.job["logs"] = (self.job["logs"] + [{"time": now(), "text": str(message)}])[-500:]

    def histories(self):
        return reviewed_histories(self.store.histories(), [], self.data["history_reviews"])

    def state(self, histories=None):
        with self.lock:
            if not self.busy() and time.monotonic() - self.legacy_stamp > 30:
                self.legacy = self.store.legacy_results()
                self.legacy_stamp = time.monotonic()
            entries, rev = self.store.entries()
            if histories is None:
                histories = self.histories()
            archived = set(self.store.meta["archived"])
            held_companies = set(self.store.meta.get("held_companies", ()))
            overlapping = set().union(*overlapping_rooms(entries, archived).values())
            review_pending = self.store.meta.get("review_recollection_pending", {})
            capture_choices = self.capture_choices(e for e in entries if entry_key(e) not in archived)
            rows = []
            for e in entries:
                key = entry_key(e)
                current_fingerprint = fingerprint(e)
                current_rules = self.rules_revision(e.company_id)
                current = self.data["results"].get(key)
                review_token = review_pending.get(key)
                review_identity_attempted = bool(current and review_token and not current.get("superseded")
                    and current.get("review_recollection_token") == review_token and current.get("fingerprint") == current_fingerprint
                    and current.get("rules_revision") == current_rules and e.excel_row not in overlapping)
                review_attempted = bool(review_identity_attempted and current.get("parser_version") == PARSER_VERSION)
                candidates = [r for r in (current, self.legacy.get(key)) if r]
                result = max(candidates, key=lambda r: r.get("checked_at", "")) if candidates else None
                result = copy.deepcopy(current if review_attempted else result)
                attempted = bool(result and not result.get("superseded")
                    and result.get("fingerprint") == current_fingerprint
                    and result.get("parser_version") == PARSER_VERSION
                    and result.get("rules_revision") == current_rules)
                pending = bool(review_token) or (key in self.store.meta["changed"] and not attempted)
                if result:
                    parser_stale = result.get("parser_version") != PARSER_VERSION
                    db_stale = (result.get("fingerprint") != current_fingerprint
                                or result.get("rules_revision") != current_rules or pending)
                    result["stale"] = parser_stale or db_stale
                    result["parser_stale_only"] = bool(parser_stale and not db_stale and e.excel_row not in overlapping)
                    if e.excel_row in overlapping:
                        result["stale"] = True
                        result["status"] = "분류 간 객실 중복: 객실 배정 확인 필요"
                    elif (result.get("status") == "정상" and result.get("price_basis") != "ledger"
                          and (result.get("pricing_verified") is not True or result.get("counting_eligible") is not True)):
                        result["status"] = "객실별 금액 검증 필요 · 재집계 필요"
                        result["counting_eligible"] = False
                    if result.get("superseded") or (review_token and not review_attempted):
                        result["previous_status"] = result["status"]
                        result["status"] = "수정 저장 완료 · 재수집 대기"
                if result and (pending or result.get("stale") or result.get("superseded") or result.get("status") != "정상"):
                    result["counting_eligible"] = False
                proposal = self.data["proposals"].get(key)
                if proposal and proposal.get("safe") and proposal.get("verified_change") is not True:
                    proposal = {**proposal, "safe": False}
                catalog = self.data["catalogs"].get(e.company_id) or self.data["dated_sources"].get(e.company_id)
                if (result and not pending and not db_stale and key not in archived and e.excel_row not in overlapping
                        and not (proposal or {}).get("changed") and not any(grouped_room_inventory(r) for r in e.rooms)):
                    restore_booking_labels(result, self.data["dated_sources"].get(e.company_id, catalog), expected_room_count(e.rooms, result))
                if (result and attempted and key not in archived and e.company_id not in held_companies
                        and e.excel_row not in overlapping and (not pending or review_attempted)
                        and not (proposal or {}).get("changed") and not (proposal or {}).get("error")):
                    if "grouped_sale_products" not in result:
                        receipts = grouped_sale_products(e.rooms, result, self.data["dated_sources"].get(e.company_id),
                            company_id=e.company_id, rules=self.rules(e.company_id), bindings=self.catalog_bindings(e))
                        if receipts:
                            other_ids = {identity for other, links in self.data["room_bindings"].items() if other != key
                                         for identity in links.values()}
                            result["grouped_sale_products"] = [row for row in receipts if row["item_key"] not in other_ids]
                    exclusive = project_exclusive_offers(e.rooms, result, self.data["dated_sources"].get(e.company_id),
                        company_id=e.company_id, rules=self.rules(e.company_id), bindings=self.catalog_bindings(e))
                    if exclusive:
                        result.update(exclusive)
                        sales = exclusive["selected_day_sales"] or {}
                        issue = exclusive_review(exclusive["exclusive_offers"])
                        if issue and result["status"].startswith("구역 전체 대관"):
                            result.update(source_status=result["status"], status=issue[2])
                        if (not issue and not exclusive["group_offer_reviews"] and result.get("identity_inventory_verified")
                                and sales.get("count_basis") == "registered_closure" and sales.get("unknown") == 0
                                and not sales.get("physical_scope_unknown")
                                and all(o["state"] != "unknown" for o in exclusive["exclusive_offers"])
                                and result["status"].startswith("구역 전체 대관") and not (proposal or {}).get("review")):
                            result.update(source_status=result["status"], status="정상", collection_review=False)
                            if proposal:
                                proposal = {**proposal, "collection_review": False, "review_reason": ""}
                    replayed = replay_registered_sales(e.rooms, result, self.data["dated_sources"].get(e.company_id),
                        company_id=e.company_id, rules=self.rules(e.company_id), bindings=self.catalog_bindings(e))
                    if replayed:
                        result.update(selected_day_sales=replayed, registered_sales_replayed=True,
                                      source_status=result.get("source_status") or result["status"])
                        if replayed.get("unknown"):
                            result["status"] = f"선택 날짜 객실 원본 미확인 {replayed['unknown']}개"
                            result["counting_eligible"] = False
                        else:
                            result["status"] = "정상"
                        if proposal and proposal.get("collection_review") and not replayed.get("unknown"):
                            proposal = {**proposal, "collection_review": False}
                elif result:
                    result.pop("grouped_sale_products", None)
                groups = partition(catalog["snapshot"], self.rules(e.company_id)) if catalog else {}
                manual = self.manual_rooms(e)
                proposal = review_proposal(proposal, e.rooms, manual=manual, excluded=groups.get("excluded", []))
                if (manual and proposal and proposal.get("excluded") and result and catalog and result.get("checked_at")
                        and catalog.get("checked_at") == result["checked_at"] and result.get("rules_revision") == current_rules
                        and proposal.get("manual") and proposal.get("before") == e.rooms
                        and proposal["excluded"] == result.get("excluded_items")):
                    products = [card for group in groups.values() for card in group]
                    result["excluded_items"] = label_legacy_exclusions(proposal["excluded"], products)
                    proposal = {**proposal, "excluded": result["excluded_items"]}
                groups = {name: [{k: item.get(k) for k in ("itemKey", "title", "decision", "reason", "mode", "inventoryUnits", "inventoryUnitCount", "inventoryEvidence")}
                                 for item in items] for name, items in groups.items()}
                for items in groups.values():
                    for item in items:
                        item.update(capture_choices.get((e.company_id, item["itemKey"]), {}))
                rows.append({**asdict(e), "key": key, "region": self.store.meta["regions"].get(key, ""),
                    "archived": key in archived, "held": e.company_id in held_companies,
                    "changed": pending, "pending_collection": pending,
                    "review_recollection_pending": bool(review_token and key not in archived),
                    "review_recollection_attempted": review_attempted, "review_identity_attempted": review_identity_attempted,
                    "result": result, "proposal": proposal, "price_amount": exact_price(e.price),
                    "item_groups": groups, "rules_revision": current_rules,
                    "items_checked_at": catalog.get("checked_at") if catalog else None})
                rows[-1]["room_inventory"] = [{"room": room, **inventory} for room in e.rooms
                    if (inventory := grouped_room_inventory(room))]
                rows[-1]["catalog_review"] = self.data.get("catalog_reviews", {}).get(key)
                rows[-1]["catalog_prices"] = self.store.meta.get("catalog_prices", {}).get(key, {})
                rows[-1]["unit_prices"] = self.store.meta.get("unit_prices", {}).get(key, {})
                rows[-1]["room_authority"] = "manual" if manual else "auto"
                rows[-1]["review_reason_type"], rows[-1]["review_blocked_count"] = review_diagnosis(rows[-1])
                rows[-1]["review_kind"] = change_review_kind(rows[-1])
                rows[-1]["price_policy"] = self.store.meta.get("price_policy", {}).get(key, {})
                valid = (result and result.get("status") == "정상" and not result.get("stale")
                         and not result.get("superseded") and not pending and key not in archived
                         and valid_counts(result) and result["total"] == expected_room_count(e.rooms, result)
                         and (result.get("price_basis") == "ledger" or result.get("pricing_verified") is True)
                         and result.get("counting_eligible") is True)
                rows[-1]["business_adjustment"] = assess(histories.get(key, []), {
                    **result, "revenue": result.get("revenue")
                }) if valid else None
            rows = unique_dated_entries(rows)
            annotate_room_matches(rows)
            catalog_links = {entry_key(e): self.catalog_bindings(e) for e in entries}
            rules, inactive = self.store.meta.get("room_rules", {}), self.store.meta.get("auto_inactive_rooms", {})
            annotate_catalog_matches(rows, catalog_links, self.data["catalog_evidence"], rules, inactive)
            annotate_group_matches(rows, self.data["catalog_group_evidence"], catalog_links, rules, inactive)
            for row in rows:
                row["catalog_review"] = project_catalog_review(row)
            order = read_json(self.order_path, {"keys": [], "revision": ""})
            return copy.deepcopy({"version": VERSION, "parser_version": PARSER_VERSION, "folder": str(self.store.folder), "today": date.today().isoformat(),
                "display_order": order["keys"], "order_revision": order["revision"],
                "revision": rev, "entries": rows, "job": self.job, "jobs": self.data["jobs"][:30],
                "discoveries": self.data["discoveries"], "business_policy": POLICY, "busy": self.busy()})

    def _selected_companies(self, entries, payload):
        if any(payload.get(flag) for flag in ("all", "review_batch", "review_all")):
            raise ValueError("선택 업체 작업은 다른 수집 범위와 함께 요청할 수 없습니다.")
        keys = payload.get("keys")
        if (not isinstance(keys, list) or not keys or len(keys) > 5000
                or any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys))):
            raise ValueError("처리할 업체를 선택해 주세요.")
        selected = set(keys)
        archived = set(self.store.meta["archived"])
        active = [(entry_key(e), e.company_id) for e in entries if entry_key(e) not in archived]
        companies = {company for key, company in active if key in selected}
        if {key for key, company in active if company in companies} != selected:
            raise ValueError("선택 업체의 분류가 바뀌었습니다. 목록을 새로고침하고 업체를 다시 선택해 주세요.")
        return companies

    def select(self, payload):
        entries, rev = self.store.entries()
        if payload.get("revision") != rev:
            raise ValueError("DB가 바뀌었습니다. 새로고침 후 다시 선택해 주세요.")
        keys = payload.get("keys")
        if payload.get("company_scope") is True:
            if self._selected_companies(entries, payload).intersection(self.store.meta.get("held_companies", ())):
                raise ValueError("보류한 업체는 보류를 해제한 후 수집해 주세요.")
        active = collectible_entries(entries, self.store.meta)
        if payload.get("review_all") is True:
            if payload.get("all") is True or payload.get("review_batch") is True:
                raise ValueError("확인 필요 전체 수집은 다른 수집 범위와 함께 요청할 수 없습니다.")
            # The open page can have an older subset of the review queue even with the same DB revision.
            scope = {row["key"] for row in self.state()["entries"] if not row["archived"]
                     and (needs_change_review(row) or row.get("review_recollection_pending"))}
            selected = [e for e in active if entry_key(e) in scope]
            if not selected:
                raise ValueError("수집할 확인 필요 항목이 없습니다.")
        elif payload.get("all") is True:
            selected = active
        elif isinstance(keys, list) and keys:
            selected = [e for e in active if entry_key(e) in keys]
            if len(selected) != len(set(keys)):
                raise ValueError("선택 항목이 변경되었거나 보류·보관되어 있습니다.")
        else:
            raise ValueError("작업할 항목을 선택해 주세요.")
        if not selected:
            raise ValueError("작업할 활성 항목이 없습니다.")
        return selected

    def start(self, kind, payload, *, published_state=None, scheduled_date=None):
        with self.lock:
            if self.busy():
                raise ValueError("작업 중입니다. 완료 또는 중지 후 다시 실행해 주세요.")
            if payload.get("today_only") is True:
                if kind != "collect" or payload.get("all") is not True:
                    raise ValueError("오늘 수집은 전체 예약 수집에서만 실행할 수 있습니다.")
                # The leased cloud payload already contains the date fixed at admission in Korea.
                checkin = (core.parse_date(payload["date"]) if published_state is not None and payload.get("date")
                           else datetime.now(timezone(timedelta(hours=9))).date())
            elif kind == "catalog":
                if payload.get("date"):
                    raise ValueError("기준정보 수집은 체크인 날짜 없이 실행합니다.")
                checkin = None
            else:
                checkin = core.parse_date(payload.get("date") or date.today().isoformat())
            if scheduled_date and (kind != "collect" or checkin.isoformat() != scheduled_date
                    or datetime.now(timezone(timedelta(hours=9))).date() != checkin):
                raise ValueError("예약 수집 대상 날짜가 지나 새 관측을 시작하지 않았습니다.")
            review_all = payload.get("review_all") is True
            if payload.get("company_scope") is True and kind != "collect":
                raise ValueError("선택 업체 수집 범위를 확인해 주세요.")
            if review_all and kind != "collect":
                raise ValueError("확인 필요 전체 범위는 수집에서만 사용할 수 있습니다.")
            if kind == "collect" and not review_all and payload.get("review_batch") is True:
                keys = payload.get("keys")
                if payload.get("all") is True or not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
                    raise ValueError("재수집할 저장 항목을 선택해 주세요.")
                pending = self.store.meta.get("review_recollection_pending", {}).keys()
                entries, _ = self.store.entries()
                active_pending = {entry_key(e) for e in collectible_entries(entries, self.store.meta)} & pending
                keys = [key for key in keys if key in active_pending]
                if not keys:
                    raise ValueError("재수집 대기 중인 저장 항목이 없습니다.")
                payload = {**payload, "all": False, "keys": keys}
            selected = self.select(payload) if kind in {"collect", "scan", "catalog"} else []
            if kind not in {"collect", "scan", "discover", "verify", "catalog"}:
                raise ValueError("알 수 없는 작업입니다.")
            if kind == "verify" and not payload.get("links", "").strip():
                raise ValueError("네이버 플레이스 링크 또는 업체번호를 입력해 주세요.")
            reviews = {entry_key(e) for e in selected} if review_all else None
            requested_review = any(payload.get(flag) is True for flag in ("all", "auto_review", "change_review"))
            published = published_state and published_state.get("revision") == payload.get("revision")
            if kind == "collect" and reviews is None and (requested_review or published):
                state = published_state if published else self.state()
                scope = {entry_key(e) for e in selected}
                pending = {r["key"] for r in state["entries"] if needs_change_review(r)}
                # Older deployed pages send only the keys when the whole review queue is selected.
                if requested_review or scope == pending:
                    reviews = scope & pending
                    def review_priority(entry):
                        key = entry_key(entry)
                        checks = (self.data["results"].get(key) or {}).get("room_checks", [])
                        deferred = any(check.get("detail_check") == "deferred" for check in checks)
                        return key not in reviews, not deferred
                    selected.sort(key=review_priority)
            self.stop.clear()
            self.job = {"id": datetime.now().strftime("%Y%m%d_%H%M%S_%f"), "kind": kind,
                "state": "running", "date": checkin.isoformat() if checkin else None, "started_at": now(),
                "message": "작업 준비 중", "total": len(selected), "completed": 0, "normal": 0, "issues": 0, "logs": []}
            if scheduled_date:
                self.job["scheduled_date"] = scheduled_date
            self.data["jobs"].insert(0, self.job)
            self.data["jobs"] = self.data["jobs"][:100]
            self.persist()
            self.worker = threading.Thread(target=self._execute, args=(kind, selected, checkin, payload, reviews), daemon=True)
            self.worker.start()
            response = {"job_id": self.job["id"]}
            if payload.get("today_only") is True:
                response["date"] = self.job["date"]
            return response

    def _execute(self, kind, selected, checkin, payload, reviews):
        try:
            with core.collection_run_lock(self.store.folder):
                if payload.get("ai_review") is True:
                    keys = payload.get("keys")
                    if (kind not in {"collect", "catalog"} or payload.get("all") or payload.get("review_all") or not isinstance(keys, list)
                            or {entry_key(e) for e in selected} != set(keys)
                            or not isinstance(payload.get("source_job_id"), str) or not payload["source_job_id"]
                            or self.store.entries()[1] != payload.get("revision")):
                        raise ValueError("Codex 점검의 원본 작업, 대상 또는 DB 버전을 확인할 수 없습니다.")
                    self.job["ai_review"] = {"source_job_id": payload["source_job_id"], "changes": {}}
                if kind == "catalog":
                    if self.store.entries()[1] != payload.get("revision"):
                        raise ValueError("객실 DB가 변경되었습니다. 기준정보 수집을 다시 시작해 주세요.")
                    collect_catalog(self, selected, payload)
                elif kind in {"collect", "scan"}:
                    processed = self._inspect(kind, selected, checkin, reviews=reviews)
                else:
                    self._discover(kind, checkin, payload)
            with self.lock:
                deferred_catalog = self.job.get("catalog_review", {}).get("unprocessed", 0)
                self.job["state"] = "stopped" if self.stop.is_set() else ("issues" if self.job["issues"] or deferred_catalog else "completed")
                message = f"{'중지' if self.stop.is_set() else '완료'}: 처리 {self.job['completed']}/{self.job['total']}"
                if kind == "collect":
                    report = self._room_match_counts(processed, checkin)
                    self.job["room_matching"] = report
                    message += (f" · 과거 근거 포함 상품 ID 전부 확인 {report['catalog_complete']}분류"
                                f" · 구역별 개별 상품 확인 {report['catalog_group_units']}개"
                                f" · 객실명·상품 ID 당일 전부 일치 {report['complete']}분류, "
                                f"일부 일치 {report['partial']}, 원본 미확인 {report['unverified']}"
                                f" · 예약 상태 확인 완료 {self.job['normal']}, 점검 {self.job['issues']}")
                elif kind == "catalog":
                    message += f" · 상품 원본 확인 {self.job['normal']}, AI 원본 재점검 대상 {self.job['issues']}"
                else:
                    message += f", 정상 {self.job['normal']}, 확인 필요 {self.job['issues']}"
                if deferred_catalog:
                    message += f" · 미처리 {deferred_catalog}개 · {self.job['catalog_review']['defer_message']}"
                self.log(message)
                counts = self.job.get("auto_changes", {})
                if counts:
                    self.log(self.job["message"] + f" · 자동 DB 수정 {counts.get('entries', 0)}항목"
                             + f", 이름 추적 {counts.get('renamed', 0)}개, 신규 {counts.get('added', 0)}개"
                             + f", 집계 대상 제외 {counts.get('excluded', 0)}개"
                             + f", 임시 보관 {counts.get('inactive', 0)}개, 자동 복원 {counts.get('restored', 0)}개")
                if kind == "collect":
                    review = self.job.get("auto_review")
                    if review:
                        self.log(self.job["message"] + f" · 자동 재점검 {review['attempted']}개"
                                 + f", 집계 복구 {review['recovered']}개")
                changes = self.job.get("change_review")
                if changes:
                    self.log(self.job["message"] + " · " + self._review_message(changes))
        except Exception as exc:
            with self.lock:
                self.job["state"] = "failed"
                if reviews is not None and "change_review" not in self.job:
                    self.job["change_review"] = {"pending": len(reviews), "auto_handled": 0, "needs_action": 0,
                                                 "collection_failed": len(reviews), "new": 0}
                changes = self.job.get("change_review")
                self.log(str(exc) + (" · " + self._review_message(changes) if changes else ""))
                (self.store.home / (self.job["id"] + "_error.txt")).write_text(traceback.format_exc(), encoding="utf-8")
        finally:
            with self.lock:
                self.job["finished_at"] = now()
                self.persist()
                atomic_json(self.store.home / (self.job["id"] + ".json"), self.job)

    @staticmethod
    def _review_message(summary):
        return (f"변경 점검 {summary['pending']}건 중 자동 처리 {summary['auto_handled']}건, "
                f"판단 필요 {summary['needs_action']}건, 수집 미확인 {summary['collection_failed']}건"
                f" · 새 점검 {summary['new']}건")

    def manual_rooms(self, entry):
        saved = self.store.meta.get("manual_rooms", {}).get(entry_key(entry), {})
        return bool(saved) and saved.get("rooms") == entry.rooms

    def capture_names(self, entry):
        saved = self.store.meta.get("manual_rooms", {}).get(entry_key(entry), {})
        return saved.get("capture_names", {}) if saved.get("rooms") == entry.rooms else {}

    def capture_choices(self, entries):
        return {(entry.company_id, identity): {"room_name": name, "target_key": entry_key(entry)}
                for entry in entries for identity, name in self.capture_names(entry).items()}

    def capture_aliases(self, entry):
        # A name-only card can be stored but cannot establish occupancy on a later page.
        return {normalize(name): {"itemKey": identity if core.BOOKING_ITEM.fullmatch(identity) else None}
                for identity, name in self.capture_names(entry).items()}

    def pinned_aliases(self, entry):
        names = set(map(normalize, entry.rooms))
        confirmed = self.data["catalog_unit_bindings"].get(entry_key(entry), {})
        return {**{name: {"itemKey": record["item_key"]} for name, record in confirmed.items() if name in names},
                **self.capture_aliases(entry)}

    def matching_aliases(self, entry, extra=None):
        return {**self.data["room_bindings"].get(entry_key(entry), {}), **(extra or {}), **self.pinned_aliases(entry)}

    def entry_snapshot(self, entry, snapshot):
        rules = self.rules(entry.company_id)
        key = entry_key(entry)
        aliases = self.matching_aliases(entry, snapshot.get("manualSourceAliases", {}).get(key))
        if self.manual_rooms(entry):
            # User-confirmed rooms win over all automatic and older product decisions.
            cards = snapshot.get("roomCards", [])
            keys = core.normalized_room_list(entry.rooms)
            chosen = [core.choose_best_room_card(key, cards, [], keys, aliases)[0] for key in keys]
            included = {item_key(card) for card in chosen if card is not None}
            scoped_rules = {}
            for card in cards:
                identity = item_key(card)
                mode = "outside_manual_list"
                if identity in included:
                    mode = "include"
                elif rules.get(identity, {}).get("mode") == "exclude":
                    mode = "exclude"
                scoped_rules[identity] = {"mode": mode}
            rules = scoped_rules
        return {**snapshot, "roomRules": rules, "roomAliases": aliases}

    def _manual_source_recheck(self, entry, snapshot, collector, *, allow_catalog=True):
        """Use the undated catalog for identity evidence only, never occupancy."""
        if (not self.manual_rooms(entry) or snapshot.get("occupancy_evidence") == "closed"
                or "detailIdentityCount" in snapshot):
            return snapshot, None
        key = entry_key(entry)
        dated_products = manual_products(snapshot)
        from_dated = manual_product_bindings(entry.rooms, dated_products)
        captures = {name: pin["itemKey"] for name, pin in self.pinned_aliases(entry).items()}
        aliases = {**self.data["room_bindings"].get(key, {}),
                   **{name: identity for name, identity in captures.items() if identity}}
        cards = snapshot.get("roomCards", [])
        keys = core.normalized_room_list(entry.rooms)
        dated_ids = Counter(item_key(card) for card in cards)
        claimed = {identity for identity in aliases.values() if dated_ids[identity]}
        extra = {room: identity for room, identity in from_dated.items()
                 if room not in captures and not dated_ids[aliases.get(room)] and identity not in claimed}

        def missing_names():
            combined = self.matching_aliases(entry, extra)
            matched = [core.choose_best_room_card(room, cards, [], keys, combined)[0] for room in keys]
            counts = Counter(item_key(card) for card in matched if card is not None)
            return [name for name, card in zip(entry.rooms, matched)
                    if card is None or counts[item_key(card)] != 1 or dated_ids[item_key(card)] != 1]

        missing = missing_names()
        coverage = {"dated_matched": len(entry.rooms) - len(missing), "dated_missing": len(missing),
                    "catalog_only": 0, "catalog_state": "not_needed"}
        if missing:
            coverage["catalog_state"] = "unavailable"
            reader = getattr(collector, "get_price_snapshot", None) if allow_catalog else None
            if reader is not None:
                try:
                    source_url, catalog = reader(entry.company_id)
                except Exception as exc:
                    if access_blocked(exc):
                        raise
                else:
                    coverage["catalog_state"] = "unverified"
                    known_paths = {match.group(1) for identity in [*aliases.values(), *dated_products]
                                   if (match := core.BOOKING_ITEM.fullmatch(identity))}
                    if catalog.get("listingStable") is True and catalog.get("url") == source_url:
                        products = {identity: card for identity, card in manual_products(catalog).items()
                                    if core.BOOKING_ITEM.fullmatch(identity).group(1) in known_paths}
                        if products:
                            coverage["catalog_state"] = "verified"
                            bindings = manual_product_bindings(entry.rooms, products)
                            for room, identity in aliases.items():
                                if identity in products:
                                    bindings[room] = identity
                            before = set(map(normalize, missing))
                            counts = Counter(bindings.values())
                            proven = {room: identity for room, identity in bindings.items()
                                      if room in before and counts[identity] == 1}
                            used = set(extra.values()) | {identity for identity in aliases.values() if dated_ids[identity]}
                            for room, identity in proven.items():
                                if room not in captures and dated_ids[identity] == 1 and identity not in used:
                                    extra[room] = identity
                                    used.add(identity)
                            missing = missing_names()
                            coverage.update(dated_matched=len(entry.rooms) - len(missing), dated_missing=len(missing),
                                catalog_only=sum(not dated_ids[identity] for identity in proven.values()))
        return {**snapshot, "manualSourceAliases": {**snapshot.get("manualSourceAliases", {}), key: extra}}, coverage

    def _reconcile_entry(self, entry, snapshot, previous, collector, confirmed, kind):
        key = entry_key(entry)
        rules = self.rules(entry.company_id)
        previous_rules = self.entry_snapshot(entry, previous)["roomRules"] if self.manual_rooms(entry) else rules
        bindings = exact_bindings(entry.rooms, previous.get("roomCards", []), previous_rules,
                                  self.data["room_bindings"].get(key))
        pinned = self.pinned_aliases(entry)
        ledger_ids = {name: pin["itemKey"] for name, pin in pinned.items() if pin["itemKey"]}
        bindings.update(ledger_ids)
        if not incomplete_catalog(snapshot):
            bindings = exact_bindings(entry.rooms, snapshot.get("roomCards", []), rules, bindings)
            bindings.update(ledger_ids)
            if kind == "scan":
                self.data["room_bindings"][key] = bindings
        peers = [e for e in self.store.entries()[0] if e.company_id == entry.company_id
                 and entry_key(e) != key and entry_key(e) not in self.store.meta["archived"]]

        inactive = self.store.meta.get("auto_inactive_rooms", {}).get(key, [])

        def inspect(current, withdrawn=None):
            scoped_rules = dict(rules)
            if self.manual_rooms(entry):
                # Keep explicit manual matches, but allow a renamed unseen product to be identified.
                for identity, rule in self.entry_snapshot(entry, current)["roomRules"].items():
                    if rule["mode"] == "include":
                        scoped_rules[identity] = rule
            other_ids = set()
            for peer in peers:
                old_rules = self.entry_snapshot(peer, previous)["roomRules"] if self.manual_rooms(peer) else rules
                peer_aliases = exact_bindings(peer.rooms, previous.get("roomCards", []), old_rules,
                                             self.data["room_bindings"].get(entry_key(peer)))
                peer_aliases = self.matching_aliases(peer, peer_aliases)
                peer_cards = current.get("roomCards", []) if self.manual_rooms(peer) else partition(current, rules)["room"]
                peer_keys = core.normalized_room_list(peer.rooms)
                for name in peer_keys:
                    card, _ = core.choose_best_room_card(name, peer_cards, [], peer_keys, peer_aliases)
                    if card is not None:
                        other_ids.add(item_key(card))
            plan = plan_changes(entry.rooms, current, scoped_rules, bindings,
                                manual=self.manual_rooms(entry), split=bool(peers), other_item_keys=other_ids,
                                captured=pinned, automatic=not incomplete_catalog(current),
                                inactive=inactive, withdrawn=withdrawn)
            if plan["changed"] or plan["identity_changed"]:
                cards = partition(current, scoped_rules)["room"]
                names = core.normalized_room_list(plan["rooms"])
                match_aliases = {**plan["bindings"], **self.capture_aliases(entry)}
                matched = [core.choose_best_room_card(name, cards, [], names, match_aliases)[0] for name in names]
                identities = [item_key(card) for card in matched if card is not None]
                conflict = len(identities) != len(set(identities)) or bool(other_ids.intersection(identities))
                uncertain = any(card.get("availabilityState") in {"unknown", "not_operating"} for card in cards)
                if current.get("occupancy_evidence") == "verified":
                    observed = core.analyze_entry_snapshot(entry, self.entry_snapshot(entry, current),
                        core.normalize_words(core.DEFAULT_STATUS_WORDS), "matched", "")
                    uncertain = uncertain or bool(observed.raw_observation)
                if conflict or uncertain:
                    plan.update(changed=False, identity_changed=False)
                    plan["summary"] += " / " + ("객실 배정 중복" if conflict else "예약 상태 미확인") + " · 자동 반영 보류"
            return plan

        plan = inspect(snapshot)
        verification = False
        if (kind == "scan" and not incomplete_catalog(snapshot) and (plan["changed"] or plan["missing"] or plan["identity_changed"])
                and entry.company_id not in confirmed):
            refresh = getattr(collector, "refresh_snapshot", None)
            if refresh and not self.stop.is_set():
                self.log(f"{entry.sheet_title}: 변경 원인 재확인 중")
                before = catalog_signature(snapshot)
                first_stable = snapshot.get("listingStable") is True
                _, snapshot = refresh(entry.company_id)
                verification = (first_stable and not incomplete_catalog(snapshot) and before == catalog_signature(snapshot)
                                and snapshot.get("listingStable") is True)
                confirmed[entry.company_id] = (catalog_signature(snapshot), verification)
                plan = inspect(snapshot)
        elif entry.company_id in confirmed:
            signature, verified = confirmed[entry.company_id]
            verification = verified and signature == catalog_signature(snapshot) and not incomplete_catalog(snapshot)
        if self.stop.is_set():
            plan["changed"] = False
            verification = False
        if kind == "scan" and plan["changed"]:
            plan["summary"] += " / DB 수정 후보 · 점검에서 확인 후 저장 필요"
        if verification and plan["identity_changed"] and not plan["changed"]:
            self.data["room_bindings"][key] = plan["bindings"]
        plan.update(applied=False, verified=verification)
        self.job.setdefault("auto_changes", {"entries": 0, "renamed": 0, "added": 0, "excluded": 0,
                                             "inactive": 0, "restored": 0})
        return entry, snapshot, plan

    def _daily_review(self, entry, snapshot, revision):
        """Describe dated evidence against the saved roster without planning an inventory edit."""
        scoped = self.entry_snapshot(entry, snapshot)
        groups = partition(scoped, scoped["roomRules"])
        exclusions = [{k: card[k] for k in ("itemKey", "title", "reason")} for card in groups["excluded"]]
        names = {normalize(room) for room in entry.rooms}
        excluded_db = [item for item in exclusions if normalize(item["title"]) in names]
        excluded_names = {normalize(item["title"]) for item in excluded_db}
        split = any(peer.company_id == entry.company_id and peer.excel_row != entry.excel_row
                    and entry_key(peer) not in self.store.meta["archived"] for peer in self.store.entries()[0])
        proposal = {"key": entry_key(entry), "revision": revision, "checked_at": now(), "before": entry.rooms,
                    "proposed": entry.rooms, "changed": False, "safe": False, "verified_change": False,
                    "manual": self.manual_rooms(entry), "collection_review": False, "split": split,
                    "added": [], "removed": [], "review": [], "excluded": exclusions,
                    "parser_version": PARSER_VERSION}
        changes = {"changed": False, "applied": False, "verified": False, "excluded_db": excluded_db,
                   "rooms": [room for room in entry.rooms if normalize(room) not in excluded_names],
                   "summary": "등록 객실 예약 상태 확인"}
        return proposal, changes

    def _proposal(self, entry, snapshot, revision):
        source_snapshot = snapshot
        snapshot = self.entry_snapshot(entry, snapshot)
        filtered, categories = filtered_snapshot(snapshot, snapshot["roomRules"])
        detected = core.extract_detected_rooms(filtered, core.normalize_words(core.DEFAULT_STATUS_WORDS))
        group = [e for e in self.store.entries()[0] if e.company_id == entry.company_id
                 and entry_key(e) not in self.store.meta["archived"]]
        matched_titles, removed = set(), []
        manual = self.manual_rooms(entry)
        for member in group:
            keys = core.normalized_room_list(member.rooms)
            aliases = snapshot["roomAliases"] if member.excel_row == entry.excel_row else self.matching_aliases(member)
            for room in member.rooms:
                card, _ = core.choose_best_room_card(core.normalize_name(room), filtered["roomCards"], [], keys, aliases)
                if card is not None:
                    matched_titles.add(core.normalize_name(card.get("title")))
                elif member.excel_row == entry.excel_row:
                    removed.append(room)
        added = [] if manual else [r for r in detected if core.normalize_name(r) not in matched_titles]
        new_reviews = []
        if manual and source_snapshot.get("occupancy_evidence") == "verified" and source_snapshot.get("listingStable") is True:
            # Preserving an owner's labels must not hide a newly published physical room.
            source_groups = partition(source_snapshot, self.rules(entry.company_id))
            source_cards = source_groups["room"]
            known_cards = source_cards + source_groups["review"]
            claimed = set()
            for member in group:
                member_keys = core.normalized_room_list(member.rooms)
                member_snapshot = self.entry_snapshot(member, source_snapshot)
                for name in member_keys:
                    candidate, _ = core.choose_best_room_card(name, known_cards, [], member_keys, member_snapshot["roomAliases"])
                    if candidate is not None:
                        claimed.add(item_key(candidate))
            identities = Counter(item_key(card) for card in source_cards)
            added = list(dict.fromkeys(card["title"] for card in source_cards
                if item_key(card) not in claimed and identities[item_key(card)] == 1
                and core.BOOKING_ITEM.fullmatch(item_key(card)) and card.get("schemaVersion") == 3
                and card.get("unitEvidence") and card.get("overnightEvidence")
                and card.get("occupancyScope") != "room_type"))
            uncertain_cards = source_groups["review"] + [{**card, "reason": "개별 객실 수 확인 필요"}
                for card in source_cards if not (card.get("unitEvidence") and card.get("overnightEvidence"))
                or card.get("occupancyScope") == "room_type"]
            new_reviews = [card for card in uncertain_cards
                if item_key(card) not in claimed and core.BOOKING_ITEM.fullmatch(item_key(card))
                and card.get("schemaVersion") == 3]
        proposal = {"key": entry_key(entry), "revision": revision, "checked_at": now(), "detected": detected,
            "added": added, "removed": [] if manual else removed, "split": len(group) > 1, "before": entry.rooms,
            "proposed": detected if not manual and len(group) == 1 and detected else entry.rooms,
            "changed": bool(added or new_reviews or not manual and (removed or categories["review"])), "safe": False, "verified_change": False,
            "manual_new": bool(manual and added), "manual_new_review": bool(new_reviews),
            "review": [{"title": c["title"], "reason": c["reason"]} for c in [*categories["review"], *new_reviews]],
            "excluded": [{"itemKey": c["itemKey"], "title": c["title"], "reason": c["reason"]} for c in categories["excluded"]],
            "parser_version": PARSER_VERSION, "manual": manual, "manual_missing": removed if manual else [],
            "collection_review": bool(manual and removed)}
        return review_proposal(proposal, entry.rooms, manual=manual)

    def _manual_review_fields(self, entry, proposal, missing, source_recheck=None):
        if not self.manual_rooms(entry):
            return
        added = proposal.get("added", []) if proposal.get("manual_new") else []
        proposal.update(manual=True, proposed=entry.rooms, before=entry.rooms, added=added, removed=[], changed=bool(added or proposal.get("manual_new_review")),
                        manual_missing=list(missing), collection_review=bool(missing), manual_source=source_recheck)
        if missing:
            extra = (f" · 날짜 미지정 예약 목록에 {source_recheck['catalog_only']}개 확인"
                     if source_recheck and source_recheck['catalog_only'] else "")
            proposal["review_reason"] = f"선택 날짜 예약 상태 미확인 {len(missing)}개 · 수동 목록 유지{extra}"

    def _review_queue(self, entries, processed, enabled):
        for entry in entries:
            yield entry, False
        if not enabled or self.stop.is_set():
            return
        pending = {key for key, ok in processed.items() if not ok}
        if not pending:
            return
        summary = {"pending": len(pending), "attempted": 0, "recovered": 0}
        self.job["auto_review"] = summary
        self.log(f"자동 재점검 시작 · 확인 필요 {len(pending)}개만 다시 확인")
        groups = {}
        source_retries = set()
        current = {entry_key(e): e for e in self.store.entries()[0]}
        for selected in entries:
            key = entry_key(selected)
            if key in pending and key in current and key not in self.store.meta["archived"]:
                observation = self.data["results"].get(key, {})
                entry = current[key]
                groups.setdefault(entry.company_id, []).append(entry)
                proposal = self.data["proposals"].get(key) or {}
                if (not observation.get("matched") or proposal.get("error")
                        or pending_detail_reads(observation.get("room_checks", []), sale=bool(observation.get("raw_observation")))):
                    source_retries.add(entry.company_id)
        deadline = time.monotonic() + AUTO_REVIEW_SECONDS
        for index, company in enumerate(sorted(groups, key=lambda company: company not in source_retries)):
            if self.stop.is_set():
                break
            if index >= AUTO_REVIEW_COMPANIES or time.monotonic() >= deadline:
                self.log("자동 재점검 한도 도달 · 남은 항목은 확인 필요로 유지")
                break
            for entry in groups[company]:
                if self.stop.is_set():
                    return
                yield entry, True

    def _scheduled_observation_open(self):
        scheduled_date = self.job.get("scheduled_date")
        if not scheduled_date or datetime.now(timezone(timedelta(hours=9))).date().isoformat() == scheduled_date:
            return True
        self.stop.set()
        self.job["date_closed"] = True
        self.log("한국 날짜가 바뀌어 새 예약 관측을 중단했습니다. 날짜 변경 전에 확인한 자료만 저장합니다.")
        return False

    def _inspect(self, kind, entries, checkin, *, reviews=None):
        words = core.normalize_words(core.DEFAULT_STATUS_WORDS)
        _, rev = self.store.entries()
        wb = None
        history_changed = False
        review_outcomes = {}
        review_pending = self.store.meta.get("review_recollection_pending", {})
        selected_review = {key: review_pending[key] for entry in entries if (key := entry_key(entry)) in review_pending}
        resolved_reviews = {}
        attempted_keys = set()
        preserved_proposals = {key for key, proposal in self.data["proposals"].items()
                               if kind == "collect" and isinstance(proposal, dict) and proposal.get("changed")
                               and (proposal.get("source_kind") == "scan" or proposal.get("verified_change") is True)}
        results = {}
        processed = {}
        review_snapshots = {}
        previous_catalogs = {**self.data["dated_sources"], **self.data["catalogs"]}
        confirmed, reported_companies = {}, set()
        self.log(f"등록 객실의 선택 날짜 예약 상태 확인 v{VERSION}" if kind == "collect" else
                 f"객실 변경 자동 판별 v{VERSION} · 변경 업체 재확인")
        if kind == "collect":
            if self.store.result.exists():
                shutil.copy2(self.store.result, self.store.home / ("현황_수집전_" + self.job["id"] + ".xlsx"))
                wb = load_workbook(self.store.result)
            else:
                wb = Workbook()
                wb.active.title = core.STATUS_SHEET_NAME
        try:
            with core.BrowserCollector(checkin, words, False, 25, self.log) as collector:
                collector.status_only = kind == "collect"
                configure = getattr(collector, "configure_stays", None)
                if configure:
                    bindings = {}
                    catalog_item_sources = {}
                    for entry in self.store.entries()[0]:
                        if entry_key(entry) in self.store.meta["archived"]:
                            continue
                        existing = self.data["room_bindings"].get(entry_key(entry), {})
                        records = bindings.setdefault(entry.company_id, {})
                        for identity in existing.values():
                            records.setdefault(identity, [])
                        source_ids = catalog_item_sources.setdefault(entry.company_id, set())
                        for proof in self.data["catalog_unit_bindings"].get(entry_key(entry), {}).values():
                            if proof.get("checked_at") and proof.get("item_key"):
                                source_ids.add(proof["item_key"])
                        aliases = self.matching_aliases(entry)
                        for name in entry.rooms:
                            identity = aliases.get(normalize(name))
                            if isinstance(identity, dict):
                                identity = identity.get("itemKey")
                            if identity:
                                records.setdefault(identity, []).append(name)
                    configure(previous_catalogs, {e.company_id: self.rules(e.company_id) for e in entries}, bindings,
                              catalog_item_sources=catalog_item_sources)
                for e, reviewing in self._review_queue(entries, processed, reviews is not None):
                    if self.stop.is_set() or not self._scheduled_observation_open():
                        break
                    key = entry_key(e)
                    if reviewing:
                        self.job["auto_review"]["attempted"] += 1
                        self.log(f"{e.sheet_title}: 자동 재점검 · 기존 객실 목록으로 예약 상태 다시 확인")
                    try:
                        if reviewing:
                            if e.company_id not in review_snapshots:
                                reread = getattr(collector, "recheck_snapshot", None)
                                reread = reread or getattr(collector, "refresh_snapshot", None)
                                if reread is None:
                                    raise RuntimeError("새로 조회할 수 없는 수집기")
                                try:
                                    review_snapshots[e.company_id] = reread(e.company_id)
                                except Exception as exc:
                                    review_snapshots[e.company_id] = exc
                            current = review_snapshots[e.company_id]
                            if isinstance(current, Exception):
                                raise current
                            url, snapshot = current
                            if (snapshot.get("listingStable") is not True and not snapshot.get("detailIdentityCount")
                                    and not snapshot.get("partialListingStates")):
                                raise RuntimeError("예약 목록이 끝까지 확인되지 않음")
                            if self.stop.is_set():
                                break
                        else:
                            url, snapshot = collector.get_snapshot(e.company_id)
                        # An observation that returned after midnight cannot describe the prior day.
                        if not self._scheduled_observation_open():
                            break
                        previous_proposal = self.data["proposals"].get(key, {})
                        if kind == "collect":
                            snapshot, manual_source = self._manual_source_recheck(e, snapshot, collector, allow_catalog=False)
                            proposal, changes = self._daily_review(e, snapshot, rev)
                        else:
                            previous = previous_catalogs.get(e.company_id, {}).get("snapshot", {})
                            e, snapshot, changes = self._reconcile_entry(e, snapshot, previous, collector, confirmed, kind)
                            snapshot, manual_source = self._manual_source_recheck(e, snapshot, collector)
                            proposal = self._proposal(e, snapshot, rev)
                            proposal["source_kind"] = "scan"
                        if e.company_id not in reported_companies:
                            if kind == "scan":
                                self.job["auto_changes"]["excluded"] += len(partition(snapshot, self.rules(e.company_id))["excluded"])
                            reported_companies.add(e.company_id)
                            for unit in snapshot.get("staySummary", []):
                                self.log(f"{e.major} / {unit['title']}: 숙박상품 {unit['products']}개 → 실물 1개 · {unit['detail']}")
                        counted = e
                        rate_plans = {}
                        if (changes["excluded_db"] and not self.manual_rooms(e)
                                and not proposal["split"] and not proposal["added"] and not proposal["review"]):
                            classified = partition(snapshot, self.rules(e.company_id))
                            pairs = bound_rate_plans(e, snapshot, self.catalog_bindings(e), classified)
                            physical = [room for room in e.rooms if room not in pairs]
                            if pairs and physical == changes["rooms"]:
                                rate_plans = pairs
                                counted = replace(e, rooms=physical)
                                changes = {**changes, "rooms": e.rooms, "changed": False,
                                           "summary": f"일반 객실 {len(physical)}개 · 같은 객실의 연박 요금제 {len(pairs)}개 별도 확인"}
                                proposal.update(proposed=e.rooms, changed=False, collection_review=False, removed=[],
                                                source_missing=[], review_reason=changes["summary"])
                        proposal["diagnosis"] = changes
                        if kind != "collect" and changes["changed"] and changes["rooms"] != e.rooms:
                            proposal.update(changed=True, before=e.rooms, proposed=changes["rooms"],
                                added=[room for room in changes["rooms"] if room not in e.rooms],
                                removed=[room for room in e.rooms if room not in changes["rooms"]],
                                safe=False, verified_change=bool(changes["verified"]),
                                review_reason=changes["summary"])
                        if (kind == "scan" and changes["verified"] and changes["changed"] and not proposal["manual"]
                                and not proposal["split"] and not proposal["review"] and not changes["missing"]
                                and not changes["uncertain_new"] and not changes["inactive_new"] and not changes["restored"]
                                and changes["rooms"] == proposal["proposed"]):
                            proposal.update(safe=True, verified_change=True)
                        snapshot = self.entry_snapshot(e, snapshot)
                        filtered, _ = filtered_snapshot(snapshot, snapshot["roomRules"])
                        room_keys = core.normalized_room_list(counted.rooms)
                        matches = [core.choose_best_room_card(k, filtered["roomCards"], words, room_keys, snapshot.get("roomAliases"))[0] for k in room_keys]
                        excluded_offers, zone_reviews, zone_cards = dated_zone_offers(snapshot, checkin, counted.rooms, matches)
                        if excluded_offers or zone_reviews:
                            units = [(room, card) for room, card in zip(counted.rooms, matches)
                                     if room not in excluded_offers and room not in zone_reviews]
                            counted = replace(counted, rooms=[room for room, _ in units])
                            matches = [card for _, card in units]
                        enrich = getattr(collector, "enrich_matched_details", None)
                        if kind == "collect" and enrich:
                            if not self._scheduled_observation_open():
                                break
                            supplied = self.store.meta.get("unit_prices", {}).get(key, {})
                            if self.store.meta.get("price_policy", {}).get(key, {}).get("mode") == "manual" and exact_price(e.price):
                                supplied = set(e.rooms)
                            snapshot, matches = enrich(snapshot, counted.rooms, matches, supplied,
                                                       self.data["results"].get(key, {}).get("room_checks", []))
                            if not self._scheduled_observation_open():
                                break
                        if kind == "collect":
                            snapshot = {**snapshot, **core.status_snapshot(snapshot)}
                        result = core.analyze_entry_snapshot(counted, snapshot, words, "matched", url)
                        if kind == "collect" and result.missing_rooms:
                            changes["missing"] = list(result.missing_rooms)
                        if zone_reviews and snapshot.get("occupancy_evidence") == "verified":
                            result.status = f"구역 전체 대관 {len(zone_reviews)}건 · 실물 객실 수와 판매 일정 확인 필요"
                            result.occupancy_evidence = "unknown"
                        elif excluded_offers and not counted.rooms:
                            result.status = "선택한 토요일의 집계 대상 없음 · 평일 전용 구역 대관"
                            result.occupancy_evidence = "unknown"
                        evidence = result.occupancy_evidence
                        closed = evidence == "closed"
                        manual = self.manual_rooms(e)
                        if manual and result.missing_count and (evidence not in {"unknown", "closed"} or snapshot.get("occupancy_evidence") == "verified"):
                            if "숙박기간별 예약상태 미확인" in result.status:
                                result.status = "수동 목록 유지 · 숙박기간별 예약상태 미확인: " + ", ".join(result.missing_rooms)
                            else:
                                result.status = f"수동 목록 저장됨 · 화면에서 확인 못한 객실 {result.missing_count}개"
                        if not manual and result.missing_count and evidence not in {"unknown", "closed"}:
                            result.status += " · " + changes["summary"]
                        matched_ids = [item_key(card) for card in matches if card is not None]
                        if len(matched_ids) != len(set(matched_ids)):
                            result.status = "같은 화면 상품에 여러 객실명이 매칭됨 · 중복 집계 확인 필요"
                        if result.status == "정상" and proposal["added"]:
                            result.status = f"신규 객실 {len(proposal['added'])}개 확인 필요"
                        if result.status == "정상" and proposal["review"]:
                            result.status = f"상품 판별 필요 {len(proposal['review'])}개: 객실/제외 선택 필요"
                        siblings = [v for v in self.store.entries()[0] if v.company_id == e.company_id and v.excel_row != e.excel_row]
                        group = [v for v in siblings if entry_key(v) not in self.store.meta["archived"]]
                        sibling_names = {room for other in group for room in other.rooms}
                        archived_names, archived_ids, sibling_ids = set(), set(), set()
                        for other in siblings:
                            other_key = entry_key(other)
                            archived = other_key in self.store.meta["archived"]
                            if archived:
                                archived_names.update(other.rooms)
                            owner_ids = archived_ids if archived else sibling_ids
                            owner_ids.update(self.data["room_bindings"].get(other_key, {}).values())
                            owner_ids.update(check.get("identity_item_key") for check in
                                (self.data["results"].get(other_key) or {}).get("room_checks") or [])
                        if any(set(core.normalized_room_list(e.rooms)) & set(core.normalized_room_list(v.rooms)) for v in group):
                            result.status = "분류 간 객실 중복: 가동률 중복 집계 주의"
                        for other in group:
                            other_snapshot = self.entry_snapshot(other, snapshot)
                            other_filtered, _ = filtered_snapshot(other_snapshot, other_snapshot["roomRules"])
                            other_keys = core.normalized_room_list(other.rooms)
                            other_cards = [core.choose_best_room_card(k, other_filtered["roomCards"], words,
                                other_keys, other_snapshot.get("roomAliases"))[0] for k in other_keys]
                            other_ids = {item_key(c) for c in other_cards if c is not None}
                            sibling_ids.update(other_ids)
                            if set(matched_ids) & other_ids:
                                result.status = "분류 간 동일 상품 중복: 객실 배정 확인 필요"
                        duplicate_stays = [item for item in changes.get("excluded_db", [])
                            if "연박특가 · 중복 제외" in str(item.get("reason", ""))]
                        if duplicate_stays and not rate_plans and snapshot.get("occupancy_evidence") == "verified" and "분류 간" not in result.status:
                            result.status = f"연박특가 중복 {len(duplicate_stays)}개 · DB 목록 확인 필요"
                        if reviewing and result.status != "정상" and not closed and self.data["results"].get(key, {}).get("matched", 0) > result.matched_count:
                            self.log(f"{e.sheet_title}: 재점검에서 확인한 객실이 더 적어 기존 점검 내역 유지")
                            continue
                        retained = bool(previous_proposal.get("changed"))
                        catalog_failed = incomplete_catalog(snapshot) or (
                            key in (reviews or ()) and snapshot.get("listingStable") is not True)
                        reason = result.status
                        if catalog_failed:
                            if closed:
                                reason = "휴장으로 객실 목록 변경 확인 보류"
                            elif result.status == "정상" or not snapshot.get("roomCards"):
                                reason = snapshot.get("occupancy_issue") or "예약 목록 전체를 확인하지 못했습니다."
                            proposal = self._unconfirmed_proposal(e, rev, previous_proposal, reason, changed=retained or not closed)
                            cached = previous_catalogs.get(e.company_id, {}).get("snapshot", {})
                            exclusions = partition(cached, self.rules(e.company_id))["excluded"]
                            proposal = review_proposal(proposal, e.rooms, manual=self.manual_rooms(e), excluded=exclusions)
                            proposal["diagnosis"] = changes
                        elif proposal["changed"]:
                            reason = changes["summary"]
                            proposal["review_reason"] = reason
                        if evidence == "unknown" and not proposal["changed"]:
                            proposal["review_reason"] = result.status
                        self._manual_review_fields(e, proposal, result.missing_rooms, manual_source)
                        conflict = "중복" in result.status
                        if conflict:
                            proposal.update(safe=False, verified_change=False, review_reason=result.status)
                        ok = (result.status == "정상" or closed) and not proposal["changed"] and not proposal.get("collection_review") and not conflict
                        if not ok and evidence == "verified":
                            result.occupancy_evidence = evidence = "unknown"
                        room_checks = self._room_checks(counted, matches, result, snapshot.get("missingDetailChecks"), checkin)
                        record_room_identities(room_checks, matches, snapshot)
                        group_offer_checks = []
                        if kind == "collect" and zone_cards:
                            offer_cards = list(zone_cards.values())
                            group_offer_checks = self._room_checks(replace(e, rooms=list(zone_cards)), offer_cards, result,
                                                                   checkin=checkin)
                            record_room_identities(group_offer_checks, offer_cards, snapshot)
                        apply_catalog_rates(room_checks, self.store.meta.get("catalog_prices", {}).get(key, {}), checkin)
                        reservation_fact = None
                        if kind == "collect" and ok and not catalog_failed and evidence == "verified" and not zone_reviews:
                            reservation_fact = confirmed_reservation_fact(room_checks, checkin, len(counted.rooms))
                        priced_rooms = sum(check["price_amount"] is not None for check in room_checks)
                        pricing_verified = bool(room_checks) and priced_rooms == len(counted.rooms)
                        counting_eligible = bool(ok and not catalog_failed and evidence == "verified")
                        revenue = None
                        if counting_eligible:
                            if result.reserved_count == 0:
                                revenue = 0
                            elif reservation_fact and (reservation_fact["reserved"], reservation_fact["total"]) == (
                                    result.reserved_count, result.saved_total):
                                revenue = reservation_fact["revenue"]
                        selected_sales = None
                        if (kind == "collect" and key not in self.store.meta["archived"]
                                and e.company_id not in self.store.meta.get("held_companies", ())):
                            selected_sales = selected_day_sales(counted.rooms, {"checkin_date": checkin.isoformat(), **snapshot},
                                room_checks, checkin, company_id=e.company_id, rules=self.rules(e.company_id),
                                registered_roster=True, bindings=self.catalog_bindings(e),
                                excluded_ids=sibling_ids, excluded_names=sibling_names,
                                excluded_new_ids=archived_ids, excluded_new_names=archived_names,
                                catalog_prices=self.store.meta.get("catalog_prices", {}).get(key, {}))
                        checked_at = now()
                        exclusive = None
                        if group_offer_checks and not (catalog_failed or conflict or key in self.store.meta["archived"]
                                or e.company_id in self.store.meta.get("held_companies", ())):
                            apply_catalog_rates(group_offer_checks, self.store.meta.get("catalog_prices", {}).get(key, {}), checkin)
                            exclusive = project_exclusive_offers(e.rooms, {"group_offer_reviews": zone_reviews,
                                "date": checkin.isoformat(), "checked_at": checked_at, "db_count": len(e.rooms),
                                "room_checks": room_checks, "group_offer_checks": group_offer_checks, "selected_day_sales": selected_sales},
                                {"snapshot": {**snapshot, "checkin_date": checkin.isoformat()}, "checked_at": checked_at},
                                company_id=e.company_id, rules=self.rules(e.company_id), bindings=self.catalog_bindings(e),
                                excluded_ids=sibling_ids | archived_ids, excluded_names=sibling_names | archived_names)
                            if exclusive:
                                zone_reviews = exclusive["group_offer_reviews"]
                                selected_sales = exclusive["selected_day_sales"]
                                group_issue = exclusive_review(exclusive["exclusive_offers"])
                                if group_issue and not zone_reviews:
                                    result.status = group_issue[2]
                                    proposal["review_reason"] = result.status
                        roster_complete = bool(selected_sales and selected_sales.get("count_basis") == "registered_closure"
                            and not selected_sales["unknown"] and not selected_sales.get("physical_scope_unknown")
                            and not (catalog_failed or conflict or zone_reviews
                            or proposal.get("changed") or proposal.get("review") or key in preserved_proposals)
                            and result.occupancy_scope != "room_type" and not result.raw_observation)
                        if roster_complete:
                            inferred = {row["room"] for row in selected_sales["rooms"] if row.get("status_basis") == "no_closure"}
                            pending_identity = (key in selected_review and any(not row.get("item_key")
                                                for row in selected_sales["rooms"]))
                            roster_complete = (not pending_identity and set(result.missing_rooms) <= inferred
                                               and (ok or bool(result.missing_rooms) or exclusive is not None)
                                               and (not exclusive or not exclusive_review(exclusive["exclusive_offers"])))
                        roster_missing = selected_sales.get("unknown", 0) if selected_sales and selected_sales.get("listing_source") else 0
                        if roster_missing:
                            ok = counting_eligible = False
                            reservation_fact = revenue = None
                        if roster_complete:
                            ok = True
                            proposal["collection_review"] = False
                            proposal.pop("review_reason", None)
                        written = (wb is not None and (selected_sales or ok and not catalog_failed or closed and not conflict or evidence == "unknown")
                                   and core.write_result_row(wb, result, checkin, reservation_fact=reservation_fact,
                                                             ledger_revenue=revenue, registered_sales=selected_sales))
                        history_changed = history_changed or written
                        with self.lock:
                            if not catalog_failed:
                                sources = self.data["dated_sources" if kind == "collect" else "catalogs"]
                                sources[e.company_id] = {"snapshot": {
                                    "roomCards": snapshot["roomCards"], "strictRoomCards": True,
                                    "selectedSaleSource": snapshot.get("selectedSaleSource"),
                                    **({"registeredRosterSource": snapshot["registeredRosterSource"]} if snapshot.get("registeredRosterSource") else {}),
                                    "listingStable": snapshot.get("listingStable"), "occupancy_evidence": snapshot.get("occupancy_evidence"),
                                    "checkin_date": checkin.isoformat() if snapshot.get("occupancy_evidence") == "verified" else None
                                }, "checked_at": checked_at}
                            if key not in preserved_proposals:
                                self.data["proposals"][key] = proposal
                            if kind == "collect":
                                identity_inventory_verified = (snapshot.get("occupancy_evidence") == "verified" and snapshot.get("listingStable") is True
                                    and not catalog_failed and not proposal["changed"] and not proposal.get("review")
                                    and not conflict)
                                inventory_verified = identity_inventory_verified and not result.missing_count and not zone_reviews
                                observation = {"status": "정상" if roster_complete else result.status, "price_basis": "ledger",
                                    "reserved": None if evidence in {"closed", "unknown"} else result.reserved_count,
                                    "matched": result.matched_count, "total": None if evidence in {"closed", "unknown"} else result.saved_total,
                                    "occupancy_evidence": evidence, "raw_observation": getattr(result, "raw_observation", None),
                                    "occupancy_scope": getattr(result, "occupancy_scope", None),
                                    "inventory_verified": inventory_verified,
                                    "identity_inventory_verified": identity_inventory_verified,
                                    "room_checks": room_checks, "selected_day_sales": selected_sales, "pricing_verified": pricing_verified,
                                    "priced_rooms": priced_rooms, "revenue": revenue, "counting_eligible": counting_eligible,
                                    "manual_source": manual_source, "collection_review": bool(proposal.get("collection_review")),
                                    "db_count": len(e.rooms), "missing": result.missing_count,
                                    "physical_room_count": len(counted.rooms) if rate_plans or excluded_offers or zone_reviews or exclusive else None,
                                    "duplicate_rate_plans": rate_plans,
                                    "excluded_group_offers": excluded_offers, "group_offer_reviews": zone_reviews,
                                    "reserved_rooms": result.reserved_rooms, "missing_rooms": result.missing_rooms,
                                    "checked_at": checked_at, "date": checkin.isoformat(), "fingerprint": fingerprint(e),
                                    "parser_version": PARSER_VERSION, "rules_revision": self.rules_revision(e.company_id),
                                    "excluded_items": proposal.get("excluded", []), "review_items": proposal.get("review", []),
                                    "diagnosis": changes,
                                    "stay_units": [dict(title=c["title"], state=c["availabilityState"],
                                        evidence=c["stayEvidence"]) for c in matches if c and c.get("stayEvidence")]}
                                if not catalog_failed and not conflict:
                                    products = grouped_sale_products(e.rooms, observation, self.data["dated_sources"].get(e.company_id),
                                        company_id=e.company_id, rules=self.rules(e.company_id), bindings=self.catalog_bindings(e),
                                        excluded_ids=sibling_ids | archived_ids)
                                    if products:
                                        observation["grouped_sale_products"] = products
                                if roster_missing:
                                    observation["source_status"] = result.status
                                    observation["status"] = f"선택 날짜 객실 원본 미확인 {roster_missing}개"
                                elif roster_complete and result.status != "정상":
                                    observation["source_status"] = result.status
                                if reservation_fact is not None:
                                    observation["reservation_fact"] = reservation_fact
                                if exclusive:
                                    observation["exclusive_offers"] = exclusive["exclusive_offers"]
                                if group_offer_checks:
                                    observation["group_offer_checks"] = group_offer_checks
                                if key in selected_review:
                                    observation["review_recollection_token"] = selected_review[key]
                                self._record_observation(key, observation)
                                attempted_keys.add(key)
                                if key in selected_review:
                                    if counting_eligible or roster_complete:
                                        resolved_reviews[key] = (observation["fingerprint"], observation["rules_revision"])
                                    else:
                                        resolved_reviews.pop(key, None)
                            if ok:
                                review_outcomes[key] = "needs_action" if key in preserved_proposals else "auto_handled"
                            elif zone_reviews and not catalog_failed:
                                review_outcomes[key] = "needs_action"
                            elif (kind == "collect" and not catalog_failed and inventory_verified
                                    and (not pricing_verified or result.raw_observation or result.occupancy_scope == "room_type"
                                         or any(c.get("detail_availability") in {"restricted", "conflict"} for c in room_checks))
                                    and not pending_detail_reads(room_checks, sale=bool(result.raw_observation))):
                                review_outcomes[key] = "needs_action"
                            elif (catalog_failed or proposal.get("collection_review") or evidence == "unknown" and not proposal["changed"]) and not conflict:
                                review_outcomes[key] = "collection_failed"
                            else:
                                review_outcomes[key] = "needs_action"
                            processed[key] = ok
                            if reviewing and ok:
                                self.job["auto_review"]["recovered"] += 1
                            self._set_collection_counts(processed)
                        results[key] = result
                        label = "자동 재점검" if reviewing else f"{self.job['completed']}/{len(entries)}"
                        adjustments = [f"{title} {len(items)}개" for title, items in (
                            ("연박 요금제 제외", rate_plans), ("대관 상품 제외", excluded_offers), ("대관 구성 보류", zone_reviews)) if items]
                        scope = f" (DB 등록 {len(e.rooms)}개, {', '.join(adjustments)})" if adjustments else ""
                        if roster_complete:
                            self.log(f"{label} {e.major} / {e.sheet_title}: 정상 · 등록 대상 {selected_sales['total']}개, "
                                     f"예약 완료 {selected_sales['reserved']}개, 예약 가능 {selected_sales['available']}개 "
                                     f"(마감 미표시 기준 {selected_sales['inferred_available']}개){scope}")
                        else:
                            self.log(f"{label} {e.major} / {e.sheet_title}: 마감 {result.reserved_count}/{result.saved_total}, 매칭 {result.matched_count}/{len(counted.rooms)}{scope} · {result.status}")
                        if changes["summary"] not in {"객실 구성 동일", "등록 객실 예약 상태 확인"}:
                            self.log(f"{e.sheet_title}: {changes['summary']}")
                    except Exception as exc:
                        if not self._scheduled_observation_open():
                            break
                        resolved_reviews.pop(key, None)
                        if reviewing:
                            self.log(f"{e.sheet_title}: 자동 재점검 실패 · 기존 점검 내역 유지 ({exc})")
                            if access_blocked(exc):
                                self.log("네이버 접근 제한 · 재점검을 중단하고 이미 확인한 결과를 저장합니다.")
                                break
                            continue
                        with self.lock:
                            processed[key] = False
                            self._set_collection_counts(processed)
                            review_outcomes[key] = "collection_failed"
                            if key not in preserved_proposals:
                                self.data["proposals"][key] = self._unconfirmed_proposal(
                                    e, rev, self.data["proposals"].get(key, {}), str(exc), changed=True)
                                self._manual_review_fields(e, self.data["proposals"][key], e.rooms)

                            if kind == "collect":
                                failed = core.EntryResult(e, 0, 0, len(e.rooms), 0, len(e.rooms), "오류: " + str(exc),
                                    "", [], list(e.rooms), [], occupancy_evidence="unknown")
                                marker_written = core.write_result_row(wb, failed, checkin, ledger_revenue=None)
                                history_changed = history_changed or marker_written
                                results[key] = failed
                                failed_checks = self._room_checks(e, [None] * len(e.rooms), failed)
                                failed_priced = sum(check["price_amount"] is not None for check in failed_checks)
                                observation = {"status": failed.status, "price_basis": "ledger", "reserved": None, "total": None,
                                    "occupancy_evidence": "unknown", "matched": 0, "missing": len(e.rooms), "db_count": len(e.rooms),
                                    "inventory_verified": False, "collection_review": self.manual_rooms(e),
                                    "room_checks": failed_checks, "selected_day_sales": None,
                                    "pricing_verified": bool(failed_checks) and failed_priced == len(e.rooms),
                                    "priced_rooms": failed_priced, "revenue": None, "counting_eligible": False,
                                    "checked_at": now(), "date": checkin.isoformat(), "fingerprint": fingerprint(e),
                                    "parser_version": PARSER_VERSION, "rules_revision": self.rules_revision(e.company_id)}
                                if key in selected_review:
                                    observation["review_recollection_token"] = selected_review[key]
                                self._record_observation(key, observation)
                                attempted_keys.add(key)
                        self.log(e.sheet_title + ": " + str(exc))
                        if access_blocked(exc):
                            raise
                    finally:
                        self.persist()
        finally:
            if "ai_review" in self.job:
                self._finish_ai_review(entries, processed)
            if reviews is not None:
                # Unvisited entries after a stop or access failure have no conclusive outcome.
                summary = {"pending": len(reviews), "auto_handled": 0, "needs_action": 0, "collection_failed": 0,
                           "new": sum(key not in reviews and outcome != "auto_handled" for key, outcome in review_outcomes.items())}
                for key in reviews:
                    summary[review_outcomes.get(key, "collection_failed")] += 1
                self.job["change_review"] = summary
            try:
                if wb is not None and history_changed:
                    self._overview(wb, checkin)
                    temp = self.store.home / "collection_result.xlsx"
                    wb.save(temp)
                    os.replace(temp, self.store.result)
                    self.job["result_saved"] = True
                    self.log("예약현황_Result.xlsx에 예약 수와 휴장·미확인 관측을 저장했습니다.")
                # A completed attempt is different from a successful match. Keep errors visible,
                # but never ask the user to save the same DB edit again.
                self.store.meta["changed"] = [k for k in self.store.meta["changed"] if k not in attempted_keys]
                entries, _ = self.store.entries()
                if results and kind == "collect":
                    core.write_run_log(self.store.backup / ("booking_run_" + self.job["id"] + ".csv"), list(results.values()))
                completed_reviews = {
                    key for entry in entries if (key := entry_key(entry)) in resolved_reviews
                    and review_pending.get(key) == selected_review[key]
                    and resolved_reviews[key] == (fingerprint(entry), self.rules_revision(entry.company_id))}
                with self.lock:
                    for key in completed_reviews:
                        del review_pending[key]
                    try:
                        self.store.save_meta()
                    except Exception:
                        review_pending.update({key: selected_review[key] for key in completed_reviews})
                        raise
                    if kind == "collect" and selected_review:
                        self.job["review_recollection"] = {"selected": len(selected_review), "completed": len(completed_reviews)}
            finally:
                if wb:
                    wb.close()
        return set(processed)

    def _finish_ai_review(self, entries, processed):
        report = self.job["ai_review"]
        changes = report.pop("changes")
        rows = []
        normal = sum(processed.values())
        for entry in entries:
            key = entry_key(entry)
            proposal = self.data["proposals"].get(key, {})
            status = (self.data["results"].get(key) or {}).get("status", "")
            if key not in processed:
                outcome, reason = "unprocessed", "이 작업에서 수집을 마치지 못함"
            elif processed[key]:
                outcome, reason = ("fixed_verified" if key in changes else "verified"), status
            else:
                outcome = "fixed_needs_review" if key in changes else "needs_review"
                reason = " · ".join(dict.fromkeys(v for v in (status, proposal.get("review_reason")) if v))
            rows.append({"key": key, "company_id": entry.company_id, "section": entry.sheet_title,
                         "outcome": outcome, "reason": reason, **changes.get(key, {})})
        report.update(total=len(entries), processed=len(processed), normal=normal,
                      needs_review=len(processed) - normal, unprocessed=len(entries) - len(processed),
                      changed_entries=len(changes), verified_after_fix=sum(bool(processed.get(key)) for key in changes),
                      rows=rows)

    def _room_match_counts(self, processed, checkin):
        counts = {"complete": 0, "partial": 0, "unverified": len(processed), "catalog_complete": 0,
                  "catalog_group_units": 0}
        if not processed:
            return counts
        for entry in self.state()["entries"]:
            if entry["key"] not in processed:
                continue
            if entry["catalog_match"]["status"] == "matched":
                counts["catalog_complete"] += 1
            counts["catalog_group_units"] += (entry.get("catalog_group_match") or {}).get("matched_units", 0)
            match = entry["room_match"]
            if match["date"] == checkin.isoformat() and match["matched"] > 0:
                level = "complete" if match["matched"] == match["expected"] else "partial"
                counts[level] += 1
                counts["unverified"] -= 1
        return counts

    def catalog_bindings(self, entry):
        links = dict(self.data["room_bindings"].get(entry_key(entry), {}))
        for name, capture in self.pinned_aliases(entry).items():
            links[name] = capture["itemKey"]
        return links

    def ingest_catalog_history(self, catalogs):
        """Import selected-date catalog receipts from an authenticated earlier snapshot."""
        with self.lock:
            products = {company: exact_catalog_products(catalog) for company, catalog in catalogs.items()}
            entries, _ = self.store.entries()
            archived = set(self.store.meta["archived"])
            rows = [dict(company_id=e.company_id, rooms=e.rooms, key=entry_key(e), archived=entry_key(e) in archived)
                    for e in entries]
            count = ingest_group_catalogs(rows, catalogs, self.data["catalog_group_evidence"],
                                          self.store.meta.get("room_rules", {}), self.store.meta.get("auto_inactive_rooms", {}))
            for entry in entries:
                key = entry_key(entry)
                if key in archived or entry.company_id not in products:
                    continue
                current = self.catalog_bindings(entry)
                rules = self.rules(entry.company_id)
                records = {}
                for name in map(normalize, entry.rooms):
                    proof = products[entry.company_id].get(name)
                    if proof and current.get(name) == proof["item_key"] and rules.get(proof["item_key"], {}).get("mode") != "exclude":
                        records[name] = proof
                if records:
                    count += merge_catalog_proofs(self.data["catalog_evidence"].setdefault(key, {}), records)
            if count:
                self.persist()
            return count

    def _record_observation(self, key, observation):
        old = self.data["results"].get(key, {})
        days = self.data["history_reviews"].get(key, {})
        # Keep a prior day's failed or pending check when the current result moves
        # on. A verified retry may clear only the same entry and check-in date.
        pending_token = self.store.meta.get("review_recollection_pending", {}).get(key)
        old_attempted = bool(pending_token and old.get("review_recollection_token") == pending_token
                             and old.get("fingerprint") == observation.get("fingerprint")
                             and old.get("rules_revision") == observation.get("rules_revision")
                             and old.get("parser_version") == PARSER_VERSION)
        old_marker = history_review_marker({"result": old, "review_recollection_pending": bool(pending_token),
                                           "review_recollection_attempted": old_attempted,
                                           "changed": old.get("superseded")})
        if old_marker:
            saved = days.get(old_marker["date"], {})
            # Publication can remove a product also claimed by another property.
            # Keep that day's checked summary when advancing to a different date.
            if (old_marker["date"] != observation.get("date") and old_marker.get("selected_day_sales")
                    and "selected_day_sales" in saved):
                old_marker["selected_day_sales"] = saved["selected_day_sales"]
            days[old_marker["date"]] = old_marker
        if pending_token and observation.get("review_recollection_token") != pending_token and "selected_day_sales" in observation:
            observation["selected_day_sales"] = None
        marker = history_review_marker({"result": observation})
        if marker:
            days[marker["date"]] = marker
        elif valid_counts(observation):
            days.pop(observation["date"], None)
        if days:
            self.data["history_reviews"][key] = days
        else:
            self.data["history_reviews"].pop(key, None)
        if old.get("occupancy_evidence") == "verified" and old.get("counting_eligible") is not False:
            observation["previous_verified"] = {field: old.get(field) for field in
                ("date", "checked_at", "status", "reserved", "total", "revenue", "fingerprint", "parser_version")}
        elif old.get("previous_verified"):
            observation["previous_verified"] = old["previous_verified"]
        # Last good data remains historical evidence, never the current attempt's result.
        self.data["results"][key] = observation

    def _room_checks(self, entry, cards, result, missing_details=None, checkin=None):
        key = entry_key(entry)
        overrides = self.store.meta.get("unit_prices", {}).get(key, {})
        manual_price = self.store.meta.get("price_policy", {}).get(key, {}).get("mode") == "manual"
        default = exact_price(entry.price) if manual_price else None
        reserved = set(result.reserved_rooms)
        missing = set(result.missing_rooms)
        checks = []
        for room, card in zip(entry.rooms, cards):
            missing_proof = (missing_details or {}).get(room, {}) if not card else {}
            matched = bool(card and room not in missing and not grouped_room_inventory(room))
            amount = overrides.get(room, default)
            source = "manual" if amount is not None else None
            known_state = matched and result.occupancy_evidence == "verified"
            price_issue = None if amount is not None else "ledger"
            issue = "개별 객실 수 확인 필요" if grouped_room_inventory(room) else (
                "예약 원본 미확인" if not matched else PRICE_ISSUE_LABELS.get(price_issue, "객실 금액 미확인") if amount is None else "")
            issue = missing_proof.get("issue") or issue
            source_url = str((card or {}).get("itemUrl") or missing_proof.get("source_url") or "")
            source_link = urlparse(source_url)
            if source_link.scheme != "https" or source_link.hostname not in {"m.booking.naver.com", "booking.naver.com", "m.place.naver.com"}:
                source_url = ""
            observed_state = (card or {}).get("availabilityState")
            availability = (observed_state if matched and observed_state in {"closed", "available"}
                            else ("closed" if room in reserved else "available") if known_state else "unknown")
            detail = card or {}
            eligible_sale = matched and availability == "closed" and detail.get("detailAvailability") not in {"restricted", "conflict"}
            sale_confirmed = bool(eligible_sale and core.confirmed_sale(card, checkin))
            closed_label = booking_closed_label(card, checkin) if eligible_sale and checkin else None
            if detail.get("detailAvailability") == "restricted" and matched:
                availability = "unavailable"
            checks.append({"room": room, "matched": matched, "reserved": room in reserved if known_state else None,
                           "price_amount": amount, "price_source": source, "issue": issue,
                           "price_issue": price_issue, "source_url": source_url,
                           "availability_state": availability, "sale_confirmed": sale_confirmed,
                           "sale_basis": "booking_closed" if closed_label else "explicit_sale" if sale_confirmed else None,
                           "source_status_labels": detail.get("statusLabels") or [],
                           "detail_check": detail.get("detailCheck") or missing_proof.get("detail_check"),
                           "detail_only_source": bool(matched and detail.get("detailOnlySource") or missing_proof.get("identity_only")),
                           "detail_availability": detail.get("detailAvailability"),
                           "detail_status_labels": detail.get("detailStatusLabels", [])})
        return checks

    @staticmethod
    def _unconfirmed_proposal(entry, revision, previous, reason, *, changed):
        proposal = {"key": entry_key(entry), "proposed": entry.rooms, "before": entry.rooms,
                    "split": False, "added": [], "removed": [], "review": [], "excluded": [], **previous}
        # Keep the last detailed candidate when today's listing is unavailable. It cannot be bulk-applied.
        return {**proposal, "checked_at": now(), "revision": revision, "error": reason, "review_reason": reason,
                "changed": changed, "safe": False, "verified_change": False}

    def _set_collection_counts(self, processed):
        normal = sum(processed.values())
        self.job.update(completed=len(processed), normal=normal, issues=len(processed) - normal)

    def _overview(self, wb, checkin):
        title = core.STATUS_SHEET_NAME
        ws = wb[title] if title in wb.sheetnames else wb.create_sheet(title, 0)
        for merged in list(ws.merged_cells.ranges):
            ws.unmerge_cells(str(merged))
        ws.delete_rows(1, ws.max_row)
        ws.append(["업체번호", "대분류", "중분류", "체크인", "마감 객실", "등록 사이트 수", "DB 객실", "예약률·가동률", "입력 금액", "추정 매출", "수집 상태", "확인 시각", "확인 예약분 소계(원)"])
        day = checkin.isoformat()
        for entry in self.state(histories={})["entries"]:
            if entry["archived"]:
                continue
            result = entry.get("result") or {}
            status = result.get("status", "미수집")
            if result and result.get("date") != day:
                status = "이전 기록 / 재수집 필요"
            sales = observed_day_sales(entry, day)
            if sales and sales.get("physical_scope_unknown"):
                status = "판매상품 예약 확인 · 실물 객실 수 미확인"
            elif sales and sales["unknown"]:
                status = f"일부 조회 · 등록 {sales['registered']}개 중 상태 미확인 {sales['unknown']}개"
            reserved = sales["reserved"] if sales else None
            total = sales["total"] if sales and not sales.get("physical_scope_unknown") else None
            manual = (entry.get("price_policy") or {}).get("mode") == "manual"
            ws.append([entry["company_id"], entry["major"], entry["sheet_title"], result.get("date", ""), reserved,
                total, len(entry["rooms"]), reserved / total if total else None,
                exact_price(entry["price"]) if manual else None, sales["revenue"] if sales else None,
                status, result.get("checked_at", ""), sales.get("known_revenue") if sales else None])
        for cell in ws[1]:
            cell.fill = PatternFill("solid", fgColor="13734D")
            cell.font = Font(name="맑은 고딕", color="FFFFFF", bold=True, size=10)
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.font = Font(name="맑은 고딕", size=10)
                cell.alignment = Alignment(vertical="center")
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                if cell.row % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor="F1F6F3")
            row[7].number_format = "0.0%"
            row[8].number_format = "#,##0"
            row[9].number_format = "#,##0"
            row[12].number_format = "#,##0"
        for col, width in zip("ABCDEFGHIJKLM", [18, 22, 30, 15, 12, 12, 12, 12, 18, 18, 42, 23, 22]):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = "D2"
        ws.auto_filter.ref = ws.dimensions
        ws.sheet_view.showGridLines = False

    def _discover(self, kind, checkin, payload):
        if kind == "discover":
            if not str(payload.get("region", "")).strip():
                raise ValueError("지역을 입력해 주세요.")
            query = str(payload.get("region", "")).strip() + " " + str(payload.get("keyword", "캠핑장"))
            candidates = search_places(query.strip(), min(20, max(1, int(payload.get("limit", 10)))), self.log, self.stop)
        else:
            ids = list(dict.fromkeys(place_id(v) for v in str(payload["links"]).splitlines() if v.strip()))
            if "" in ids or not ids or len(ids) > 20:
                raise ValueError("네이버 플레이스 링크 또는 업체번호를 한 줄에 하나씩 입력해 주세요. 최대 20개입니다.")
            candidates = [{"company_id": c, "name": "", "region": str(payload.get("region", ""))} for c in ids]
        with self.lock:
            self.data["discoveries"] = []
            self.job["total"] = len(candidates)
        with core.BrowserCollector(checkin, core.normalize_words(core.DEFAULT_STATUS_WORDS), False, 25, self.log) as collector:
            for candidate in candidates:
                if self.stop.is_set():
                    break
                verified = verify_place(collector, candidate)
                verified["existing"] = any(e.company_id == candidate["company_id"] for e in self.store.entries()[0])
                with self.lock:
                    self.data["discoveries"].append(verified)
                    self.job["completed"] += 1
                    self.job["normal" if verified["verified"] else "issues"] += 1
                self.log(verified["name"] + ": " + verified["status"])
                self.persist()

    def _accept_verified_renames(self, old, new, revision):
        key = entry_key(old)
        proposal = self.data["proposals"].get(key) or {}
        diagnosis = proposal.get("diagnosis") or {}
        if (proposal.get("revision") != revision or proposal.get("parser_version") != PARSER_VERSION
                or proposal.get("verified_change") is not True or diagnosis.get("verified") is not True
                or proposal.get("before") != old.rooms or proposal.get("proposed") != new.rooms):
            return
        catalog = (self.data["catalogs"].get(old.company_id) or {}).get("snapshot") or {}
        if catalog.get("listingStable") is not True:
            return
        bindings = self.data["room_bindings"].get(key, {})
        ledger = self.data["catalog_unit_bindings"].get(key, {})
        old_names, new_names = set(map(normalize, old.rooms)), set(map(normalize, new.rooms))
        products = {normalize(card["title"]): item_key(card) for card in partition(catalog, self.rules(old.company_id))["room"]}
        counts = Counter(item_key(card) for card in catalog.get("roomCards", []))
        titles = Counter(normalize(card.get("title")) for card in catalog.get("roomCards", []))
        captures = self.capture_aliases(new)
        for rename in diagnosis.get("renamed") or []:
            if not isinstance(rename, dict) or not all(isinstance(rename.get(k), str) for k in ("before", "after", "itemKey")):
                continue
            before, after, identity = normalize(rename["before"]), normalize(rename["after"]), rename["itemKey"]
            if (before not in old_names - new_names or after not in new_names - old_names or rename.get("basis")
                    or bindings.get(before) != identity or products.get(after) != identity
                    or titles[after] != 1 or counts[identity] != 1
                    or after in captures and captures[after]["itemKey"] != identity
                    or bindings.get(after, identity) != identity):
                continue
            bindings[after] = bindings.pop(before)
            if before in ledger and ledger[before].get("item_key") == identity and after not in ledger:
                ledger[after] = ledger.pop(before)

    def apply(self, payload, *, room_rules=None, archive_keys=(), capture_names=None, _desk_batch=False):
        with self.lock:
            if self.busy():
                raise ValueError("작업 중에는 DB를 저장할 수 없습니다. 중지 후 저장해 주세요.")
            if payload.get("create_company") is True:
                edits = payload.get("edits")
                if (not isinstance(edits, list) or len(edits) != 1 or not isinstance(edits[0], dict)
                        or any(payload.get(k) for k in ("force_manual", "desk_batch", "review_edit", "from_proposal"))
                        or any(edits[0].get(k) for k in ("key", "rooms_only", "from_proposal"))
                        or not str(edits[0].get("major") or "").strip()):
                    raise ValueError("신규 캠핑장 한 곳의 이름과 업체번호를 입력해 주세요.")
            if payload.get("desk_batch") is True:
                return self._apply_desk_batch(payload)
            edits = payload.get("edits", [])
            # Older review toolbars sent an explicit room-only edit but no separate review flag.
            legacy_review = (isinstance(payload.get("force_manual"), bool) and bool(edits)
                             and all(edit.get("rooms_only") is True and isinstance(edit.get("from_proposal"), bool)
                                     for edit in edits))
            review_keys = {edit["key"] for edit in edits if edit.get("key")
                           and (payload.get("review_edit") is True or legacy_review
                                or payload.get("from_proposal") is True or edit.get("from_proposal") is True)}
            for edit in edits:
                if edit.get("room_authority") != "manual" and (payload.get("from_proposal") or edit.get("from_proposal")):
                    proposal = self.data["proposals"].get(edit.get("key"), {})
                    if (proposal.get("verified_change") is not True or proposal.get("safe") is not True
                            or proposal.get("proposed") != clean_rooms(edit.get("rooms"))
                            or proposal.get("parser_version") != PARSER_VERSION or proposal.get("review")
                            or proposal.get("error") or proposal.get("revision") != payload.get("revision")):
                        raise ValueError("상품 판별에서 확인 필요 항목을 먼저 객실 또는 제외로 지정해 주세요. 이전 버전의 후보는 다시 점검해야 합니다.")
            before_entries = {entry_key(e): e for e in self.store.entries()[0]}
            before_changed = set(self.store.meta["changed"])
            before_unit_prices = copy.deepcopy(self.store.meta.get("unit_prices", {}))
            before_policy = {key: (self.manual_rooms(e), self.rules_revision(e.company_id)) for key, e in before_entries.items()}
            price_policy, price_rows = {}, {}
            for edit in edits:
                old = before_entries.get(edit.get("key"))
                if edit.get("rooms_only"):
                    continue
                key = edit.get("key")
                next_key = entry_key(core.DbEntry(0, str(edit.get("company_id", "")).strip(), "", str(edit.get("sheet_title", "")).strip(), "", []))
                policy = self.store.meta.get("price_policy", {}).get(key, {})
                value = str(edit.get("price", "")).strip()
                if edit.get("price_mode") not in (None, "manual", "auto"):
                    raise ValueError("금액 확인 기준이 올바르지 않습니다.")
                keep_price = _desk_batch and "price_mode" not in edit and old and value == old.price
                if not keep_price and (not old or value != old.price or not policy or edit.get("price_mode") == "manual") and value:
                    price_policy[next_key] = {"mode": "manual", "saved_at": now()}
                elif old and (value != old.price or edit.get("price_mode") == "auto") and not value:
                    price_policy[next_key] = {"mode": "auto_max", "saved_at": now()}
                previous = self.data["results"].get(key)
                if old and previous and not room_rules and key not in review_keys and edit.get("unit_prices", before_unit_prices.get(key, {})) == before_unit_prices.get(key, {}):
                    new = core.DbEntry(old.excel_row, str(edit.get("company_id", "")), str(edit.get("major", "")).strip(),
                                      str(edit.get("sheet_title", "")).strip(), value, edit.get("rooms", []))
                    if isinstance(new.rooms, str):
                        new.rooms = [v.strip() for v in new.rooms.splitlines() if v.strip()]
                    same_policy = edit.get("room_authority", "manual" if before_policy[key][0] else "auto") == ("manual" if before_policy[key][0] else "auto")
                    if (only_price_changed(old, new) and same_policy and value != old.price
                            and previous.get("status") == "정상" and not previous.get("superseded")
                            and previous.get("fingerprint") == fingerprint(old)
                            and previous.get("parser_version") == PARSER_VERSION
                            and previous.get("rules_revision") == self.rules_revision(old.company_id)):
                        checks = previous.get("room_checks", [])
                        overrides = before_unit_prices.get(key, {})
                        new_amount = exact_price(value)
                        booked = [c for c in checks if c["reserved"]]
                        fact = previous.get("reservation_fact") or {}
                        verified = previous.get("price_basis") != "ledger" or not booked or (
                            fact.get("reserved"), fact.get("total")) == (previous.get("reserved"), previous.get("total"))
                        revenue = (sum(overrides.get(c["room"], new_amount) for c in booked)
                                   if new_amount is not None and checks and verified else None)
                        price_rows[key] = {**previous, "_price_revenue": revenue}
            result = self.store.apply(payload, room_rules=room_rules, archive_keys=archive_keys,
                                      _price_policy=price_policy, _price_rows=price_rows, _review_edit_keys=review_keys,
                                      _capture_names=capture_names, _history_on_change_only=_desk_batch)
            after_entries = {entry_key(e): e for e in self.store.entries()[0]}
            queued = set(result.get("review_recollection_pending", []))
            catalog_reviews = self.data.get("catalog_reviews", {})
            catalog_units = self.data["catalog_unit_bindings"]
            renamed_reviews = {}
            retained_units = {}
            for edit, new_key in zip(edits, result["keys"]):
                old_key = edit.get("key")
                old = before_entries.get(old_key)
                new = after_entries[new_key]
                if old_key in review_keys and old_key == new_key and old and old.rooms != new.rooms:
                    self._accept_verified_renames(old, new, payload["revision"])
                if old and old.company_id == new.company_id and old_key in catalog_units:
                    names = set(map(normalize, new.rooms))
                    captures = self.capture_aliases(new)
                    retained_units[new_key] = {name: proof for name, proof in catalog_units[old_key].items()
                        if name in names and (name not in captures or captures[name]["itemKey"] == proof["item_key"])}
                if old_key != new_key and old and old.company_id == new.company_id and old.rooms == new.rooms and old_key in catalog_reviews:
                    renamed_reviews[new_key] = catalog_reviews[old_key]
            for edit, new_key in zip(edits, result["keys"]):
                old_key = edit.get("key")
                if old_key != new_key and old_key in self.data["history_reviews"]:
                    self.data["history_reviews"][new_key] = self.data["history_reviews"].pop(old_key)
                old = before_entries.get(old_key)
                new = after_entries[new_key]
                catalog_units.pop(old_key, None)
                catalog_units.pop(new_key, None)
                if old_key != new_key or (old and old.rooms != new.rooms):
                    catalog_reviews.pop(old_key, None)
                    catalog_reviews.pop(new_key, None)
                if old_key != new_key:
                    self.data["catalog_evidence"].pop(old_key, None)
                elif old and old.rooms != new.rooms:
                    names = set(map(normalize, new.rooms))
                    saved = self.data["catalog_evidence"].get(new_key, {})
                    self.data["catalog_evidence"][new_key] = {name: proof for name, proof in saved.items() if name in names}
                unchanged = bool(old and fingerprint(old) == fingerprint(new)
                    and before_policy[old_key] == (self.manual_rooms(new), self.rules_revision(new.company_id)))
                previous = self.data["results"].get(old_key)
                price_only = bool(old and old.price != new.price and only_price_changed(old, new)
                    and before_policy[old_key] == (self.manual_rooms(new), self.rules_revision(new.company_id)))
                if new_key in queued or not price_only:
                    self.data["proposals"].pop(edit.get("key"), None)
                if new_key in queued:
                    if previous:
                        previous["superseded"] = True
                        if old_key != new_key:
                            self.data["results"][new_key] = self.data["results"].pop(old_key)
                    continue
                if price_only and previous and previous.get("fingerprint") == fingerprint(old) and not previous.get("superseded"):
                    previous["fingerprint"] = fingerprint(new)
                    if previous.get("counting_eligible") is True:
                        default = exact_price(new.price)
                        overrides = self.store.meta.get("unit_prices", {}).get(new_key, {})
                        for check in previous.get("room_checks", []):
                            check.update(price_amount=overrides.get(check["room"], default), price_source="manual")
                        previous["pricing_verified"] = all(c["price_amount"] is not None for c in previous.get("room_checks", []))
                        if old_key in price_rows:
                            previous["revenue"] = price_rows[old_key]["_price_revenue"]
                            if previous.get("reservation_fact") and previous.get("price_basis") == "ledger":
                                previous["reservation_fact"]["revenue"] = previous["revenue"]
                        else:
                            previous["revenue"] = None
                old_prices = before_unit_prices.get(old_key, {})
                prices_changed = self.store.meta.get("unit_prices", {}).get(new_key, {}) != old_prices
                if prices_changed:
                    if previous:
                        previous["superseded"] = True
                elif unchanged or price_only:
                    if old_key not in before_changed:
                        self.store.meta["changed"] = [k for k in self.store.meta["changed"] if k != new_key]
                elif previous:
                    previous["superseded"] = True
                    if old_key != new_key:
                        self.data["results"][new_key] = self.data["results"].pop(old_key)
            catalog_reviews.update(renamed_reviews)
            catalog_units.update({key: units for key, units in retained_units.items() if units})
            for proposal in self.data["proposals"].values():
                if proposal.get("revision") == payload["revision"]:
                    proposal["revision"] = result["revision"]
            self.store.save_meta()
            self.persist()
            return result

    def _apply_desk_batch(self, payload):
        entries, revision = self.store.entries()
        if payload.get("revision") != revision:
            raise ValueError("원장이 변경되었습니다. 최신 목록에서 초안을 다시 확인해 주세요.")
        active = {entry_key(e): e for e in entries if entry_key(e) not in self.store.meta["archived"]}
        edits = {}
        submitted = payload.get("edits")
        if not isinstance(submitted, list) or not 0 < len(submitted) <= 1000:
            raise ValueError("저장할 수정 항목을 확인해 주세요.")
        for edit in submitted:
            key = edit.get("key") if isinstance(edit, dict) else None
            if not isinstance(key, str) or key not in active or key in edits:
                raise ValueError("수정할 분류가 변경되거나 중복됐습니다. 최신 목록을 확인해 주세요.")
            entry = active[key]
            expected = {"company_id": entry.company_id, "major": entry.major, "sheet_title": entry.sheet_title,
                        "region": self.store.meta["regions"].get(key, ""), "rooms": entry.rooms, "price": entry.price,
                        "unit_prices": self.store.meta.get("unit_prices", {}).get(key, {}),
                        "room_authority": "manual" if self.manual_rooms(entry) else "auto",
                        "price_policy": self.store.meta.get("price_policy", {}).get(key, {}).get("mode", "")}
            if edit.get("baseline") != expected:
                raise ValueError(f"{entry.sheet_title}의 원장 내용이 변경됐습니다. 초안과 다시 대조해 주세요.")
            if edit.get("price") != entry.price or "price_mode" in edit:
                value = edit.get("price")
                if value == "":
                    valid_price = edit.get("price_mode") == "auto"
                else:
                    amount = exact_price(value)
                    valid_price = edit.get("price_mode") == "manual" and amount is not None and 0 < amount <= 100000000
                if not valid_price:
                    raise ValueError(f"{entry.sheet_title}의 공통 금액은 1원부터 1억 원까지의 원 단위 또는 자동으로 입력해 주세요.")
            allowed = ("key", "company_id", "major", "sheet_title", "rooms", "price", "unit_prices", "region",
                       "room_authority", "price_mode")
            edits[key] = {field: edit[field] for field in allowed if field in edit}
        source_approvals = payload.get("source_approvals", [])
        if not isinstance(source_approvals, list) or len(source_approvals) > len(edits):
            raise ValueError("원본 상품 확인 목록이 올바르지 않습니다.")
        rules, archives, captures = {}, set(), {}
        for approval in source_approvals:
            if not isinstance(approval, dict):
                raise ValueError("원본 상품 확인 목록이 올바르지 않습니다.")
            company, planned, rule, empty, names, rooms = self._review_plan(approval, entries, revision)
            if company in rules:
                raise ValueError("같은 업체의 원본 상품 확인이 중복되었습니다.")
            for item in planned:
                key = item["key"]
                if key not in edits or clean_rooms(edits[key].get("rooms")) != item["rooms"]:
                    raise ValueError("편집한 객실명과 원본 상품 배정이 다릅니다. 이 업체의 상품 배정을 다시 확인해 주세요.")
                if key in empty and edits[key].get("sheet_title") != active[key].sheet_title:
                    raise ValueError("보관할 분류의 이름을 함께 변경할 수 없습니다.")
                edits[key]["room_authority"] = item["room_authority"]
            rules[company] = rule
            archives.update(empty)
            captures.update(names)
        result = self.apply({"revision": revision, "edits": list(edits.values()), "review_edit": True},
                            room_rules=rules or None, archive_keys=archives, capture_names=captures, _desk_batch=True)
        result["saved_keys"] = list(edits)
        if archives:
            result["keys"] = [key for key in result["keys"] if key not in archives]
            result["archived_keys"] = sorted(archives)
        return result

    def _review_plan(self, payload, entries, revision):
        entry = next((e for e in entries if entry_key(e) == payload.get("key")), None)
        if not entry or revision != payload.get("revision"):
            raise ValueError("확인 중 DB가 변경되었습니다. 최신 변경 목록을 다시 열어 주세요.")
        company = entry.company_id
        catalog = self.data["catalogs"].get(company) or self.data["dated_sources"].get(company)
        if not catalog or catalog.get("checked_at") != payload.get("items_checked_at"):
            raise ValueError("수집된 상품 목록이 바뀌었습니다. 최신 변경 목록을 다시 확인해 주세요.")
        if payload.get("rules_revision") != self.rules_revision(company):
            raise ValueError("다른 화면에서 상품 확인 기준이 바뀌었습니다. 다시 열어 주세요.")
        group = [e for e in entries if e.company_id == company and entry_key(e) not in self.store.meta["archived"]]
        targets = {entry_key(e): e for e in group}
        cards = {item_key(c): c for c in catalog["snapshot"].get("roomCards", [])}
        decisions = payload.get("decisions", [])
        if (not cards or not isinstance(decisions, list) or len(decisions) != len(cards)
                or not all(isinstance(v, dict) and isinstance(v.get("itemKey"), str) for v in decisions)
                or {v["itemKey"] for v in decisions} != set(cards)):
            raise ValueError("모든 수집 상품의 확인 결과가 필요합니다. 목록을 다시 열어 주세요.")
        rooms = {key: [] for key in targets}
        capture_names = {key: {} for key in targets}
        previous_choices = self.capture_choices(group)
        assigned_names = set()
        confirmed_at = datetime.now().isoformat(timespec="microseconds")
        rules = copy.deepcopy(self.rules(company))
        for choice in decisions:
            card = cards[choice["itemKey"]]
            mode = choice.get("mode")
            if mode not in {"include", "exclude"}:
                raise ValueError("확인 필요 상품을 객실 또는 제외로 선택해 주세요.")
            if mode == "include":
                target = choice.get("target_key")
                if target not in targets:
                    raise ValueError("새 객실이 들어갈 분류를 선택해 주세요.")
                source_name = str(card.get("title") or "").strip()
                if not source_name:
                    raise ValueError("이름을 확인할 수 없는 상품은 제외하거나 다시 수집해 주세요.")
                identity = item_key(card)
                previous = previous_choices.get((company, identity), {})
                name = choice.get("room_name", previous.get("room_name", source_name))
                if (not isinstance(name, str) or not normalize(name) or len(name.strip()) > 180
                        or len(name.strip().splitlines()) != 1 or any(ord(c) < 32 for c in name.strip())):
                    raise ValueError("각 상품의 저장 객실명을 1~180자의 한 줄 텍스트로 입력해 주세요.")
                name = name.strip()
                normalized = normalize(unicodedata.normalize("NFC", name))
                if normalized in assigned_names:
                    raise ValueError("한 업체에서 같은 객실명을 두 상품 또는 여러 분류에 지정할 수 없습니다.")
                assigned_names.add(normalized)
                rooms[target].append(name)
                if name != source_name or previous.get("room_name") == name:
                    capture_names[target][identity] = name
            rules[choice["itemKey"]] = {"mode": mode, "title": card["title"], "updated_at": confirmed_at}
        empty = {key for key in targets if not rooms[key]}
        if set(payload.get("archive_empty_keys", [])) != empty:
            raise ValueError("객실이 없는 분류의 보관 여부를 확인해 주세요.")
        if len(empty) == len(targets):
            raise ValueError("확정할 객실이 없습니다. 수집 오류인지 확인해 주세요.")
        edits = [{**asdict(e), "key": key, "rooms": rooms[key] or e.rooms,
                  "room_authority": "manual" if capture_names[key] else "auto"} for key, e in targets.items()]
        return company, edits, rules, empty, capture_names, rooms

    def approve_review(self, payload):
        with self.lock:
            if self.busy():
                raise ValueError("진행 중인 작업이 끝난 뒤 변경 내용을 확인해 주세요.")
            entries, revision = self.store.entries()
            company, edits, rules, empty, capture_names, rooms = self._review_plan(payload, entries, revision)
            result = self.apply({"revision": revision, "edits": edits, "review_edit": True},
                                room_rules={company: rules}, archive_keys=empty, capture_names=capture_names)
            result["keys"] = [key for key in result["keys"] if key not in empty]
            result["archived_keys"] = sorted(empty)
            result["approved_rooms"] = {key: value for key, value in rooms.items() if value}
            return result

    def rules(self, company):
        return self.store.meta.get("room_rules", {}).get(company, {})

    def rules_revision(self, company):
        return hashlib.sha256(json.dumps(self.rules(company), sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def set_rules(self, payload):
        with self.lock:
            if self.busy():
                raise ValueError("작업 완료 후 상품 판별 기준을 저장해 주세요.")
            with core.collection_run_lock(self.store.folder):
                entries, rev = self.store.entries()
                entry = next((e for e in entries if entry_key(e) == payload.get("key")), None)
                if not entry or payload.get("revision") != rev:
                    raise ValueError("DB가 변경되었습니다. 화면을 새로고침해 주세요.")
                company = entry.company_id
                if payload.get("rules_revision") != self.rules_revision(company):
                    raise ValueError("상품 판별 기준이 변경되었습니다. 다시 열어 주세요.")
                catalog = self.data["catalogs"].get(company) or self.data["dated_sources"].get(company)
                if not catalog:
                    raise ValueError("선택 업체의 객실명 점검을 먼저 실행해 주세요.")
                cards = {item_key(c): c for c in catalog["snapshot"]["roomCards"]}
                rules = copy.deepcopy(self.rules(company))
                for change in payload.get("items", []):
                    key, mode = change.get("itemKey"), change.get("mode")
                    if key not in cards or mode not in {"auto", "include", "exclude"}:
                        raise ValueError("확인할 수 없는 상품 판별 요청입니다.")
                    if mode == "auto":
                        rules.pop(key, None)
                    else:
                        rules[key] = {"mode": mode, "title": cards[key]["title"], "updated_at": now()}
                before = copy.deepcopy(self.store.meta)
                backup = self.store.home / ("상품판별_수정전_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".json")
                atomic_json(backup, before)
                self.store.meta.setdefault("room_rules", {})[company] = rules
                group = [e for e in entries if e.company_id == company]
                self.store.meta["changed"] = sorted(set(self.store.meta["changed"] + [entry_key(e) for e in group]))
                try:
                    self.store.save_meta()
                except Exception:
                    self.store.meta = before
                    raise
                for e in group:
                    self.data["proposals"][entry_key(e)] = self._proposal(e, catalog["snapshot"], rev)
                self.persist()
                return {"keys": [entry_key(e) for e in group], "backup": str(backup)}

    def reorder(self, payload):
        with self.lock, core.collection_run_lock(self.store.folder):
            entries, rev = self.store.entries()
            order = read_json(self.order_path, {"keys": [], "revision": ""})
            if payload.get("revision") != rev or payload.get("order_revision") != order["revision"]:
                raise ValueError("목록 또는 순서가 변경되었습니다. 창을 닫고 새로고침한 뒤 다시 정렬해 주세요.")
            active = {entry_key(e) for e in entries} - set(self.store.meta["archived"])
            keys = payload.get("keys")
            if (not isinstance(keys, list) or len(keys) > 5000
                    or any(not isinstance(k, str) for k in keys)
                    or len(keys) != len(set(keys)) or set(keys) != active):
                raise ValueError("목록이 변경되었습니다. 활성 항목 전체의 순서를 확인해 주세요.")
            known = {entry_key(e) for e in entries}
            keys = keys + [k for k in order["keys"] if k in known and k not in active]
            updated = {"keys": keys, "revision": secrets.token_hex(16)}
            atomic_json(self.order_path, updated)
            return {"display_order": keys, "order_revision": updated["revision"]}

    def hold(self, payload):
        with self.lock:
            if self.busy():
                raise ValueError("작업 완료 후 수집 보류 상태를 변경해 주세요.")
            with core.collection_run_lock(self.store.folder):
                entries, revision = self.store.entries()
                if payload.get("revision") != revision:
                    raise ValueError("DB가 바뀌었습니다. 새로고침해 주세요.")
                if type(payload.get("held")) is not bool or payload.get("company_scope") is not True:
                    raise ValueError("업체의 보류 또는 해제 상태를 선택해 주세요.")
                companies = self._selected_companies(entries, payload)
                held = set(self.store.meta.get("held_companies", ()))
                changed = held | companies if payload["held"] else held - companies
                self._save_company_scope("held_companies", changed)
                return {"keys": list(payload["keys"]), "count": len(payload["keys"]),
                        "companies": len(companies), "held": payload["held"]}

    def _save_company_scope(self, field, updated):
        previous = self.store.meta.get(field)
        if set(previous or ()) == updated:
            return
        self.store.meta[field] = sorted(updated)
        try:
            self.store.save_meta()
        except Exception:
            if previous is None:
                self.store.meta.pop(field)
            else:
                self.store.meta[field] = previous
            raise

    def archive(self, payload):
        with self.lock:
            if self.busy():
                raise ValueError("작업 완료 후 보관 상태를 변경해 주세요.")
            with core.collection_run_lock(self.store.folder):
                entries, rev = self.store.entries()
                if payload.get("revision") != rev:
                    raise ValueError("DB가 바뀌었습니다. 새로고침해 주세요.")
                company_scope = payload.get("company_scope") is True
                if company_scope:
                    if payload.get("archived") is not True:
                        raise ValueError("업체 삭제 범위를 확인해 주세요.")
                    companies = self._selected_companies(entries, payload)
                keys = set(payload.get("keys", []))
                if not keys or not keys <= {entry_key(e) for e in entries}:
                    raise ValueError("보관할 항목을 선택해 주세요.")
                archived = set(self.store.meta["archived"])
                updated = archived | keys if payload.get("archived", True) else archived - keys
                if archived - updated:
                    validate_room_ownership(entries, archived, entries, updated)
                self._save_company_scope("archived", updated)
                if company_scope:
                    return {"keys": list(payload["keys"]), "count": len(keys), "companies": len(companies)}
                return {"count": len(keys)}


class Server(ThreadingHTTPServer):
    daemon_threads = True


def make_server(manager, port):
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, body, content_type="application/json; charset=utf-8"):
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8") if not isinstance(body, bytes) else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def do_GET(self):
            if not self.valid_host():
                return self.send(403, {"error": "허용되지 않은 호스트"})
            path = urlparse(self.path).path
            try:
                if path == "/api/health":
                    return self.send(200, {"version": VERSION, "folder": str(manager.store.folder)})
                if path == "/api/state":
                    return self.send(200, manager.state())
                if path == "/api/desk-history":
                    day = parse_qs(urlparse(self.path).query).get("date", [""])[0]
                    try:
                        with manager.lock:
                            histories = manager.histories()
                            records = reviewed_histories(histories, manager.state(histories)["entries"])
                            report = desk_history(records, day)
                    except ValueError as exc:
                        return self.send(400, {"error": str(exc)})
                    return self.send(200, report)
                if path == "/api/history":
                    key = parse_qs(urlparse(self.path).query).get("key", [""])[0]
                    with manager.lock:
                        return self.send(200, {"history": reviewed_histories(manager.histories(), manager.state()["entries"]).get(key, [])})
                if path in {"/download/db", "/download/result"}:
                    file = manager.store.db if path.endswith("db") else manager.store.result
                    with manager.lock:
                        from booking_business import workbook_bytes
                        body = file.read_bytes() if path.endswith("db") else workbook_bytes(file, manager.state(), manager.histories())
                    return self.send(200, body, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                if path in {"/", "/app.js", "/style.css", "/lucide.min.js", "/favicon.svg", "/desk.js", "/desk.css",
                            "/desk-editor.js", "/desk-editor.css", "/desk-metrics.js", "/desk-drafts.js"}:
                    file = SUPPORT / "web" / ("index.html" if path == "/" else path[1:])
                    body = file.read_bytes()
                    if path == "/":
                        body = body.replace(b"__TOKEN__", token.encode())
                    return self.send(200, body, (mimetypes.guess_type(str(file))[0] or "text/plain") + "; charset=utf-8")
                return self.send(404, {"error": "페이지 없음"})
            except Exception as exc:
                return self.send(500, {"error": str(exc)})

        def do_POST(self):
            origin = self.headers.get("Origin")
            valid_origin = not origin or origin in {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
            if not self.valid_host() or not valid_origin or self.headers.get("X-Booking-Token") != token:
                return self.send(403, {"error": "이 프로그램 화면에서 다시 요청해 주세요."})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if size < 0 or size > 2_000_000:
                    raise ValueError("요청이 너무 큽니다.")
                data = json.loads(self.rfile.read(size) or b"{}")
                path = urlparse(self.path).path
                if path == "/api/start":
                    result = manager.start(data.get("kind"), data)
                elif path == "/api/stop":
                    manager.stop.set()
                    result = {"message": "현재 항목 처리 후 중지합니다."}
                elif path == "/api/apply":
                    result = manager.apply(data)
                elif path == "/api/business-refresh":
                    with manager.lock:
                        if manager.busy() or data.get("revision") != manager.store.entries()[1]:
                            raise ValueError("작업 종료 후 새로고침하고 다시 계산해 주세요.")
                        manager.store.history_cache = None
                        result = {"message": "저장 자료 영업 보정 재계산 완료"}
                elif path == "/api/archive":
                    result = manager.archive(data)
                elif path == "/api/hold":
                    result = manager.hold(data)
                elif path == "/api/list-order":
                    result = manager.reorder(data)
                elif path == "/api/room-rules":
                    result = manager.set_rules(data)
                elif path == "/api/approve-review":
                    result = manager.approve_review(data)
                else:
                    return self.send(404, {"error": "알 수 없는 요청"})
                self.send(200, result)
            except (ValueError, RuntimeError, PermissionError) as exc:
                self.send(409, {"error": str(exc)})
            except Exception as exc:
                self.send(500, {"error": str(exc)})

    return Server(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, default=SUPPORT.parent)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--date", default=date.today().isoformat())
    args = parser.parse_args()
    args.folder = args.folder.resolve()
    for port in range(args.port, args.port + 20):
        address = f"http://127.0.0.1:{port}"
        try:
            with urlopen(address + "/api/health", timeout=0.2) as response:
                health = json.load(response)
            if health.get("folder") != str(args.folder) or health.get("version") != VERSION:
                continue
        except Exception:
            continue
        if args.collect:
            with urlopen(address) as response:
                token = re.search(r'name="booking-token" content="([^"]+)"', response.read().decode()).group(1)
            with urlopen(address + "/api/state") as response:
                state = json.load(response)
            request = Request(address + "/api/start", data=json.dumps({"kind": "collect", "date": args.date,
                "revision": state["revision"], "all": True}).encode(), headers={"Content-Type": "application/json", "X-Booking-Token": token})
            with urlopen(request) as response:
                job_id = json.load(response)["job_id"]
            while True:
                with urlopen(address + "/api/state") as response:
                    state = json.load(response)
                job = next((j for j in state["jobs"] if j["id"] == job_id), None)
                if job and job["state"] != "running":
                    print(json.dumps(job, ensure_ascii=False))
                    return 0 if job["state"] in {"completed", "issues"} else 1
                time.sleep(2)
        if not args.no_open:
            webbrowser.open(address)
        return 0
    service_home = args.folder / core.BACKUP_FOLDERNAME / "통합관리"
    service_home.mkdir(parents=True, exist_ok=True)
    guard = open(service_home / "manager_service.lock", "a+b")
    if guard.seek(0, os.SEEK_END) == 0:
        guard.write(b"0")
        guard.flush()
    guard.seek(0)
    try:
        booking_file_lock.acquire(guard)
    except OSError as exc:
        guard.close()
        raise RuntimeError("프로그램이 시작 중이거나 명령 수집이 실행 중입니다. 잠시 후 다시 열어 주세요.") from exc
    atexit.register(guard.close)
    manager = Manager(args.folder)
    if args.collect:
        manager.start("collect", {"date": args.date, "revision": manager.store.entries()[1], "all": True})
        manager.worker.join()
        print(json.dumps(manager.job, ensure_ascii=False))
        return 0 if manager.job["state"] in {"completed", "issues"} else 1
    for port in range(args.port, args.port + 20):
        try:
            server = make_server(manager, port)
            break
        except OSError:
            continue
    else:
        raise RuntimeError("사용 가능한 프로그램 포트를 찾지 못했습니다.")
    address = f"http://127.0.0.1:{server.server_port}"
    atomic_json(manager.store.home / "server.json", {"url": address, "pid": os.getpid(), "version": VERSION})
    if not args.no_open:
        webbrowser.open(address)
    print(address, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        log_path = SUPPORT / "manager_start_error.txt"
        log_path.write_text(traceback.format_exc(), encoding="utf-8")
        if sys.stdout is None:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"시작 실패. 오류 기록: {log_path}", "캠핑 인사이트", 16)
        else:
            traceback.print_exc()
        raise SystemExit(1)
