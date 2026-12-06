"""Selected-night evidence for a single sale product naming several physical sites."""
import re
from collections import Counter
from datetime import date

from booking_business import valid_inferred_item
from booking_catalog_source import RATE_PLAN_TITLE
from booking_pricing import ledger_rate
from booking_schedule import is_whole_zone
from booking_selected_sales import multiple_unit_numbers, valid_roster_source
from room_classifier import classify, grouped_room_inventory, normalize
from room_stays import (BOOKING_CLOSED_LABELS, CONFIRMED_SALE_LABELS, DETAIL_NON_OPERATING,
                        DETAIL_UNAVAILABLE, WEATHER_CLOSURE, stay_length)


LEADING_PAIR = re.compile(r"(\d{1,3})\s*[,，]\s*(\d{1,3})\s+([^,，\d]*(?:글램핑|캐빈|카라반|객실|사이트|방갈로))")


def _members(room):
    if not multiple_unit_numbers(room) or is_whole_zone(room) or RATE_PLAN_TITLE.search(room):
        return []
    hint = grouped_room_inventory(room)
    if hint:
        return hint["units"]
    pair = LEADING_PAIR.fullmatch(room.strip())
    if pair and 0 < int(pair[1]) < int(pair[2]):
        return [f"{n} {pair[3]}" for n in (pair[1], pair[2])]
    return []


def _product_state(card):
    raw = list(card.get("statusLabels") or ())
    if card.get("detailCheck") == "verified":
        raw.extend(card.get("detailStatusLabels") or ())
    labels = {normalize(x) for x in raw}
    sale = bool(labels & (BOOKING_CLOSED_LABELS | CONFIRMED_SALE_LABELS))
    open_now = "예약가능" in labels or card.get("availabilityEvidence") is True or card.get("detailAvailability") == "available"
    state = card.get("availabilityState")
    if (card.get("bookingDisabled") is True or card.get("detailAvailability") in {"restricted", "conflict"}
            or state in {"not_operating", "unavailable"} or labels & (DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE)
            or any(WEATHER_CLOSURE.fullmatch(normalize(text)) for text in [*raw, *str(card.get("text") or "").splitlines()])
            or sale and (open_now or state == "available") or state == "closed" and not sale):
        return "unknown"
    if sale:
        return "closed"
    if open_now and (card.get("saleConfirmed") or card.get("detailAvailability") == "sold"):
        return "unknown"
    if open_now:
        return "available"
    return "unknown" if card.get("saleConfirmed") or card.get("reserved") or card.get("detailAvailability") == "sold" else "no_closure"


def grouped_sale_products(rooms, result, capture, *, company_id, rules, bindings, excluded_ids=()):
    """Emit product-level evidence only. Physical inventory and revenue stay in the individual ledger."""
    candidates = [(room, members) for room in rooms if (members := _members(room))]
    if not candidates or not capture or not result.get("checked_at") or result["checked_at"] != capture.get("checked_at"):
        return []
    snap = capture.get("snapshot") or {}
    source = snap.get("registeredRosterSource") or snap.get("selectedSaleSource")
    if (not valid_roster_source(source, result.get("date"), company_id) or snap.get("strictRoomCards") is not True
            or snap.get("listingStable") is not True or snap.get("occupancy_evidence") != "verified"
            or snap.get("checkin_date") != result["date"] or snap.get("availabilityNotice") or snap.get("occupancy_issue")):
        return []
    day = date.fromisoformat(result["date"])
    cards = snap.get("roomCards") or []
    prefix = "product:" + source["merchant_path"] + "/items/"
    ids = Counter(card.get("itemKey") for card in cards)
    if any(isinstance(key, str) and key.startswith("product:") and not key.startswith(prefix) for key in ids):
        return []
    roster = Counter(normalize(name) for name in rooms)
    names = Counter(normalize(card.get("title")) for card in cards)
    by_name = {normalize(card.get("title")): card for card in cards}
    checks = result.get("room_checks") or []
    check_names = Counter(normalize(check.get("room")) for check in checks)
    by_room = {normalize(check.get("room")): check for check in checks}
    rows = []
    for room, members in candidates:
        name = normalize(room)
        if roster[name] != 1 or names[name] != 1 or check_names[name] != 1:
            continue
        card, check = by_name[name], by_room[name]
        key = card.get("itemKey") or ""
        if (not key.startswith(prefix) or ids[key] != 1 or key in excluded_ids or classify(card, rules)[0] == "excluded"
                or any(x and x != key for x in (bindings.get(name), check.get("identity_item_key")))
                or check.get("source_url") and not valid_inferred_item({"source_url": check["source_url"], "item_key": key}, source, day)
                or not valid_inferred_item({"source_url": card.get("itemUrl"), "item_key": key}, source, day)
                or card.get("schemaVersion") != 3
                or card.get("overnightEvidence") is not True or card.get("unitEvidence") is not True
                or card.get("ratePlanEvidence") or card.get("stayEvidence") or stay_length(card) != 1
                or name not in {normalize(line) for line in str(card.get("text") or "").splitlines()}):
            continue
        overlaps = {normalize(member) for member in members}
        rate = ledger_rate(check)
        rows.append({"room": room, "item_key": key, "source_url": card["itemUrl"], "listing_url": source["url"],
                     "date": result["date"], "checked_at": result["checked_at"], "availability_state": _product_state(card),
                     "price_amount": rate, "price_source": check["price_source"] if rate else None,
                     "overlaps_registered": [r for r in rooms if normalize(r) in overlaps],
                     "product_count": 1, "structure": "one_sale_product", "physical_count": None, "counted": False})
    return rows
