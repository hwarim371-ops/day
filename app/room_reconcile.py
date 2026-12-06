"""Plan inventory changes for review, preserving evidence for absent units."""
import re
from collections import Counter
from difflib import SequenceMatcher

from room_classifier import classify, grouped_room_inventory, item_key, normalize, partition
from naver_room_booking_upgraded import choose_best_room_card, normalize_name, dated_sale_listing
from room_stays import BOOKING_ITEM, confirmed_sale, dated_item_url, stay_length


def stable_id(card):
    value = item_key(card)
    return value if value.startswith("product:") and len(value) > 8 else ""


def family(title):
    # Only an explicit numbered unit can be added to an existing homogeneous group.
    title = normalize(title)
    match = re.fullmatch(r"([a-z가-힣]+[-_]?)\d+(번|호|동|사이트)?", title)
    return (match.group(1), match.group(2)) if match else None


def exact_bindings(rooms, cards, rules, saved=None):
    allowed = partition({"roomCards": cards}, rules)["room"]
    counts = Counter(stable_id(c) for c in cards)
    bindings = {normalize(n): v for n, v in (saved or {}).items()
                if normalize(n) in {normalize(r) for r in rooms} and str(v).startswith("product:")}
    for name in rooms:
        key = normalize(name)
        matches = [c for c in allowed if normalize(c.get("title")) == key and stable_id(c)]
        if len(matches) == 1 and counts[stable_id(matches[0])] == 1:
            bindings[key] = stable_id(matches[0])
    return bindings


def rename_score(before, after):
    left, right = normalize(before), normalize(after)
    numbers = re.findall(r"\d+", left)
    if not numbers or numbers != re.findall(r"\d+", right):
        return 0
    unit = r"\d+(?:번|호|동|사이트)|(?:사이트|객실|글램핑|카라반)[-_]?\d+|[a-z][-_]?\d+"
    if not re.search(unit, left) or not re.search(unit, right):
        return 0
    # A site becoming glamping or a different tariff is not just a spelling change.
    for token in ("글램핑", "카라반", "독채", "노키즈", "파쇄석만"):
        if (token in left) != (token in right):
            return 0
    return SequenceMatcher(None, left, right).ratio()


def plan_changes(rooms, snapshot, rules, bindings, *, manual=False, split=False,
                 other_item_keys=(), automatic=False, inactive=(), withdrawn=None, captured=None):
    captured = captured or {}
    groups = partition(snapshot, rules)
    raw = snapshot.get("roomCards", [])
    counts = Counter(stable_id(c) for c in raw)
    titles = Counter(normalize(c.get("title")) for c in groups["room"])
    eligible = {stable_id(c): c for c in groups["room"]
                if stable_id(c) and counts[stable_id(c)] == 1 and titles[normalize(c.get("title"))] == 1
                and c.get("schemaVersion") == 3 and c.get("unitEvidence") and c.get("overnightEvidence")}
    renamed, noise, missing, matched = [], [], [], []
    next_rooms = []
    used = set()
    for name in rooms:
        key = normalize(name)
        bound = bindings.get(key)
        if key in captured:
            target, _ = choose_best_room_card(normalize_name(name), groups["room"], [], [], captured)
            if counts[captured[key]["itemKey"]] > 1:
                target = None
        else:
            exact = [c for c in groups["room"] if normalize(c.get("title")) == key]
            target = eligible.get(bound) if bound else None
            if target is None and len(exact) == 1:
                target = exact[0]
            if target is None:
                target, _ = choose_best_room_card(normalize_name(name), groups["room"], [],
                                                 [normalize_name(n) for n in rooms])
        excluded = [c for c in groups["excluded"] if normalize(c.get("title")) == key]
        if target is not None and item_key(target) not in used:
            used.add(item_key(target))
            matched.append(target)
            title = target["title"].strip()
            if key not in captured and title != name and bound and target is eligible.get(bound):
                renamed.append({"before": name, "after": title, "itemKey": bound})
                next_rooms.append(name if manual else title)
            else:
                next_rooms.append(name)
        elif excluded and not manual and not grouped_room_inventory(name):
            noise.append({"title": name, "reason": excluded[0]["reason"]})
        else:
            next_rooms.append(name)
            missing.append(name)
    added = [c for c in groups["room"] if item_key(c) not in used and item_key(c) not in other_item_keys]
    inferred = {}
    if automatic and snapshot.get("listingStable") is True:
        for name in list(missing):
            if normalize(name) in captured:
                continue
            candidates = sorted([(rename_score(name, c["title"]), stable_id(c), c) for c in added
                                 if stable_id(c) in eligible], key=lambda v: v[0], reverse=True)
            if not candidates or candidates[0][0] < .88:
                continue
            score, identity, target = candidates[0]
            if len(candidates) > 1 and score - candidates[1][0] < .08:
                continue
            if any(rename_score(other, target["title"]) >= score - .08 for other in missing if other != name):
                continue
            title = target["title"].strip()
            renamed.append({"before": name, "after": title, "itemKey": identity, "basis": "numbered_name"})
            next_rooms[next_rooms.index(name)] = name if manual else title
            inferred[normalize(name if manual else title)] = identity
            missing.remove(name)
            matched.append(target)
            used.add(identity)
            added.remove(target)

    restored, remaining_inactive = [], []
    for record in inactive:
        name = record["title"]
        target = eligible.get(record.get("itemKey"))
        if target is None and record.get("reason") != "verified_listing_absence":
            matches = [c for c in eligible.values() if normalize(c["title"]) == normalize(name)]
            target = matches[0] if len(matches) == 1 else None
        if automatic and target is not None and stable_id(target) not in used and stable_id(target) not in other_item_keys:
            title = name if manual else target["title"].strip()
            next_rooms.insert(min(record.get("index", len(next_rooms)), len(next_rooms)), title)
            inferred[normalize(title)] = stable_id(target)
            restored.append(name)
            used.add(stable_id(target))
            if target in added:
                added.remove(target)
        else:
            remaining_inactive.append(record)

    inactive_new = []
    # A healthy, twice-confirmed listing can shrink; never empty or rapidly drain a DB.
    baseline = len(rooms) + len(inactive)
    unverified_stays = any(c.get("stayEvidence") and c.get("availabilityState") == "unknown"
                           for c in groups["room"])
    healthy = (automatic and snapshot.get("listingStable") is True and missing and not unverified_stays
               and not added and not groups["review"] and len(matched) >= 2 and len(eligible) == len(groups["room"]))
    within_limit = (len(remaining_inactive) + len(missing)) / max(baseline, 1) <= .25
    ids = [bindings.get(normalize(name), "") for name in missing]
    check_withdrawals = (healthy and not within_limit and not manual and not split
                         and len(missing) / max(len(rooms), 1) <= .25
                         and len(set(ids)) == len(missing) and all(ids))
    verified_withdrawal = check_withdrawals and all((withdrawn or {}).get(identity) for identity in ids)
    if healthy and (within_limit or verified_withdrawal):
        inactive_new = [{"title": name, "itemKey": identity, "index": rooms.index(name),
                         "reason": "verified_listing_absence" if verified_withdrawal else "stable_listing_absence",
                         **({"evidence": withdrawn[identity]} if verified_withdrawal else {})}
                        for name, identity in zip(missing, ids)]
        next_rooms = [name for name in next_rooms if name not in missing]
        remaining_inactive.extend(inactive_new)
        missing = []
    numbered = [family(c["title"]) for c in matched]
    common = numbered[0] if numbered and all(f == numbered[0] for f in numbered) else None
    prices = [c.get("priceAmount") for c in matched]
    common_price = prices[0] if prices and all(isinstance(p, (int, float)) and p > 0 and p == prices[0] for p in prices) else None
    safe_additions = (not manual and not split and not missing and not groups["review"]
                      and common is not None and common_price is not None and snapshot.get("listingStable") is True)
    unresolved_ids = {normalize(record["title"]) for record in remaining_inactive
                      if record.get("reason") == "verified_listing_absence"}
    accepted = [c for c in added if normalize(c["title"]) not in unresolved_ids and safe_additions and family(c["title"]) == common
                and c.get("schemaVersion") == 3 and c.get("unitEvidence")
                and c.get("overnightEvidence") and stable_id(c) in eligible and c.get("priceAmount") == common_price]
    # Even one ambiguous new product could be an alternative tariff for the same unit.
    if len(accepted) != len(added):
        accepted = []
    if not manual:
        next_rooms.extend(c["title"].strip() for c in accepted)
    if not next_rooms or len({normalize(n) for n in next_rooms}) != len(next_rooms):
        next_rooms = list(rooms)
        accepted = []
    uncertain_new = [c["title"] for c in added if c not in accepted] if not manual else []
    automatic_exclusions = [c for c in groups["excluded"] if c["mode"] != "exclude"]
    selected_exclusions = [c for c in groups["excluded"] if c["mode"] == "exclude"]
    reasons = []
    if renamed:
        reasons.append(f"객실명 변경 {len(renamed)}개" + (" · 직접 지정한 이름 유지" if manual else ""))
    if accepted:
        reasons.append(f"동일 유형 신규 객실 {len(accepted)}개")
    if noise:
        reasons.append(f"DB 비객실 후보 {len(noise)}개")
    if inactive_new:
        reasons.append(f"현재 판매목록 미노출 {len(inactive_new)}개 · DB 제외 후보")
    if verified_withdrawal:
        reasons.append("날짜 미지정 목록 미노출 · 날짜 지정/미지정 상세가 업체 목록으로 돌아감")
    elif check_withdrawals:
        reasons.append("기존 보관 수와 합산한 자동 보관 한도 초과 · 상품별 날짜 미지정 판매목록·상세 확인 필요")
    if restored:
        reasons.append(f"다시 판매되는 객실 {len(restored)}개 · DB 추가 후보")
    if automatic_exclusions:
        reasons.append(f"공지·혜택·비숙박 {len(automatic_exclusions)}개 제외")
    if selected_exclusions:
        reasons.append(f"지정 목록 밖·사용자 제외 {len(selected_exclusions)}개")
    if missing:
        label = "수집 화면 불완전" if snapshot.get("listingStable") is False or not raw else "이름·판매 여부 확인"
        reasons.append(f"{label} {len(missing)}개 · DB 유지")
    if uncertain_new:
        reasons.append(f"신규·분류·금액 확인 {len(uncertain_new)}개")
    if groups["review"]:
        reasons.append(f"상품 판별 확인 {len(groups['review'])}개")
    next_bindings = exact_bindings(next_rooms, raw, rules, bindings)
    next_bindings.update(inferred)
    for key, alias in captured.items():
        if alias["itemKey"]:
            next_bindings[key] = alias["itemKey"]
        else:
            next_bindings.pop(key, None)
    return {"rooms": next_rooms, "renamed": renamed, "added": [c["title"] for c in accepted],
            "inactive_new": inactive_new, "inactive": remaining_inactive, "restored": restored,
            "identity_changed": bool(inferred),
            "withdrawal_candidates": ids if check_withdrawals and not verified_withdrawal else [],
            "excluded_db": noise, "missing": missing, "uncertain_new": uncertain_new,
            "excluded_count": len(groups["excluded"]), "review_count": len(groups["review"]),
            "automatic_exclusions": len(automatic_exclusions), "selected_exclusions": len(selected_exclusions),
            "summary": " / ".join(reasons) or "객실 구성 동일", "manual": manual,
            "changed": next_rooms != rooms, "bindings": next_bindings}


def catalog_signature(snapshot):
    return sorted((item_key(c), str(c.get("title", "")), bool(c.get("unitEvidence")),
                   bool(c.get("overnightEvidence")), str(c.get("priceAmount")), classify(c)[0])
                  for c in snapshot.get("roomCards", []))


def verified_room_patch(entry, snapshot, plan, rules, old_bindings, checkin, inactive=()):
    """Build a reproducible correction receipt from one selected-date listing."""
    restoring = bool(plan["restored"])
    if (not plan["changed"] or not (plan["renamed"] or plan["added"] or restoring)
            or any(plan[field] for field in ("missing", "review_count", "uncertain_new", "excluded_db", "inactive_new"))
            or (restoring and (plan["renamed"] or plan["added"])) or (plan["identity_changed"] and not restoring)
            or snapshot.get("occupancy_evidence") != "verified"):
        return None
    # Only an existing product identity authorizes a rename. Similar titles can
    # still help matching, but must never move a user's label or unit price.
    if any(r.get("basis") or old_bindings.get(normalize(r["before"])) != r["itemKey"] for r in plan["renamed"]):
        return None
    known = set(old_bindings.values())
    merchants = {match[1] for identity in known if (match := BOOKING_ITEM.fullmatch(identity))}
    if not dated_sale_listing(snapshot, entry.company_id, merchants, checkin, 1, known, set()):
        return None
    cards = partition(snapshot, rules)["room"]
    by_name = {normalize(c.get("title")): c for c in cards}
    if (len(cards) != len(by_name) or len(cards) != len(plan["rooms"])
            or len({item_key(c) for c in cards}) != len(cards)):
        return None
    for name in plan["rooms"]:
        card = by_name.get(normalize(name))
        if (not card or card.get("schemaVersion") != 3 or card.get("unitEvidence") is not True
                or card.get("overnightEvidence") is not True or card.get("occupancyScope") == "room_type"
                or card.get("stayEvidence") or card.get("ratePlanEvidence") or grouped_room_inventory(name)
                or stay_length(card) != 1 or card.get("detailAvailability") in {"restricted", "conflict"}
                or not dated_item_url(card.get("itemUrl"), item_key(card), checkin)
                or not (card.get("availabilityState") == "available" and card.get("availabilityEvidence") is True
                        or card.get("availabilityState") == "closed" and confirmed_sale(card, checkin))):
            return None
    restored = []
    if restoring:
        for name in entry.rooms:
            key = normalize(name)
            identity = item_key(by_name[key])
            if plan["bindings"].get(key) != identity or (key in old_bindings and old_bindings[key] != identity):
                return None
        by_id = Counter(record.get("itemKey") for record in inactive)
        include_titles = Counter(normalize(rule.get("title")) for rule in rules.values() if rule.get("mode") == "include")
        for name in plan["restored"]:
            original = [record for record in inactive if normalize(record["title"]) == normalize(name)]
            card = by_name.get(normalize(name))
            identity = item_key(card) if card else None
            rule = rules.get(identity, {})
            if (len(original) != 1 or not identity or by_id[identity] != 1 or original[0].get("itemKey") != identity
                    or original[0].get("reason") not in {"stable_listing_absence", "verified_listing_absence"}
                    or original[0]["title"] != name or card["title"] != name or rule.get("title") != name
                    or rule.get("mode") != "include" or include_titles[normalize(name)] != 1
                    or classify(card)[0] != "room"):
                return None
            restored.append({"title": name, "item_key": identity})
        restored_ids = {r["item_key"] for r in restored}
        if (len(restored_ids) != len(restored)
                or [r for r in inactive if r.get("itemKey") not in restored_ids] != plan["inactive"]
                or [name for name in plan["rooms"] if name not in plan["restored"]] != entry.rooms):
            return None
    return {"source_url": snapshot["url"], "before_count": len(entry.rooms), "after_count": len(plan["rooms"]),
            "restored": restored,
            "renamed": [{"before": r["before"], "after": r["after"], "item_key": r["itemKey"]} for r in plan["renamed"]],
            "added": [{"title": name, "item_key": item_key(by_name[normalize(name)])} for name in plan["added"]]}
