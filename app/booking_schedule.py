"""Identify a dated whole-zone offer without treating it as an extra physical unit."""
import re
from collections import Counter

from booking_detail import dated_item_url
from room_classifier import item_key, normalize

# A private room/cabin is a normal sellable unit. Require an entire zone/site
# booking, such as a lettered zone followed by a whole-rental tariff.
AREA = re.compile(r"구역|캠핑장|야영장|글램핑장|존\s*(?:전체|통대관)|(?:^|[\s.])[a-z](?=\s*(?:[\[(]|구역|존))", re.I)
BUYOUT = re.compile(r"통\s*대관|전체\s*(?:구역\s*)?대관|구역\s*전체\s*(?:를\s*)?대관")
WEEKDAY_OFFER = re.compile(r"(?:평일(?:\s*(?:에만|만|전용|한정))?|월\s*[~～–-]\s*금(?:요일)?(?:\s*(?:전용|한정))?)"
                           r"\s*(?:프라이빗\s*)?(?:(?:[a-z]\s*)?구역\s*)?(?:통\s*대관|전체\s*대관)\s*(?=$|[\])])", re.I)


def is_whole_zone(name):
    return bool(AREA.search(name) and BUYOUT.search(name))


def dated_zone_offers(snapshot, checkin, rooms, matches):
    """Keep a verified dated sale card even when its physical unit count is unknown."""
    excluded, unresolved, cards = {}, {}, {}
    if snapshot.get("occupancy_evidence") != "verified" or snapshot.get("listingStable") is not True:
        return excluded, unresolved, cards
    identities = Counter(item_key(card) for card in snapshot.get("roomCards", []))
    for room, card in zip(rooms, matches):
        title = str((card or {}).get("title") or "")
        if not (is_whole_zone(title) or is_whole_zone(room)):
            continue
        text = str((card or {}).get("text") or "")
        current = (card and identities[item_key(card)] == 1 and card.get("schemaVersion") == 3
                   and card.get("unitEvidence") is True and card.get("overnightEvidence") is True
                   and normalize(title) == normalize(room) and is_whole_zone(title)
                   and normalize(title) in {normalize(line) for line in text.splitlines()}
                   and dated_item_url(card.get("itemUrl"), item_key(card), checkin))
        if (current and checkin.weekday() == 5 and WEEKDAY_OFFER.search(title)
                and card.get("availabilityState") == "closed" and not card.get("availabilityEvidence")
                and not card.get("saleConfirmed") and not card.get("priceAmount")
                and not re.search(r"(?:토요일|주말|토\s*[·/]\s*일)", text)
                and not re.search(r"무료|혜택|쿠폰|할인|이벤트|대관\s*(?:불가|제외|아님)", title)
                and not any(normalize(label) in {"매진", "예약완료", "판매완료", "예매완료", "예약가능"} for label in card.get("statusLabels", []))):
            excluded[room] = "평일 전용 구역 통대관 · 선택한 토요일 판매 대상 제외"
        else:
            unresolved[room] = "구역 전체 대관 · 포함된 실물 객실과 판매 일정 확인 필요"
            if current:
                cards[room] = card
    return excluded, unresolved, cards


def zone_offers(snapshot, checkin, rooms, matches):
    excluded, unresolved, _ = dated_zone_offers(snapshot, checkin, rooms, matches)
    return excluded, unresolved
