"""Read an undated, public Naver merchant catalog independently from booked-night inventory."""
import re
import time
import unicodedata
from urllib.parse import parse_qsl, urlsplit

from room_classifier import classify, grouped_room_inventory, normalize
from room_stays import BOOKING_ITEM, NUMBERED_UNIT


HOSTS = {"m.booking.naver.com", "booking.naver.com"}
PLACE_HOSTS = {"m.place.naver.com", "place.naver.com"}
MERCHANT = re.compile(r"/booking/\d+/bizes/\d+")
PLACE = re.compile(r"/(?:accommodation|place|camping)/(\d+)(?:/(?:home|booking|room))?")
UNIT = re.compile(r"(?:^|[\s(\[-])(?:[A-Z]\d{0,3}|\d{1,3})\s*(?:번|호|동)?(?:$|[\s,):\]-])|(?:단독|독채)\s*(?:한\s*동|1\s*동)|(?:데크|강자갈|강돌|파쇄석|잔디|카라반|글램핑|사이트)\s*[-_ ]?\d{1,3}(?!\w)|[A-Za-z가-힣]+\s*\d{1,3}$")
TYPE = re.compile(r"랜덤|임의\s*배정|현장\s*배정|객실\s*(?:타입|유형)|룸\s*타입|사이트\s*타입|(?:객실|사이트)\s*\d+\s*(?:개|실)\s*(?:중|보유)|최소\s*(?:[2-9]|\d{2,})\s*박")
WON = r"(?:[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)"
PER_NIGHT = r"(?:기본\s*)?(?:1\s*박\s*(?:당|기준)?\s*(?:(?:기본|숙박|객실|사이트)\s*)?(?:요금|가격|금액|가)?|(?:기본|숙박|객실|사이트)\s*(?:요금|가격|금액|가)\s*\(?\s*1\s*박\s*(?:당|기준)?\s*\)?)"
AMOUNT = re.compile(rf"(?P<min>{WON})\s*(?:(?:원\s*)?[~～〜–—-]\s*(?P<max>{WON})\s*)?원")
BASIS = re.compile(PER_NIGHT)
CLEAR_EXCLUSIONS = {"숙박 객실이 아닌 당일·시간제 이용 상품", "객실이 아닌 부대시설·추가 상품", "시간 단위로 이용하는 비숙박 상품",
                    "독립 이벤트·쿠폰·혜택 안내"}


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


def catalog_merchant(url):
    parsed = _parts(url)
    path = parsed.path.rstrip("/")
    return path if parsed.scheme == "https" and parsed.netloc in HOSTS and MERCHANT.fullmatch(path) and _undated_query(parsed) else ""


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


def parse_catalog(pages, merchant, company_id, published=False):
    """Require a complete, unfiltered list whose rooms and merchant belong to this Place."""
    if not MERCHANT.fullmatch(merchant or "") or not pages:
        return _failure("날짜 미지정 공식 예약 목록 미확인")
    titles, observed, rooms, unresolved = {}, {}, {}, {}
    place_ids = set()
    visible_items = set()
    totals = set()
    for idx, snap in enumerate(pages):
        if catalog_merchant(snap.get("url")) != merchant:
            return _failure("날짜 미지정 공식 예약 목록 주소 또는 업체 불일치", merchant)
        if (snap.get("catalogUndated") is not True or snap.get("selectedStayText") or snap.get("availabilityNotice")):
            return _failure("기본 목록에 선택 날짜·예약 재고 또는 객실 필터가 적용됨", merchant)
        if (snap.get("listingStable") is not True or not snap.get("catalogScope") or snap.get("catalogIncomplete")
                or snap.get("pendingListing") or bool(snap.get("catalogNext")) != (idx < len(pages)-1)):
            return _failure("전체 객실 목록 또는 다음 페이지 확인 필요", merchant)
        place_ids.update(m[1] for link in snap.get("placeLinks", []) if (p := _parts(link)).scheme == "https"
                         and p.netloc in PLACE_HOSTS and (m := PLACE.fullmatch(p.path.rstrip("/"))))
        if snap.get("catalogTotal") is not None:
            totals.add(snap["catalogTotal"])
        for card in snap.get("catalogCards", []):
            link = card.get("itemUrl", "")
            p = _parts(link)
            key = "product:" + p.path
            if _product_path(link) != merchant or not _undated_query(p):
                return _failure("다른 예약 업체 또는 날짜 지정 상품 연결", merchant)
            visible_items.add(key)
            title = str(card.get("title") or "").strip()
            identity = normalize(unicodedata.normalize("NFKC", title))
            if (not identity or len(title) > 180 or card.get("unitEvidence") is not True
                    or card.get("itemKey") != key):
                return _failure("객실 제목 또는 예약 상품 식별자 미확인", merchant)
            low, high, evidence = _base_price(card.get("basePriceBlocks", []))
            decision, reason = classify(card)
            if decision == "excluded" and reason in CLEAR_EXCLUSIONS:
                category = "non_room"
            elif (decision != "room" or not card.get("overnightEvidence") or grouped_room_inventory(title)
                  or TYPE.search(card.get("text", "")) or not (NUMBERED_UNIT.search(title) or UNIT.search(title)
                  or card.get("singleUnit") is True)):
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
    if (totals and totals != {len(visible_items)}) or not visible_items:
        return _failure("표시된 상품 수와 전체 목록 수 확인 필요", merchant)
    if not rooms:
        return {**_failure("개별 숙박 객실 미확인 · " + ", ".join(list(unresolved.values())[:3]), merchant),
                "unresolved_count": len(unresolved), "source_count": len(unresolved)}
    reason = "개별 객실·구역 구분 확인 필요 · " + ", ".join(list(unresolved.values())[:3]) if unresolved else ""
    return {"verified": True, "merchant_path": merchant, "source_url": "https://m.booking.naver.com" + merchant,
            "rooms": list(rooms.values()), "reason": reason, "inventory_complete": not unresolved,
            "unresolved_count": len(unresolved), "source_count": len(rooms) + len(unresolved)}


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
        if p.scheme == "https" and p.netloc in HOSTS and MERCHANT.fullmatch(p.path.rstrip("/")):
            paths.add(p.path.rstrip("/"))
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
    # Revalidate the official Place -> merchant link independently of saved DB names and prices.
    deadline = min(time.monotonic() + 70, getattr(collector, "base_catalog_deadline", float("inf")))
    for tab in ("room", "booking"):
        place_url = "https://m.place.naver.com/accommodation/" + company + "/" + tab
        discovery = collector._read_snapshot(place_url, deadline=deadline, base_catalog=True)
        published = _place_merchants(discovery, company)
        if published:
            break
        redirected = catalog_merchant(discovery.get("url", ""))
        if redirected:
            published = {redirected}
            break
    paths = published or known
    if len(paths) != 1 or paths & shared or (known and published and known != published):
        return _failure("플레이스와 하나의 공식 예약 업체를 연결할 수 없음")
    path = next(iter(paths))
    url = "https://m.booking.naver.com" + path
    pages, seen = [], set()
    for _ in range(24):
        page = collector._read_base_catalog_page(url, deadline)
        if (catalog_merchant(page.get("url")) != path or page.get("catalogUndated") is not True
                or page.get("catalogIncomplete") or page.get("listingStable") is not True or not page.get("catalogScope")):
            return parse_catalog([page], path, company, path in published)
        ids = tuple(sorted(c.get("itemUrl", "") for c in page.get("catalogCards", [])))
        if not ids or ids in seen:
            return _failure("객실 목록이 비었거나 페이지가 반복됨", path)
        pages.append(page)
        seen.add(ids)
        next_page = page.get("catalogNext")
        if not next_page:
            return parse_catalog(pages, path, company, path in published)
        if next_page != "button" and catalog_merchant(next_page) != path:
            return _failure("전체 목록의 다음 페이지 또는 업체 불일치", path)
        url = next_page
    return _failure("전체 객실 페이지 끝을 확인할 수 없음", path)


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
  const enabled = el => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  const pager = el => el.closest('nav,[role=navigation],[class*="pagin" i],[class*="paging" i]');
  const next = controls.filter(el => enabled(el) && !el.closest('form') && (/^(?:다음\s*페이지|Next page)$/i.test(label(el)) ||
    (pager(el) && /^(?:다음|Next|›|>)$/i.test(label(el)) || el.rel === 'next')));
  const more = controls.filter(el => enabled(el) && !el.closest('form') && /^(?:객실|상품|사이트|숙소)?\s*(?:전체\s*보기|더\s*(?:보기|불러오기))$|^모든\s*(?:객실|상품)\s*보기$/.test(label(el)));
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
  const datePattern = /\d{1,4}\s*[월.\/-]\s*\d{1,2}(?:일|\b)/;
  const placeholder = /^(?:(?:체크인|체크아웃|이용|예약|숙박)\s*)?(?:날짜|일정|기간)\s*(?:를\s*)?(?:선택(?:하기|해\s*주세요)?|미지정|미선택)$|^날짜\s*없이\s*보기$/;
  const activeDate = controls.some(el => {
    const value = [el.value, el.getAttribute('aria-label'), text(el)].filter(Boolean).join(' ');
    if (el.matches('input[type=date],input[name*=checkin i],input[name*=checkout i],input[name*=date i]')) return !!el.value;
    return (datePattern.test(value) && (/(?:체크인|체크아웃|\d+\s*박|기간|~|부터|–)/.test(value) ||
      /date|calendar|checkin|checkout/i.test(el.className || ''))) || /^(?:오늘|내일|이번\s*주말)(?:\s*체크인)?$/.test(label(el));
  }) || [...document.querySelectorAll('[aria-selected=true],[data-start-date],[data-checkin],[data-checkout],[data-selected-date]')]
    .some(el => shown(el) && !excluded(el) && (datePattern.test(label(el)) ||
      ['startDate','checkin','checkout','selectedDate'].some(k => datePattern.test(el.dataset[k] || ''))));
  const formDate = [...document.querySelectorAll('input[name],time[datetime], [class*="stay_date" i],[class*="selected_date" i]')].some(el => {
    if (excluded(el) || el.closest('article,li,[role=listitem]')) return false;
    if (el.tagName === 'INPUT') return /^(?:checkin|checkout|startdate|enddate|arrivaldate|departuredate)$/i.test(el.name) && /\d{4}[-.]?\d{2}[-.]?\d{2}/.test(el.value);
    return shown(el) && datePattern.test(label(el)) && /(?:체크인|체크아웃|부터|~|–|\d+\s*박)/.test(label(el));
  });
  const selectedFilter = controls.some(el => el.getAttribute('aria-selected') === 'true' &&
    (el.getAttribute('role') === 'tab' && !/^(?:전체|모든\s*객실|객실|상품|예약)(?:\s*(?:목록|보기|상품|객실))?$/.test(label(el))));
  const listHeads = [...document.querySelectorAll('h1,h2,h3,[role=heading],[class*="list_title" i]')]
    .filter(el => shown(el) && !excluded(el) && !el.closest('li,article,[role=listitem]')).map(text);
  const overall = /^(?:전체\s*(?:객실|상품|사이트)|모든\s*(?:객실|상품)|(?:객실|상품|사이트)(?:\s*전체|\s*목록|\s*리스트))(?:\s*\(?\d+\s*개?\)?)?$/;
  const totals = listHeads.map(t => /^(?:전체\s*)?(?:객실|상품|사이트)(?:\s*(?:목록|전체))?\s*\(?(\d+)\s*개\)?$/.exec(t)).filter(Boolean).map(m=>Number(m[1]));
  const section = /^\/(?:booking\/\d+\/bizes\/\d+)\/items\/\d+\/?$/;
  const productLinks = [...document.querySelectorAll('a[href]')].filter(el => shown(el) && !excluded(el) && section.test(new URL(el.href).pathname));
  const anchors = el => [...el.querySelectorAll('a[href]')].filter(a => shown(a) && section.test(new URL(a.href).pathname));
  const cardSelector = 'li,article,[role=listitem],[data-item-id],[class*="item_card" i],[class*="ProductCard"]';
  const seen = new Set(), cards = [];
  let incomplete = ambiguousPager || nav.length > 1 || new Set(totals).size > 1;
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
    const links = [...new Set((node === a ? [a] : anchors(node)).map(el=>el.href))];
    if (links.length !== 1 || text(node).length > 4000) { incomplete=true; continue; }
    const named = [...node.querySelectorAll('[data-product-title],span.fjSjb,h2,h3,[class*="item_title" i],[class*="productname" i],[class*="item_name" i],strong')]
      .find(el=>shown(el) && !el.closest(priceSelector) && !/^[0-9,.~ 원-]+$/.test(text(el)));
    const img = a.querySelector('img[alt]');
    const firstLine = (a.innerText || '').split('\n').map(norm).find(Boolean);
    const title = named ? text(named) : (firstLine || (img && !/^(?:객실|상품)?\s*(?:이미지|사진)$/.test(norm(img.alt)) ? norm(img.alt) : ''));
    const visibleText = (node.innerText || '').trim();
    const capacity = /기준\s*\d+\s*인(?:\s*\(최대\s*\d+\s*인\))?/.test(visibleText);
    const siteSpec = /(?:사이트|데크|파쇄석|강돌|강자갈|잔디)[^\n]{0,60}\d+(?:\.\d+)?\s*m\s*[xX×*]\s*\d+(?:\.\d+)?\s*m/i.test(visibleText) ||
      /사이트\s*\([^)]*\d+(?:\.\d+)?\s*[m㎡][^)]*\)/.test(visibleText);
    const lodgingSpec = /(?:객실|독채|펜션|카라반|방갈로|글램핑)\s*\([^)]*(?:침실|욕실|면적|㎡)[^)]*\)/.test(visibleText) ||
      /(?:일반객실|독채|펜션|카라반|방갈로|글램핑)[,， ]+기준\s*\d+\s*인/.test(visibleText) && /(?:침실|욕실)\s*\d+/.test(visibleText);
    const physicalSite = capacity && (siteSpec || lodgingSpec) && /^\/booking\/3\/bizes\/\d+\/?$/.test(location.pathname);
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
    const datedStatus = /^(?:예약\s*가능|예약\s*마감|매진|예약\s*완료|잔여\s*\d+\s*(?:개|실))$/;
    const status = labels.some(line=>datedStatus.test(line)) || [...node.querySelectorAll('span,strong,button,[role=status]')].some(el=>shown(el) && !el.children.length &&
      datedStatus.test(text(el)));
    const path = new URL(links[0]).pathname;
    cards.push({itemKey:'product:'+path, itemUrl:links[0], title, text:visibleText, schemaVersion:3, unitEvidence:!!title, datedStock:status,
      singleUnit:/^(?:1|true)$/.test(node.dataset.physicalUnit || '') || /(?:객실|사이트)\s*(?:수|개수)\s*[:：]?\s*1\s*(?:실|개)/.test(visibleText),
      physicalSite, overnightEvidence:physicalSite || /(?:최소\s*\d+\s*박|1\s*박\s*(?:기준|당|요금)|체크[ -]?인[\s\S]*체크[ -]?아웃|캠핑사이트[,，]?\s*기준\s*\d+\s*인)/.test(visibleText),
      basePriceBlocks:prices});
  }
  const hasPlaceholder = controls.some(el=>placeholder.test(label(el)));
  const dateFree = !activeDate && !formDate && !selectedFilter && !cards.some(c=>c.datedStock);
  const nodes = [...seen], parent = nodes[0]?.parentElement;
  const unitList = nodes.length > 0 && (nodes.every(n=>n.closest('ul,ol,[role=list],[class*="list" i]')) ||
      nodes.every(n=>n.parentElement === parent) && (nodes.length > 1 || nodes[0].closest('main,[role=main]')));
  const directUnits = unitList && cards.length > 0 && cards.some(c=>c.physicalSite);
  const inventoryScope = listHeads.some(t => overall.test(t)) || totals.length > 0 || hasPlaceholder && cards.length > 0 || directUnits;
  const unknownCard = [...document.querySelectorAll('li,article,[role=listitem],[data-item-id]')].some(n=>
    shown(n) && !excluded(n) && !anchors(n).length && !n.closest('nav') && /최소\s*\d+\s*박|(?:객실|숙박)\s*요금/.test(text(n)) &&
    !n.parentElement.closest('li,article,[role=listitem]'));
  const target = nav[0], href = target?.getAttribute('href');
  return {url:location.href, catalogCards:cards, catalogUndated:dateFree, catalogScope:inventoryScope,
    catalogIncomplete:incomplete || unknownCard || cards.length >= 1000, catalogTotal:totals[0] ?? null,
    catalogNext:target ? (href && !href.startsWith('#') ? target.href : 'button') : ''};
}
"""
