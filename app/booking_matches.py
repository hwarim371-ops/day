"""Describe selected-date room identity independently of price and sales evidence."""
from collections import Counter
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

from booking_business import expected_room_count, valid_day
from booking_detail import dated_item_url
from booking_pricing import ledger_rate
from booking_schedule import SCOPES
from room_classifier import item_key, normalize, partition
from room_stays import BOOKING_ITEM


def record_room_identities(checks, cards, snapshot):
    trusted = snapshot.get("listingStable") is True and snapshot.get("occupancy_evidence") == "verified"
    aliases = snapshot.get("roomAliases") or {}
    for check, card in zip(checks, cards):
        check["identity_item_key"] = None
        name = normalize(check["room"])
        bound = aliases.get(name)
        if isinstance(bound, dict):
            bound = bound.get("itemKey")
        if not card:
            detail = (snapshot.get("missingDetailChecks") or {}).get(check["room"], {})
            independent = (detail.get("identity_only") is True and detail.get("detail_check") == "verified"
                           and detail.get("detail_overnight_unit") is True
                           and detail.get("source_url") == check.get("source_url")
                           and item_checkin(check.get("source_url"), bound) is not None)
            if (trusted or independent) and bound and detail.get("identity_item_key") == bound:
                check["identity_item_key"] = bound
            continue
        if not trusted:
            continue
        product = item_key(card)
        if name == normalize(card.get("title")) or bound == product:
            check["identity_item_key"] = product


def _identity_checks(result):
    """Only a source-verified, specifically bound whole-zone product adds an identity."""
    checks = list(result.get("room_checks") or [])
    for offer in result.get("exclusive_offers") or []:
        if not isinstance(offer, dict):
            continue
        rule = SCOPES.get(offer.get("item_key"))
        if (rule and offer.get("scope_source_url") == rule["source"] and offer.get("scope_verified_on") == rule["verified_on"]
                and normalize(offer.get("room")) == normalize(rule["name"])
                and offer.get("date") == result.get("date") and offer.get("checked_at") == result.get("checked_at")):
            checks.append({"room": offer["room"], "identity_item_key": offer["item_key"],
                           "source_url": offer.get("source_url"), "sale_unit": "exclusive_group"})
    return checks


def confirmed_reservation_fact(checks, day, expected):
    """Require a distinct dated saleable product and unambiguous state for every unit."""
    if not day or day == date.max or not expected or len(checks) != expected:
        return None
    names = {normalize(check.get("room")) for check in checks}
    if len(names) != expected or "" in names:
        return None
    seen = set()
    sold_prices = []
    for check in checks:
        key = check.get("identity_item_key")
        if (check.get("matched") is not True or key in seen or check.get("detail_availability") in {"conflict", "restricted"}
                or not dated_item_url(check.get("source_url"), key, day)):
            return None
        seen.add(key)
        availability = check.get("availability_state")
        if availability == "closed" and check.get("sale_confirmed") is True:
            sold_prices.append(ledger_rate(check))
        elif availability != "available" or check.get("sale_confirmed") is True:
            return None
    amount = sum(sold_prices) if all(price is not None for price in sold_prices) else None
    return {"reserved": len(sold_prices), "total": expected, "revenue": amount, "price_basis": "ledger"}


def annotate_room_matches(entries):
    owners = Counter()
    projections = []
    for entry in entries:
        result = entry.get("result") or {}
        day = valid_day(result.get("date"))
        names = set(entry["rooms"])
        excluded = set(result.get("duplicate_rate_plans") or {}) | set(result.get("excluded_group_offers") or {})
        if expected_room_count(entry["rooms"], result) != len(names - excluded):
            excluded = set()
        expected = names - excluded
        checks = _identity_checks(result)
        reviewed_save = entry.get("review_recollection_pending") and (
            entry.get("review_recollection_attempted") or entry.get("review_identity_attempted"))
        # A parser upgrade can invalidate financial figures while the same dated
        # product ID and the unchanged registered name still attest identity.
        parser_only = result.get("parser_stale_only") is True or (reviewed_save and not entry.get("review_recollection_attempted"))
        current = (day and day < date.max and not entry.get("archived") and not result.get("superseded")
                   and (reviewed_save or not (result.get("stale") and not parser_only or entry.get("changed")
                                               or entry.get("review_recollection_pending"))))
        identities = {}
        if current:
            name_counts = Counter(check.get("room") for check in checks)
            bindings = (result.get("diagnosis") or {}).get("bindings") or {}
            titles = {}
            for card in (entry.get("item_groups") or {}).get("room", []):
                product = card.get("itemKey")
                if product and ((result.get("checked_at") and result["checked_at"] == entry.get("items_checked_at"))
                                or dated_item_url(card.get("itemUrl"), product, day)):
                    titles[product] = "" if product in titles else normalize(card.get("title"))
            for check in checks:
                name = check.get("room")
                if name not in expected or name_counts[name] != 1:
                    continue
                link = check.get("source_url")
                if not isinstance(link, str):
                    continue
                try:
                    identity = "product:" + urlsplit(link).path
                except ValueError:
                    continue
                if "identity_item_key" in check:
                    verified = check["identity_item_key"] == identity
                else:
                    verified = not parser_only and check.get("matched") is True and (bindings.get(normalize(name)) == identity
                               or titles.get(identity) == normalize(name))
                if verified and dated_item_url(link, identity, day):
                    identities[name] = (day, identity)
            owners.update(identities.values())
        projections.append((entry, expected, excluded, identities))

    for entry, expected, excluded, identities in projections:
        result = entry.get("result") or {}
        proposal = entry.get("proposal") or {}
        matched = sum(owners[identity] == 1 for identity in identities.values())
        if not matched:
            status = "unverified"
        elif result.get("group_offer_reviews"):
            status = "quantity"
        elif matched != len(expected):
            status = "partial"
        elif (result.get("identity_inventory_verified", result.get("inventory_verified")) is not True
              or result.get("occupancy_scope") == "room_type"
              or entry.get("room_inventory") or proposal.get("changed") or proposal.get("review") or proposal.get("added")):
            status = "quantity"
        else:
            status = "matched"
        entry["room_match"] = {"status": status, "date": result.get("date"), "matched": matched,
                               "expected": len(expected), "excluded_offers": len(excluded)}


def item_checkin(url, identity):
    if not isinstance(url, str):
        return None
    try:
        start = parse_qs(urlsplit(url).query).get("startDate", [])
    except ValueError:
        return None
    day = valid_day(start[0]) if len(start) == 1 else None
    if day and day < date.max and dated_item_url(url, identity, day):
        return day
    return None


def observed_at(value):
    try:
        if not isinstance(value, str) or "T" not in value:
            return False
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def dated_bindings(result):
    """A receipt proves a named booking product on its source date, never a sale."""
    day = valid_day(result.get("date"))
    stamp = result.get("checked_at")
    if not day or day == date.max or not observed_at(stamp) or result.get("superseded"):
        return {}
    checks = _identity_checks(result)
    counts = Counter(normalize(c.get("room")) for c in checks)
    records = {}
    for check in checks:
        name = normalize(check.get("room"))
        identity = check.get("identity_item_key")
        if name and counts[name] == 1 and dated_item_url(check.get("source_url"), identity, day):
            records[name] = {"item_key": identity, "checked_at": stamp, "checkin": day.isoformat()}
            if check.get("sale_unit"):
                records[name]["sale_unit"] = check["sale_unit"]
    return records


def exact_catalog_products(catalog):
    """Only canonical, dated, individually identifiable room cards from the property's own catalog."""
    snapshot = catalog.get("snapshot") or {}
    stamp = catalog.get("checked_at")
    if not observed_at(stamp) or snapshot.get("strictRoomCards") is not True or snapshot.get("listingStable") is False:
        return {}
    cards = snapshot.get("roomCards") or []
    counts = Counter(item_key(c) for c in cards)
    names = Counter(normalize(c.get("title")) for c in cards)
    proofs = {}
    for card in partition(snapshot)["room"]:
        identity, name = item_key(card), normalize(card.get("title"))
        if (not name or counts[identity] != 1 or names[name] != 1 or not BOOKING_ITEM.fullmatch(identity)
                or card.get("schemaVersion") != 3 or card.get("unitEvidence") is not True
                or card.get("overnightEvidence") is not True):
            continue
        day = item_checkin(card.get("itemUrl"), identity)
        selected = snapshot.get("checkin_date")
        if day and (not selected or selected == day.isoformat()):
            proofs[name] = {"item_key": identity, "checked_at": stamp, "checkin": day.isoformat()}
    return proofs


def merge_catalog_proofs(target, records):
    changes = 0
    for name, record in records.items():
        previous = target.get(name) or {}
        if record["checked_at"] > previous.get("checked_at", ""):
            target[name] = record
            changes += 1
    return changes


def annotate_catalog_matches(entries, bindings, evidence, room_rules, inactive):
    """Retain identity across collection days without promoting a stored ID to dated observation."""
    owners = Counter()
    rows = []
    for entry in entries:
        key = entry["key"]
        result = entry.get("result") or {}
        rules = room_rules.get(entry["company_id"], {})
        blocked_ids = {identity for identity, rule in rules.items() if rule.get("mode") == "exclude"}
        blocked_ids.update(r.get("itemKey") for r in inactive.get(key, []))
        settling = entry.get("review_recollection_attempted") or entry.get("review_identity_attempted")
        pending = entry.get("review_recollection_pending") and not settling
        changed = entry.get("changed") or result.get("stale") and not result.get("parser_stale_only")
        blocked = bool(entry.get("archived") or result.get("superseded") or pending or changed and not settling)
        saved = bindings.get(key, {})
        current = dated_bindings(result) if not blocked else {}
        counts = Counter(map(normalize, entry["rooms"]))
        omitted = set(result.get("duplicate_rate_plans") or {}) | set(result.get("excluded_group_offers") or {})
        if expected_room_count(entry["rooms"], result) != len(set(entry["rooms"]) - omitted):
            omitted = set()
        catalog_titles = {}
        for group in (entry.get("item_groups") or {}).values():
            for card in group:
                catalog_titles.setdefault(card.get("itemKey"), set()).add(normalize(card.get("title")))
        candidates = {}
        # Count competing claims even if a different entry is waiting for recollection.
        for room in entry["rooms"]:
            if entry.get("archived") or room in omitted:
                continue
            name = normalize(room)
            saved_id = saved.get(name)
            direct = current.get(name, {})
            direct_id = direct.get("item_key")
            for identity in {v for v in (saved_id, direct_id) if isinstance(v, str)}:
                if isinstance(identity, str) and BOOKING_ITEM.fullmatch(identity) and identity not in blocked_ids:
                    owners[identity] += 1
            identity = saved_id or direct_id
            if (blocked or counts[name] != 1 or name in saved and not saved_id or not isinstance(identity, str)
                    or not BOOKING_ITEM.fullmatch(identity) or identity in blocked_ids
                    or saved_id and direct_id and saved_id != direct_id):
                continue
            proof = direct or evidence.get(key, {}).get(name, {})
            latest_titles = catalog_titles.get(identity)
            if (not direct and latest_titles and latest_titles != {name}
                    and (entry.get("items_checked_at") or "") >= proof.get("checked_at", "")):
                continue
            candidates[room] = (identity, proof if proof.get("item_key") == identity else {})
        rows.append((entry, candidates, len(entry["rooms"]) - len(omitted), len(omitted)))
    for entry, candidates, expected, excluded in rows:
        details = {room: {"item_key": identity, "source_checked_at": proof.get("checked_at"), "checkin": proof.get("checkin"),
                          **({"sale_unit": "exclusive_group"} if proof.get("sale_unit") == "exclusive_group" else {})}
                   for room, (identity, proof) in candidates.items() if owners[identity] == 1}
        seen = [p["source_checked_at"] for p in details.values() if observed_at(p["source_checked_at"])]
        matched = len(seen)
        if matched and matched == expected:
            status = "matched"
        elif expected and len(details) == expected:
            status = "registered"
        else:
            status = "partial" if details else "unverified"
        entry["catalog_match"] = {"status": status, "expected": expected, "matched": matched,
                                  "registered_only": len(details) - matched, "excluded_offers": excluded, "rooms": details,
                                  "source_checked_at": max(seen, default=None), "first_source_checked_at": min(seen, default=None)}
