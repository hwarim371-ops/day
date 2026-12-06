"""Resolve stay-length tariffs into one physical unit, with dated evidence."""
import copy
import re
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse, urlsplit

from room_classifier import classify, grouped_room_inventory, item_key, normalize

STAY_TAG = re.compile(r"[\[(]\s*(\d+)\s*박(?:\s*전용)?\s*[\])]")
NUMBERED_UNIT = re.compile(r"(?:사이트|객실|글램핑|카라반|캐빈)\s*[-_]?\s*\d+|[a-z가-힣]+[-_]\d+|\d+\s*(?:번|호|동)", re.I)
MAX_NIGHTS = 7
BOOKING_LIST = re.compile(r"(/booking/\d+/bizes/\d+)(/items)?/?")
BOOKING_ITEM = re.compile(r"product:(/booking/\d+/bizes/\d+)/items/\d+")
BOOKING_CLOSED_LABELS = {"마감", "예약마감"}
CONFIRMED_SALE_LABELS = {"예매완료", "예약완료", "판매완료", "매진"}
DETAIL_NON_OPERATING = {"휴무", "휴장", "미운영", "운영중단", "운영중지"}
DETAIL_UNAVAILABLE = {"판매중지", "예약불가", "예약접수종료", "예약접수마감", "판매종료"}

WEATHER_CLOSURE = re.compile(r"(?:오늘|당일)?(?:우천|폭우|호우|강풍|폭설|태풍|기상악화|악천후)"
                            r"(?:(?:으)?로(?:인한|인해)?|때문에)?(?:임시)?(?:휴장|휴무|미운영|운영중단|운영중지|예약중단)")


def dated_item_url(url, identity, checkin):
    if not isinstance(url, str) or not isinstance(identity, str) or not BOOKING_ITEM.fullmatch(identity):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    params = parse_qs(parsed.query)
    return (parsed.scheme == "https" and parsed.netloc in {"booking.naver.com", "m.booking.naver.com"}
            and "product:" + parsed.path == identity
            and params.get("startDate") == [checkin.isoformat()]
            and params.get("endDate") == [(checkin + timedelta(days=1)).isoformat()])


def booking_closed_label(card, checkin):
    """Return the operator's booking-complete indicator for one dated sales item."""
    if (not card or not isinstance(checkin, date) or checkin == date.max or card.get("schemaVersion") != 3
            or card.get("unitEvidence") is not True or card.get("overnightEvidence") is not True
            or card.get("stayEvidence") or card.get("ratePlanEvidence") or card.get("occupancyScope") == "room_type"
            or grouped_room_inventory(card.get("title")) or stay_length(card) != 1
            or card.get("availabilityState") not in {None, "closed"} or card.get("availabilityEvidence") is True
            or card.get("detailAvailability") in {"restricted", "conflict"}
            or not dated_item_url(card.get("itemUrl"), card.get("itemKey"), checkin)):
        return None
    raw = list(card.get("statusLabels") or [])
    if card.get("detailCheck") == "verified":
        raw.extend(card.get("detailStatusLabels") or [])
    labels = {normalize(label) for label in raw if isinstance(label, str)}
    if labels & (DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE | {"예약가능"}):
        return None
    return next((label for label in ("예약마감", "마감") if label in labels), None)


def apply_detail_availability(card, status_labels, checkin=None):
    """Corroborate a single unit using controls for its verified selected stay."""
    if (card.get("stayEvidence") or card.get("ratePlanEvidence") or card.get("occupancyScope") == "room_type"
            or grouped_room_inventory(card.get("title"))):
        return card
    labels = {normalize(label) for label in status_labels or () if isinstance(label, str)}
    labels &= CONFIRMED_SALE_LABELS | DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE | BOOKING_CLOSED_LABELS | {"예약가능"}
    if not labels:
        return card
    detail = {**card, "detailStatusLabels": sorted(labels)}
    sold = bool(labels & CONFIRMED_SALE_LABELS) or bool(labels & BOOKING_CLOSED_LABELS and booking_closed_label(detail, checkin))
    open_now = "예약가능" in labels
    restricted = bool(labels & (DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE))
    list_state = card.get("availabilityState")
    conflict = ((open_now and (labels & BOOKING_CLOSED_LABELS or list_state == "closed"))
                or (list_state == "available" and (sold or restricted or labels & BOOKING_CLOSED_LABELS))
                or (restricted and confirmed_sale(card))
                or sum((sold, open_now, restricted)) > 1)
    if conflict:
        detail.update(detailAvailability="conflict", availabilityState="unknown",
                      availabilityEvidence=False, saleConfirmed=False, reserved=False)
    elif restricted:
        detail.update(detailAvailability="restricted", availabilityState="not_operating",
                      availabilityEvidence=False, saleConfirmed=False, reserved=False)
    elif sold and list_state == "closed":
        detail.update(detailAvailability="sold", saleConfirmed=True)
    return detail


def unit_title(title):
    title = str(title or "").strip()
    cleaned = STAY_TAG.sub("", title).strip()
    return cleaned if NUMBERED_UNIT.search(cleaned) else title


def stay_length(card):
    tags = [int(n) for n in STAY_TAG.findall(str(card.get("title", "")))]
    minimum = [int(n) for n in re.findall(r"최소\s*(\d+)\s*박", str(card.get("text", "")))]
    return max(tags + minimum + [1])


def members(card):
    return card.get("stayMembers") or [card]


def required_stays(cards, rules=None):
    return sorted({stay_length(c) for card in cards for c in members(card)
                   if classify(c, rules)[0] == "room" and stay_length(c) > 1})


def verified_dates(snapshot, checkin, nights):
    checkout = checkin + timedelta(days=nights)
    parsed = urlparse(snapshot.get("url", ""))
    query = parse_qs(parsed.query, keep_blank_values=True)
    if parsed.scheme == "https" and parsed.netloc in {"m.booking.naver.com", "booking.naver.com"}:
        listing = BOOKING_LIST.fullmatch(parsed.path)
        if (not listing or not listing[2] or query.get("guests") != ["2"]
                or query.keys() - {"startDate", "endDate", "guests", "area", "lang", "theme", "entry"}):
            return False
        start, end = query.get("startDate"), query.get("endDate")
        expected = [checkin.isoformat()], [checkout.isoformat()]
    else:
        if query.get("guest", ["2"]) != ["2"]:
            return False
        start, end = query.get("checkin"), query.get("checkout")
        expected = [checkin.strftime("%Y%m%d")], [checkout.strftime("%Y%m%d")]
    if (start, end) != expected:
        return False
    text = snapshot.get("selectedStayText", "")
    durations = re.findall(r"(?<!\d)(\d+)\s*박", text)
    if durations != [str(nights)]:
        return False
    if "부터" in text and "까지" in text:
        dates = re.findall(r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일", text)
        if len(dates) != 2 or not re.search(r"일[^\d]*부터\s*(?:\d{4}년\s*)?\d{1,2}월", text):
            return False
        (sy, sm, sd), (ey, em, ed) = dates
    else:
        date_label = r"(?:(\d{4})\.\s*)?(\d{1,2})\s*[월.]\s*(\d{1,2})[일.]?\s*(?:\([월화수목금토일](?:요일)?\))?"
        compact = re.fullmatch(r"(?:일정|날짜|숙박일정)?\s*" + date_label + r"\s*[~～–]\s*" + date_label
                               + r"\s*[,·(]?\s*\d+\s*박\s*\)?", text.strip())
        if not compact:
            return False
        sy, sm, sd, ey, em, ed = compact.groups()
    return ((int(sy or checkin.year), int(sm), int(sd)) == (checkin.year, checkin.month, checkin.day)
            and (int(ey or checkout.year), int(em), int(ed)) == (checkout.year, checkout.month, checkout.day))


def snapshot_occupancy_evidence(snapshot, checkin, nights):
    if snapshot and snapshot.get("occupancy_evidence") == "unknown" and snapshot.get("occupancy_issue"):
        return "unknown", snapshot["occupancy_issue"]
    if not snapshot or not verified_dates(snapshot, checkin, nights):
        return "unknown", "조회 날짜 미확인"
    if snapshot.get("listingStable") is not True:
        return "unknown", "예약 목록 미확인"
    notice = snapshot.get("availabilityNotice")
    if notice == "closed":
        if any(card.get("availabilityEvidence") is True for card in snapshot.get("roomCards", [])):
            return "unknown", "휴장 문구와 예약 가능 객실이 함께 표시됨"
        return "closed", "휴장 확인"
    if notice == "cutoff":
        return "unknown", "예약 접수기간 미확인"
    return "verified", ""


def confirmed_sale(card, checkin=None):
    if booking_closed_label(card, checkin):
        return True
    if "saleConfirmed" in card:
        return card["saleConfirmed"] is True
    return any(normalize(label) in CONFIRMED_SALE_LABELS for label in card.get("statusLabels", []))


def _state(card, snapshot, nights, checkin, status_words):
    if (card is None or snapshot_occupancy_evidence(snapshot, checkin, nights)[0] != "verified"
            or card.get("availabilityState") in {"unknown", "not_operating"}):
        return "unknown"
    labels = {normalize(label) for label in card.get("statusLabels", [])}
    if labels & (DETAIL_UNAVAILABLE | DETAIL_NON_OPERATING):
        return "unknown"
    if labels & ({normalize(w) for w in status_words} | BOOKING_CLOSED_LABELS):
        if "예약가능" in labels or card.get("availabilityState") == "available" or card.get("availabilityEvidence") is True:
            return "unknown"
        return "closed"
    # A missing sold-out label alone is not evidence that an alternative tariff is open.
    return "available" if card.get("availabilityEvidence") is True else "unknown"


def combine_stays(base, views, checkin, status_words, known=(), rules=None, confirm_unlisted=None):
    """Use each tariff only in its own valid duration; retain unobserved alternatives."""
    rules = rules or {}
    by_id, observations = {}, {}
    for nights, snapshot in sorted(views.items()):
        for raw in snapshot.get("roomCards", []):
            identity = item_key(raw)
            by_id.setdefault(identity, copy.deepcopy(raw))
            observations[(identity, nights)] = raw
    families = defaultdict(list)
    unchanged = []
    for identity, card in by_id.items():
        if classify(card, rules)[0] == "room":
            families[normalize(unit_title(card.get("title")))].append(card)
        else:
            unchanged.append(card)
    # An alternative disappearing must not turn a site into "sold out".
    for old in known:
        for raw in members(old):
            family = normalize(unit_title(raw.get("title")))
            variant_family = family in families and (old.get("stayMembers") or stay_length(raw) > 1
                or any(stay_length(c) > 1 for c in families[family]))
            if (variant_family and item_key(raw) not in by_id
                    and classify(raw, rules)[0] == "room"):
                families[family].append(copy.deepcopy(raw))
                by_id[item_key(raw)] = raw
    cards, summaries = list(unchanged), []
    for family, products in families.items():
        durations = [stay_length(c) for c in products]
        tagged = any(STAY_TAG.search(str(c.get("title", ""))) for c in products)
        if not tagged and max(durations) == 1:
            for card in products:
                observed = observations.get((item_key(card), 1))
                state = _state(observed, views.get(1), 1, checkin, status_words)
                cards.append({**card, "availabilityState": state, "reserved": state == "closed",
                              "saleConfirmed": state == "closed" and confirmed_sale(observed, checkin)})
            continue
        # Equal names alone are not enough to combine multiple products of the same tariff.
        ambiguous = (len(set(durations)) != len(durations)
                     or (len(products) > 1 and not NUMBERED_UNIT.search(unit_title(products[0].get("title")))))
        if ambiguous:
            cards.extend({**c, "availabilityState": "unknown"} for c in products)
            continue
        products.sort(key=lambda c: (stay_length(c), item_key(c)))
        evidence = []
        for product in products:
            nights = stay_length(product)
            snapshot = views.get(nights)
            observed = observations.get((item_key(product), nights))
            state = _state(observed, snapshot, nights, checkin, status_words)
            proof = {}
            if (state == "unknown" and confirm_unlisted and snapshot and
                    not any((item_key(product), n) in observations for n in views) and
                    all(snapshot_occupancy_evidence(v, checkin, n)[0] == "verified" for n, v in views.items())):
                sibling_keys = [item_key(c) for c in products if
                                (item_key(c), stay_length(c)) in observations and
                                _state(observations[item_key(c), stay_length(c)], views[stay_length(c)],
                                       stay_length(c), checkin, status_words) != "unknown"]
                if sibling_keys:
                    proof = confirm_unlisted(product, sibling_keys, nights) or {}
                    if proof:
                        state = "not_offered"
            evidence.append({"itemKey": item_key(product), "title": product["title"], "nights": nights,
                "checkin": checkin.isoformat(), "checkout": (checkin + timedelta(days=nights)).isoformat(),
                "state": state, "saleConfirmed": state == "closed" and confirmed_sale(observed, checkin),
                "url": snapshot.get("url", "") if snapshot else "", **proof})
        active = [(p, e["state"]) for p, e in zip(products, evidence) if e["state"] != "not_offered"]
        primary = active[0][0] if active else products[0]
        states = [state for _, state in active]
        state = "available" if "available" in states else "closed" if states and all(s == "closed" for s in states) else "unknown"
        title = unit_title(primary["title"])
        labels = []
        if state == "closed":
            for detail in evidence:
                if detail["state"] == "closed":
                    observed = observations[(detail["itemKey"], detail["nights"])]
                    labels.extend(observed.get("statusLabels", []))
            labels = list(dict.fromkeys(labels))
        details = ", ".join(f"{e['nights']}박 " + {"available": "가능", "closed": "마감", "unknown": "미확인",
                            "not_offered": "판매목록 미게시 확인"}[e["state"]] for e in evidence)
        cards.append({**primary, "title": title, "titleKey": re.sub(r"\s+", "", title),
            "statusLabels": labels, "reserved": state == "closed", "availabilityState": state,
            # A two-night offer may be sold out only on the second night.
            "saleConfirmed": state == "closed" and any(item["nights"] == 1 and item["saleConfirmed"]
                                                        for item in evidence),
            "stayMembers": products, "memberItemKeys": [item_key(c) for c in products], "stayEvidence": evidence,
            "text": title + "\n" + details, "textKey": normalize(title + details),
            "priceAmount": None, "schemaVersion": 3})
        summaries.append({"title": title, "products": len(products), "state": state, "detail": details})
    return {**base, "roomCards": cards, "staySummary": summaries,
            "listingStable": base.get("listingStable") is True and all(v.get("listingStable") for v in views.values()),
            "stayQueries": [{"nights": n, "verified": verified_dates(v, checkin, n)} for n, v in sorted(views.items())]}
