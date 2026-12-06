"""Booking metrics for the individually verified physical units on a selected day."""
import re
from collections import Counter
from datetime import date

from booking_catalog_source import NUMBERED_ALIAS, RATE_PLAN_TITLE, TYPE, UNIT
from booking_pricing import apply_catalog_rates, nightly_price_check
from booking_schedule import is_whole_zone
from room_classifier import grouped_room_inventory, item_key, normalize, partition
from room_stays import (BOOKING_ITEM, BOOKING_CLOSED_LABELS, CONFIRMED_SALE_LABELS, DETAIL_NON_OPERATING,
                        DETAIL_UNAVAILABLE, NUMBERED_UNIT, WEATHER_CLOSURE, confirmed_sale, dated_item_url, stay_length)


# Campground cards also use e.g. "*D구역/호수뷰 101*데크", with the pitch number
# between the named zone and its amenities. A capacity (2인) is not a pitch number.
ZONE_NUMBER = re.compile(r"[A-Z가-힣]+\s*(?:구역|존)\s*/[^*/\n]*?(?<!\d)\d{1,3}\s*\*", re.I)
ASSIGNED_UNIT = re.compile(r"(?:^|[\s(\[])[A-Z]\s*[-_]?\d{1,3}\s*(?:카라반|글램핑|사이트|객실|캐빈|캠핑하우스)|"
                           r"(?:^|[\s(\[])\d{1,3}봉\s*(?=$|[\[(])|"
                           r"^(?:[A-Z]|[가-힣]{1,8})동(?=\s*(?:$|[\[(]))", re.I)
PRIVATE_HOUSE = re.compile(r"(?m)^\s*독채\s*[,，]\s*기준\s*\d+\s*인")
PITCH_SIZE = re.compile(r"\d+(?:\.\d+)?\s*m\s*[x×]\s*\d+(?:\.\d+)?\s*m", re.I)
# Cards that sell a choice of pitches/units cannot identify which one is booked.
POOLED = re.compile(r"선착순\s*배정|무작위\s*배정|지정\s*(?:불가|불가능)|사이트\s*(?:지정\s*)?불가|"
                    r"(?:현장|랜덤|임의)\s*(?:지정|추첨)|(?:복수|다수)\s*(?:객실|사이트)|"
                    r"(?:사이트|객실|데크|호실)\s*(?:번호\s*)?미지정")
MULTIPLE_NUMBERS = re.compile(r"(?<!\d)(?:[A-Z]\s*[-_]?\s*)?\d{1,3}\s*[,，~～〜–—]\s*"
                              r"(?:[A-Z]\s*[-_]?\s*)?\d{1,3}(?![\d,])", re.I)


def individual_unit(card, registered):
    title = card["title"]
    text = str(card.get("text") or "")
    if (card.get("schemaVersion") != 3 or card.get("unitEvidence") is not True or card.get("overnightEvidence") is not True
            or card.get("ratePlanEvidence") or card.get("stayEvidence") or card.get("inventoryUnitCount")
            or card.get("occupancyScope") == "room_type" or is_whole_zone(title) or grouped_room_inventory(title)
            or MULTIPLE_NUMBERS.search(title) or TYPE.search(text) or POOLED.search(text)
            or RATE_PLAN_TITLE.search(title) or stay_length(card) != 1):
        return False
    if normalize(title) not in {normalize(line) for line in text.splitlines()}:
        return False
    if (card.get("singleUnit") is True or NUMBERED_UNIT.search(title) or UNIT.search(title)
            or NUMBERED_ALIAS.search(title) or ZONE_NUMBER.search(title) or ASSIGNED_UNIT.search(title)):
        return True
    # A registered named pitch can have a unique product and physical footprint
    # without a numbered name. Don't infer unseen inventory from generic room types.
    return bool(registered and (PRIVATE_HOUSE.search(text) or "캠핑사이트" in normalize(text) and PITCH_SIZE.search(text)))


def _state(card, check, day):
    state = card.get("availabilityState")
    if (card.get("bookingDisabled") is True or card.get("detailAvailability") in {"restricted", "conflict"}
            or check.get("detail_availability") in {"restricted", "conflict"}
            or (check and check.get("availability_state") != state)):
        return None
    labels = {normalize(label) for label in card.get("statusLabels") or []}
    if card.get("detailCheck") == "verified":
        labels.update(normalize(label) for label in card.get("detailStatusLabels") or [])
    if (labels & (DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE)
            or any(WEATHER_CLOSURE.fullmatch(label) for label in labels)
            or any(WEATHER_CLOSURE.fullmatch(normalize(line)) for line in str(card.get("text") or "").splitlines())):
        return None
    if state == "available" and card.get("availabilityEvidence") is True:
        if not (labels & (CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS) or card.get("saleConfirmed") or check.get("sale_confirmed")):
            return state
    if (state == "closed" and labels & (BOOKING_CLOSED_LABELS | CONFIRMED_SALE_LABELS)
            and not (card.get("availabilityEvidence") or "예약가능" in labels) and confirmed_sale(card, day)):
        return state
    return None


def _amount(value):
    return value if type(value) is int and 0 < value <= 100_000_000 else None


def _unit_row(card, check, day, catalog_prices):
    identity = item_key(card)
    if not dated_item_url(card.get("itemUrl"), identity, day) or not individual_unit(card, bool(check)):
        return None
    state = _state(card, check, day)
    if not state:
        return None
    price_check = nightly_price_check(card, confirmed_room=True)
    observed = _amount(price_check["amount"])
    origin = ("detail" if observed == card.get("detailPriceAmount") else "listing") if observed else None
    manual = _amount(check.get("price_amount")) if check.get("price_source") == "manual" else None
    price = {"matched": True, "identity_item_key": identity, "source_url": card["itemUrl"],
             "price_amount": manual or observed, "price_source": "manual" if manual else "selected_date" if observed else None}
    records = catalog_prices or {}
    if identity not in records and isinstance(check.get("catalog_price"), dict):
        records = {identity: check["catalog_price"]}
    apply_catalog_rates([price], records, day)
    return {"room": check.get("room") or card["title"], "item_key": identity, "source_url": card["itemUrl"],
            "registered": bool(check), "availability_state": state, "sale_confirmed": state == "closed",
            "price_amount": price["price_amount"], "price_source": price["price_source"],
            "observed_price_amount": observed, "observed_price_origin": origin, "observed_price_issue": price_check["issue"]}


def selected_day_sales(rooms, snapshot, checks, day, *, rules=None, allow_new=True, excluded_ids=(),
                       excluded_names=(), excluded_new_ids=(), excluded_new_names=(), catalog_prices=None, company_id=None):
    """Return dated unit receipts. Unresolved rooms and unassigned split-category products are omitted.

    For archived replay, pass only the company snapshot saved with this observation,
    and require its saved check-in date and timestamp to agree with the observation.
    The collector passes its newly fetched snapshot with the verified check-in date.
    """
    if not isinstance(day, date) or day == date.max or not snapshot or snapshot.get("checkin_date") != day.isoformat():
        return None
    raw = snapshot.get("roomCards") or []
    if snapshot.get("listingStable") is not True or snapshot.get("occupancy_evidence") != "verified":
        if snapshot.get("occupancy_evidence") != "unknown" or snapshot.get("availabilityNotice"):
            return None
        # Both paths have independently verified the company, registered name and
        # product ID, selected-stay control and an explicit item-level sale state.
        states = snapshot.get("partialListingStates") or {}
        if raw and states:
            raw = [{**card, "availabilityState": states[item_key(card)]} if item_key(card) in states else card for card in raw]
            bound = {card.get("itemUrl"): card for card in raw if item_key(card) in states}
            checks = [{**check, "matched": True, "identity_item_key": item_key(card),
                       "availability_state": states[item_key(card)]}
                      for check in checks if (card := bound.get(check.get("source_url")))
                      and normalize(check.get("room")) == normalize(card["title"])]
        elif not raw and snapshot.get("datedDetailSaleCards"):
            raw = [card for card in snapshot["datedDetailSaleCards"] if card.get("detailOnlySource") is True
                   and card.get("detailCheck") == "verified" and card.get("detailOvernightUnit") is True]
            details = {item_key(card): card for card in raw}
            checks = [{**check, "matched": True, "availability_state": details[key]["availabilityState"]}
                      for check in checks if check.get("detail_only_source") is True
                      and (key := check.get("identity_item_key")) in details
                      and check.get("source_url") == details[key].get("itemUrl")
                      and normalize(check.get("room")) == normalize(details[key]["title"])]
        else:
            return None
        allow_new = False
    key_counts = Counter(item_key(card) for card in raw)
    titles = Counter(normalize(card.get("title")) for card in raw)
    room_names = Counter(normalize(name) for name in rooms)
    check_ids = Counter(check.get("identity_item_key") for check in checks)
    check_names = Counter(normalize(check.get("room")) for check in checks)
    excluded_ids = set(excluded_ids)
    excluded_names = {normalize(name) for name in excluded_names}
    candidates = {item_key(card): card for card in partition({"roomCards": raw}, rules)["room"]
                  if key_counts[item_key(card)] == 1 and titles[normalize(card["title"])] == 1
                  and item_key(card) not in excluded_ids and normalize(card["title"]) not in excluded_names}
    rows, merchants = [], set()
    for check in checks:
        name, key = normalize(check.get("room")), check.get("identity_item_key")
        card = candidates.get(key)
        if (not card or check.get("matched") is not True or room_names[name] != 1 or check_names[name] != 1
                or name in excluded_names or check_ids[key] != 1 or grouped_room_inventory(check.get("room"))
                or is_whole_zone(check.get("room") or "") or not dated_item_url(check.get("source_url"), key, day)
                or not dated_item_url(card.get("itemUrl"), key, day)):
            continue
        merchants.add(BOOKING_ITEM.fullmatch(key).group(1))
        row = _unit_row(card, check, day, catalog_prices)
        if row:
            rows.append(row)
    source = snapshot.get("selectedSaleSource") or {}
    if (allow_new and company_id and source.get("company_id") == company_id and source.get("date") == day.isoformat()
            and isinstance(source.get("merchant_path"), str)):
        merchants.add(source["merchant_path"])
    if len(merchants) != 1:
        return None
    if allow_new:
        excluded_new_ids = set(excluded_new_ids)
        excluded_new_names = {normalize(name) for name in excluded_new_names}
        for key, card in candidates.items():
            merchant = BOOKING_ITEM.fullmatch(key)
            if (not merchant or merchant[1] not in merchants or key in check_ids or key in excluded_new_ids
                    or normalize(card["title"]) in room_names or normalize(card["title"]) in excluded_new_names):
                continue
            row = _unit_row(card, {}, day, catalog_prices)
            if row:
                rows.append(row)
    return summarize_selected_rooms(rows, day.isoformat(), len(rooms))


def summarize_selected_rooms(rows, day, registered):
    if not rows:
        return None
    booked = [row for row in rows if row["sale_confirmed"]]
    prices = [row["price_amount"] for row in booked if row["price_amount"] is not None]
    return {"date": day, "registered": registered, "total": len(rows), "reserved": len(booked),
            "available": len(rows) - len(booked), "added": sum(not row["registered"] for row in rows),
            "priced_reserved": len(prices), "revenue": sum(prices) if len(prices) == len(booked) else None, "rooms": rows}
