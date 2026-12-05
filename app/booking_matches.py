"""Describe selected-date room identity independently of price and sales evidence."""
from collections import Counter
from urllib.parse import urlsplit

from booking_business import expected_room_count, valid_day
from booking_detail import dated_item_url
from room_classifier import item_key, normalize


def record_room_identities(checks, cards, snapshot):
    trusted = snapshot.get("listingStable") is True and snapshot.get("occupancy_evidence") == "verified"
    aliases = snapshot.get("roomAliases") or {}
    for check, card in zip(checks, cards):
        check["identity_item_key"] = None
        if not trusted:
            continue
        name = normalize(check["room"])
        bound = aliases.get(name)
        if isinstance(bound, dict):
            bound = bound.get("itemKey")
        if not card:
            detail = (snapshot.get("missingDetailChecks") or {}).get(check["room"], {})
            if bound and detail.get("identity_item_key") == bound:
                check["identity_item_key"] = bound
            continue
        product = item_key(card)
        if name == normalize(card.get("title")) or bound == product:
            check["identity_item_key"] = product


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
        checks = result.get("room_checks") or []
        reviewed_save = entry.get("review_recollection_pending") and entry.get("review_recollection_attempted")
        current = (day and not entry.get("archived") and not result.get("superseded")
                   and (reviewed_save or not (result.get("stale") or entry.get("changed")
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
                    verified = check.get("matched") is True and (bindings.get(normalize(name)) == identity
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
