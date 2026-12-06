"""Read an undated, public Naver merchant catalog independently from booked-night inventory."""
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit

from room_classifier import classify, grouped_room_inventory, normalize
from room_stays import BOOKING_ITEM, NUMBERED_UNIT


HOSTS = {"m.booking.naver.com", "booking.naver.com"}
PLACE_HOSTS = {"m.place.naver.com", "place.naver.com"}
MERCHANT = re.compile(r"/booking/\d+/bizes/\d+")
LISTING = re.compile(r"(/booking/\d+/bizes/\d+)(?:/items)?/?")
PLACE = re.compile(r"/(?:accommodation|place|camping)/(\d+)(?:/(?:home|booking|room))?")
UNIT = re.compile(r"(?:^|[\s(\[-])(?:[A-Z]\d{0,3}|\d{1,3})\s*(?:번|호|동)?(?:$|[\s,):\]-])|(?:단독|독채)\s*(?:한\s*동|1\s*동)|(?:데크|강자갈|강돌|파쇄석|잔디|카라반|글램핑|사이트)\s*[-_ ]?\d{1,3}(?!\w)|[A-Za-z가-힣]+\s*\d{1,3}$")
TYPE = re.compile(r"랜덤|임의\s*배정|현장\s*배정|객실\s*(?:타입|유형)|룸\s*타입|사이트\s*타입|(?:객실|사이트)\s*\d+\s*(?:개|실)\s*(?:중|보유)|최소\s*(?:[2-9]|\d{2,})\s*박")
# Some merchant units retain their former numbered name in parentheses.
NUMBERED_ALIAS = re.compile(r"[a-z가-힣]+\s*\d{1,3}(?:호|동|번)?\s*\(\s*[a-z가-힣]+\s*\d{1,3}(?:호|동|번)?\s*\)\s*$", re.I)
# Campground cards also use e.g. "*D구역/호수뷰 101*데크", with the pitch number
# between the named zone and its amenities. A capacity (2인) is not a pitch number.
ZONE_NUMBER = re.compile(r"[A-Z가-힣]+\s*(?:구역|존)\s*/[^*/\n]*?(?<!\d)\d{1,3}\s*\*", re.I)
ASSIGNED_UNIT = re.compile(r"(?:^|[\s(\[])[A-Z]\s*[-_]?\d{1,3}\s*(?:카라반|글램핑|사이트|객실|캐빈|캠핑하우스)|"
                           r"(?:^|[\s(\[])\d{1,3}봉\s*(?=$|[\[(])|"
                           r"^(?:[A-Z]|[가-힣]{1,8})동(?=\s*(?:$|[\[(]))", re.I)
RATE_PLAN_TITLE = re.compile(r"연박|특가|패키지|할인|프로모션|얼리버드|이벤트|평일\s*전용|주말\s*전용|\d+\s*박\s*(?:전용|상품)|\b(?:PKG|PACKAGE)\b", re.I)
WON = r"(?:[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)"
PER_NIGHT = r"(?:기본\s*)?(?:1\s*박\s*(?:당|기준)?\s*(?:(?:기본|숙박|객실|사이트)\s*)?(?:요금|가격|금액|가)?|(?:기본|숙박|객실|사이트)\s*(?:요금|가격|금액|가)\s*\(?\s*1\s*박\s*(?:당|기준)?\s*\)?)"
AMOUNT = re.compile(rf"(?P<min>{WON})\s*(?:(?:원\s*)?[~～〜–—-]\s*(?P<max>{WON})\s*)?원")
BASIS = re.compile(PER_NIGHT)
CLEAR_EXCLUSIONS = {"숙박 객실이 아닌 당일·시간제 이용 상품", "객실이 아닌 부대시설·추가 상품", "시간 단위로 이용하는 비숙박 상품",
                    "독립 이벤트·쿠폰·혜택 안내"}


def individually_named(title):
    return bool(NUMBERED_UNIT.search(title) or UNIT.search(title) or NUMBERED_ALIAS.search(title)
                or ZONE_NUMBER.search(title) or ASSIGNED_UNIT.search(title))


def _parts(url):
    try:
        return urlsplit(url) if isinstance(url, str) else urlsplit("")
    except ValueError:
        return urlsplit("")


def _undated_query(parts):
    if parts.fragment:
        return False
    params = parse_qsl(parts.query, keep_blank_values=True)
    allowed = {"lang": {"ko", "en"}, "theme": {"place"}, "area": {"pll"}, "tab": {"items", "rooms", "details"}}
    return all((key == "page" and re.fullmatch(r"[1-9]\d{0,4}", value)) or value in allowed.get(key, ())
               for key, value in params) and len(params) == len({k for k, _ in params})


def _display_stay(parts):
    """Only the clean storefront's optional one-night navigation dates may accompany a catalog."""
    params = parse_qsl(parts.query, keep_blank_values=True)
    values = dict(params)
    start, end = values.get("startDate", ""), values.get("endDate", "")
    if len(values) != len(params) or not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in (start, end)):
        return None
    other = [(key, value) for key, value in params if key not in {"startDate", "endDate"}]
    if not _undated_query(parts._replace(query=urlencode(other))):
        return None
    try:
        if date.fromisoformat(end) - date.fromisoformat(start) == timedelta(days=1):
            return start, end
    except ValueError:
        pass
    return None


def _home_stay(url, merchant):
    p = _parts(url)
    return _display_stay(p) if _listing_merchant(p) == merchant and p.path.rstrip("/") == merchant else None


def _listing_merchant(parts):
    match = LISTING.fullmatch(parts.path)
    return match[1] if parts.scheme == "https" and parts.netloc in HOSTS and match else ""


def catalog_merchant(url):
    parsed = _parts(url)
    return _listing_merchant(parsed) if _undated_query(parsed) else ""


def _product_path(url):
    p = _parts(url)
    member = BOOKING_ITEM.fullmatch("product:" + p.path)
    return member[1] if member and p.scheme == "https" and p.netloc in HOSTS | PLACE_HOSTS else ""


def _base_price(blocks):
    quotes = {}
    for block in blocks:
        raw = str(block.get("text", ""))
        text = " ".join(unicodedata.normalize("NFKC", raw).split())
        # Parse an entire structured room rate. "최소 1박" describes a stay restriction, never the billing unit.
        match = AMOUNT.search(text)
        if not match:
            return None, None, ""
        prefix, suffix = text[:match.start()].strip(" :："), text[match.end():].strip(" /·()")
        if prefix and not BASIS.fullmatch(prefix) or suffix and not BASIS.fullmatch(suffix):
            return None, None, ""
        if not prefix and not suffix and block.get("nightly") is not True and block.get("basis") != "undated_site":
            return None, None, ""
        low = int(match["min"].replace(",", ""))
        high = int((match["max"] or match["min"]).replace(",", ""))
        if not 0 < low <= high <= 100_000_000:
            return None, None, ""
        evidence = text if prefix or suffix else ("1박 · " if block.get("nightly") else "날짜 미지정 객실 기본 표시가 · ") + text
        quotes[(low, high)] = evidence
    if len(quotes) == 1:
        (low, high), evidence = next(iter(quotes.items()))
        return low, high, evidence
    return None, None, ""


def _failure(reason, merchant=""):
    return {"verified": False, "merchant_path": merchant, "source_url": "https://m.booking.naver.com" + merchant if merchant else "",
            "rooms": [], "reason": reason, "inventory_complete": False, "unresolved_count": 0, "source_count": 0}


def _page_issue(snap, merchant, home_stay=None):
    parsed = _parts(snap.get("url"))
    if not _listing_merchant(parsed):
        return "공식 예약 업체의 상품 목록 주소에 도달하지 못함"
    if _listing_merchant(parsed) != merchant:
        return "다른 예약 업체의 상품 목록으로 이동됨"
    if home_stay:
        if _home_stay(snap.get("url"), merchant) != home_stay or snap.get("catalogShowcase") is not True:
            return "업체 소개의 독립된 상품 목록과 조회 주소를 확인하지 못함"
    elif not _undated_query(parsed):
        keys = {k.casefold() for k, _ in parse_qsl(parsed.query, keep_blank_values=True)}
        if keys & {"startdate", "enddate", "checkin", "checkout", "date", "arrivaldate", "departuredate"}:
            return "예약 사이트가 날짜가 지정된 주소로 이동함"
        return "예약 목록 주소에 범위를 확인하지 못한 필터가 포함됨"
    if not home_stay and snap.get("catalogUndated") is not True:
        return snap.get("catalogDateReason") or "예약 상품 목록의 날짜·재고 필터 미확인"
    if snap.get("selectedStayText") and "catalogDateReason" not in snap:
        return "예약 화면에 체크인·체크아웃 기간이 선택됨"
    if snap.get("availabilityNotice"):
        return "선택 날짜의 운영·예약 접수 안내가 표시됨"
    if snap.get("catalogIncomplete"):
        return snap.get("catalogIncompleteReason") or "상품 카드 식별자 또는 다음 페이지 이동을 확인하지 못함"
    if snap.get("catalogScrollUnsafe"):
        return snap.get("catalogScrollReason") or "이전 상품이 숨겨져 페이지 전체의 상품 식별자를 대조할 수 없음"
    return ""


def _inventory_issue(snap):
    if snap.get("catalogLoading") or snap.get("pendingListing"):
        return "상품 목록의 로딩 또는 펼치기가 끝나지 않음"
    if snap.get("listingStable") is not True:
        return snap.get("catalogScrollReason") or "스크롤 후 상품 목록의 끝을 확인하지 못함"
    if not snap.get("catalogCards"):
        return "공식 예약 목록에서 상품 번호가 연결된 카드를 찾지 못함"
    if not snap.get("catalogScope"):
        return snap.get("catalogScopeReason") or "화면에 나온 상품이 업체의 전체 객실 목록인지 확인 필요"
    return ""


def parse_catalog(pages, merchant, company_id, published=False, *, allow_partial=False, _home_stay_proof=None):
    """Validate all observed merchandise; an incomplete list cannot establish inventory counts."""
    if not MERCHANT.fullmatch(merchant or "") or not pages:
        return _failure("날짜 미지정 공식 예약 목록 미확인")
    titles, observed, rooms, unresolved = {}, {}, {}, {}
    place_ids = set()
    visible_items = set()
    totals = set()
    incomplete = ""
    previous_page = 0
    for idx, snap in enumerate(pages):
        error = _page_issue(snap, merchant, _home_stay_proof)
        if error:
            return _failure(error, merchant)
        page_number = int(dict(parse_qsl(_parts(snap["url"]).query)).get("page", "1"))
        if page_number > previous_page + 1:
            incomplete = incomplete or "상품 목록 중간 페이지가 누락됨"
        previous_page = page_number
        incomplete = incomplete or _inventory_issue(snap)
        if bool(snap.get("catalogNext")) != (idx < len(pages)-1):
            incomplete = incomplete or "다음 상품 페이지를 끝까지 확인하지 못함"
        place_ids.update(m[1] for link in snap.get("placeLinks", []) if (p := _parts(link)).scheme == "https"
                         and p.netloc in PLACE_HOSTS and (m := PLACE.fullmatch(p.path.rstrip("/"))))
        if snap.get("catalogTotal") is not None:
            totals.add(snap["catalogTotal"])
        for card in snap.get("catalogCards", []):
            link = card.get("itemUrl", "")
            p = _parts(link)
            key = "product:" + p.path
            if (_product_path(link) != merchant or not (_undated_query(p)
                    or _home_stay_proof and _display_stay(p) == _home_stay_proof)):
                return _failure("다른 예약 업체 또는 날짜 지정 상품 연결", merchant)
            visible_items.add(key)
            title = str(card.get("title") or "").strip()
            identity = normalize(unicodedata.normalize("NFKC", title))
            if (not identity or len(title) > 180 or card.get("unitEvidence") is not True
                    or card.get("itemKey") != key):
                return _failure("객실 제목 또는 예약 상품 식별자 미확인", merchant)
            low, high, evidence = _base_price(card.get("basePriceBlocks", []))
            decision, reason = classify(card)
            if (decision == "excluded" and reason in CLEAR_EXCLUSIONS
                    and not (reason == "독립 이벤트·쿠폰·혜택 안내" and card.get("overnightEvidence") and RATE_PLAN_TITLE.search(title))):
                category = "non_room"
            elif (decision != "room" or not card.get("overnightEvidence") or grouped_room_inventory(title)
                  or TYPE.search(card.get("text", "")) or RATE_PLAN_TITLE.search(title)
                  or not (individually_named(title) or card.get("singleUnit") is True)):
                category = "unresolved"
            else:
                category = "room"
            signature = (identity, low, high, category)
            if (identity in titles and titles[identity] != key) or (key in observed and observed[key] != signature):
                return _failure("동일 객실명·상품 식별자 중복 또는 페이지 간 금액 불일치 · " + title, merchant)
            titles[identity], observed[key] = key, signature
            if category == "non_room":
                continue
            if category == "unresolved":
                unresolved[key] = title
                continue
            rooms[key] = {"item_key": key, "title": title, "min_price": low, "max_price": high, "price_evidence": evidence}

    if (place_ids and place_ids != {company_id}) or not (published or place_ids == {company_id}):
        return _failure("현재 플레이스와 예약 업체의 연결 미확인", merchant)
    if len(totals) > 1 or totals and len(visible_items) > min(totals):
        return _failure("표시된 전체 상품 수와 상품 번호가 서로 모순됨", merchant)
    if totals and len(visible_items) < min(totals):
        incomplete = incomplete or f"판매처 표시 상품 {min(totals)}개 중 {len(visible_items)}개만 확인"
    if (incomplete and not allow_partial) or not visible_items:
        return _failure(incomplete or "상품 번호가 연결된 객실 카드를 찾지 못함", merchant)
    if not rooms:
        return {**_failure("개별 숙박 객실 미확인 · " + ", ".join(list(unresolved.values())[:3]), merchant),
                "unresolved_count": len(unresolved), "source_count": len(unresolved)}
    reason = "개별 객실·구역 구분 확인 필요 · " + ", ".join(list(unresolved.values())[:3]) if unresolved else ""
    listing_path = _parts(pages[0]["url"]).path.rstrip("/")
    return {"verified": True, "merchant_path": merchant, "source_url": "https://m.booking.naver.com" + listing_path,
            "showcase_urls": list(dict.fromkeys(p["url"] for p in pages)),
            "rooms": list(rooms.values()), "reason": incomplete or reason, "inventory_complete": not incomplete and not unresolved,
            "unresolved_count": None if incomplete else len(unresolved),
            "source_count": None if incomplete else len(rooms) + len(unresolved)}


def _source_merchants(collector, company):
    paths = set()
    for key in collector._bound_items.get(company, ()):
        m = BOOKING_ITEM.fullmatch(key)
        if m:
            paths.add(m[1])
    saved = collector._known_catalogs.get(company, {}).get("snapshot", {})
    for card in saved.get("roomCards", []):
        url = card.get("itemUrl", "")
        if card.get("itemKey") == "product:" + _parts(url).path and (path := _product_path(url)):
            paths.add(path)
    return paths


def _place_merchants(snapshot, company):
    p = _parts(snapshot.get("url"))
    place = PLACE.fullmatch(p.path.rstrip("/"))
    if p.scheme != "https" or p.netloc not in PLACE_HOSTS or not place or place[1] != company:
        return set()
    paths = set()
    for link in snapshot.get("bookingListingLinks", []):
        p = _parts(link)
        if merchant := _listing_merchant(p):
            paths.add(merchant)
    for card in snapshot.get("roomCards", []):
        url = card.get("itemUrl", "")
        if card.get("itemKey") == "product:" + _parts(url).path and (path := _product_path(url)):
            paths.add(path)
    return paths


def collect_base_catalog(collector, company):
    if not isinstance(company, str) or not re.fullmatch(r"\d{5,15}", company):
        return _failure("플레이스 업체번호 미확인")
    known = _source_merchants(collector, company)
    shared = set().union(*(_source_merchants(collector, other) for other in
                          collector._bound_items.keys() | collector._known_catalogs.keys() if other != company))
    published = set()
    listing_links = []
    # Revalidate the official Place -> merchant link independently of saved DB names and prices.
    deadline = min(time.monotonic() + 70, getattr(collector, "base_catalog_deadline", float("inf")))
    for tab in ("room", "booking", "home"):
        place_url = "https://m.place.naver.com/accommodation/" + company + "/" + tab
        discovery = collector._read_snapshot(place_url, deadline=deadline, base_catalog=True)
        published = _place_merchants(discovery, company)
        if published:
            listing_links = discovery.get("bookingListingLinks", [])
            break
        redirected = _listing_merchant(_parts(discovery.get("url", "")))
        if redirected:
            published = {redirected}
            listing_links = [discovery["url"]]
            break
    paths = published or known
    if not paths:
        return _failure("플레이스 객실·예약·홈에서 공식 예약 업체 번호를 찾지 못함")
    if len(paths) != 1 or paths & shared:
        return _failure("하나의 플레이스 전용 예약 업체 번호를 구분할 수 없음")
    if known and published and known != published:
        return _failure("등록된 상품의 업체 번호와 현재 플레이스의 예약 업체 번호가 다름")
    path = next(iter(paths))
    root = "https://m.booking.naver.com" + path
    # Inventory and base rates normally live on the merchant home. /items is the
    # booking route; some merchants also publish a genuinely undated list there.
    home = next((link for link in listing_links if _home_stay(link, path)), root)
    first = collector._read_base_catalog_page(home, deadline)
    stay = _home_stay(first.get("url"), path)
    landed = _parts(first.get("url"))
    same_merchant = _listing_merchant(landed) == path
    redirected_to_booking = same_merchant and landed.path.rstrip("/") == path + "/items"
    links = [*listing_links, *first.get("bookingListingLinks", [])]
    if redirected_to_booking:
        links.append(first["url"])
    if home == root and not stay and same_merchant:
        cards = first.get("catalogCards") or []
        dated_links = any(_display_stay(_parts(c.get("itemUrl"))) for c in cards)
        needs_stay = not cards or (first.get("catalogShowcase") and (not first.get("catalogUndated") or dated_links))
        if redirected_to_booking or (landed.path.rstrip("/") == path and _undated_query(landed) and needs_stay):
            # Only the booking route may have been published. A bare home may
            # redirect there even though its dated introduction has the price list.
            today = datetime.now(timezone(timedelta(hours=9))).date()
            seed_url = root + "?" + urlencode({"startDate": today.isoformat(), "endDate": (today+timedelta(days=1)).isoformat()})
            if time.monotonic() >= deadline:
                return _failure("소개 상품 확인 시간 한도에 도달함", path)
            first = collector._read_base_catalog_page(seed_url, deadline)
            stay = _home_stay(first.get("url"), path)
    if stay and first.get("catalogShowcase") is True:
        return _crosscheck_showcase(collector, company, path, path in published, first, stay, deadline)
    if _page_issue(first, path) or not first.get("catalogCards"):
        links.extend(first.get("bookingListingLinks", []))
        if (_listing_merchant(_parts(first.get("url"))) == path and
                any(_listing_merchant(p := _parts(link)) == path and p.path.rstrip("/") == path+"/items" for link in links)):
            if time.monotonic() >= deadline:
                return _failure("소개 상품 확인 시간 한도에 도달함", path)
            first = collector._read_base_catalog_page(root+"/items", deadline)
    result, _ = _read_catalog_pages(collector, company, path, path in published, first, deadline)
    return result


def _read_catalog_pages(collector, company, path, published, first, deadline, stay=None):
    pages, seen = [], set()
    page = first
    for _ in range(24):
        issue = _page_issue(page, path, stay)
        if issue or not page.get("catalogCards"):
            return _failure(issue or _inventory_issue(page), path), []
        ids = tuple(sorted(c.get("itemKey", "") for c in page["catalogCards"]))
        if ids in seen:
            return _failure("다음 페이지에서 같은 상품 목록이 반복됨", path), []
        pages.append(page)
        seen.add(ids)
        link = page.get("catalogNext")
        if not link:
            return parse_catalog(pages, path, company, published, allow_partial=not stay, _home_stay_proof=stay), pages
        valid_next = (_home_stay(link, path) == stay) if stay else (catalog_merchant(link) == path)
        if link != "button" and not valid_next:
            return _failure("다음 페이지가 같은 업체의 전체 상품 소개 목록인지 확인하지 못함", path), []
        page = collector._read_base_catalog_page(link, deadline)
    return _failure("전체 객실 페이지 끝을 확인할 수 없음", path), []


def _crosscheck_showcase(collector, company, path, published, first, stay, deadline):
    """Two independently navigated stay contexts must show the same physical catalog."""
    initial, first_pages = _read_catalog_pages(collector, company, path, published, first, deadline, stay)
    if not initial["verified"]:
        return initial
    first_day = date.fromisoformat(stay[0])
    # Choose a different weekday rather than a same-weekday repeat.
    if first_day > date.max - timedelta(days=5):
        return _failure("소개 상품을 대조할 유효한 조회 기간이 없음", path)
    alternate = ((first_day+timedelta(days=3)).isoformat(), (first_day+timedelta(days=4)).isoformat())
    alternate_url = "https://m.booking.naver.com" + path + "?" + urlencode(dict(zip(("startDate","endDate"), alternate)))
    if time.monotonic() >= deadline:
        return _failure("다른 날짜의 소개 상품을 대조할 시간 한도에 도달함", path)
    other = collector._read_base_catalog_page(alternate_url, deadline)
    compared, other_pages = _read_catalog_pages(collector, company, path, published, other, deadline, alternate)
    if not compared["verified"]:
        return _failure("다른 날짜에서도 같은 업체 소개 상품 목록인지 확인 필요 · " + compared["reason"], path)
    def visible_products(pages):
        return {(card["itemKey"], normalize(card["title"])) for page in pages for card in page["catalogCards"]}
    other_rooms = {row["item_key"]:row for row in compared["rooms"]}
    if (visible_products(first_pages) != visible_products(other_pages)
            or {row["item_key"] for row in initial["rooms"]} != set(other_rooms)):
        return _failure("날짜를 바꾸자 업체 소개의 상품 목록이 달라짐", path)
    for row in initial["rooms"]:
        other_row = other_rooms[row["item_key"]]
        if (row["min_price"], row["max_price"]) != (other_row["min_price"], other_row["max_price"]):
            row.update(min_price=None, max_price=None, price_evidence="")
        elif row["max_price"]:
            row["price_evidence"] = "업체 소개 · 두 조회 기간 동일 표시가 · " + row["price_evidence"].removeprefix("날짜 미지정 객실 기본 표시가 · ")
    initial["showcase_urls"] += compared["showcase_urls"]
    return initial


# Merchant pages can scroll the product list inside a fixed mobile layout.
# Sample before scrolling, so a virtualized list cannot silently lose early items.
CATALOG_SCROLL_DOM = r"""
() => {
  const links = [...document.querySelectorAll('a[href]')].filter(a => a.getClientRects().length &&
    !a.closest('aside,footer,[role=complementary],[class*="recommend" i]') &&
    /^\/booking\/\d+\/bizes\/\d+\/items\/\d+\/?$/.test(new URL(a.href).pathname));
  const ids = [...new Set(links.map(a => new URL(a.href).pathname))].sort();
  const roots = new Set([document.scrollingElement || document.documentElement]);
  for (const link of links) {
    for (let p = link.parentElement; p && p !== document.body; p = p.parentElement) {
      if (p.clientHeight > 0 && p.scrollHeight > p.clientHeight + 2 &&
          /^(?:auto|scroll|overlay)$/.test(getComputedStyle(p).overflowY)) roots.add(p);
    }
  }
  const sizes = [...roots].map(r => r.scrollHeight);
  const bottom = [...roots].every(r => r.scrollTop + r.clientHeight >= r.scrollHeight - 2);
  for (const root of roots) {
    if (root.scrollHeight > root.scrollTop + root.clientHeight + 2) root.scrollTop = root.scrollHeight;
  }
  return {ids, sizes, bottom};
}
"""


# Inspect the rendered merchant page. Only a scoped, visible item with a canonical product
# link can contribute an inventory row. Price evidence stays attached to that exact card.
CATALOG_DOM = r"""
advance => {
  const shown = el => !!el && !!el.getClientRects().length &&
    (!el.checkVisibility || el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
  const norm = s => (s || '').replace(/\s+/g,' ').trim();
  const text = el => norm(el.innerText);
  const label = el => norm(el.getAttribute('aria-label') || text(el));
  const outside = 'aside,footer,[role=complementary],[class*="review" i],[class*="recommend" i],[class*="nearby" i]';
  const excluded = el => !!el.closest(outside) || (() => {
    const section = el.closest('section,[role=region]');
    const heading = section?.querySelector(':scope > h2,:scope > h3,:scope > header');
    return !!heading && /리뷰|후기|추천|주변\s*숙소/.test(text(heading));
  })();
  const controls = [...document.querySelectorAll('button,a,[role=button],[role=tab],input,select')]
    .filter(el => shown(el) && !excluded(el));
  const productPath = /^\/booking\/\d+\/bizes\/\d+\/items\/\d+\/?$/;
  const isProductLink = el => productPath.test(el.closest('a[href]')?.pathname || '');
  const productLinks = [...document.querySelectorAll('a[href]')].filter(el => shown(el) && !excluded(el) && isProductLink(el));
  const anchors = el => [...el.querySelectorAll('a[href]')].filter(a => shown(a) && isProductLink(a));
  const enabled = el => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  const pager = el => el.closest('nav,[role=navigation],[class*="pagin" i],[class*="paging" i]');
  const next = controls.filter(el => enabled(el) && !el.closest('form') && (/^(?:다음\s*페이지|Next page)$/i.test(label(el)) ||
    (pager(el) && /^(?:다음|Next|›|>)$/i.test(label(el)) || el.rel === 'next')));
  const cardSelector = 'li,article,[role=listitem],[data-item-id],[class*="item_card" i],[class*="ProductCard"]';
  const more = controls.filter(el => {
    if (!enabled(el) || el.closest('form') || isProductLink(el)) return false;
    if (/^(?:객실|상품|사이트|숙소)\s*(?:전체\s*보기|더\s*(?:보기|불러오기))$|^모든\s*(?:객실|상품)\s*보기$/.test(label(el))) return true;
    if (!/^(?:전체\s*보기|더\s*(?:보기|불러오기))$/.test(label(el))) return false;
    const card = el.closest(cardSelector);
    if (card && anchors(card).length) return false;
    const group = el.closest('section,[role=region],main,[role=main]') || el.parentElement;
    return !!group && productLinks.some(a => group.contains(a));
  });
  const numbered = controls.filter(el=>!el.closest('form') && pager(el) && /^\d{1,4}$/.test(label(el)));
  const currentPages = [...new Set(numbered.filter(el=>el.getAttribute('aria-current') === 'page' ||
    el.matches('[aria-selected=true],.active,.selected')).map(el=>Number(label(el))))];
  const currentPage = currentPages[0] || Number(new URL(location.href).searchParams.get('page') || 1);
  let ambiguousPager = currentPages.length > 1;
  if (!next.length && numbered.some(el=>Number(label(el)) > currentPage)) {
    const candidates = numbered.filter(el=>enabled(el) && Number(label(el)) === currentPage+1);
    if (candidates.length === 1) next.push(candidates[0]); else ambiguousPager=true;
  }
  const nav = [...new Set([...next,...more])];
  if (advance) {
    if (nav.length !== 1 || nav[0].tagName === 'A' && nav[0].getAttribute('href')?.match(/^(?!#).+/)) return false;
    nav[0].click(); return true;
  }
  const datePattern = /(?:^|[^\d])(?:\d{4}\s*[년.\/-]\s*)?(?:0?[1-9]|1[0-2])\s*[월.\/-]\s*(?:0?[1-9]|[12]\d|3[01])(?:일|[^\d]|$)/;
  const placeholder = /^(?:(?:체크인|체크아웃|이용|예약|숙박)\s*)?(?:날짜|일정|기간)\s*(?:를\s*)?(?:선택(?:하기|해\s*주세요)?|미지정|미선택)$|^날짜\s*없이\s*보기$/;
  const dateControls = controls.filter(el => {
    // A product link can contain a decimal review score, a price range and a minimum stay.
    // Only navigation and date controls can indicate the selected stay.
    if (isProductLink(el) || anchors(el).length) return false;
    const value = [el.value, el.getAttribute('aria-label'), text(el)].filter(Boolean).join(' ');
    if (el.matches('input[type=date],input[name*=checkin i],input[name*=checkout i],input[name*=date i]'))
      return datePattern.test(el.value) || /^\d{8}$/.test(el.value);
    return (datePattern.test(value) && (/(?:체크인|체크아웃|\d+\s*박|기간|~|부터|–)/.test(value) ||
      /date|calendar|checkin|checkout/i.test(el.className || ''))) || /^(?:오늘|내일|이번\s*주말)(?:\s*체크인)?$/.test(label(el));
  }).concat([...document.querySelectorAll('[aria-selected=true],[data-start-date],[data-checkin],[data-checkout],[data-selected-date]')]
    .filter(el => shown(el) && !excluded(el) && !isProductLink(el) && (datePattern.test(label(el)) ||
      ['startDate','checkin','checkout','selectedDate'].some(k => datePattern.test(el.dataset[k] || '')))));
  const formDates = [...document.querySelectorAll('input[name],time[datetime], [class*="stay_date" i],[class*="selected_date" i]')].filter(el => {
    if (excluded(el) || el.closest('article,li,[role=listitem]')) return false;
    if (el.tagName === 'INPUT') return /^(?:checkin|checkout|startdate|enddate|arrivaldate|departuredate)$/i.test(el.name) && /\d{4}[-.]?\d{2}[-.]?\d{2}/.test(el.value);
    return shown(el) && datePattern.test(label(el)) && /(?:체크인|체크아웃|부터|~|–|\d+\s*박)/.test(label(el));
  });
  const allTab = /^(?:전체|모든\s*객실|객실|상품|예약)(?:\s*(?:목록|보기|상품|객실))?(?:\s*\(?\d+\s*개?\)?)?$/;
  const selectedFilter = controls.some(el => el.getAttribute('aria-selected') === 'true' &&
    el.getAttribute('role') === 'tab' && !allTab.test(label(el)));
  const listHeads = [...document.querySelectorAll('h1,h2,h3,[role=heading],[class*="list_title" i]')]
    .filter(el => shown(el) && !excluded(el) && !el.closest('li,article,[role=listitem]')).map(text);
  const overall = /^(?:전체\s*(?:객실|상품|사이트)|모든\s*(?:객실|상품)|(?:객실|상품|사이트)(?:\s*전체|\s*목록|\s*리스트))(?:\s*\(?\d+\s*개?\)?)?$/;
  const totals = listHeads.map(t => /^(?:전체\s*)?(?:객실|상품|사이트)(?:\s*(?:목록|전체))?\s*\(?(\d+)\s*개\)?$/.exec(t)).filter(Boolean).map(m=>Number(m[1]));
  const seen = new Set(), cards = [];
  let incompleteReason = (ambiguousPager || nav.length > 1) ? '다음 상품 목록 이동 버튼을 하나로 식별할 수 없음'
    : new Set(totals).size > 1 ? '목록의 전체 상품 수 표시가 서로 다름' : '';
  const skipPrices = /(?:추가|옵션|인원|인당|1인|반려견|장작|청소|보증금|침구|침대|할인|쿠폰|적립|최저|최고|부터|주중|주말|성수기|얼리버드|대실|시간요금)/;
  const priceSelector = '[data-nightly-price],[data-price-unit],[itemprop=price],[class*="price" i],[class*="rate" i]';
  for (const a of productLinks) {
    let node = a.closest(cardSelector);
    if (!node) {
      node = a;
      // A bare title link often shares a compact product wrapper with its rate.
      for (let p = a.parentElement; p && !p.matches('main,body,section,ul,ol,[role=list]') && p !== document.documentElement; p=p.parentElement) {
        if (new Set(anchors(p).map(x=>x.href)).size !== 1 || text(p).length > 1600) break;
        if (p.querySelector(priceSelector) || p.querySelector('h2,h3,[data-product-title]')) { node = p; break; }
      }
    }
    if (seen.has(node)) continue;
    seen.add(node);
    const linked = node === a ? [a] : anchors(node);
    const links = [...new Set(linked.map(el=>el.href))];
    if (links.length !== 1 || text(node).length > 4000) { incompleteReason='한 카드에서 하나의 예약 상품을 식별할 수 없음'; continue; }
    const titleSelector = '[data-product-title],span.fjSjb,h2,h3,[class*="item_title" i],[class*="producttitle" i],[class*="productname" i],[class*="item_name" i],strong[class*="title" i]';
    const named = [...node.querySelectorAll(titleSelector)].find(el=>shown(el) && !el.closest(priceSelector));
    const img = a.querySelector('img[alt]');
    // The first link may wrap only a photograph; the name and price share its card.
    const firstLine = (linked.find(el => text(el)) || node).innerText.split('\n').map(norm).find(Boolean);
    const title = named ? text(named) : (firstLine || (img && !/^(?:객실|상품)?\s*(?:이미지|사진)$/.test(norm(img.alt)) ? norm(img.alt) : ''));
    const visibleText = (node.innerText || '').trim();
    const capacity = /기준\s*\d+\s*인(?:\s*\(최대\s*\d+\s*인\))?/.test(visibleText);
    const siteSpec = /(?:사이트|데크|파쇄석|강돌|강자갈|잔디)[^\n]{0,60}\d+(?:\.\d+)?\s*m\s*[xX×*]\s*\d+(?:\.\d+)?\s*m/i.test(visibleText) ||
      /사이트\s*\([^)]*\d+(?:\.\d+)?\s*[m㎡][^)]*\)/.test(visibleText);
    const lodgingSpec = /(?:객실|독채|펜션|카라반|방갈로|글램핑)\s*\([^)]*(?:침실|욕실|면적|㎡)[^)]*\)/.test(visibleText) ||
      /(?:^|\n)\s*(?:일반\s*객실|독채|펜션|카라반|방갈로|글램핑|캠핑\s*사이트)[,， ]+기준\s*\d+\s*인/.test(visibleText);
    // These are accommodation product details; the Python classifier separately verifies
    // whether the product identifies a single pitch, a room type, or a day-use offer.
    const physicalSite = capacity && (siteSpec || lodgingSpec) && /^\/booking\/3\/bizes\/\d+(?:\/items)?\/?$/.test(location.pathname);
    const labels = visibleText.split(/\n+/).map(norm).filter(Boolean);
    const titleAt = labels.indexOf(title);
    const withoutPaymentLogo = t => norm(t).replace(/\s*(?:Npay|네이버페이)\s*\+?$/i,'').trim();
    const firstPrice = titleAt < 0 ? '' : withoutPaymentLogo(labels[titleAt+1] || '');
    const completeAmount = /^(?:[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)\s*(?:(?:원\s*)?[~～〜–—-]\s*(?:[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)\s*)?원$/;
    const excludedRate = 'del,s,[class*="coupon" i],[class*="discount" i],[class*="extra" i],[class*="option" i],[class*="addon" i],[class*="review" i],[class*="bed" i]';
    const markedExtra = [...node.querySelectorAll(excludedRate)].some(el => shown(el) && withoutPaymentLogo(text(el)) === firstPrice);
    const displayRate = !markedExtra && physicalSite && completeAmount.test(firstPrice) &&
      !skipPrices.test(labels.slice(titleAt+1,titleAt+3).join(' '));
    const genericPrices = [...node.querySelectorAll(priceSelector)].filter(shown);
    const prices = genericPrices.filter(el => !genericPrices.some(p=>p !== el && p.contains(el))).flatMap(el => {
      if (el.closest(excludedRate)) return [];
      let neighbour = el;
      while (neighbour.parentElement && neighbour.parentElement !== node && !neighbour.parentElement.contains(named || a)) neighbour = neighbour.parentElement;
      const own = withoutPaymentLogo(text(el)), context = withoutPaymentLogo(text(neighbour));
      if (skipPrices.test(context) || el.querySelector('del,s')) return [];
      const unit = el.closest('[data-price-unit]')?.dataset.priceUnit || '';
      const nightly = /^(?:night|per_night|1박)$/i.test(unit) || el.hasAttribute('data-nightly-price');
      // Do not isolate an amount from "60,000원부터" or prices belonging to another rate plan.
      if (context !== own && /(?:원\s*(?:부터|이상|이하)|최저|최고)/.test(context)) return [];
      const scope = /^(?:기본\s*)?1\s*박\s*(?:기준|당|요금|가격|금액)?\s*[:：]?\s*$/.test(context.replace(own,'').trim());
      return [{text:own,nightly:nightly || scope,basis:displayRate && own === firstPrice ? 'undated_site' : ''}];
    });
    // On a physical camping pitch Naver displays its merchant base rate immediately under the name.
    // The adjacent Npay logo is a payment mark. Availability and a particular stay are not implied.
    if (displayRate && prices.every(p => p.text === firstPrice || /^\d[\d,]*\s*원?$/.test(p.text) && firstPrice.includes(p.text))) {
      prices.splice(0,prices.length,{text:firstPrice,basis:'undated_site'});
    }
    const datedStatus = /^(?:예약\s*가능|예약\s*마감|마감|예약불가|매진|판매종료|미운영|휴장|예약\s*완료|잔여\s*\d+\s*(?:개|실))$/;
    const status = labels.some(line=>datedStatus.test(line)) || [...node.querySelectorAll('span,strong,button,[role=status]')].some(el=>shown(el) && !el.children.length &&
      datedStatus.test(text(el)));
    const path = new URL(links[0]).pathname;
    cards.push({itemKey:'product:'+path, itemUrl:links[0], title, text:visibleText, schemaVersion:3, unitEvidence:!!title, datedStock:status,
      singleUnit:/^(?:1|true)$/.test(node.dataset.physicalUnit || '') || /(?:객실|사이트)\s*(?:수|개수)\s*[:：]?\s*1\s*(?:실|개)/.test(visibleText),
      physicalSite, overnightEvidence:physicalSite || /(?:최소\s*\d+\s*박|1\s*박\s*(?:기준|당|요금)|체크[ -]?인[\s\S]*체크[ -]?아웃|캠핑사이트[,，]?\s*기준\s*\d+\s*인)/.test(visibleText),
      basePriceBlocks:prices});
  }
  const hasPlaceholder = controls.some(el=>placeholder.test(label(el)));
  const selectedDays = [...dateControls, ...formDates];
  const dateReason = selectedDays.length ? '달력 또는 예약 날짜 입력에 실제 선택 날짜가 표시됨'
    : selectedFilter ? '전체 상품 이외의 분류 필터가 선택됨'
    : cards.some(c=>c.datedStock) ? '상품 카드에 예약 가능·마감·잔여 수량이 표시됨' : '';
  const nodes = [...seen], parent = nodes[0]?.parentElement;
  const unitList = nodes.length > 0 && (nodes.every(n=>n.closest('ul,ol,[role=list],[class*="list" i]')) ||
      nodes.every(n=>n.parentElement === parent) && (nodes.length > 1 || nodes[0].closest('main,[role=main]')));
  const directUnits = unitList && cards.length > 0 && cards.some(c=>c.physicalSite);
  const inventoryScope = listHeads.some(t => overall.test(t)) || totals.length > 0 || hasPlaceholder && cards.length > 0 || directUnits;
  // A booking navigation panel on a merchant introduction can select dates for
  // the separate /items page. Date controls in or shared with the cards remain filters.
  const home = new URL(location.href);
  const merchantHome = /^\/booking\/3\/bizes\/\d+\/?$/.test(home.pathname);
  const isBookingNav = a => a.origin === home.origin && a.pathname.replace(/\/$/,'') === home.pathname.replace(/\/$/,'') + '/items';
  const inBookingPanel = el => {
    const link = el.closest('a[href]');
    if (link && isBookingNav(link)) return true;
    for (let box = el.parentElement; box && !box.matches('body,main,[role=main]'); box = box.parentElement) {
      if (productLinks.some(a => box.contains(a))) break;
      if ([...box.querySelectorAll('a[href]')].some(isBookingNav)) return true;
      if (box.matches('form[action]') && isBookingNav(new URL(box.action))) return true;
    }
    return false;
  };
  const showcase = merchantHome && inventoryScope && directUnits && !selectedFilter && !cards.some(c=>c.datedStock)
    && selectedDays.every(inBookingPanel);
  const unknownCard = [...document.querySelectorAll('li,article,[role=listitem],[data-item-id]')].some(n=>
    shown(n) && !excluded(n) && !anchors(n).length && !n.closest('nav') && /최소\s*\d+\s*박|(?:객실|숙박)\s*요금/.test(text(n)) &&
    !n.parentElement.closest('li,article,[role=listitem]'));
  if (unknownCard) incompleteReason = '숙박 상품 카드에 공식 상품 링크가 없음';
  if (cards.length >= 1000) incompleteReason = '한 페이지의 상품 수 확인 한도 초과';
  const loading = [...document.querySelectorAll('[aria-busy=true]')].some(el => shown(el) && !excluded(el));
  const target = nav[0], href = target?.getAttribute('href');
  return {url:location.href, catalogCards:cards, catalogShowcase:showcase, catalogUndated:!dateReason, catalogDateReason:dateReason, catalogScope:inventoryScope,
    catalogScopeReason:inventoryScope ? '' : cards.length ? '상품 카드가 전체 숙박 상품 목록인지 확인할 수 없음' : '표시된 공식 예약 상품 링크가 없음',
    catalogIncomplete:!!incompleteReason, catalogIncompleteReason:incompleteReason, catalogLoading:loading, catalogTotal:totals[0] ?? null,
    catalogNext:target ? (href && !href.startsWith('#') ? target.href : 'button') : ''};
}
"""
