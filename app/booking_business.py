"""Owner-requested operating-day assumptions, separate from observed closures."""
from __future__ import annotations

import io
import math
import re
from collections import Counter
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

from booking_pricing import ledger_rate
from booking_selected_sales import eligible_registered_rooms, valid_roster_room, valid_roster_source
from room_classifier import normalize
from room_stays import BOOKING_ITEM, dated_item_url


POLICY = {"version": "weekday-off-v2", "window_days": 28, "min_weekdays": 10,
          "min_weekends": 4, "weekday_average_full_only": True,
          "weekend_days": ["Friday", "Saturday"]}


def valid_day(value):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def valid_counts(row):
    total, reserved = row.get("total"), row.get("reserved")
    return (not counting_blocked(row)
            and row.get("occupancy_evidence") in (None, "", "verified")
            and type(total) is int and total > 0 and type(reserved) is int
            and 0 <= reserved <= total)


def expected_room_count(rooms, result):
    rates = result.get("duplicate_rate_plans") or {}
    groups = result.get("excluded_group_offers") or {}
    declared = result.get("physical_room_count")
    if not rates and not groups and declared is None:
        return len(rooms)
    omitted = set(rates) | set(groups)
    counted = set(rooms) - omitted
    if (type(declared) is int and declared == len(counted) and omitted <= set(rooms)
            and all(base in counted for base in rates.values())):
        return declared
    return None


def counting_blocked(row):
    """Explicit verification failures also exclude plausible-looking old counts."""
    return (row.get("counting_eligible") is False
            or isinstance(row.get("selected_day_sales"), dict) and row["selected_day_sales"].get("physical_scope_unknown") is True
            or (row.get("pricing_verified") is False
                and not (row.get("price_basis") == "ledger" and row.get("counting_eligible") is True))
            or row.get("review_recollection_pending") is True)


def entry_counting_blocked(entry):
    result = entry.get("result") or {}
    return (entry.get("review_recollection_pending") is True or entry.get("changed")
            or result.get("stale") or counting_blocked(result)
            or (entry.get("proposal") or {}).get("changed"))


def percent_number_format(value):
    if isinstance(value, (int, float)) and 0.9995 <= value < 1:
        return '"100% 미만"'
    return "0.0%"


def is_weekend(day):
    return day.weekday() in (4, 5)


def normalize_history(rows):
    days = {}
    for row in rows:
        day = valid_day(row.get("date"))
        if not day:
            continue
        evidence = row.get("occupancy_evidence")
        if valid_counts(row):
            days[day] = {**row, "date": day.isoformat()}
        elif evidence in ("closed", "unknown") or counting_blocked(row):
            # Keep the original records intact, but never let an earlier success
            # hide the latest failed check for the same check-in date.
            days[day] = {**row, "date": day.isoformat(), "reserved": None,
                         "total": None, "rate": None, "revenue": None}
    return [days[day] for day in sorted(days)]


def assess(history, current):
    day = valid_day(current.get("date"))
    evidence = current.get("occupancy_evidence")
    excluded = evidence in ("closed", "unknown") or counting_blocked(current)
    if not day or (not excluded and not valid_counts(current)):
        return None
    # Current observations replace the same day's last successful record. Future
    # observations must not affect an earlier check-in date's calculation.
    start = day - timedelta(days=POLICY["window_days"] - 1)
    sample = [h for h in normalize_history([*history, current])
              if valid_counts(h) and start <= valid_day(h["date"]) <= day]
    weekdays = [h for h in sample if not is_weekend(valid_day(h["date"]))]
    weekends = [h for h in sample if is_weekend(valid_day(h["date"]))]
    weekday_total = sum(h["total"] for h in weekdays)
    weekend_total = sum(h["total"] for h in weekends)
    weekday_reserved = sum(h["reserved"] for h in weekdays)
    weekend_reserved = sum(h["reserved"] for h in weekends)
    sufficient = (len(weekdays) >= POLICY["min_weekdays"]
                  and len(weekends) >= POLICY["min_weekends"])
    # Compare integer room-day totals, not rounded display percentages. A single
    # full weekday or an average merely higher than weekends is not enough.
    pattern = (sufficient and weekday_reserved == weekday_total
               and weekend_reserved < weekend_total)
    weekend = is_weekend(day)
    if current.get("review_recollection_pending") is True:
        reason = "recollection_pending"
    elif evidence == "closed":
        reason = "observed_closed"
    elif counting_blocked(current):
        reason = "verification_required"
    elif evidence == "unknown":
        reason = "observation_unknown"
    elif weekend:
        reason = "weekend"
    elif evidence == "verified" and current["reserved"] == current["total"]:
        reason = "unchanged"
    else:
        reason = "insufficient" if not sufficient else "weekday_average_full" if pattern else "unchanged"
    closed = reason == "weekday_average_full"
    revenue = current.get("revenue")
    if isinstance(revenue, bool) or not isinstance(revenue, (int, float)) or not math.isfinite(revenue) or revenue < 0:
        revenue = None
    return {"policy_version": POLICY["version"], "date": day.isoformat(), "reason": reason,
            "occupancy_evidence": evidence,
            "assumed_closed": closed, "day_type": "weekend" if weekend else "weekday",
            "sample_start": start.isoformat(), "sample_end": day.isoformat(),
            "weekday_days": len(weekdays), "weekend_days": len(weekends), "sufficient": sufficient,
            "weekday_rate": weekday_reserved / weekday_total if weekday_total else None,
            "weekend_rate": weekend_reserved / weekend_total if weekend_total else None,
            "reserved": None if excluded else 0 if closed else current["reserved"],
            "total": None if excluded else 0 if closed else current["total"],
            "rate": None if excluded or closed else current["reserved"] / current["total"],
            "revenue": None if excluded else 0 if closed else revenue}


def annotate_history(rows, changed_days=()):
    normalized = normalize_history(rows)
    # At most one record per date survives normalization. Earlier records cannot
    # fall inside this row's calendar window, even with missing dates.
    lookback = POLICY["window_days"] - 1
    if changed_days:
        start = valid_day(min(changed_days))
        last = valid_day(max(changed_days))
        end = last + timedelta(days=min(lookback, (date.max - last).days))
    else:
        start = end = None
    return [row if start and not start <= valid_day(row["date"]) <= end and "business_adjustment" in row
            else {**row, "business_adjustment": assess(normalized[max(0, index - lookback):index], row)}
            for index, row in enumerate(normalized)]


SALES_SUMMARY_FIELDS = ("date", "reserved", "available", "total", "revenue", "priced_reserved", "registered",
                        "added", "price_basis", "count_basis", "unknown", "inferred_available", "listing_source",
                        "known_revenue", "inferred_items", "physical_scope_unknown", "scope_hold_rooms")


def valid_inferred_item(item, source, day):
    if not isinstance(item, dict) or not isinstance(source, dict):
        return False
    key = item.get("item_key")
    product = BOOKING_ITEM.fullmatch(key) if isinstance(key, str) else None
    url = item.get("source_url")
    if not product or product[1] != source.get("merchant_path") or not dated_item_url(url, key, day):
        return False
    parsed = urlsplit(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    return not parsed.fragment and all(params.get(field, ["2"]) == ["2"] for field in ("guest", "guests"))


def valid_sales_room(room, fact, day):
    if not isinstance(room, dict) or room.get("registered") is not True or not isinstance(room.get("room"), str):
        return False
    if room.get("status_basis") == "no_closure":
        source = fact.get("listing_source")
        return (valid_roster_room(room, source, day) and
                (fact.get("count_basis") != "registered_partial" or valid_inferred_item(room, source, day)))
    source = fact.get("listing_source")
    if source:
        product = BOOKING_ITEM.fullmatch(str(room.get("item_key") or ""))
        if not product or not valid_roster_source(source, day) or product[1] != source["merchant_path"]:
            return False
    return (day and day < date.max and room.get("availability_state") in ("available", "closed")
            and room.get("sale_confirmed") is (room["availability_state"] == "closed")
            and dated_item_url(room.get("source_url"), room.get("item_key"), day))


def validated_sales_rooms(fact, checkin):
    rooms = [room for room in fact["rooms"] if valid_sales_room(room, fact, checkin)]
    if len(rooms) < fact["registered"]:
        # Whole-list inference cannot stand in for an absent card on a partially observed roster.
        source = fact.get("listing_source")
        return [room for room in rooms if room.get("status_basis") != "no_closure" or valid_inferred_item(room, source, checkin)]
    return rooms


def selected_sales_summary(fact, day):
    """Project a dated receipt onto the roster recorded for that date."""
    checkin = valid_day(day)
    if not isinstance(fact, dict) or not checkin or checkin == date.max or fact.get("date") != day:
        return None
    numbers = ("reserved", "available", "total", "priced_reserved", "registered", "added")
    if any(type(fact.get(k)) is not int or fact[k] < 0 for k in numbers):
        return None
    registered = fact["registered"]
    if not registered or not fact["total"]:
        return None
    summary = {field: fact[field] for field in SALES_SUMMARY_FIELDS if field in fact}
    rooms = fact.get("rooms")
    if isinstance(rooms, list):
        valid = validated_sales_rooms(fact, checkin)
        ids = [r["item_key"] for r in valid if r.get("item_key")]
        names = [normalize(r["room"]) for r in valid]
        if (not valid or len(valid) > registered or len(set(ids)) != len(ids) or len(set(names)) != len(names)
                or any(not name for name in names)):
            return None
        booked = [r for r in valid if r["sale_confirmed"]]
        prices = [amount for room in booked if (amount := ledger_rate(room)) is not None]
        summary.update(reserved=len(booked), available=len(valid)-len(booked), added=0, price_basis="ledger",
                       inferred_available=sum(r.get("status_basis") == "no_closure" for r in valid),
                       priced_reserved=len(prices), revenue=sum(prices) if len(prices) == len(booked) else None)
    elif rooms is not None or fact["added"] or fact["priced_reserved"] > fact["reserved"]:
        # A legacy compact receipt that includes unregistered rooms omits their individual sale states.
        return None
    known = summary["reserved"] + summary["available"]
    if not 0 < known <= registered or summary.get("priced_reserved", 0) > summary["reserved"]:
        return None
    inferred = summary.get("inferred_available", 0)
    if type(inferred) is not int or not 0 <= inferred <= summary["available"]:
        return None
    unknown = registered - known
    if not isinstance(rooms, list):
        compact = fact.get("count_basis") in ("registered_partial", "registered_closure")
        if ((not compact and fact["total"] != known) or (compact and (fact["total"] != registered
                or type(fact.get("unknown", 0)) is not int or fact.get("unknown", 0) != unknown))):
            return None
    if fact.get("listing_source"):
        if not valid_roster_source(fact["listing_source"], checkin):
            return None
    elif inferred:
        return None
    summary.update(total=registered, unknown=unknown, inferred_available=inferred,
                   count_basis="registered_partial" if unknown or fact.get("count_basis") == "registered_partial" else "registered_closure")
    partial = summary["count_basis"] == "registered_partial"
    source = summary.get("listing_source")
    if partial and inferred:
        items = ([{k: r[k] for k in ("item_key", "source_url")} for r in valid if r.get("status_basis") == "no_closure"]
                 if isinstance(rooms, list) else fact.get("inferred_items"))
        if (not isinstance(items, list) or len(items) != inferred
                or not all(valid_inferred_item(item, source, checkin) for item in items)
                or len({item["item_key"] for item in items}) != inferred):
            return None
        summary["inferred_items"] = [{k: item[k] for k in ("item_key", "source_url")} for item in items]
    else:
        summary.pop("inferred_items", None)
    if summary.get("price_basis") != "ledger":
        summary.update(priced_reserved=0, revenue=None)
    amount = summary.get("revenue")
    known_amount = amount if isinstance(rooms, list) or "known_revenue" not in fact else fact["known_revenue"]
    if not summary["reserved"]:
        summary["known_revenue"] = None if unknown else 0
    elif (summary.get("price_basis") == "ledger" and summary["priced_reserved"] == summary["reserved"]
          and type(known_amount) is int and known_amount > 0):
        summary["known_revenue"] = known_amount
    else:
        summary["known_revenue"] = None
    scope_unknown = fact.get("physical_scope_unknown") is True
    if scope_unknown:
        summary["physical_scope_unknown"] = True
        held = fact.get("scope_hold_rooms")
        if isinstance(held, list) and all(isinstance(n, str) and n.strip() for n in held):
            summary["scope_hold_rooms"] = list(dict.fromkeys(held))
        else:
            summary.pop("scope_hold_rooms", None)
    else:
        summary.pop("physical_scope_unknown", None)
        summary.pop("scope_hold_rooms", None)
    if unknown or scope_unknown:
        summary["revenue"] = None
    elif not summary["reserved"]:
        summary["revenue"] = 0
    elif summary["priced_reserved"] != summary["reserved"] or type(amount) is not int or amount <= 0:
        summary["revenue"] = None
    return summary


def confirmed_booking_subtotal(facts, unknown):
    """Subtotal of confirmed bookings only when all those bookings have stored rates."""
    booked = [f for f in facts if f["reserved"]]
    if not booked:
        return 0 if facts and not unknown else None
    if any(f.get("known_revenue") is None for f in booked):
        return None
    return sum(f["known_revenue"] for f in booked)


def historical_zero_sales(row, day):
    """Recover a completed zero from the original day's fully attributed reservation counts."""
    fact = row.get("reservation_fact")
    if ("selected_day_sales" in row or not isinstance(fact, dict) or not valid_day(day)
            or row.get("date") != day or row.get("stale") or row.get("superseded") or row.get("review_recollection_pending")
            or row.get("raw_observation") or row.get("group_offer_reviews") or row.get("occupancy_scope") == "room_type"):
        return None
    total = fact.get("total")
    registered = row.get("db_count", total)
    if (type(total) is not int or total <= 0 or type(registered) is not int or registered != total
            or type(fact.get("reserved")) is not int or fact["reserved"] != 0
            or not (fact.get("revenue") is None or type(fact["revenue"]) is int and fact["revenue"] == 0)):
        return None
    # A failed retry may still retain a previous verified reference. Only the
    # row's own confirmed counts, or an inventory verified before a pricing-only
    # failure, can establish that its original roster was fully checked.
    reason = str(row.get("observation_reason") or row.get("status") or "")
    verified = (row.get("occupancy_evidence") == "verified" and row.get("counting_eligible") is not False
                and row.get("inventory_verified") is not False and row.get("reserved") == 0
                and type(row.get("reserved")) is int and type(row.get("total")) is int and row["total"] == total
                and row.get("missing") in (None, 0) and reason in ("", "정상"))
    price_only = (row.get("occupancy_evidence") == "unknown" and row.get("inventory_verified") is True
                  and type(row.get("db_count")) is int and row["db_count"] == total and row.get("missing") == 0
                  and reason.startswith(("객실 금액 미확인", "객실별 금액 검증 필요")))
    if not (verified or price_only):
        return None
    return {"date": day, "price_basis": "ledger", "count_basis": "registered_closure", "registered": total,
            "total": total, "reserved": 0, "available": total, "unknown": 0, "inferred_available": 0,
            "added": 0, "priced_reserved": 0, "known_revenue": 0, "revenue": 0}


def eligible_day_result(entry, day):
    result = entry.get("result") or {}
    if (entry.get("archived") or entry.get("held") or result.get("superseded") or result.get("legacy")
            or result.get("occupancy_evidence") == "closed" or result.get("parser_stale_only") or not result.get("checked_at") or result.get("date") != day):
        return None
    if (result.get("stale") or entry.get("changed") or entry.get("pending_collection")
            or entry.get("review_recollection_pending")) and not (
                entry.get("review_recollection_pending") and entry.get("review_recollection_attempted") is True):
        return None
    return result


def observed_day_sales(entry, day):
    result = eligible_day_result(entry, day)
    if not result:
        return None
    fact = result.get("selected_day_sales") or {}
    if fact.get("listing_source") and not valid_roster_source(fact["listing_source"], day, entry.get("company_id")):
        return None
    if fact:
        return selected_sales_summary(fact, day)
    zero = historical_zero_sales(result, day)
    if zero and "rooms" in entry and len(eligible_registered_rooms(entry["rooms"])) != zero["registered"]:
        return None
    return zero


def uncounted_dated_offers(entry, day):
    """Keep evidenced group products visible without selling their underlying rooms twice."""
    result = eligible_day_result(entry, day)
    checkin = valid_day(day)
    if not result or not checkin:
        return {}
    counted = {r.get("item_key") for r in (result.get("selected_day_sales") or {}).get("rooms", [])}
    rows = {}
    group_states = {"closed": "묶음 상품 예약마감", "available": "묶음 상품 예약 가능 표시",
                    "no_closure": "묶음 상품 마감 표시 없음", "unknown": "묶음 상품 상태 미확인"}
    for product in [*(result.get("exclusive_offers") or []), *(result.get("grouped_sale_products") or [])]:
        if (not isinstance(product, dict) or product.get("counted") is not False or product.get("item_key") in counted
                or product.get("date") != day or product.get("checked_at") != result.get("checked_at")
                or product.get("room") not in (entry.get("rooms") or [])):
            continue
        product_id = BOOKING_ITEM.fullmatch(str(product.get("item_key") or ""))
        if not product_id:
            continue
        source = product.get("listing_source") or {"url": product.get("listing_url"), "date": day,
                  "company_id": entry.get("company_id"), "merchant_path": product_id[1]}
        if not valid_roster_source(source, checkin, entry.get("company_id")) or not valid_inferred_item(product, source, checkin):
            continue
        if product.get("listing_source") == source:
            label, reason = "통대관 · 집계 제외", product.get("reason") or "통대관 상태 미확인"
            rate = {"price_amount": product.get("rate_amount"), "price_source": product.get("rate_source")}
        elif product.get("listing_url") == source["url"] and product.get("availability_state") in group_states:
            label, reason = "묶음 상품 · 집계 제외", group_states[product["availability_state"]] + " · 개별 배정 미확인"
            rate = product
        else:
            continue
        amount = ledger_rate(rate)
        rows[product["room"]] = {"label": label, "reason": reason, "price_amount": amount,
                                 "price_source": rate.get("price_source") if amount else None,
                                 "source_url": product["source_url"]}
    # These checks were captured by the daily collector's verified group-product
    # path, including operators with no documented mapping of physical members.
    checks = result.get("group_offer_checks") or []
    pending = result.get("group_offer_reviews") or {}
    keys = Counter(c.get("identity_item_key") for c in checks if isinstance(c, dict))
    names = Counter(c.get("room") for c in checks if isinstance(c, dict))
    source = (result.get("selected_day_sales") or {}).get("listing_source")
    for check in checks:
        if not isinstance(check, dict):
            continue
        name, key = check.get("room"), check.get("identity_item_key")
        if (not isinstance(name, str) or name in rows or name not in pending or name not in (entry.get("rooms") or [])
                or key in counted or keys[key] != 1 or names[name] != 1):
            continue
        product_id = BOOKING_ITEM.fullmatch(str(key or ""))
        proof = {"item_key": key, "source_url": check.get("source_url")}
        if (not product_id or (source and not valid_roster_source(source, checkin, entry.get("company_id")))
                or not valid_inferred_item(proof, source or {"merchant_path": product_id[1]}, checkin)):
            continue
        state = check.get("availability_state")
        confirmed = (check.get("matched") is True and check.get("detail_availability") not in {"conflict", "restricted"})
        observed = ("통대관 예약마감" if confirmed and state == "closed" and check.get("sale_confirmed") is True else
                    "통대관 예약 가능 표시" if confirmed and state == "available" and not check.get("sale_confirmed") else "통대관 상태 미확인")
        rate = ledger_rate(check)
        rows[name] = {"label": "통대관 · 집계 제외", "reason": observed + " · " + str(pending[name]),
                      "price_amount": rate, "price_source": check.get("price_source") if rate else None, "source_url": proof["source_url"]}
    return rows


def registered_section_size(entry, day):
    """Use the dated denominator where present, or the current roster of an uncollected section."""
    result = entry.get("result") or {}
    if (result.get("date") == day and result.get("occupancy_evidence") == "closed" and not result.get("stale")
            and not result.get("superseded") and not entry.get("changed") and not entry.get("review_recollection_pending")):
        return 0
    fact = observed_day_sales(entry, day)
    if fact:
        return fact["registered"]
    excluded = (entry.get("result") or {}).get("duplicate_rate_plans") or {}
    return len(eligible_registered_rooms(entry.get("rooms") or [], excluded_names=excluded))


def unique_dated_entries(entries):
    """Remove product / unit collisions before publishing a dated summary without room IDs."""
    by_item, by_name, candidates = Counter(), Counter(), {}
    projected_entries = []
    for original in entries:
        entry = original
        result = entry.get("result") or {}
        day = result.get("date")
        summary = observed_day_sales(entry, day)
        if summary and result.get("selected_day_sales") is None:
            result = {**result, "selected_day_sales": summary, "registered_sales_replayed": True}
            entry = {**entry, "result": result}
        projected_entries.append(entry)
        if not summary:
            continue
        checkin = valid_day(day)
        company = str(entry.get("company_id") or entry["key"])
        rooms = []
        fact = result["selected_day_sales"]
        if not isinstance(fact.get("rooms"), list):
            continue
        for room in validated_sales_rooms(fact, checkin):
            if not room["room"].strip():
                continue
            item = (day, room["item_key"]) if room.get("item_key") else None
            name = (day, company, normalize(room["room"]))
            if item:
                by_item[item] += 1
            by_name[name] += 1
            rooms.append((room, item, name))
        candidates[entry["key"]] = rooms
    published = []
    for entry in projected_entries:
        result = entry.get("result") or {}
        if entry["key"] in candidates:
            fact = result["selected_day_sales"]
            kept = [room for room, item, name in candidates[entry["key"]] if (not item or by_item[item] == 1) and by_name[name] == 1]
            kept = [{**room, "price_amount": ledger_rate(room),
                     "price_source": room.get("price_source") if ledger_rate(room) is not None else None}
                    for room in kept]
            kept = validated_sales_rooms({**fact, "rooms": kept}, valid_day(result["date"]))
            summary = selected_sales_summary({**fact, "rooms": kept}, result["date"])
            updated = {**summary, "rooms": kept} if summary else None
            missing = fact.get("unknown_rooms")
            if (updated and updated["unknown"] and isinstance(missing, list)
                    and len(missing) == updated["unknown"] and all(isinstance(name, str) and name.strip() for name in missing)):
                names = {normalize(name) for name in missing}
                registered = {normalize(name) for name in entry.get("rooms") or []}
                known = {normalize(room["room"]) for room in kept}
                if len(names) == len(missing) and names <= registered and names.isdisjoint(known):
                    updated["unknown_rooms"] = list(missing)
            entry = {**entry, "result": {**result, "selected_day_sales": updated}}
        published.append(entry)
    return published


def history_review_marker(entry):
    current = entry.get("result") or {}
    if not valid_day(current.get("date")) or entry.get("archived"):
        return None
    pending = bool(entry.get("review_recollection_pending"))
    proposal = entry.get("proposal") or {}
    unchanged = not (pending or entry.get("changed") or current.get("superseded") or proposal.get("changed"))
    sales = observed_day_sales(entry, current["date"])
    projection = {"selected_day_sales": sales} if "selected_day_sales" in current else {}
    if sales and current.get("checked_at"):
        projection["checked_at"] = current["checked_at"]
    if sales and current.get("price_basis") == "ledger":
        projection["price_basis"] = "ledger"
    old_parser = current.get("parser_stale_only") is True
    if (old_parser and unchanged and not proposal.get("collection_review")
            and current.get("status") == "정상" and (current.get("pricing_verified") is True or current.get("price_basis") == "ledger")
            and current.get("occupancy_evidence") == "verified"
            and valid_counts({**current, "counting_eligible": True})):
        # A newer parser requires a fresh collection for live totals. The date's
        # last verified observation remains valid as historical evidence.
        return None
    if (not entry_counting_blocked(entry) and current.get("status") in (None, "정상")
            and current.get("occupancy_evidence") not in ("closed", "unknown")):
        return {"date": current["date"], **projection} if projection else None
    closed = (current.get("occupancy_evidence") == "closed" and unchanged and
              (not current.get("stale") or old_parser and current.get("status") == "휴장 확인"))
    return {"date": current["date"], **projection, "occupancy_evidence": "closed" if closed else "unknown",
            "counting_eligible": False, "review_recollection_pending": pending,
            "observation_reason": current.get("observation_reason") or current.get("status"),
            **({"reservation_fact": current["reservation_fact"]} if current.get("reservation_fact")
               and unchanged and (not current.get("stale") or old_parser and current.get("booking_labels_revalidated"))
               and not closed else {}),
            **{field: current[field] for field in ("raw_observation", "checked_at", "price")
               if current.get(field) is not None}}


def reviewed_histories(histories, entries, saved=None):
    """Use the latest check for each date while preserving the source workbook."""
    overrides = {key: dict(days) for key, days in (saved or {}).items() if key in histories}
    for entry in entries:
        marker = history_review_marker(entry)
        current = entry.get("result") or {}
        if (marker is None and not entry.get("archived") and current.get("parser_stale_only")
                and "selected_day_sales" in current and valid_day(current.get("date"))):
            # The strict historical observation is retained on a parser upgrade.
            # Keep its dated confirmed-only sample, including an explicitly empty sample.
            day = current["date"]
            marker = {"date": day, "selected_day_sales": selected_sales_summary(current["selected_day_sales"], day)}
        if marker and current.get("registered_sales_replayed"):
            # A projection explains one archived capture. An independently collected
            # history point for the same stay may have different rooms or reservations.
            day = marker["date"]
            originals = [row for row in histories.get(entry["key"], []) if row.get("date") == day]
            stored = overrides.get(entry["key"], {}).get(day)
            if stored:
                originals.append(stored)
            if not originals or any(row.get("checked_at") != current.get("checked_at") for row in originals):
                continue
        if marker:
            if current.get("price_basis") == "ledger":
                marker["price_basis"] = "ledger"
            overrides.setdefault(entry["key"], {})[marker["date"]] = marker
    result = {key: rows if all("business_adjustment" in row for row in rows) else annotate_history(rows)
              for key, rows in histories.items()}
    for key, days in overrides.items():
        rows = result.get(key, [])
        by_day = {row["date"]: row for row in rows}
        for when, marker in days.items():
            if "selected_day_sales" in marker and "occupancy_evidence" not in marker:
                days[when] = {**by_day.get(when, {"occupancy_evidence": "unknown"}), **marker}
        for row in rows:
            marker = days.get(row.get("date"))
            raw = row.get("raw_observation") or {}
            logged = (marker or {}).get("raw_observation") or {}
            if (raw and logged and "confirmed_sold" in raw and "confirmed_sold" not in logged
                    and all(raw.get(field) == logged.get(field) for field in ("closed", "total"))
                    and row.get("observation_reason") == marker.get("observation_reason")):
                days[row["date"]] = {**marker, "raw_observation": raw}
        result[key] = annotate_history([*rows, *days.values()], days)
    return result


def desk_history(histories, day):
    """Return only the measures used by the 14-day operations desk, by category."""
    end = valid_day(day)
    if end is None or end.isoformat() != day:
        raise ValueError("조회 날짜를 확인해 주세요.")
    start = date.fromordinal(max(1, end.toordinal() - 13)).isoformat()
    fields = ("date", "reserved", "total", "revenue", "occupancy_evidence", "counting_eligible",
              "pricing_verified", "price_basis", "observation_reason", "review_recollection_pending")
    nested = {
        "business_adjustment": ("policy_version", "date", "reason", "assumed_closed", "day_type",
                                "sufficient", "weekday_rate", "weekend_rate"),
        "raw_observation": ("closed", "total", "confirmed_sold"),
        "reservation_fact": ("reserved", "total", "revenue", "price_basis"),
        "selected_day_sales": SALES_SUMMARY_FIELDS,
    }
    history_by_key = {}
    for key, records in histories.items():
        days = {}
        for record in records:
            row_day = record.get("date")
            if not isinstance(row_day, str) or not start <= row_day <= day:
                continue
            row = {k: record[k] for k in fields if k in record}
            recovered = historical_zero_sales(record, row_day)
            for name, names in nested.items():
                value = (record.get(name) or recovered) if name == "selected_day_sales" else record.get(name)
                if name == "selected_day_sales" and isinstance(value, dict):
                    row[name] = selected_sales_summary(value, row_day)
                elif isinstance(value, dict):
                    row[name] = {k: value[k] for k in names if k in value}
                elif name == "selected_day_sales" and name in record:
                    row[name] = None
            days[row_day] = row
        if days:
            history_by_key[key] = [days[key_day] for key_day in sorted(days)]
    return {"date": day, "start": start, "manifest": None, "historyByKey": history_by_key}


def recover_history_reviews(jobs, labels):
    """Recover only the last fully attributable set of checks on a legacy job date."""
    markers, seen_dates = {}, set()
    for job in jobs:  # Jobs are stored newest first. An incomplete later job is ambiguous.
        day = job.get("date")
        if job.get("kind") != "collect" or not valid_day(day) or day in seen_dates:
            continue
        seen_dates.add(day)
        if (not job.get("result_saved") or job.get("state") not in ("completed", "issues")
                or not job.get("total") or job.get("completed") != job["total"]):
            continue
        logs = job.get("logs", [])
        # Earlier collectors used different eligibility rules. Their raw records
        # cannot be reclassified from a free-text operation summary.
        if not any(re.match(r"객실 변경 자동 판별 v2\.14\.\d+ · ", log.get("text", "")) for log in logs):
            continue
        observations = {}
        for log in logs:
            match = re.fullmatch(r"(?:\d+/\d+|자동 재점검) (.+?): 마감 (\d+)/(\d+), 매칭 \d+/\d+ · (.+)",
                                 log.get("text", ""))
            if match and match[1] in labels:
                status = match[4]
                point = {"date": day, "status": status,
                         "occupancy_evidence": "closed" if status == "휴장 확인" else None}
                if "실제 매진 미확인" in status and int(match[2]) == int(match[3]) > 0:
                    point["raw_observation"] = {"closed": int(match[2]), "total": int(match[3])}
                observations[labels[match[1]]] = point
        issues = sum(point["status"] not in ("정상", "휴장 확인") for point in observations.values())
        if len(observations) != job["total"] or issues != job.get("issues"):
            continue
        for key, point in observations.items():
            marker = history_review_marker({"result": point})
            if marker:
                markers.setdefault(key, {})[day] = marker
    return markers


def reason_label(adjustment):
    if not adjustment:
        return "집계 제외"
    return {"weekend": "주말 · 원본 유지", "weekday_average_full": "평일 미영업 추정 · 평일 평균 100%",
            "observed_closed": "미영업 확인", "observation_unknown": "예약 상태 미확인",
            "recollection_pending": "DB 수정 저장 · 재집계 대기",
            "verification_required": "객실·금액 검증 필요 · 집계 제외",
            "insufficient": "비교 자료 부족 · 원본 유지", "unchanged": "보정 없음"}[adjustment["reason"]]


def workbook_bytes(path, state, histories):
    """Append derived columns to an export without rewriting stored observations."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from naver_room_booking_upgraded import STATUS_SHEET_NAME, overview_columns

    histories = reviewed_histories(histories, state["entries"])
    wb = load_workbook(path)
    headers = ["보정 가동률", "보정 예상매출", "영업 보정 사유", "평일 평균(28일)",
               "주말 평균(28일)", "평일 표본일", "주말 표본일", "보정 기준"]

    def report_columns(ws, minimum=1):
        existing = {str(cell.value).replace(" ", ""): cell.column for cell in ws[1] if cell.value}
        # Earlier exports used this three-column layout. Recognize it as a
        # group so unrelated columns called "사유" stay intact.
        previous = existing.get("보정가동률")
        if previous and (existing.get("보정매출"), existing.get("사유")) == (previous + 1, previous + 2):
            existing.setdefault("보정예상매출", previous + 1)
            existing.setdefault("영업보정사유", previous + 2)
        columns = []
        next_column = max(ws.max_column + 1, minimum)
        for title in headers:
            column = existing.get(title.replace(" ", ""))
            if column is None:
                column = next_column
                next_column += 1
            columns.append(column)
        return columns

    def write(ws, row, columns, adjustment):
        a = adjustment or {}
        values = [a.get("rate"), a.get("revenue"), reason_label(adjustment),
                  a.get("weekday_rate"), a.get("weekend_rate"),
                  a.get("weekday_days"), a.get("weekend_days"), POLICY["version"]]
        for offset, value in enumerate(values):
            cell = ws.cell(row, columns[offset], value)
            if value is None:
                cell.value = None
            if isinstance(value, str):
                cell.data_type = "s"
            cell.number_format = percent_number_format(value) if offset in (0, 3, 4) else "#,##0" if offset == 1 else "General"
    def heading(ws, columns):
        for offset, (column, title) in enumerate(zip(columns, headers)):
            cell = ws.cell(1, column, title)
            cell.font = Font(name="맑은 고딕", color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="2563A6")
            ws.column_dimensions[get_column_letter(column)].width = 38 if offset == 2 else 20
        ws.auto_filter.ref = ws.dimensions

    try:
        entries = {e["sheet_title"]: e for e in state["entries"]}
        if STATUS_SHEET_NAME in wb.sheetnames:
            ws = wb[STATUS_SHEET_NAME]
            columns = overview_columns(ws)
            if {"section", "date"} <= columns.keys():
                export_columns = report_columns(ws)
                for row in range(2, ws.max_row + 1):
                    entry = entries.get(str(ws.cell(row, columns["section"]).value))
                    a = entry.get("business_adjustment") if entry and not entry.get("archived") and not entry_counting_blocked(entry) else None
                    raw = ws.cell(row, columns["date"]).value
                    row_date = raw.date().isoformat() if hasattr(raw, "hour") else raw.isoformat() if isinstance(raw, date) else str(raw)
                    write(ws, row, export_columns, a if a and a["date"] == row_date else None)
                heading(ws, export_columns)
        for title, entry in entries.items():
            if title not in wb.sheetnames or title == STATUS_SHEET_NAME:
                continue
            ws = wb[title]
            export_columns = report_columns(ws, minimum=7)
            records = {h["date"]: h.get("business_adjustment") for h in histories.get(entry["key"], [])}
            for row in range(2, ws.max_row + 1):
                raw = ws.cell(row, 1).value
                row_date = raw.date().isoformat() if hasattr(raw, "hour") else raw.isoformat() if isinstance(raw, date) else str(raw)
                write(ws, row, export_columns, records.get(row_date))
            heading(ws, export_columns)
        from company_report import add_company_views
        add_company_views(wb, state, histories)
        from booking_daily_report import add_daily_report
        add_daily_report(wb, state, histories)
        output = io.BytesIO()
        wb.save(output)
        return output.getvalue()
    finally:
        wb.close()
