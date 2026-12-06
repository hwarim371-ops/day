"""Booking metrics for the individually verified physical units on a selected day."""
import re
from collections import Counter
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

from booking_catalog_source import RATE_PLAN_TITLE, TYPE, individually_named
from booking_pricing import apply_catalog_rates, ledger_rate
from booking_schedule import is_whole_zone
from room_classifier import classify, grouped_room_inventory, item_key, normalize, partition
from room_stays import (BOOKING_ITEM, BOOKING_CLOSED_LABELS, CONFIRMED_SALE_LABELS, DETAIL_NON_OPERATING,
                        DETAIL_UNAVAILABLE, WEATHER_CLOSURE, confirmed_sale, dated_item_url, stay_length, verified_dates)


PRIVATE_HOUSE = re.compile(r"(?m)^\s*독채\s*[,，]\s*기준\s*\d+\s*인")
PITCH_SIZE = re.compile(r"\d+(?:\.\d+)?\s*m\s*[x×]\s*\d+(?:\.\d+)?\s*m", re.I)
# Cards that sell a choice of pitches/units cannot identify which one is booked.
POOLED = re.compile(r"선착순\s*배정|무작위\s*배정|지정\s*(?:불가|불가능)|사이트\s*(?:지정\s*)?불가|"
                    r"(?:현장|랜덤|임의)\s*(?:지정|추첨)|(?:복수|다수)\s*(?:객실|사이트)|"
                    r"(?:사이트|객실|데크|호실)\s*(?:번호\s*)?미지정")
MULTIPLE_NUMBERS = re.compile(r"(?<!\d)(?:[A-Z]\s*[-_]?\s*)?\d{1,3}\s*[,，~～〜–—]\s*"
                              r"(?:[A-Z]\s*[-_]?\s*)?\d{1,3}(?![\d,])", re.I)

# Some venues prefix the identity of a single pitch with the numbered zone it lies in.
# The suffix must name exactly one member of that same zone.
ZONE_MEMBER = re.compile(r"\[[^\[\]\d]*?(?P<zone>[A-Z]{1,3})\s*[-_]?\s*(?P<first>\d{1,3})\s*[~～〜–—-]\s*"
                         r"(?:(?P=zone)\s*[-_]?)?\s*(?P<last>\d{1,3})\s*(?:존|구역)\s*\]\s*"
                         r"(?:사이트\s+)?(?P=zone)\s*[-_]?\s*(?P<unit>\d{1,3})(?:\s*(?:번|호))?", re.I)


def _numbered_zone_member(name):
    match = ZONE_MEMBER.fullmatch(name.strip())
    return bool(match and 0 < int(match["first"]) <= int(match["unit"]) <= int(match["last"])
                and int(match["first"]) < int(match["last"]))


def multiple_unit_numbers(name):
    return bool((grouped_room_inventory(name) or MULTIPLE_NUMBERS.search(name)
                 or re.search(r"\d\s*-\s*[A-Z][- _]?\d+\s*(?:존|구역)\s*\]", name, re.I))
                and not _numbered_zone_member(name))


def individual_unit(card, registered, *, roster=False):
    title = card["title"]
    text = str(card.get("text") or "")
    if (card.get("schemaVersion") != 3 or card.get("unitEvidence") is not True or card.get("overnightEvidence") is not True
            or card.get("ratePlanEvidence") or card.get("stayEvidence") or card.get("inventoryUnitCount")
            or card.get("occupancyScope") == "room_type" or is_whole_zone(title) or multiple_unit_numbers(title)
            or TYPE.search(text) or POOLED.search(text)
            or RATE_PLAN_TITLE.search(title) or stay_length(card) != 1):
        return False
    if normalize(title) not in {normalize(line) for line in text.splitlines()}:
        return False
    if roster and registered:
        # The owner's one-row-per-site register supplies unit identity, unless
        # the offer itself describes a pool, buyout or alternate stay tariff above.
        return True
    if card.get("singleUnit") is True or individually_named(title):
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


def _unit_row(card, check, day, catalog_prices, *, roster=False):
    identity = item_key(card)
    if not dated_item_url(card.get("itemUrl"), identity, day) or not individual_unit(card, bool(check), roster=roster):
        return None
    state = _state(card, check, day)
    if not state:
        return None
    manual = ledger_rate(check) if check.get("price_source") == "manual" else None
    price = {"matched": True, "identity_item_key": identity, "source_url": card["itemUrl"],
             "price_amount": manual, "price_source": "manual" if manual else None}
    records = catalog_prices
    if records is None:
        records = {identity: check.get("catalog_price")}
    apply_catalog_rates([price], records, day)
    return {"room": check.get("room") or card["title"], "item_key": identity, "source_url": card["itemUrl"],
            "registered": bool(check), "availability_state": state, "sale_confirmed": state == "closed",
            "price_amount": price["price_amount"], "price_source": price["price_source"]}


def valid_roster_source(source, day, company_id=None):
    """Check the saved listing belongs to this merchant and the requested one-night stay."""
    if not isinstance(source, dict):
        return False
    try:
        day = date.fromisoformat(day) if isinstance(day, str) else day
        if not isinstance(day, date) or day == date.max or source.get("date") != day.isoformat():
            return False
        url = urlsplit(source.get("url") or "")
    except (TypeError, ValueError):
        return False
    owner = source.get("company_id")
    merchant = source.get("merchant_path")
    if (not isinstance(owner, str) or not owner.isdecimal() or company_id is not None and owner != company_id
            or not isinstance(merchant, str) or not re.fullmatch(r"/booking/\d+/bizes/\d+", merchant)
            or url.scheme != "https" or url.fragment):
        return False
    q = parse_qs(url.query, keep_blank_values=True)
    checkout = day + timedelta(days=1)
    if url.netloc in {"m.booking.naver.com", "booking.naver.com"}:
        return (url.path.rstrip("/") == merchant + "/items" and q.get("guests") == ["2"]
                and not (q.keys() - {"startDate", "endDate", "guests", "area", "lang", "theme", "entry"})
                and q.get("startDate") == [day.isoformat()] and q.get("endDate") == [checkout.isoformat()])
    return (url.netloc in {"m.place.naver.com", "place.naver.com"}
            and re.fullmatch(r"/(?:accommodation|place|camping)/" + owner + r"/(?:room|booking)/?", url.path) is not None
            and q.get("guest", ["2"]) == ["2"] and q.get("level", ["top"]) == ["top"]
            and q.get("checkin") == [day.strftime("%Y%m%d")]
            and q.get("checkout") == [checkout.strftime("%Y%m%d")]
            and not (q.keys() - {"guest", "businessCategory", "checkin", "checkout", "entry", "lang", "theme", "from", "entryDate", "level"}))


def valid_roster_room(room, source, day):
    if (not isinstance(room, dict) or not valid_roster_source(source, day) or room.get("registered") is not True
            or not isinstance(room.get("room"), str) or not room["room"].strip()
            or room.get("status_basis") != "no_closure" or room.get("availability_state") != "available"
            or room.get("sale_confirmed") is not False):
        return False
    item = room.get("item_key")
    if item is None:
        return (urlsplit(source["url"]).hostname in {"booking.naver.com", "m.booking.naver.com"}
                and room.get("source_url") == source["url"])
    day = date.fromisoformat(day) if isinstance(day, str) else day
    return (dated_item_url(room.get("source_url"), item, day)
            and BOOKING_ITEM.fullmatch(item)[1] == source["merchant_path"])


def _list_source(snapshot, checks, day, owner):
    if (snapshot.get("listingStable") is not True or snapshot.get("occupancy_evidence") != "verified"
            or snapshot.get("availabilityNotice") or not snapshot.get("roomCards") or not owner):
        return None
    merchants = {hit[1] for c in snapshot["roomCards"] if (hit := BOOKING_ITEM.fullmatch(item_key(c)))}
    if len(merchants) != 1:
        return None
    merchant = next(iter(merchants))
    products = [card for card in snapshot["roomCards"] if card.get("unitEvidence") and card.get("overnightEvidence")
                and classify(card)[0] == "room"]
    if not products or not all(dated_item_url(card.get("itemUrl"), item_key(card), day) for card in products):
        return None
    source = snapshot.get("registeredRosterSource") or snapshot.get("selectedSaleSource")
    if valid_roster_source(source, day, owner) and source["merchant_path"] == merchant and (
            not snapshot.get("url") or snapshot["url"] == source["url"]):
        return source
    # Older fetchers can still prove a direct visit to the owner's Place tab.
    source = {"company_id": owner, "date": day.isoformat(), "merchant_path": merchant, "url": snapshot.get("url")}
    if (valid_roster_source(source, day, owner) and urlsplit(source["url"]).netloc in {"m.place.naver.com", "place.naver.com"}
            and verified_dates(snapshot, day, 1) and any(dated_item_url(c.get("source_url"), c.get("identity_item_key"), day)
                                                       for c in checks)):
        return source
    return None


def _eligible_name(name):
    text = str(name or "")
    return bool(text.strip() and not (multiple_unit_numbers(text) or is_whole_zone(text) or TYPE.search(text)
                                      or POOLED.search(text) or RATE_PLAN_TITLE.search(text))
                and classify({"title": text})[0] == "room")


def eligible_registered_rooms(rooms, *, rules=None, bindings=None, excluded_ids=(), excluded_names=()):
    bindings, rules = bindings or {}, rules or {}
    omitted_names = {normalize(name) for name in excluded_names}
    omitted_ids = {iid for iid in excluded_ids if iid}
    return [room for room in rooms if _eligible_name(room) and normalize(room) not in omitted_names
            and bindings.get(normalize(room)) not in omitted_ids
            and rules.get(bindings.get(normalize(room)), {}).get("mode") not in {"exclude", "outside_manual_list"}]


def _roster_restriction(card, check):
    labels = {normalize(label) for label in [*(card.get("statusLabels") or []), *(card.get("detailStatusLabels") or [])]}
    sold = (check.get("sale_confirmed") is True or check.get("reserved") is True or check.get("availability_state") == "closed"
            or card.get("saleConfirmed") is True or card.get("reserved") is True
            or card.get("availabilityState") == "closed" or bool(labels & (CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS)))
    detail = {card.get("detailAvailability"), check.get("detail_availability")}
    if sold or "conflict" in detail:
        return "conflict"
    if (card.get("bookingDisabled") is True or card.get("availabilityState") in {"not_operating", "unavailable"}
            or "restricted" in detail or labels & (DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE)
            or any(WEATHER_CLOSURE.fullmatch(normalize(line)) for line in str(card.get("text") or "").splitlines())):
        return "off"
    return None


def _roster_sales(rooms, snapshot, checks, day, source, rules, catalog_prices, excluded_ids, bindings):
    raw = snapshot["roomCards"]
    by_item = {item_key(card): card for card in raw}
    by_name = {normalize(card.get("title")): card for card in raw}
    ids = Counter(item_key(card) for card in raw)
    names = Counter(normalize(card.get("title")) for card in raw)
    checks_by_name = {normalize(check.get("room")): check for check in checks}
    check_names = Counter(normalize(check.get("room")) for check in checks)
    rows, unknown, used = [], [], set()
    direct_list = urlsplit(source["url"]).hostname in {"booking.naver.com", "m.booking.naver.com"}
    uncertain_detail = any(check.get("issue") and not (by_name.get(normalize(check.get("room")))
                           or by_item.get(check.get("identity_item_key"))) for check in checks)
    listing_covers_missing = direct_list and not uncertain_detail and not snapshot.get("partialListingStates")
    for room in rooms:
        name = normalize(room)
        check = checks_by_name.get(name, {})
        known_id = check.get("identity_item_key") or bindings.get(name)
        if known_id and (not isinstance(known_id, str) or known_id in used
                         or not (key := BOOKING_ITEM.fullmatch(known_id)) or key[1] != source["merchant_path"]):
            return None
        card = by_item.get(known_id) or by_name.get(name)
        identity = item_key(card) if card else None
        if check_names[name] > 1 or (card and (identity in used or ids[identity] > 1 or names[normalize(card.get("title"))] > 1
                or known_id and identity != known_id or not dated_item_url(card.get("itemUrl"), identity, day)
                or BOOKING_ITEM.fullmatch(identity)[1] != source["merchant_path"])):
            return None
        if known_id:
            used.add(known_id)
        if card:
            used.add(identity)
            if (identity in excluded_ids or classify(card, rules)[0] != "room" or not individual_unit(card, True, roster=True)):
                continue
            bound = {**check, "room": room}
            if not check.get("matched"):
                bound["availability_state"] = card.get("availabilityState")
            observed = _unit_row(card, bound, day, catalog_prices, roster=True)
            if observed:
                rows.append({**observed, "status_basis": "observed"})
                continue
            restriction = _roster_restriction(card, check)
            if restriction == "off":
                continue
            if restriction:
                return None
        if check.get("detail_availability") in {"restricted", "conflict"} or check.get("sale_confirmed") is True:
            return None
        # A stable Place tab may show only part of the registered inventory.
        # Only the full merchant list supports the older list-only rule, and a
        # failed individual lookup still leaves that specific room unresolved.
        if not card and not listing_covers_missing:
            unknown.append(room)
            continue
        rows.append({"room": room, "registered": True, "item_key": identity,
                     "source_url": card["itemUrl"] if card else source["url"],
                     "status_basis": "no_closure", "availability_state": "available", "sale_confirmed": False,
                     "price_amount": ledger_rate(check), "price_source": check.get("price_source") if ledger_rate(check) else None})
    if not any(row["item_key"] for row in rows):
        return None
    fact = summarize_selected_rooms(rows, day.isoformat(), len(rows) + len(unknown), source)
    if fact and unknown:
        fact["unknown_rooms"] = unknown
    return fact


def selected_day_sales(rooms, snapshot, checks, day, *, rules=None, allow_new=True, excluded_ids=(),
                       excluded_names=(), excluded_new_ids=(), excluded_new_names=(), catalog_prices=None, company_id=None,
                       registered_roster=False, bindings=None):
    """Return dated unit receipts. Unresolved rooms and unassigned split-category products are omitted.

    For archived replay, pass only the company snapshot saved with this observation,
    and require its saved check-in date and timestamp to agree with the observation.
    The collector passes its newly fetched snapshot with the verified check-in date.
    """
    if not isinstance(day, date) or day == date.max or not snapshot or snapshot.get("checkin_date") != day.isoformat():
        return None
    if registered_roster:
        bindings = bindings or {}
        if snapshot.get("availabilityNotice"):
            return None
        rooms = eligible_registered_rooms(rooms, rules=rules, bindings=bindings, excluded_ids=excluded_ids,
                                          excluded_names=excluded_names)
        if not rooms or len({normalize(room) for room in rooms}) != len(rooms):
            return None
        allow_new = False
        source = _list_source(snapshot, checks, day, company_id)
        if source:
            roster = _roster_sales(rooms, snapshot, checks, day, source, rules, catalog_prices, excluded_ids, bindings)
            if roster:
                return roster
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
    fact = summarize_selected_rooms(rows, day.isoformat(), len(rooms), registered_roster=registered_roster)
    if fact and registered_roster and fact["unknown"]:
        known = {normalize(row["room"]) for row in rows}
        fact["unknown_rooms"] = [name for name in rooms if normalize(name) not in known]
    return fact


def _replay_card_coverage(rooms, previous, snapshot, checks, day, owner, rules, bindings):
    """Recheck an earlier dated roster receipt that treated missing cards as open or a zone label as a pool."""
    source = previous.get("listing_source")
    if (previous.get("count_basis") != "registered_closure" or previous.get("date") != day.isoformat()
            or previous.get("unknown") != 0 or previous.get("added") != 0 or not valid_roster_source(source, day, owner)
            or source != (snapshot.get("registeredRosterSource") or snapshot.get("selectedSaleSource"))):
        return None
    rows = previous.get("rooms")
    if (not isinstance(rows, list) or len(rows) != previous.get("registered") or not rows
            or not all(isinstance(row, dict) and row.get("room") in rooms for row in rows)):
        return None
    by_room = {row["room"]: row for row in rows}
    if len(by_room) != len(rows):
        return None
    missing_cards = any(not row.get("item_key") and row.get("status_basis") == "no_closure" for row in rows)
    restored = [room for room in rooms if room not in by_room and _numbered_zone_member(room)]
    if not (missing_cards or restored):
        return None
    eligible = [room for room in rooms if room in by_room or room in restored]
    fresh = selected_day_sales(eligible, snapshot, checks, day, company_id=owner, rules=rules,
                               bindings=bindings, registered_roster=True)
    if not fresh or fresh.get("listing_source") != source or fresh["registered"] < previous["registered"]:
        return None
    confirmed = {row["room"]: row for row in fresh["rooms"]}
    # A historical correction must retain the actual item and sale evidence
    # for every individually identified row of the previous receipt.
    for name, prior in by_room.items():
        if prior.get("item_key"):
            after = confirmed.get(name, {})
            if any(after.get(field) != prior.get(field) for field in ("item_key", "availability_state", "sale_confirmed")):
                return None
    if (fresh["unknown"] == 0 and fresh["registered"] == previous["registered"]
            and fresh["inferred_available"] == previous.get("inferred_available")):
        return None
    return fresh


def replay_registered_sales(rooms, observation, source_record, *, company_id, rules, bindings):
    """Interpret only the complete dated listing saved with this very observation."""
    previous = observation.get("selected_day_sales")
    if (not isinstance(source_record, dict) or previous is not None and not isinstance(previous, dict)
            or not observation.get("checked_at") or source_record.get("checked_at") != observation["checked_at"]
            or observation.get("superseded") or observation.get("legacy") or observation.get("parser_stale_only")
            or observation.get("occupancy_evidence") == "closed" or observation.get("occupancy_scope") == "room_type"
            or not observation.get("identity_inventory_verified") or observation.get("group_offer_reviews")
            or observation.get("db_count") != len(rooms)):
        return None
    try:
        day = date.fromisoformat(observation["date"])
    except (KeyError, ValueError, TypeError):
        return None
    snapshot = source_record.get("snapshot")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("roomCards"), list):
        return None
    if not all(isinstance(card, dict) for card in snapshot["roomCards"]):
        return None
    checks = observation.get("room_checks") or []
    omitted = set(observation.get("excluded_group_offers") or {}) | set(observation.get("duplicate_rate_plans") or {})
    registered = [name for name in rooms if name not in omitted]
    source = snapshot.get("registeredRosterSource") or snapshot.get("selectedSaleSource")
    if (day == date.max or snapshot.get("checkin_date") != day.isoformat() or not valid_roster_source(source, day, company_id)
            or not isinstance(checks, list) or not checks or not all(isinstance(check, dict) and isinstance(check.get("room"), str) for check in checks)
            or {check.get("room") for check in checks} != set(registered)):
        return None
    if previous and previous.get("count_basis"):
        return _replay_card_coverage(registered, previous, snapshot, checks, day, company_id, rules, bindings)
    # Never reinterpret a genuinely missing site, split assignment, permission
    # failure or newer roster as a historical zero. An archived daily receipt is
    # sufficient when each registered identity is present on the original page.
    card_ids = Counter(item_key(card) for card in snapshot.get("roomCards") or [])
    identities = [check.get("identity_item_key") for check in checks]
    if (len(identities) != len(registered) or not all(isinstance(identity, str) for identity in identities)
            or len(set(identities)) != len(registered)
            or any(card_ids[identity] != 1 or not dated_item_url(check.get("source_url"), identity, day)
                   or BOOKING_ITEM.fullmatch(identity)[1] != source["merchant_path"]
                   for identity, check in zip(identities, checks))):
        return None
    fact = selected_day_sales(registered, snapshot, checks, day, registered_roster=True,
                              company_id=company_id, rules=rules, bindings=bindings)
    if (not fact or fact.get("count_basis") != "registered_closure" or fact["unknown"]
            or fact["registered"] != len(registered) or any(not row.get("item_key") for row in fact["rooms"])):
        return None
    return fact


def summarize_selected_rooms(rows, day, registered, listing_source=None, *, registered_roster=False):
    if not rows:
        return None
    booked = [row for row in rows if row["sale_confirmed"]]
    prices = [amount for row in booked if (amount := ledger_rate(row)) is not None]
    roster = listing_source is not None or registered_roster
    if roster and (registered < len(rows) or any(not row["registered"] for row in rows)):
        return None
    coverage = {}
    if roster:
        coverage = {"count_basis": "registered_closure" if listing_source and len(rows) == registered else "registered_partial",
                    "known_revenue": sum(prices) if len(prices) == len(booked) and (booked or len(rows) == registered) else None,
                    "unknown": registered - len(rows), "inferred_available": sum(row.get("status_basis") == "no_closure" for row in rows)}
        if listing_source:
            coverage["listing_source"] = listing_source
            if coverage["unknown"] and coverage["inferred_available"]:
                coverage["inferred_items"] = [{"item_key": row["item_key"], "source_url": row["source_url"]}
                                              for row in rows if row.get("status_basis") == "no_closure"]
    return {**coverage, "date": day, "price_basis": "ledger", "registered": registered, "total": registered if roster else len(rows), "reserved": len(booked),
            "available": len(rows) - len(booked), "added": sum(not row["registered"] for row in rows),
            "priced_reserved": len(prices), "revenue": sum(prices) if len(prices) == len(booked)
            and (not roster or len(rows) == registered) else None, "rooms": rows}
