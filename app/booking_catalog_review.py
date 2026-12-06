"""Save room identities and reference rates from the official merchant catalogue."""
from time import monotonic
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from booking_catalog_source import catalog_merchant

import naver_room_booking_upgraded as core
from booking_store import entry_key
from room_classifier import normalize


CATALOG_JOB_SECONDS = 18 * 60 + 30
DEFERRED = {"time_budget": "기준정보 수집 시간 한도 도달 · 이번 작업 미처리",
            "access_limited": "예약 원본 접근 제한으로 후속 조회 중단",
            "stopped": "사용자가 수집을 중지해 미처리", "interrupted": "기준정보 수집 실행 중단"}


def read_catalog(collector, company):
    source = collector.get_base_catalog(company)
    if source.get("verified") is not True:
        raise ValueError(source.get("reason") or "공식 상품 소개에서 사이트 목록을 확인하지 못함")
    rooms = source["rooms"]
    merchant = source.get("merchant_path")
    unresolved = source.get("unresolved_count", 0)
    complete = source.get("inventory_complete", True) is True
    incomplete_list = (not complete and unresolved is None and source.get("source_count") is None
                       and bool(rooms) and bool(source.get("reason")))
    valid_counts = type(unresolved) is int and unresolved >= 0 and complete == (unresolved == 0)
    if (not (incomplete_list or valid_counts) or not merchant or catalog_merchant(source.get("source_url")) != merchant
            or not (rooms or unresolved)):
        raise ValueError("상품 소개의 업체 주소 또는 사이트 목록 미확인")
    names = set()
    products = {}
    for raw in rooms:
        key, title = raw["item_key"], raw["title"]
        match = core.BOOKING_ITEM.fullmatch(key)
        if (not match or match[1] != merchant or not isinstance(title, str) or not normalize(title)
                or key in products or normalize(title) in names):
            raise ValueError("업체·상품 번호 또는 객실 이름 중복으로 목록 확인 필요")
        low, high, evidence = raw.get("min_price"), raw.get("max_price"), raw.get("price_evidence")
        if not (type(low) is int and type(high) is int and 0 < low <= high <= 100000000 and evidence):
            low, high, evidence = None, None, ""
        products[key] = {"item_key": key, "title": title, "min_price": low, "max_price": high, "price_evidence": evidence}
        names.add(normalize(title))
    return {"source_url": source["source_url"], "merchant_path": merchant, "products": products,
            "showcase_urls": source.get("showcase_urls") or [],
            "inventory_complete": complete, "unresolved_count": unresolved,
            "source_count": None if incomplete_list else len(rooms) + unresolved,
            "reason": source.get("reason") or ""}


def match_company(manager, members, products, require_bound):
    titles = {normalize(card["title"]): key for key, card in products.items()}
    matched, claims = {}, Counter()
    for entry in members:
        key = entry_key(entry)
        bindings = manager.catalog_bindings(entry)
        section = {}
        for room in entry.rooms:
            name = normalize(room)
            bound, named = bindings.get(name), titles.get(name)
            if (require_bound or name in bindings) and not bound:
                continue
            candidate = bound or named
            if candidate in products and not (bound and named and bound != named):
                section[room] = candidate
                claims[candidate] += 1
        matched[key] = section
    return {key: {name: iid for name, iid in section.items() if claims[iid] == 1}
            for key, section in matched.items()}, set(claims)


def catalog_patch(entry, matches, extras, products, rules, inactive, bindings):
    """Accept complete, non-destructive changes within a single automatic category."""
    if len(matches) != len(entry.rooms):
        return None
    renamed = [{"before": room, "after": products[iid]["title"], "item_key": iid}
               for room, iid in matches.items() if room != products[iid]["title"]]
    if any(bindings.get(normalize(r["before"])) != r["item_key"] for r in renamed):
        return None
    names = [products[matches[r]]["title"] for r in entry.rooms]
    added, restored = [], []
    include_titles = Counter(normalize(r.get("title")) for r in rules.values() if r.get("mode") == "include")
    for iid in extras:
        room = products[iid]
        title = room["title"]
        rule = rules.get(iid, {})
        includes = (rule.get("mode") == "include" and rule.get("title") == title
                    and include_titles[normalize(title)] == 1)
        archived = [r for r in inactive if r.get("itemKey") == iid or normalize(r["title"]) == normalize(title)]
        if archived:
            if (len(archived) != 1 or archived[0].get("itemKey") != iid or archived[0]["title"] != title
                    or not includes or archived[0].get("reason") not in {"stable_listing_absence", "verified_listing_absence"}):
                return None
            restored.append({"title": title, "item_key": iid})
            names.insert(min(archived[0].get("index", len(names)), len(names)), title)
        else:
            # An exclusive automatic category owns independently identified physical
            # units even when their names and prices describe different pitch types.
            if rule.get("mode") == "include" and not includes:
                return None
            added.append({"title": title, "item_key": iid})
            names.append(title)
    if not names or names == entry.rooms or (restored and (added or renamed)):
        return None
    return names, {"added": added, "restored": restored, "renamed": renamed}


def category_scope(manager, members, source, archived_units):
    rules = manager.rules(members[0].company_id)
    products = {iid: card for iid, card in source["products"].items() if rules.get(iid, {}).get("mode") != "exclude"}
    complete = source["inventory_complete"]
    sections, claimed = match_company(manager, members, products, require_bound=not complete)
    # A retired sibling category can still own products on the merchant page.
    products = {iid: card for iid, card in products.items()
                if iid in claimed or (iid not in archived_units and normalize(card["title"]) not in archived_units)}
    extras = [iid for iid in products if iid not in claimed]
    patch = None
    if complete and len(members) == 1 and not manager.manual_rooms(members[0]):
        entry = members[0]
        key = entry_key(entry)
        inactive = manager.store.meta.get("auto_inactive_rooms", {}).get(key, [])
        patch = catalog_patch(entry, sections[key], extras, products, rules, inactive, manager.catalog_bindings(entry))
    return products, sections, extras, patch


def inspect_category(manager, entry, source, products, matches, extras, patch, checked_at):
    key = entry_key(entry)
    rules = manager.rules(entry.company_id)
    complete = source["inventory_complete"]
    manual = manager.manual_rooms(entry)
    renamed = any(room != products[iid]["title"] for room, iid in matches.items())
    changed = {"added": [], "restored": [], "renamed": []}
    rejected_patch = ""
    if patch:
        names, changed = patch
        rename = {r["before"]: r["after"] for r in changed["renamed"]}
        prices = manager.store.meta.get("unit_prices", {}).get(key, {})
        direct = {rename.get(room, room): amount for room, amount in prices.items()}
        restored_ids = {r["item_key"] for r in changed["restored"]}
        inactive = manager.store.meta.get("auto_inactive_rooms", {}).get(key, [])
        remaining = [r for r in inactive if r.get("itemKey") not in restored_ids]
        try:
            manager.store.apply({"revision": manager.store.entries()[1], "edits": [
                {"key": key, "rooms_only": True, "rooms": names, "unit_prices": direct}]},
                _collection_locked=True, _inventory={key: remaining} if restored_ids else {}, _history_on_change_only=True)
        except ValueError as exc:
            rejected_patch = str(exc)
            changed = {"added": [], "restored": [], "renamed": []}
        else:
            entry = next(e for e in manager.store.entries()[0] if entry_key(e) == key)
            matches = {p["title"]: iid for iid, p in products.items()}
            manager.data["room_bindings"][key] = {normalize(name): iid for name, iid in matches.items()}
            extras, renamed = [], False
    missing = len(entry.rooms) - len(matches)
    names_by_id = {iid: room for room, iid in matches.items()}
    rooms = [{**p, "room_name": names_by_id.get(iid, "")} for iid, p in products.items() if iid in names_by_id or iid in extras]
    meta = manager.store.meta.setdefault("catalog_prices", {})
    previous = meta.get(key, {})
    current, saved, priced = {}, 0, 0
    # A missing unit cannot withdraw its last confirmed rate. A different
    # product under the same name must never inherit that rate.
    registered = manager.catalog_bindings(entry)
    titles = {normalize(p["title"]): iid for iid, p in source["products"].items()}
    for room in entry.rooms:
        name = normalize(room)
        iid = registered.get(name)
        prior = previous.get(iid, {})
        if (iid and iid not in source["products"] and titles.get(name, iid) == iid
                and rules.get(iid, {}).get("mode") != "exclude" and prior.get("basis") == "catalog_high"
                and catalog_merchant(prior.get("source_url")) == source["merchant_path"]):
            current[iid] = prior
    ledger = manager.data.setdefault("catalog_unit_bindings", {})
    registered_names = {normalize(room) for room in entry.rooms}
    ledger[key] = {name: proof for name, proof in ledger.get(key, {}).items() if name in registered_names}
    identities = manager.data["room_bindings"].setdefault(key, {})
    merchant_url = "https://m.booking.naver.com" + source["merchant_path"]
    for name, iid in matches.items():
        identities[normalize(name)] = iid
        ledger[key][normalize(name)] = {"item_key": iid, "checked_at": checked_at}
        p = products[iid]
        prior = previous.get(iid, {})
        if p["max_price"] is None:
            if prior.get("basis") == "catalog_high" and catalog_merchant(prior.get("source_url")) == source["merchant_path"]:
                current[iid] = prior
            continue
        priced += 1
        record = {"title": p["title"], "amount": p["max_price"], "min_amount": p["min_price"], "max_amount": p["max_price"],
                  "basis": "catalog_high", "checked_at": checked_at, "merchant_path": source["merchant_path"],
                  "source_url": merchant_url, "price_evidence": p["price_evidence"]}
        if source["source_url"] != merchant_url:
            record["listing_url"] = source["source_url"]
        if any(prior.get(field) != record[field] for field in ("amount","min_amount","max_amount","basis","merchant_path")):
            saved += 1
        current[iid] = record
    meta[key] = current
    inventory_ok = complete and not missing and not extras and (manual or not renamed) and bool(entry.rooms)
    reasons = [rejected_patch] if rejected_patch else []
    if not complete:
        reasons.append(source["reason"] or f"실물 객실 수 미확인 상품 {source['unresolved_count']}개")
    if missing:
        reasons.append(f"등록 객실 {missing}개 상품 ID 또는 분류 대조 필요")
    if extras:
        reasons.append(f"원본 상품 {len(extras)}개 객실 등록·분류 확인 필요")
    if renamed and not manual:
        reasons.append("기존 상품 이름 변경 확인 필요")
    if priced < len(matches):
        reasons.append(f"이번 원본 표시 단가 미확인 {len(matches) - priced}개")
    if not entry.rooms and not reasons:
        reasons.append("등록 객실 없음")
    return {"verified": True, "inventory_verified": inventory_ok, "needs_review": not inventory_ok or bool(reasons),
            "reason": " · ".join(reasons) or "객실 목록 및 1실 기준단가 확인",
            "checked_at": checked_at, "source_url": source["source_url"], "showcase_urls": source["showcase_urls"],
            "source_count": source["source_count"], "source_inventory_complete": complete,
            "unresolved_count": source["unresolved_count"], "registered_count": len(entry.rooms), "matched_count": len(matches),
            "priced_count": priced, "rooms": rooms}, changed, saved


def collect_catalog(manager, selected, payload):
    entries = manager.store.entries()[0]
    by_company, targets = defaultdict(list), defaultdict(list)
    archived_units = defaultdict(set)
    bound = defaultdict(dict)
    for entry in entries:
        if entry_key(entry) in manager.store.meta["archived"]:
            protected = archived_units[entry.company_id]
            protected.update(normalize(room) for room in entry.rooms)
            protected.update(manager.catalog_bindings(entry).values())
            continue
        by_company[entry.company_id].append(entry)
        for name, iid in manager.catalog_bindings(entry).items():
            if iid:
                bound[entry.company_id].setdefault(iid, []).append(name)
    if payload.get("all") is not True:
        positions = {key: i for i, key in enumerate(payload["keys"])}
        selected = sorted(selected, key=lambda entry: positions[entry_key(entry)])
    for entry in selected:
        targets[entry.company_id].append(entry)
    receipts = manager.data.setdefault("catalog_reviews", {})
    companies = list(targets)
    if payload.get("all") is True:
        companies.sort(key=lambda company: min((receipts.get(entry_key(e)) or {}).get("checked_at") or ""
                                               for e in targets[company]))
    rows = {}
    follow_up = payload.get("ai_review") is True
    deadline = monotonic() + CATALOG_JOB_SECONDS
    deferred = "interrupted"
    try:
        with core.BrowserCollector(None, [], False, 25, manager.log) as collector:
            collector.base_catalog_deadline = deadline
            collector.configure_stays(manager.data["catalogs"], {c: manager.rules(c) for c in by_company}, bound)
            for company in companies:
                selected_entries = targets[company]
                if manager.stop.is_set():
                    break
                if monotonic() >= deadline:
                    deferred = "time_budget"
                    break
                checked_at = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
                source, error = None, ""
                try:
                    source = read_catalog(collector, company)
                    products, sections, extras, patch = category_scope(manager, by_company[company], source, archived_units[company])
                    confirm = follow_up or (payload.get("all") is True and payload.get("ai_monitor") is True and patch is not None)
                    if confirm and not manager.stop.is_set():
                        if monotonic() >= deadline:
                            deferred = "time_budget"
                            break
                        if source != read_catalog(collector, company):
                            error = "두 차례 조회한 기준 객실 목록 또는 단가가 달라 재확인 필요"
                except Exception as exc:
                    if monotonic() >= deadline:
                        deferred = "time_budget"
                        break
                    error = str(exc) or "예약 원본 조회 실패"
                for entry in selected_entries:
                    if manager.stop.is_set():
                        break
                    key = entry_key(entry)
                    changed, saved = {"added": [], "restored": [], "renamed": []}, 0
                    if error:
                        receipt = {"verified": False, "inventory_verified": False, "needs_review": True, "reason": error,
                                   "checked_at": checked_at, "source_url": f"https://m.place.naver.com/accommodation/{company}/booking",
                                   "source_count": None, "source_inventory_complete": False,
                                   "unresolved_count": None, "registered_count": len(entry.rooms),
                                   "matched_count": 0, "priced_count": 0, "rooms": []}
                    else:
                        with manager.lock:
                            receipt, changed, saved = inspect_category(manager, entry, source, products, sections[key], extras,
                                                                      patch if confirm else None, checked_at)
                    fixed = any(changed.values()) or bool(saved)
                    outcome = ("fixed_needs_review" if fixed else "needs_review") if receipt["needs_review"] else ("fixed_verified" if fixed else "verified")
                    with manager.lock:
                        receipts[key] = receipt
                        rows[key] = {"key": key, "company_id": company, "section": entry.sheet_title, "outcome": outcome,
                                     **{k: receipt[k] for k in ("reason", "source_count", "source_inventory_complete", "unresolved_count",
                                                                "registered_count", "matched_count", "priced_count")},
                                     **changed, "prices_saved": saved}
                        manager.job["completed"] += 1
                        manager.job["issues" if receipt["needs_review"] else "normal"] += 1
                        manager.store.save_meta()
                        manager.persist()
                    manager.log(f"{entry.sheet_title} · {receipt['reason']} · 객실 매칭 {receipt['matched_count']}/{receipt['registered_count']}")
                if error and any(word in error for word in ("접근 제한", "접근을 제한", "접근이 제한", "HTTP 429", "HTTP 403")):
                    deferred = "access_limited"
                    break
    finally:
        if manager.stop.is_set():
            deferred = "stopped"
        unprocessed = len(selected) - len(rows)
        for entry in selected:
            key = entry_key(entry)
            if key not in rows:
                rows[key] = {"key": key, "company_id": entry.company_id, "section": entry.sheet_title,
                             "outcome": "unprocessed", "reason": DEFERRED[deferred], "defer_reason": deferred, "prices_saved": 0}
        report = {"total": len(selected), "processed": len(selected) - unprocessed, "normal": manager.job["normal"],
                  "needs_review": manager.job["issues"], "unprocessed": unprocessed,
                  "changed_entries": sum(row["outcome"].startswith("fixed_") for row in rows.values()),
                  "verified_after_fix": sum(row["outcome"] == "fixed_verified" for row in rows.values()),
                  "prices_saved": sum(row["prices_saved"] for row in rows.values()), "rows": list(rows.values())}
        if unprocessed:
            report["defer_reason"] = deferred
            report["defer_message"] = DEFERRED[deferred]
        if follow_up:
            report["source_job_id"] = payload["source_job_id"]
            manager.job["ai_review"] = report
        manager.job["catalog_review"] = report
