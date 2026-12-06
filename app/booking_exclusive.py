"""Keep a whole-zone booking and its component inventory in separate units."""
from collections import Counter
from datetime import date
import re

from booking_pricing import ledger_rate
from booking_schedule import SCOPES, dated_zone_offers
from booking_selected_sales import _roster_restriction, _state, summarize_selected_rooms, valid_roster_source
from room_classifier import item_key, normalize
from room_stays import dated_item_url, stay_length


def _scope_conflict(rule, card):
    """Hold an older scope if the current seller explicitly changes its composition."""
    detail = normalize(str(card.get("text") or "") + " " + str(card.get("detailText") or ""))
    if re.search(r"(?:대관|상품|판매|운영)(?:운영)?(?:중단|폐지|종료)|(?:대관|구성)(?:이|을)?(?:변경|개편)|대관불가", detail):
        return True
    if rule["schedule"] == "평일 한정" and re.search(r"주말(?:만|전용|한정)|평일(?:휴장|운영안함)", detail):
        return True
    for label, count in rule["members"]:
        if label.isalpha():
            quantity = re.findall(re.escape(normalize(label)) + r"([0-9]+)(?:실|개|동)", detail)
            if any(value != str(count) for value in quantity):
                return True
    pitch_labels = {normalize(label) for label, _ in rule["members"] if re.fullmatch(r"[A-Za-z]+[0-9]+", label)}
    prefixes = {re.match(r"[a-z]+", name)[0] for name in pitch_labels}
    mentioned = set()
    for prefix in prefixes:
        mentioned.update(prefix + number for number in re.findall(re.escape(prefix) + r"-?(\d+)(?!\d)", detail))
    if mentioned and mentioned != pitch_labels:
        return True
    return bool(re.search(r"(?:[2-9]\d*|두|여러)팀(?:이|이상)?(?:공동|공유|함께|동시)", detail))


def _scope_rows(rooms, checks, rule, group_name, key, day):
    merchant = key.rsplit("/items/", 1)[0] + "/items/"
    member_labels = {normalize(label) for label in rule["member_labels"]}
    checks = {check.get("room"): check for check in checks}
    included, ambiguous = [], []
    for name in rooms:
        if name == group_name:
            continue
        check = checks.get(name) or {}
        identity = str(check.get("identity_item_key") or "")
        separate_name = rule["separate"].get(identity.rsplit("/", 1)[-1])
        if identity.startswith(merchant) and normalize(name) == normalize(separate_name):
            continue
        if normalize(name) in member_labels and identity.startswith(merchant) and dated_item_url(check.get("source_url"), identity, day):
            included.append(name)
        else:
            ambiguous.append(name)
    return included, ambiguous


def _offer_state(card, check, day, schedule):
    state = _state(card, check, day)
    labels = list(card.get("statusLabels") or [])
    if card.get("detailCheck") == "verified":
        labels.extend(card.get("detailStatusLabels") or [])
    if state == "closed":
        return "closed", "observed", "선택일 통대관 예약 완료 · 한 팀"
    if state == "available":
        return state, "observed", "선택일 통대관 판매 가능 표시"
    if _roster_restriction(card, check) or labels:
        return "unknown", "unverified", "선택일 통대관의 예약 완료·판매 가능 여부 미확인"
    return "listed", "no_closure", f"선택일 통대관 노출·마감 표시 없음 · {schedule} 상품의 판매 가능 여부 미확인"


def _sales_with_offer(fact, offer, rooms, day, source):
    if offer["state"] not in {"closed", "available"}:
        return fact
    # An available alternative cannot add capacity while it overlaps existing
    # products. For a sold buyout keep one sale; hold unidentifiable components
    # out of known results until their exact membership can be checked.
    related = set(offer["registered_members"]) | set(offer["pending_overlap_rooms"])
    if offer["state"] == "available" and related:
        return fact
    old_rows = (fact or {}).get("rooms") or []
    base = (fact or {}).get("registered", len(rooms) - 1)
    if not isinstance(base, int) or base < 0 or any(row.get("item_key") == offer["item_key"] for row in old_rows):
        return fact
    included = set(offer["registered_members"]) if offer["sale_confirmed"] else set()
    kept = [r for r in old_rows if r["room"] not in related]
    kept.append({"room": offer["room"], "item_key": offer["item_key"], "source_url": offer["source_url"],
                 "registered": True, "sale_unit": "exclusive_group", "status_basis": "observed",
                 "availability_state": offer["state"], "sale_confirmed": offer["sale_confirmed"],
                 "price_amount": offer["rate_amount"], "price_source": offer["rate_source"]})
    missing = set((fact or {}).get("unknown_rooms") or [])
    # Remove all confirmed and potentially overlapping units from the sale-unit
    # denominator. Physical capacity of an overlapping roster is not established.
    roster_names = {row["room"] for row in old_rows} | missing
    if not fact or base == len(rooms) - 1:
        roster_names.update(set(rooms) - {offer["room"]})
    held = related & roster_names
    computed = summarize_selected_rooms(kept, day.isoformat(), base + 1 - len(held), source)
    if not computed:
        return fact
    offer["counted"] = True
    offer["included_rooms"] = sorted(included)
    if offer["pending_overlap_rooms"]:
        computed.update(physical_scope_unknown=True, scope_hold_rooms=offer["pending_overlap_rooms"], revenue=None)
    if computed["unknown"] == len(missing - held) and missing - held:
        computed["unknown_rooms"] = sorted(missing - held)
    return computed


def exclusive_review(offers):
    """The first outstanding group issue that affects the current booking or its amount."""
    offers = [o for o in offers if isinstance(o, dict)]
    missing_rates = [o for o in offers if o.get("sale_confirmed") is True and o.get("rate_amount") is None]
    if missing_rates:
        return "pricing", len(missing_rates), "예약된 통대관 원장 단가 미확인"
    held = {name for o in offers if o.get("sale_confirmed") is True for name in o.get("pending_overlap_rooms") or []
            if isinstance(name, str)}
    if held:
        return "inventory", len(held), "통대관 예약 완료 · 개별 상품의 대관 포함 여부 미확인: " + ", ".join(sorted(held))
    unknown = [o for o in offers if o.get("state") == "unknown"]
    if unknown:
        return "availability", len(unknown), "통대관 구성 확인 · 선택일 판매 상태 미확인"
    return None


def project_exclusive_offers(rooms, observation, source_record, *, company_id, rules=None, bindings=None,
                             excluded_ids=(), excluded_names=()):
    """Apply documented scope only to its own unique, dated and bound product.

    Works for both a new collection and re-projecting that collection's archived
    snapshot. A generic weekday rule alone never proves a selected day's sale.
    """
    if (observation.get("exclusive_offers") or not observation.get("group_offer_reviews")
            or not isinstance(source_record, dict) or not observation.get("checked_at")
            or source_record.get("checked_at") != observation["checked_at"]
            or observation.get("db_count") != len(rooms) or observation.get("superseded") or observation.get("legacy")):
        return None
    snapshot = source_record.get("snapshot") or {}
    try:
        day = date.fromisoformat(observation["date"])
    except (KeyError, TypeError, ValueError):
        return None
    source = snapshot.get("registeredRosterSource") or snapshot.get("selectedSaleSource")
    if (not valid_roster_source(source, day, company_id) or snapshot.get("availabilityNotice")
            or snapshot.get("checkin_date") != day.isoformat()
            or snapshot.get("url") and snapshot["url"] != source["url"]):
        return None
    cards = snapshot.get("roomCards") or []
    if not all(isinstance(c, dict) for c in cards):
        return None
    ids = Counter(item_key(c) for c in cards)
    names = Counter(normalize(c.get("title")) for c in cards)
    day_checks = observation.get("room_checks") or []
    group_checks = observation.get("group_offer_checks") or []
    room_counts = Counter(normalize(name) for name in rooms)
    checked_names = Counter(c.get("room") for c in group_checks)
    fact = observation.get("selected_day_sales")
    offers = []
    for check in group_checks:
        key, room = check.get("identity_item_key"), check.get("room")
        rule = SCOPES.get(key)
        if (not rule or rule["owner"] != company_id or room not in observation["group_offer_reviews"]
                or room not in rooms or room in excluded_names or key in excluded_ids
                or normalize(room) != normalize(rule["name"]) or room_counts[normalize(room)] != 1
                or checked_names[room] != 1 or ids[key] != 1 or names[normalize(room)] != 1
                or (bindings or {}).get(normalize(room), key) != key
                or (rules or {}).get(key, {}).get("mode") in {"exclude", "outside_manual_list"}
                or key.rsplit("/items/", 1)[0] != "product:" + source["merchant_path"]
                or not dated_item_url(check.get("source_url"), key, day)):
            continue
        card = next(c for c in cards if item_key(c) == key)
        if (card.get("itemUrl") != check["source_url"] or card.get("stayEvidence") or card.get("ratePlanEvidence")
                or stay_length(card) != 1 or normalize(card.get("title")) != normalize(room)
                or day.isoformat() < rule["verified_on"] or _scope_conflict(rule, card)
                or room not in dated_zone_offers(snapshot, day, [room], [card])[2]):
            continue
        members, pending = _scope_rows(rooms, day_checks, rule, room, key, day)
        state, basis, reason = _offer_state(card, check, day, rule["schedule"])
        price = ledger_rate(check)
        offer = {"room": room, "item_key": key, "source_url": card["itemUrl"], "scope_source_url": rule["source"],
                 "scope_verified_on": rule["verified_on"], "scope_schedule": rule["schedule"],
                 "date": day.isoformat(), "checked_at": observation["checked_at"], "listing_source": source,
                 "scope_members": [{"label": label, "count": count} for label, count in rule["members"]],
                 "registered_members": members, "pending_overlap_rooms": pending, "included_rooms": [],
                 "state": state, "status_basis": basis, "reason": reason, "sale_confirmed": state == "closed",
                 "counted": False, "rate_amount": price, "rate_source": check.get("price_source") if price else None}
        fact = _sales_with_offer(fact, offer, rooms, day, source)
        offers.append(offer)
    if not offers:
        return None
    unresolved = {k: v for k, v in observation["group_offer_reviews"].items() if k not in {o["room"] for o in offers}}
    return {"exclusive_offers": offers, "group_offer_reviews": unresolved, "selected_day_sales": fact}
