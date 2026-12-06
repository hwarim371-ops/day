"""Verify a missing room quote against the same product's dated booking detail."""
import re
import time
from collections import Counter
from datetime import timedelta

from room_classifier import normalize
from room_stays import BOOKING_CLOSED_LABELS, CONFIRMED_SALE_LABELS, DETAIL_NON_OPERATING, DETAIL_UNAVAILABLE, WEATHER_CLOSURE, dated_item_url

# Extract only small visible blocks beside the selected stay, excluding calendars,
# other products, recommendation lists and reviews. Never activate a booking action.
READ_DETAIL = r"""
(expectedTitle) => {
  const visible = el => !el.closest('[hidden],[aria-hidden="true"]') && el.getClientRects().length > 0 &&
    el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const text = el => (el.innerText || '').trim();
  const norm = value => value.replace(/[\s\u200b]+/g, '').toLowerCase();
  const blocked = /서비스 이용이 제한|접근이 제한|자동입력 방지|비정상적인 접근/.test(document.body?.innerText || '');
  if (blocked) return {blocked: true};
  if (document.querySelector('[aria-busy="true"]')) return false;
  const excluded = '[role="grid"],[class*="calendar" i],[class*="review" i],[class*="recommend" i],aside,' +
    '[class*="promotion" i],[class*="coupon" i],[class*="notice" i],[class*="policy" i]';
  const headings = document.querySelectorAll('h1,h2,h3,[role="heading"],strong,[class*="title" i],[class*="name" i]');
  const names = Array.from(headings).filter(el => !el.closest(excluded) && visible(el) && norm(text(el)) === norm(expectedTitle));
  if (!names.length) return false;
  const generic = /^(?:예약|숙박|객실|요금|가격|선택|이용)(?:정보|요금|상세|일정|기간|선택|안내|확인|내역|금액|상태)?$/;
  const otherHeadings = Array.from(document.querySelectorAll('h1,h2,h3,[role="heading"],[class*="item_title" i],[class*="product_name" i]'))
    .filter(el => visible(el) && !el.closest(excluded) && text(el) && norm(text(el)) !== norm(expectedTitle) && !generic.test(norm(text(el))));
  const boundary = 'article,li,[role="listitem"],main,[class*="product" i]';
  const owns = el => {
    for (let root = el; root && root !== document.body; root = root.parentElement) {
      if (otherHeadings.some(heading => root.contains(heading))) return false;
      const links = Array.from(root.querySelectorAll('a[href*="/bizes/"][href*="/items/"]'));
      if (links.some(a => new URL(a.href).pathname !== location.pathname)) return false;
      if (names.some(name => root.contains(name))) return true;
      if (root.matches(boundary)) return false;
    }
    return false;
  };
  const blocks = new Map();
  for (const start of document.querySelectorAll('button,[role="button"],dt,span,strong,time,label,p,div')) {
    if (start.children.length > 3 || start.closest(excluded) || !visible(start)) continue;
    const label = text(start);
    if (label.length > 90 || !/(?:체크인|숙박일정|숙박 일정|\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}[.-]\s*\d{1,2})/.test(label)) continue;
    if (start.querySelector(boundary) || !owns(start)) continue;
    for (let el = start, depth = 0; el && el !== document.body && depth < 6; el = el.parentElement, depth++) {
      const value = text(el);
      if (value.length > 480 || el.closest(excluded) || el.querySelector(excluded)) break;
      if (Array.from(el.querySelectorAll('*')).some(child => !visible(child) && child.textContent.trim())) break;
      if (Array.from(el.querySelectorAll(boundary)).some(child =>
          child.querySelector('h1,h2,h3,strong,img[alt]') && !names.some(name => child.contains(name)))) break;
      if (!owns(el)) continue;
      const links = Array.from(el.querySelectorAll('a[href*="/bizes/"][href*="/items/"]'));
      if (links.some(a => new URL(a.href).pathname !== location.pathname)) break;
      if (!((/체크인/.test(value) && /체크아웃/.test(value)) || /1\s*박/.test(value))) continue;
      const indicators = [...el.querySelectorAll('[role="status"],[class*="soldout" i],button,[role="button"],[class*="status" i]')];
      const statuses = indicators.filter(n => visible(n) && !n.closest('nav,[role="navigation"],[role="progressbar"],[class*="step" i]'))
        .map(n => {
          const label = text(n) || n.getAttribute('aria-label') || '';
          if (/^(?:예약하기|예약가능|즉시예약|지금예약|예약신청)$/.test(norm(label)))
            return n.disabled === true || n.closest('[aria-disabled="true"],fieldset[disabled]') ? '예약불가' : '예약가능';
          return label;
        }).filter(label => label.length <= 32);
      blocks.set(value, statuses);
    }
  }
  if (!blocks.size) return false;
  const lodging = /(?:캠핑사이트|오토캠핑|글램핑|카라반|일반객실|독채|캐빈|방갈로)[,\s]+기준\s*\d+\s*인/;
  const otherStay = /데이유즈|당일이용|시간\s*이용|최소\s*(?:[2-9]|\d{2,})\s*박/;
  const specs = Array.from(document.querySelectorAll('p,span,li,dd,div')).filter(el => {
    if (el.childElementCount > 2) return false;
    const value = text(el);
    return value.length <= 140 && (lodging.test(value) || otherStay.test(value)) && visible(el)
      && !el.closest(excluded) && !el.querySelector(excluded) && owns(el);
  }).map(text);
  const overnightUnit = specs.some(t => lodging.test(t)) && !specs.some(t => otherStay.test(t));
  return {url: location.href, title: expectedTitle, overnightUnit, blocks: [...blocks].map(([text, statuses]) => ({text, statuses}))};
}
"""
# A booking form can render the stay selector before it renders the invoice.
# Re-read the same bounded DOM after a short settle when either field is absent.
SETTLED_DETAIL = """
async ({title, statusOnly}) => {
  const read = (""" + READ_DETAIL + """);
  const initial = read(title);
  if (!initial || initial.blocked) return initial;
  const hasQuote = !statusOnly && initial.blocks.some(section => /[0-9,]+\\s*원/.test(section.text));
  const hasStatus = initial.blocks.some(section => section.statuses.some(label =>
      /^(?:매진|마감|예약마감|예약가능|예약완료|예매완료|판매완료|휴장|휴무|예약불가)$/.test(label.replace(/\\s/g, ''))));
  if (hasStatus && (statusOnly || hasQuote)) return initial;
  await new Promise(resolve => setTimeout(resolve, 850));
  return read(title);
}
"""
DATE = re.compile(r"(?<!\d)(?:(\d{4})\s*[년.\-/]\s*)?(\d{1,2})\s*[월.\-/]\s*(\d{1,2})(?:\s*일)?(?!\d)")
QUOTE = re.compile(r"(?:1\s*박\s*(?:요금|가격|금액)|(?:기본\s*)?(?:숙박|객실|사이트)\s*(?:요금|금액))\s*[:：]?\s*"
                   r"(\d{1,3}(?:,\d{3})+|\d+)\s*원", re.I)
STATUSES = CONFIRMED_SALE_LABELS | DETAIL_NON_OPERATING | DETAIL_UNAVAILABLE | BOOKING_CLOSED_LABELS | {"예약가능"}


def detail_proof(page, card, checkin, *, status_only=False):
    if not dated_item_url(page.get("url"), card["itemKey"], checkin) or normalize(page.get("title")) != normalize(card["title"]):
        return {"detailCheck": "unverified"}
    amounts, labels, verified, ambiguous = set(), set(), False, False
    checkout = checkin + timedelta(days=1)
    for section in page.get("blocks", []):
        block = section["text"]
        days = DATE.findall(block)
        if len(days) != 2 or any((int(month), int(day)) != (expected.month, expected.day)
                                or (year and int(year) != expected.year)
                                for (year, month, day), expected in zip(days, (checkin, checkout))):
            continue
        if any(int(n) != 1 for n in re.findall(r"(?<!\d)(\d+)\s*박", block)):
            continue
        if not (("체크인" in block and "체크아웃" in block) or
                (re.search(r"(?<!\d)1\s*박", block) and re.search(r"[~～–—]|부터|\s-\s", block))):
            continue
        verified = True
        labels.update(normalize(label) for label in section.get("statuses", []) if normalize(label) in STATUSES)
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if any(WEATHER_CLOSURE.fullmatch(normalize(label)) for label in [*lines, *section.get("statuses", [])]):
            labels.add("휴장")
        if status_only:
            continue
        for index, line in enumerate(lines):
            for candidate in (line, line + " " + lines[index + 1] if index + 1 < len(lines) else ""):
                quote = QUOTE.fullmatch(candidate)
                if quote:
                    amounts.add(int(quote.group(1).replace(",", "")))
            if (line in {"부터", "이상", "이하", "최대", "최소"}
                    or re.search(r"\d[\d,]*\s*(?:원\s*)?(?:부터|이상|이하|[~～–—])", DATE.sub("", line))
                    or re.fullmatch(r"[~～–—-]", line)):
                ambiguous = True
    if not verified:
        return {"detailCheck": "unverified"}
    proof = {"detailCheck": "verified", "detailStatusLabels": sorted(labels)}
    if page.get("overnightUnit") is True:
        proof["detailOvernightUnit"] = True
    if status_only:
        return proof
    proof["detailPriceAmount"] = next(iter(amounts)) if len(amounts) == 1 and 0 not in amounts and not ambiguous else None
    if ambiguous:
        proof["detailPriceIssue"] = "range"
    elif len(amounts) > 1 or 0 in amounts:
        proof["detailPriceIssue"] = "unconfirmed"
    return proof


class DetailReader:
    """Share evidence across split entries/rechecks, with a single run-wide budget."""
    def __init__(self):
        self.cache = {}
        self.attempts = Counter()
        self.remaining_seconds = 360
        self.blocked = False

    def read(self, context, cards, checkin, *, status_only=False):
        candidates = {(checkin, card["itemKey"], normalize(card["title"]), status_only): card for card in cards
                      if dated_item_url(card.get("itemUrl"), card.get("itemKey", ""), checkin)}
        titles_per_item = Counter(key[1] for key in candidates)
        unseen = [(key, card) for key, card in candidates.items() if titles_per_item[key[1]] == 1
                  and (key not in self.cache or self.cache[key]["detailCheck"] == "unavailable" and self.attempts[key] < 2)]
        # A recheck should reach rooms deferred by the first pass before repeating failed reads.
        unseen.sort(key=lambda item: self.attempts[item[0]])
        start = time.monotonic()
        deadline = start + min(15, max(0, self.remaining_seconds))
        try:
            for index in range(0, len(unseen), 3):
                if self.blocked or time.monotonic() >= deadline:
                    break
                pages = []
                try:
                    for key, card in unseen[index:index + 3]:
                        if time.monotonic() >= deadline:
                            break
                        try:
                            self.cache.pop(key, None)
                            self.attempts[key] += 1
                            page = context.new_page()
                            pages.append((key, card, page))
                            response = page.goto(card["itemUrl"], wait_until="commit", timeout=self._timeout(deadline, 2500))
                            if response and response.status in (403, 429):
                                self.blocked = True
                                break
                            if response and response.status >= 400:
                                self.cache[key] = {"detailCheck": "unavailable"}
                        except Exception:
                            self.cache[key] = {"detailCheck": "unavailable"}
                    for key, card, page in pages:
                        if self.blocked or time.monotonic() >= deadline:
                            break
                        if key in self.cache:
                            continue
                        try:
                            value = page.wait_for_function(SETTLED_DETAIL, arg={"title": card["title"], "statusOnly": status_only}, polling=250,
                                                           timeout=self._timeout(deadline, 2500)).json_value()
                            if value.get("blocked"):
                                self.blocked = True
                                break
                            self.cache[key] = detail_proof(value, card, checkin, status_only=status_only)
                        except Exception:
                            self.cache[key] = {"detailCheck": "unavailable"}
                finally:
                    for _, _, page in pages:
                        if not page.is_closed():
                            page.close()
        finally:
            self.remaining_seconds -= time.monotonic() - start
        default = {"detailCheck": "blocked" if self.blocked else "deferred"}
        return {key[1]: self.cache.get(key, default) if titles_per_item[key[1]] == 1 else {"detailCheck": "unverified"}
                for key in candidates}

    @staticmethod
    def _timeout(deadline, maximum):
        return max(1, min(maximum, int(1000 * (deadline - time.monotonic()))))
