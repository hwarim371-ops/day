"""Conservative nightly list-price extraction from matched accommodation cards."""
import re

from room_classifier import classify
from room_stays import BOOKING_CLOSED_LABELS, CONFIRMED_SALE_LABELS, stay_length

NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
PRICE_LINE = re.compile(
    rf"({NUMBER})\s*(?:원\s*)?(?:[~～–-]\s*({NUMBER})\s*)?원"
    r"(?:\s*(?:Npay|네이버페이)\s*\+?)?", re.I)


def nightly_max(card, *, confirmed_room=False):
    title = str(card.get("title", ""))
    pricing_card = card
    if confirmed_room and card.get("unitEvidence") and card.get("overnightEvidence"):
        clean_title = re.sub(r"\([^()]*배치도\s*확인[^()]*\)", "", title).strip()
        pricing_card = {**card, "title": clean_title}
    decision, reason = classify(pricing_card)
    missing_type = (confirmed_room and card.get("unitEvidence")
                    and reason == "숙박·캠핑사이트 근거 부족")
    if decision != "room" and not missing_type:
        return None
    text = str(card.get("text", ""))
    for line in text.splitlines():
        nightly = re.fullmatch(r"\s*1박\s*(?:당|기준|요금|가격)?\s*[:：]?\s*(.+)", line)
        total = re.fullmatch(r"\s*(\d+)박\s*(?:총요금|총액|합계)\s*[:：]?\s*(.+)", line)
        explicit = nightly or total
        if explicit:
            price = PRICE_LINE.fullmatch(explicit.groups()[-1].strip())
            if price:
                amount = max(int(v.replace(",", "")) for v in price.groups() if v)
                nights = int(total.group(1)) if total else 1
                if amount > 0 and 1 <= nights <= 7 and amount % nights == 0:
                    return amount // nights
    # Unlabelled multi-night prices are neither assumed nightly nor divided blindly.
    if stay_length(card) > 1:
        return None
    for line in text.splitlines():
        match = PRICE_LINE.fullmatch(line.strip())
        if match:
            values = [int(v.replace(",", "")) for v in match.groups() if v]
            return max(values) if min(values) > 0 else None
    return None


def only_price_changed(before, after):
    return (before.company_id, before.major, before.sheet_title, before.rooms) == (
        after.company_id, after.major, after.sheet_title, after.rooms)


def pending_detail_reads(checks, *, sale=False):
    return sum(check.get("detail_check") in {"unverified", "unavailable", "blocked", "deferred"}
               and (check.get("price_amount") is None or sale and check.get("sale_confirmed") is not True)
               for check in checks)


def nightly_exact(card, *, confirmed_room=False):
    """A selected-date amount must be one nightly price, never a range ceiling."""
    title = str(card.get("title", ""))
    pricing_card = card
    if confirmed_room and card.get("unitEvidence") and card.get("overnightEvidence"):
        pricing_card = {**card, "title": re.sub(r"\([^()]*배치도\s*확인[^()]*\)", "", title).strip()}
    decision, reason = classify(pricing_card)
    if decision != "room" and not (confirmed_room and card.get("unitEvidence")
                                     and reason == "숙박·캠핑사이트 근거 부족"):
        return None
    if card.get("detailPriceConflict"):
        return None
    detail = card.get("detailPriceAmount")
    if card.get("detailCheck") == "verified" and type(detail) is int and detail > 0 and stay_length(card) == 1:
        return detail
    text = str(card.get("text", ""))
    explicit, ordinary = [], []
    for line in text.splitlines():
        nightly = re.fullmatch(r"\s*1박\s*(?:당|기준|요금|가격)?\s*[:：]?\s*(.+)", line)
        total = re.fullmatch(r"\s*(\d+)박\s*(?:총요금|총액|합계)\s*[:：]?\s*(.+)", line)
        labelled = nightly or total
        candidate = labelled.groups()[-1].strip() if labelled else line.strip()
        if candidate in {"~", "～", "–", "-", "부터"} or re.fullmatch(rf"{NUMBER}\s*원?\s*부터", candidate):
            return None
        match = PRICE_LINE.fullmatch(candidate)
        if match:
            values = [int(value.replace(",", "")) for value in match.groups() if value]
            nights = int(total.group(1)) if total else 1
            if len(set(values)) > 1 or min(values) <= 0 or not 1 <= nights <= 7 or values[0] % nights:
                return None
            (explicit if labelled else ordinary).append(values[0] // nights)
        elif re.fullmatch(rf"(?:{NUMBER}\s*(?:원)?\s*[~～–-]|[~～–-]\s*{NUMBER}\s*(?:원)?)", candidate):
            # Naver often renders ranges across separate lines.
            return None
    values = explicit or ordinary
    if values:
        if len(set(values)) != 1 or not explicit and stay_length(card) > 1:
            return None
        return values[0]
    # A structured single-price extraction is still subject to room classification.
    value = card.get("priceAmount")
    if type(value) is int and value > 0 and stay_length(card) == 1:
        return value
    return None


PRICE_ISSUE_LABELS = {
    "closed_hidden": "마감 상품 · 원본에 금액 미표시",
    "missing": "원본에 금액 미표시",
    "range": "가격 범위만 표시 · 선택 날짜 단가 미확인",
    "duration": "숙박기간별 1박 단가 미확인",
    "unconfirmed": "선택 날짜의 확정 단가 미확인",
    "conflict": "선택 날짜 목록과 상품 상세의 단가가 다름",
    "source": "객실 예약 원본 미확인",
}


def nightly_price_check(card, *, confirmed_room=False):
    """Explain a missing quote without substituting another room, day or range ceiling."""
    if not card:
        return {"amount": None, "issue": "source"}
    if card.get("detailPriceConflict"):
        return {"amount": None, "issue": "conflict"}
    amount = nightly_exact(card, confirmed_room=confirmed_room)
    if amount is not None:
        return {"amount": amount, "issue": None}
    if card.get("detailCheck") == "verified" and card.get("detailPriceIssue") in {"range", "unconfirmed"}:
        return {"amount": None, "issue": card["detailPriceIssue"]}
    text = str(card.get("text", ""))
    has_price = bool(re.search(rf"{NUMBER}\s*원", text)) or type(card.get("priceAmount")) is int
    closed = card.get("availabilityState") == "closed" or any(
        isinstance(label, str) and "".join(label.split()) in (BOOKING_CLOSED_LABELS | CONFIRMED_SALE_LABELS)
        for label in card.get("statusLabels", []))
    if not has_price:
        issue = "closed_hidden" if closed else "missing"
    elif re.search(rf"{NUMBER}\s*(?:원)?\s*[~～–-]", text) or re.search(r"(?m)^\s*(?:[~～–-]|부터)\s*$", text) or re.search(rf"{NUMBER}\s*원\s*부터", text):
        issue = "range"
    elif stay_length(card) > 1:
        issue = "duration"
    else:
        issue = "unconfirmed"
    return {"amount": None, "issue": issue}
