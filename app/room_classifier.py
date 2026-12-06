"""Classify sale items, not every piece of text on the room page."""
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit

PARSER_VERSION = "room-items-10"
MANUAL_SCOPE_REASON = "수기 등록 목록 밖 · 이 분류의 집계 제외"
USER_EXCLUSION_REASON = "사용자가 제외한 상품"

_PROMOTION = re.compile(r"쿠폰|프로모션|이벤트|할인|혜택|특가")
_PROMO_PREFIX = re.compile(r"^\[([^\[\]]+)\]\s*")
_NUMBERED_SLOT = re.compile(r"(?:(?:사이트|객실|글램핑|카라반|텐트|캐빈)[-_]?\d+|[a-z가-힣]+[-_]\d+|\d+(?:번|호|동))$")
_BOOKING_PRODUCT = re.compile(r"product:(/booking/\d+/bizes/\d+)/items/\d+")
_PLACE_INTRO = re.compile(r"/accommodation/\d+/room/(\d+)")
_NUMBERED_RANGE = re.compile(
    r"(?<![\w])(?P<prefix>[a-zA-Z]{1,4})?(?P<join>[-_ ]?)"
    r"(?P<start>\d{1,3})\s*[~～〜–—-]\s*"
    r"(?:(?P<end_prefix>[a-zA-Z]{1,4})(?P<end_join>[-_ ]?))?"
    r"(?P<end>\d{1,3})(?P<suffix>번|호|동|사이트)?(?![\w])")
_NUMBERED_LIST = re.compile(
    r"(?P<prefix>.*(?:사이트|객실|글램핑|카라반|캐빈|방갈로))\s*"
    r"(?P<numbers>\d{1,3}(?:\s*[,，]\s*\d{1,3}){1,19})(?P<suffix>번|호|동)?")


def grouped_room_inventory(title):
    """Return explicit room numbers as review hints, never observed inventory.

    ``A 사이트 (A1-A6)`` or ``캐빈 3,4`` may name several units or a combined
    rental. The numbers help the owner check the DB, but do not establish the
    actual physical unit count, availability, or price on their own.
    """
    title = str(title or "").strip()
    numbered_list = _NUMBERED_LIST.fullmatch(title)
    if numbered_list:
        tokens = re.split(r"\s*[,，]\s*", numbered_list["numbers"])
        numbers = [int(token) for token in tokens]
        padded = any(token.startswith("0") for token in tokens)
        if (not all(number > 0 for number in numbers) or len(set(numbers)) != len(numbers)
                or padded and len({len(token) for token in tokens}) != 1
                or not numbered_list["suffix"] and re.fullmatch(r"\d{1,3}(?:,\d{3})+", numbered_list["numbers"])):
            return None
        units = [numbered_list["prefix"].rstrip() + token + (numbered_list["suffix"] or "") for token in tokens]
        return {"units": units, "count": len(units), "range": numbered_list["numbers"]}
    matches = list(_NUMBERED_RANGE.finditer(title))
    if len(matches) != 1:
        return None
    match = matches[0]
    prefix, other = match["prefix"] or "", match["end_prefix"] or ""
    if other and prefix.casefold() != other.casefold():
        return None
    if other and match["join"] != match["end_join"]:
        return None
    # Unlettered ranges require a room/site label or an explicit unit suffix.
    # Never interpret people, nights, dimensions, dates, or prices as inventory.
    before, after = title[:match.start()], title[match.end():]
    if re.search(r"[a-zA-Z][-_]?\d", before + " " + after):
        return None
    if re.match(r"\s*[,/;&~～〜–—-]\s*(?:[a-zA-Z][-_]?)?\d", after):
        return None
    if re.match(r"\s*(?:인|명|박|일|월|년|원|만원|시간|시|평|㎡|m[²2]?|%|개|kg|cm)(?:\b|$)", after, re.I):
        return None
    if not prefix and not match["suffix"]:
        labelled_parenthesis = (re.search(r"(?:사이트|객실|글램핑|카라반|캐빈|방갈로)\s*[（(]\s*$", before)
                                and re.match(r"\s*[)）]", after))
        if not labelled_parenthesis:
            return None
    start, end = int(match["start"]), int(match["end"])
    if not 1 <= start < end or end - start >= 200:
        return None
    padded = match["start"].startswith("0") or match["end"].startswith("0")
    if padded and len(match["start"]) != len(match["end"]):
        return None
    width = len(match["start"]) if padded else 0
    join = match["join"] if prefix else ""
    suffix = match["suffix"] or ""
    units = [f"{prefix}{join}{str(n).zfill(width)}{suffix}" for n in range(start, end + 1)]
    return {"units": units, "count": len(units), "range": match.group(0)}


def normalize(value):
    return re.sub(r"\s+|\u200b", "", str(value or "")).casefold()


def item_key(card):
    return card.get("itemKey") or "name:" + normalize(card.get("title"))


def non_booking_card(card):
    try:
        link = urlsplit(str(card.get("itemUrl") or ""))
    except ValueError:
        return ""
    intro = _PLACE_INTRO.fullmatch(link.path)
    if (link.hostname in {"m.place.naver.com", "place.naver.com"} and intro
            and parse_qs(link.query).get("reviewItem") == [intro[1]]):
        return "예약 상품과 별개인 네이버 장소 소개 카드"
    text = str(card.get("text", ""))
    if not card.get("itemUrl") and item_key(card).startswith("name:") and not card.get("statusLabels"):
        if (not card.get("overnightEvidence")
                and re.search(r"(?:^|\n)\s*\d{4}년\s*\d{1,2}월\s*\d{1,2}일\s*[월화수목금토일]요일\s*(?:\n|$)", text)
                and re.search(r"(?:^|\n)\s*이미지\s*수\s*\n\s*\d+", text)):
            return "예약 상품과 별개인 방문 후기 카드"
        if (normalize(card.get("title")) == "사이트정보" and re.match(r"^\s*사이트\s*정보\s*[:：]", text)
                and card.get("priceAmount") is None and not card.get("availabilityEvidence") and not card.get("reserved")
                and card.get("availabilityState") not in {"available", "closed"}):
            return "판매 정보가 없는 캠핑장 소개 카드"
    return ""


def classify(card, rules=None):
    title = str(card.get("title", "")).strip()
    key = normalize(title)
    rule = (rules or {}).get(item_key(card), {})
    if rule.get("mode") == "exclude":
        return "excluded", USER_EXCLUSION_REASON
    if rule.get("mode") == "outside_manual_list":
        return "excluded", MANUAL_SCOPE_REASON
    category = non_booking_card(card)
    if category:
        return "excluded", category
    if not key:
        return "review", "상품명 확인 불가"
    grouped = grouped_room_inventory(title)
    if rule.get("mode") == "include" and not grouped:
        return "room", "사용자가 객실로 확인한 상품"
    if re.search(r"공지|필독|이용안내|예약안내|안내사항|이용규칙|이용수칙|유의사항|주의사항|환불규정|배치도|오시는길|문의|상담|알림받기|더보기|\*{2,}", key):
        return "excluded", "공지·안내·문의·혜택 상품"
    if re.fullmatch(r"예약(?:하기|가능)?|상세보기|펼쳐보기|접기|날짜선택|사진(?:보기)?|리뷰(?:보기)?|공유|찜하기", key):
        return "excluded", "객실이 아닌 화면 버튼"
    if re.search(r"데이유즈|dayuse|당일(?:치기|이용|캠크닉|피크닉)|당일권|숙박불가|비숙박|캠크닉|피크닉|시간이용|이용권|입장권|오전권|오후권|바베큐장|바비큐장|캠핑식당", key):
        return "excluded", "숙박 객실이 아닌 당일·시간제 이용 상품"
    if re.fullmatch(r"(?:단독사용|개별|공용|추가)*(?:샤워실|화장실|개수대|주차권|주차비|장작|숯|바비큐세트|바베큐세트)(?:이용|대여|추가|만)?", key):
        return "excluded", "객실이 아닌 부대시설·추가 상품"
    if _PROMOTION.search(key):
        # A promotion on a numbered room is not a separate coupon product.
        named_unit = re.search(r"(?:사이트|객실|글램핑|카라반|텐트|동|호)\s*[-_]?\s*\d+|[a-z가-힣]+[-_]\d+|\d+\s*(?:번|호|동)(?:\b|$)", title, re.I)
        if not (named_unit and card.get("unitEvidence") and card.get("overnightEvidence")
                and str(card.get("itemKey", "")).startswith("product:")):
            if named_unit or (card.get("overnightEvidence") and re.search(r"사이트|객실|글램핑|카라반|펜션", title)):
                return "review", "할인 객실인지 독립 혜택 상품인지 확인 필요"
            return "excluded", "독립 이벤트·쿠폰·혜택 안내"
    if re.match(r"^(?:캠핑사이트|글램핑|카라반|펜션|방갈로|객실)?[,，]?(?:기준|최대)\d+인", key):
        return "excluded", "상품명이 아닌 객실 사양 설명"
    if grouped:
        return "review", f"객실 번호 {grouped['count']}개가 함께 표시됨 · 개별 객실 수·예약·금액 확인 필요"
    if re.search(r"공사중|운영중단|운영중지|준비중|오픈예정|전체이용|전체대관|[a-z]~[a-z]구역|구역\d+박예약", key):
        return "review", "공사·묶음·대체 상품 여부 확인 필요"
    text = str(card.get("text", ""))
    if re.search(r"(?:^|\n)\s*(?:데이유즈|day\s*use)\s*(?:\n|$)|\d+\s*시간\s*이용", text, re.I):
        return "excluded", "시간 단위로 이용하는 비숙박 상품"
    if card.get("schemaVersion") == 3 and not card.get("unitEvidence"):
        return "review", "개별 판매 항목 근거 부족"
    if card.get("schemaVersion") == 3 and not card.get("overnightEvidence"):
        return "review", "숙박·캠핑사이트 근거 부족"
    return "room", "개별 객실 상품 확인"


def _identity(card, title):
    product = _BOOKING_PRODUCT.fullmatch(item_key(card))
    if not (product and card.get("schemaVersion") == 3 and card.get("unitEvidence")
            and card.get("overnightEvidence")):
        return None
    # The listing can truncate parenthesized amenities; require the whole numbered
    # room name, not just a number or a fuzzy match.
    if card.get("stayMembers") or re.search(r"\d+\s*박", title) or re.search(r"최소\s*[2-9]\d*\s*박|최소\s*1\d+\s*박", str(card.get("text", ""))):
        return None
    slot, _, description = title.partition("(")
    slot = normalize(slot)
    if not _NUMBERED_SLOT.search(slot):
        return None
    return (product.group(1), slot), normalize(description).rstrip(")")


def _package_specs(card):
    if (card.get("schemaVersion") != 3 or not card.get("unitEvidence")
            or not card.get("overnightEvidence") or card.get("stayMembers")):
        return None
    # Use the provider's structured specification lines, never sales copy or just an equal price.
    lines = [normalize(line) for line in str(card.get("text", "")).splitlines()]
    capacity = [line for line in lines if re.fullmatch(r"[^,]+,기준\d+인\(최대\d+인\)", line)]
    layout = [line for line in lines if re.fullmatch(r"침실\d+,침대\d+,욕실\d+,최소1박", line)]
    if len(capacity) == len(layout) == 1:
        return capacity[0], layout[0]
    return None


def _package_state(card):
    state = card.get("availabilityState")
    if state in {"unknown", "not_operating"}:
        return "unknown"
    closed = state == "closed" or card.get("reserved") is True
    available = state == "available" or card.get("availabilityEvidence") is True
    if available == closed:
        return "unknown"
    return "available" if available else "closed"


def _package_options(cards):
    standards, offers = defaultdict(list), defaultdict(list)
    for card in cards:
        if card["decision"] != "room" and card["reason"] != "할인 객실인지 독립 혜택 상품인지 확인 필요":
            continue
        product = _BOOKING_PRODUCT.fullmatch(card["itemKey"])
        specs = _package_specs(card)
        if not product or not specs:
            continue
        name, _, detail = card["title"].replace("：", ":").partition(":")
        prefix = _PROMO_PREFIX.match(name)
        if prefix:
            if (card["mode"] != "auto" or not re.search(r"(?<![a-z])(?:pkg|package)(?![a-z])|패키지", prefix[1], re.I)
                    or re.search(r"\d+\s*박|당일|대실", prefix[1]) or detail):
                continue
            name = name[prefix.end():]
            group = offers
        else:
            if card["decision"] != "room" or re.search(r"\d+\s*(?:호|동|번)|\d+\s*[-~]\s*\d+", detail):
                continue
            group = standards
        name = normalize(name)
        if not re.fullmatch(r"[가-힣a-z][가-힣a-z0-9-]*(?:카라반|글램핑|캐빈|객실|룸|빌라|코티지|방갈로)", name):
            continue
        group[(product[1], name)].append((card, specs))
    decisions = {}
    for identity, packages in offers.items():
        if len(standards[identity]) != 1:
            continue
        original, specs = standards[identity][0]
        matching = [card for card, shape in packages if shape == specs]
        if not matching:
            continue
        plans = [original, *matching]
        evidence = [{"itemKey": card["itemKey"], "title": card["title"], "state": _package_state(card)}
                    for card in plans]
        states = [plan["state"] for plan in evidence]
        state = "available" if "available" in states else "closed" if all(v == "closed" for v in states) else "unknown"
        original.update(occupancyScope="room_type", ratePlanEvidence=evidence, saleConfirmed=False,
                        availabilityState=state, reserved=state == "closed", availabilityEvidence=state == "available")
        if state != "closed":
            original["statusLabels"] = []
        for card in matching:
            decisions[card["itemKey"]] = "excluded", "같은 객실형의 패키지 요금제 · 판매상태는 기본형과 함께 확인"
    return decisions


def _promotion_exclusions(cards):
    standard = defaultdict(list)
    glamping_storefronts = set()
    for card in cards:
        if card["decision"] != "room" or _PROMOTION.search(card["title"]):
            continue
        identity = _identity(card, card["title"])
        if identity is None:
            continue
        unit, description = identity
        standard[unit].append((card, description))
        if "글램핑" in unit[1]:
            glamping_storefronts.add(unit[0])
    excluded = {}
    for card in cards:
        if card["mode"] != "auto" or card["decision"] == "excluded":
            continue
        title = card["title"].strip()
        prefix = _PROMO_PREFIX.match(title)
        if prefix and _PROMOTION.search(prefix[1]) and not re.search(r"\d+\s*박", prefix[1]):
            identity = _identity(card, title[prefix.end():])
            if identity is not None:
                unit, description = identity
                originals = standard[unit]
                if len(originals) == 1:
                    original, detail = originals[0]
                    same_detail = description.startswith(detail) or detail.startswith(description)
                    if same_detail:
                        # A closed promotional offer is not a sold room. If only
                        # the promotion appears open, don't assert occupancy either.
                        conflict = ((card.get("availabilityEvidence") is True or card.get("availabilityState") == "available") and
                                    (original.get("reserved") is True or original.get("availabilityState") == "closed"))
                        excluded[card["itemKey"]] = (
                            ("review", "기존 객실과 할인 상품의 예약 상태가 달라 확인 필요") if conflict else
                            ("excluded", "같은 번호의 기존 객실에 붙은 할인 상품 · 중복 제외")
                        )
                        continue
        key = normalize(title)
        product = _BOOKING_PRODUCT.fullmatch(card["itemKey"])
        if (card["decision"] == "review" and product and product.group(1) in glamping_storefronts
                and "수험생" in key and "할인" in key and "수험표필수" in key and "글램핑" in key
                and not _NUMBERED_SLOT.search(key.split("(", 1)[0])):
            excluded[card["itemKey"]] = "excluded", "동 번호가 없는 수험표 필수 할인 상품 · 객실 수에서 제외"
    return excluded


def _long_stay_options(cards):
    """Detect a named unit sold again as a long-stay offer in the same storefront."""
    standard, offers = defaultdict(list), defaultdict(list)
    for card in cards:
        product = _BOOKING_PRODUCT.fullmatch(card["itemKey"])
        if (not product or card["decision"] == "excluded" or card.get("schemaVersion") != 3
                or not card.get("unitEvidence") or not card.get("overnightEvidence") or card.get("stayMembers")):
            continue
        name = card["title"].strip()
        prefix = _PROMO_PREFIX.match(name)
        if prefix and normalize(prefix[1]) != "연박특가":
            continue
        unit = normalize(name[prefix.end():] if prefix else name)
        if not re.fullmatch(r"\d+번[가-힣a-z0-9_-]*(?:룸|객실|글램핑|카라반|캐빈|방갈로|사이트)", unit):
            continue
        if not prefix and card["decision"] != "room":
            continue
        capacity = [normalize(line) for line in str(card.get("text", "")).splitlines()
                    if re.fullmatch(r"[^,]+,기준\d+인\(최대\d+인\)", normalize(line))]
        (offers if prefix else standard)[(product[1], unit)].append((card, capacity))

    decisions = {}
    for key, variants in offers.items():
        originals = standard[key]
        if not originals:
            continue
        for card, capacity in variants:
            if len(originals) != 1 or not capacity or originals[0][1] != capacity:
                decisions[card["itemKey"]] = "review", "같은 번호의 연박특가 · 객실 수 중복 여부 확인 필요"
                continue
            original = originals[0][0]
            if _package_state(original) != "available" and _package_state(card) != "closed":
                decisions[card["itemKey"]] = "review", "같은 객실의 연박특가 · 예약 상태가 달라 확인 필요"
                continue
            card["duplicateRoomItem"] = original["itemKey"]
            decisions[card["itemKey"]] = "excluded", "같은 번호·이름·정원의 객실에 붙은 연박특가 · 중복 제외"
    return decisions


def partition(snapshot, rules=None):
    cards = []
    seen = set()
    for raw in snapshot.get("roomCards", []):
        key = item_key(raw)
        if key in seen:
            continue
        seen.add(key)
        decision, reason = classify(raw, rules)
        grouped = grouped_room_inventory(raw.get("title"))
        inventory = ({"inventoryUnits": grouped["units"], "inventoryUnitCount": grouped["count"],
                      "inventoryEvidence": "name_range"} if grouped else {})
        clean = {name: value for name, value in raw.items()
                 if name not in {"inventoryUnits", "inventoryUnitCount", "inventoryEvidence", "duplicateRoomItem"}}
        cards.append({**clean, **inventory, "title": str(raw.get("title", "")), "itemKey": key,
                      "decision": decision, "reason": reason,
                      "mode": (rules or {}).get(key, {}).get("mode", "auto")})
    decisions = _promotion_exclusions(cards)
    decisions.update(_package_options(cards))
    decisions.update(_long_stay_options(cards))
    result = {"room": [], "excluded": [], "review": []}
    for card in cards:
        if card["itemKey"] in decisions:
            card["decision"], card["reason"] = decisions[card["itemKey"]]
        result[card["decision"]].append(card)
    return result


def filtered_snapshot(snapshot, rules=None):
    groups = partition(snapshot, rules)
    # Generic page-text matching would reintroduce notices and unrelated room mentions.
    return {**snapshot, "roomCards": groups["room"], "candidates": [], "strictRoomCards": True}, groups
