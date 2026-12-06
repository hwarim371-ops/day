"""Save room identities and reference rates from the official merchant catalogue."""
from time import monotonic
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from booking_catalog_source import catalog_merchant

import naver_room_booking_upgraded as core
from booking_store import entry_key
from booking_matches import observed_at
from booking_pricing import KST, catalog_ledger_amount
from booking_selected_sales import valid_roster_source
from room_classifier import normalize


CATALOG_JOB_SECONDS = 18 * 60 + 30
DEFERRED = {"time_budget": "기준정보 수집 시간 한도 도달 · 이번 작업 미처리",
            "access_limited": "예약 원본 접근 제한으로 후속 조회 중단",
            "stopped": "사용자가 수집을 중지해 미처리", "interrupted": "기준정보 수집 실행 중단"}


# These failures establish only how much of the merchant page was readable.
# An unrecognized error or a positive identity/quantity discrepancy stays actionable.
SOURCE_RETRY_REASONS = (
    "달력 또는 예약 날짜 입력에 실제 선택 날짜가 표시됨", "예약 사이트가 날짜가 지정된 주소로 이동함",
    "공식 예약 목록에서 상품 번호가 연결된 카드를 찾지 못함", "상품 번호가 연결된 객실 카드를 찾지 못함",
    "예약 상품 목록의 날짜·재고 필터 미확인", "기본 목록에 선택 날짜·예약 재고 또는 객실 필터가 적용됨",
    "예약 화면에 체크인·체크아웃 기간이 선택됨", "선택 날짜의 운영·예약 접수 안내가 표시됨",
    "전체 상품 이외의 분류 필터가 선택됨", "상품 카드에 예약 가능·마감·잔여 수량이 표시됨",
    "날짜를 바꾸자 업체 소개의 상품 목록이 달라짐", "표시된 공식 예약 상품 링크가 없음",
    "상품 목록의 로딩 또는 펼치기가 끝나지 않음", "스크롤 후 상품 목록의 끝을 확인하지 못함",
    "목록을 스크롤하는 중 이전 상품이 사라져 전체 상품 번호 대조 불가", "스크롤 조회 한도 내에 상품 목록의 끝이 안정되지 않음",
    "전체 객실 페이지 끝을 확인할 수 없음", "전체 객실 목록 또는 다음 페이지 확인 필요",
    "소개 상품 확인 시간 한도에 도달함", "다른 날짜의 소개 상품을 대조할 시간 한도에 도달함",
    "업체 소개의 독립된 상품 목록과 조회 주소를 확인하지 못함", "상품 카드가 전체 숙박 상품 목록인지 확인할 수 없음",
    "화면에 나온 상품이 업체의 전체 객실 목록인지 확인 필요", "네이버 접근 제한: 기본 목록 확인을 중단합니다.",
)


def _source_retry_only(receipt, rooms):
    reason = receipt.get("reason") or ""
    if receipt.get("verified") is False:
        return (reason in SOURCE_RETRY_REASONS and receipt.get("source_count") is None
                and receipt.get("unresolved_count") is None and receipt.get("matched_count") == 0
                and receipt.get("priced_count") == 0 and receipt.get("rooms") == [])
    if not (receipt.get("verified") is True and receipt.get("source_inventory_complete") is True
            and receipt.get("inventory_verified") is True and receipt.get("unresolved_count") == 0
            and receipt.get("matched_count") == len(rooms) and type(receipt.get("priced_count")) is int
            and 0 <= receipt["priced_count"] < len(rooms)
            and reason == f"이번 원본 표시 단가 미확인 {len(rooms) - receipt['priced_count']}개"):
        return False
    products = receipt.get("rooms") or []
    if (not isinstance(products, list) or len(products) != len(rooms)
            or not all(isinstance(row, dict) and isinstance(row.get("room_name"), str) for row in products)):
        return False
    merchant = catalog_merchant(receipt.get("source_url"))
    ids = [row.get("item_key") for row in products]
    return (all(isinstance(i, str) and (m := core.BOOKING_ITEM.fullmatch(i)) and m[1] == merchant for i in ids)
            and len(set(ids)) == len(rooms) and {row.get("room_name") for row in products} == set(rooms))


def _inventory_product_ids(entry, rooms):
    """A documented sale product resolves its ledger entry, never its physical unit count."""
    inventory = entry.get("room_inventory") or []
    if not inventory:
        return {}
    result = entry.get("result") or {}
    products = result.get("grouped_sale_products") or []
    listing = (result.get("selected_day_sales") or {}).get("listing_source")
    day = result.get("date")
    if (not isinstance(inventory, list) or not isinstance(products, list) or not products
            or not observed_at(result.get("checked_at")) or result.get("superseded") or result.get("legacy")
            or result.get("stale") and not entry.get("review_recollection_attempted")
            or not entry.get("company_id") or not valid_roster_source(listing, day, entry["company_id"])):
        return None
    checkin = date.fromisoformat(day)
    bound = {}
    for group in inventory:
        if not isinstance(group, dict) or not isinstance(group.get("units"), list):
            return None
        name, members = group.get("room"), group["units"]
        if (not isinstance(name, str) or name not in rooms or name in bound or len(members) < 2
                or not all(isinstance(m, str) and normalize(m) for m in members)):
            return None
        offers = [p for p in products if isinstance(p, dict) and p.get("room") == name]
        if len(offers) != 1:
            return None
        offer = offers[0]
        key = offer.get("item_key")
        item = core.BOOKING_ITEM.fullmatch(key) if isinstance(key, str) else None
        units = {normalize(member) for member in members}
        overlaps = [room for room in rooms if normalize(room) in units]
        if (not item or item[1] != listing["merchant_path"] or offer.get("date") != day
                or offer.get("checked_at") != result["checked_at"] or offer.get("listing_url") != listing["url"]
                or not core.dated_item_url(offer.get("source_url"), key, checkin)
                or offer.get("structure") != "one_sale_product" or type(offer.get("product_count")) is not int
                or offer["product_count"] != 1 or offer.get("counted") is not False or "physical_count" not in offer
                or offer["physical_count"] is not None or offer.get("overlaps_registered") != overlaps):
            return None
        bound[name] = key
    return bound


def _catalog_room_ids(entry, receipt, rooms, groups):
    # The same name can occur under a new SKU. Never inherit the old rate or
    # dismiss a conflict between the stored link, sale receipt and catalogue.
    proofs = (entry.get("catalog_match") or {}).get("rooms") or {}
    if not isinstance(proofs, dict):
        return None
    ids = {room: [groups[room]] if room in groups else [] for room in rooms}
    witnessed = dict(groups)
    for name, proof in proofs.items():
        if name in ids and isinstance(proof, dict) and observed_at(proof.get("source_checked_at")):
            ids[name].append(proof.get("item_key"))
            witnessed[name] = proof.get("item_key")
    if receipt.get("verified") is True:
        for row in receipt.get("rooms") or []:
            name = row.get("room_name")
            if name in ids:
                ids[name].append(row.get("item_key"))
                witnessed[name] = row.get("item_key")
    for check in (entry.get("result") or {}).get("room_checks") or []:
        if not isinstance(check, dict):
            return None
        name = check.get("room")
        if isinstance(name, str) and name in ids:
            price = check.get("catalog_price") or {}
            if not isinstance(price, dict):
                return None
            ids[name].extend(i for i in (check.get("identity_item_key"), price.get("item_key")) if i is not None)
    if not all(isinstance(i, str) and core.BOOKING_ITEM.fullmatch(i) for values in ids.values() for i in values):
        return None
    if any(len(set(values)) > 1 for values in ids.values()):
        return None
    claimed = [values[0] for values in ids.values() if values]
    if len(set(claimed)) != len(claimed) or len({i.rsplit("/items/", 1)[0] for i in claimed}) > 1:
        return None
    return witnessed


def catalog_user_action(entry, receipt):
    """A failed AI source retry requires input only when the operating roster is unsettled."""
    rooms = entry.get("rooms") or []
    if (entry.get("archived") or entry.get("held") or not rooms or receipt.get("registered_count") != len(rooms)
            or not all(isinstance(room, str) and normalize(room) for room in rooms)
            or len(set(map(normalize, rooms))) != len(rooms) or not _source_retry_only(receipt, rooms)):
        return True
    result, proposal = entry.get("result") or {}, entry.get("proposal") or {}
    pending = entry.get("changed") or entry.get("review_recollection_pending") or entry.get("pending_collection")
    attempted = entry.get("review_recollection_attempted") or entry.get("review_identity_attempted")
    if (result.get("superseded") or pending and not attempted
            or result.get("group_offer_reviews") or result.get("occupancy_scope") == "room_type"
            or "중복" in str(result.get("status", "")) or "중복" in str(result.get("source_status", ""))
            or any(proposal.get(field) for field in ("changed", "added", "removed", "review", "manual_new", "manual_new_review", "verified_change"))):
        return True
    groups = _inventory_product_ids(entry, rooms)
    if groups is None:
        return True
    identities = _catalog_room_ids(entry, receipt, rooms, groups)
    if identities is None:
        return True
    matched = entry.get("catalog_match") or {}
    all_observed = (matched.get("status") == "matched" and matched.get("expected") == matched.get("matched") == len(rooms)
                    or receipt.get("verified") is True and receipt.get("inventory_verified") is True)
    if entry.get("room_authority") != "manual" and not (all_observed and len(identities) == len(rooms)):
        return True
    common = entry.get("price_amount") if (entry.get("price_policy") or {}).get("mode") == "manual" else None
    direct, catalog = entry.get("unit_prices") or {}, entry.get("catalog_prices") or {}
    today = datetime.now(KST).date()
    for room in rooms:
        amount = direct.get(room, common)
        if type(amount) is int and 0 < amount <= 100000000:
            continue
        iid = identities.get(room)
        if catalog_ledger_amount(catalog.get(iid), iid, today) is None:
            return True
    return False


def project_catalog_review(entry):
    receipt = entry.get("catalog_review")
    if not isinstance(receipt, dict) or "needs_review" not in receipt:
        return receipt
    source_needs_review = receipt.get("source_needs_review", receipt["needs_review"]) is True
    action = source_needs_review and catalog_user_action(entry, receipt)
    return {**receipt, "source_needs_review": source_needs_review, "needs_review": action, "user_action_required": action}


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
