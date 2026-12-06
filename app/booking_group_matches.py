"""Historical correspondence between explicitly numbered ranges and separate booking products."""
import hashlib
import json
import re
from collections import Counter, defaultdict

from booking_matches import exact_catalog_products
from room_classifier import grouped_room_inventory, normalize
from room_stays import BOOKING_ITEM

# Accept only a declared zone followed by its explicit, consistently lettered range.
_GROUP = re.compile(r"([A-Za-z]{1,4})\s*(?:사이트|존|구역)\s*[(（][^()（）]+[)）]")
_UNIT = re.compile(r"[A-Za-z]{1,4}\d{1,3}")
_MENTION = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,4}\d{1,3})(?![A-Za-z0-9])")
# Family/site descriptions in a bracketed zone are topology labels. Rate-plan labels are not.
_CARD = re.compile(r"(?:\[\s*([A-Za-z]{1,4})\s*(?:존|구역)(?:\s*-\s*(?:한|두|[1-9])\s*가족\s*사이트)?\s*\]\s*)?([A-Za-z]{1,4}\d{1,3})")


def group_units(name):
    zone = _GROUP.fullmatch(str(name).strip())
    inventory = grouped_room_inventory(name) if zone else None
    if not inventory:
        return ()
    units = tuple(unit.upper() for unit in inventory["units"])
    if all(_UNIT.fullmatch(unit) and unit.rstrip("0123456789") == zone[1].upper() for unit in units):
        return units
    return ()


def registered_signature(rooms):
    return hashlib.sha256(json.dumps(sorted(rooms), ensure_ascii=False).encode()).hexdigest()


def mentioned_units(title):
    hints = grouped_room_inventory(title)
    return {t.upper() for t in _MENTION.findall(title)} | {
        t.upper() for t in (hints or {}).get("units", ()) if _UNIT.fullmatch(t)}


def catalog_units(catalog):
    proofs = exact_catalog_products(catalog)
    candidates, mentions = {}, Counter()
    for card in (catalog.get("snapshot") or {}).get("roomCards") or ():
        title = card.get("title") or ""
        mentions.update(mentioned_units(title))
        tag = _CARD.fullmatch(title.strip())
        proof = proofs.get(normalize(title))
        if not tag or not proof or card.get("stayEvidence") or card.get("ratePlanEvidence") or card.get("stayMembers"):
            continue
        unit = tag[2].upper()
        if (not tag[1] or tag[1].upper() == unit.rstrip("0123456789")) and card.get("occupancyScope") != "room_type":
            candidates[unit] = proof
    return {unit: proof for unit, proof in candidates.items() if mentions[unit] == 1}


def blocked_ids(entry, rules, inactive):
    key, company = entry["key"], entry["company_id"]
    return {i for i, rule in rules.get(company, {}).items() if rule.get("mode") in {"exclude", "outside_manual_list"}} | {
        row.get("itemKey") for row in inactive.get(key, ())}


def ingest_group_catalogs(entries, catalogs, group_evidence, rules, inactive):
    """Select a single authentic catalog observation per entry; never union observations."""
    prepared, changes = {}, 0
    merchant_owners = defaultdict(set)
    for company, catalog in catalogs.items():
        for card in (catalog.get("snapshot") or {}).get("roomCards") or ():
            identity = card.get("itemKey")
            merchant = BOOKING_ITEM.fullmatch(identity) if isinstance(identity, str) else None
            if merchant:
                merchant_owners[merchant[1]].add(company)
    for entry in entries:
        names = entry["rooms"]
        ranges = {name: units for name in names if (units := group_units(name))}
        company, key = entry["company_id"], entry["key"]
        if not ranges or entry.get("archived") or company not in catalogs:
            continue
        if company not in prepared:
            prepared[company] = catalog_units(catalogs[company])
        available = prepared[company]
        blocked = blocked_ids(entry, rules, inactive)
        days = defaultdict(dict)
        for name, units in ranges.items():
            proofs = [available[unit] for unit in units if unit in available]
            if len(proofs) != len(units) or any(p["item_key"] in blocked for p in proofs):
                continue
            checkins = {p["checkin"] for p in proofs}
            merchants = {BOOKING_ITEM.fullmatch(p["item_key"])[1] for p in proofs}
            if len(checkins) == len(merchants) == 1:
                days[(checkins.pop(), merchants.pop())][name] = [p["item_key"] for p in proofs]
        if not days:
            continue
        # Multiple merchants or check-in dates within the property's matching groups are ambiguous.
        if len(days) != 1:
            continue
        ((checkin, merchant), groups), = days.items()
        if merchant_owners[merchant] != {company}:
            continue
        stamp = catalogs[company]["checked_at"]
        signature = registered_signature(names)
        previous = group_evidence.get(key) or {}
        if previous.get("signature") == signature:
            old_groups = previous["groups"]
            conflict = any(name in old_groups and old_groups[name] != products for name, products in groups.items())
            if conflict and stamp <= previous["checked_at"]:
                continue
            if not conflict and (len(groups), stamp) <= (len(old_groups), previous["checked_at"]):
                continue
        group_evidence[key] = dict(signature=signature, company_id=company, merchant=merchant,
                                   checked_at=stamp, checkin=checkin, groups=groups)
        changes += 1
    return changes


def annotate_group_matches(entries, group_evidence, bindings, rules, inactive):
    """Require unambiguous ownership across current active ranges, unit names and product IDs."""
    unit_owners, id_owners, group_ids = Counter(), set(), Counter()
    merchant_owners = defaultdict(set)
    for entry in entries:
        if entry.get("archived"):
            continue
        company, key = entry["company_id"], entry["key"]
        bound = bindings.get(key, {})
        for identity in bound.values():
            merchant = BOOKING_ITEM.fullmatch(identity) if isinstance(identity, str) else None
            if merchant:
                merchant_owners[merchant[1]].add(company)
        proof = group_evidence.get(key) or {}
        if proof.get("signature") == registered_signature(entry["rooms"]) and proof.get("company_id") == company:
            merchant_owners[proof["merchant"]].add(company)
            for ids in proof["groups"].values():
                group_ids.update(ids)
        for name in entry["rooms"]:
            unit_owners.update((company, unit) for unit in mentioned_units(name))
            if isinstance(identity := bound.get(normalize(name)), str):
                id_owners.add(identity)
        for check in (entry.get("result") or {}).get("room_checks") or ():
            if check.get("room") in entry["rooms"] and isinstance(check.get("identity_item_key"), str):
                id_owners.add(check["identity_item_key"])

    for entry in entries:
        company, key = entry["company_id"], entry["key"]
        ranges = {name: units for name in entry["rooms"] if (units := group_units(name))}
        if not ranges:
            entry.pop("catalog_group_match", None)
            continue
        proof = group_evidence.get(key) or {}
        groups = []
        result = entry.get("result") or {}
        attempted = entry.get("review_recollection_attempted") or entry.get("review_identity_attempted")
        pending = (entry.get("review_recollection_pending") or entry.get("changed")) and not attempted
        if (not entry.get("archived") and not pending and not result.get("superseded")
                and not (result.get("stale") and not result.get("parser_stale_only") and not attempted)
                and proof.get("company_id") == company and proof.get("signature") == registered_signature(entry["rooms"])
                and merchant_owners[proof["merchant"]] == {company}):
            excluded = blocked_ids(entry, rules, inactive)
            for name, units in ranges.items():
                ids = proof["groups"].get(name, [])
                if (len(units) != len(ids) or len(set(ids)) != len(ids) or
                        any(unit_owners[company, unit] != 1 for unit in units) or
                        any(i in excluded or i in id_owners or group_ids[i] != 1 for i in ids)):
                    continue
                groups.append(dict(room=name, checkin=proof["checkin"], checked_at=proof["checked_at"],
                                   units=[dict(unit=u, item_key=i) for u, i in zip(units, ids)]))
        entry["catalog_group_match"] = dict(status="matched" if len(groups) == len(ranges) else "partial" if groups else "unverified",
            matched_groups=len(groups), expected_groups=len(ranges), matched_units=sum(len(g["units"]) for g in groups),
            source_checked_at=proof.get("checked_at") if groups else None, groups=groups)
