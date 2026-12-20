/* Owner-only UI and HMAC-authenticated GitHub worker bridge. */
const ROLES = ['db.xlsx', 'result.xlsx', 'catalog.json', 'workspace.json', 'state.json', 'history.json'];
const TERMINAL = ['completed', 'issues', 'stopped', 'failed', 'interrupted'];
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const MAX_ZIP = 8000000;
const MAX_EXPANDED = 24000000;
const QUEUE_MAX_MS = 120 * 60 * 1000;
const QUEUE_UNVERIFIED_MS = 45 * 60 * 1000;
const EMPTY_JOB_GRACE_MS = 2 * 60 * 1000;
const STARTUP_RETRY_CODES = ['INVALID_JSON', 'RESPONSE_URL_EXPIRED', 'TIMEOUT', 'NETWORK_ERROR',
  'CONNECTION_RESET', 'SERVICE_TEMPORARY', 'BUSY'];

function props_() { return PropertiesService.getScriptProperties(); }
function setting_(name) {
  const value = props_().getProperty(name);
  if (!value) throw new Error('설정이 필요합니다: ' + name);
  return value;
}
function owner_() {
  const email = Session.getActiveUser().getEmail().toLowerCase();
  if (!email || email !== setting_('OWNER_EMAIL').toLowerCase()) throw new Error('소유자 계정으로 로그인해 주세요.');
}
function bridgeError_(code, message, retryable) {
  const error = new Error(message);
  error.bridgeCode = code;
  error.retryable = retryable === true;
  return error;
}
function jobRecordError_(code, message, retryable) {
  const error = bridgeError_(code, message, retryable);
  error.jobRecordUnavailable = true;
  return error;
}
function locked_(fn) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(15000)) throw bridgeError_('BUSY', '다른 요청 처리 중입니다. 잠시 후 자동으로 다시 연결합니다.', true);
  try { return fn(); } finally { lock.releaseLock(); }
}
function json_(id) { return JSON.parse(DriveApp.getFileById(id).getBlob().getDataAsString('UTF-8')); }
function saveJson_(folder, name, value) { return folder.createFile(name, JSON.stringify(value), 'application/json').getId(); }
function hex_(bytes) { return bytes.map(b => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join(''); }
function sha_(bytes) { return hex_(Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes)); }
function same_(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
function iso_() { return new Date(Date.now() + 9 * 3600000).toISOString().replace('Z', '+09:00'); }
function root_() { return DriveApp.getFolderById(setting_('ROOT_FOLDER_ID')); }
function jobsFolder_() { return DriveApp.getFolderById(setting_('JOBS_FOLDER_ID')); }
function manifest_(id) {
  const cache = CacheService.getScriptCache(), key = 'manifest:' + id;
  const cached = cache.get(key);
  if (cached) return JSON.parse(cached);
  const value = json_(id), text = JSON.stringify(value);
  if (text.length < 20000) cache.put(key, text, 21600);
  return value;
}
function current_() { return manifest_(setting_('CURRENT_MANIFEST_ID')); }
function fileUrl_(id) { return 'https://drive.google.com/file/d/' + id + '/view'; }

// Display order is independent of worker snapshots and never rewrites booking data.
function listOrder_() {
  const id = props_().getProperty('LIST_ORDER_FILE_ID');
  if (!id) return {keys: [], revision: ''};
  const cache = CacheService.getScriptCache(), cached = cache.get('list-order:' + id);
  if (cached) return JSON.parse(cached);
  const value = json_(id), text = JSON.stringify(value);
  if (text.length < 20000) cache.put('list-order:' + id, text, 21600);
  return value;
}
function saveListOrder_(payload) {
  const state = json_(current_().files['state.json']), order = listOrder_();
  if (!payload || payload.revision !== state.revision || payload.order_revision !== order.revision)
    throw new Error('목록 또는 순서가 변경되었습니다. 창을 닫고 새로고침한 뒤 다시 정렬해 주세요.');
  const active = state.entries.filter(e => !e.archived).map(e => e.key), keys = payload.keys;
  if (!Array.isArray(keys) || keys.length > 5000 || keys.length !== active.length
      || new Set(keys).size !== keys.length || keys.some(k => typeof k !== 'string' || !active.includes(k)))
    throw new Error('목록이 변경되었습니다. 활성 항목 전체의 순서를 확인해 주세요.');
  const known = new Set(state.entries.map(e => e.key));
  const value = {keys: keys.concat(order.keys.filter(k => known.has(k) && !active.includes(k))), revision: Utilities.getUuid()};
  const text = JSON.stringify(value);
  let id = props_().getProperty('LIST_ORDER_FILE_ID');
  if (id) DriveApp.getFileById(id).setContent(text);
  else {
    id = saveJson_(root_(), '캠핑장_목록순서.json', value);
    props_().setProperty('LIST_ORDER_FILE_ID', id);
  }
  const cache = CacheService.getScriptCache();
  cache.remove('list-order:' + id);
  if (text.length < 20000) cache.put('list-order:' + id, text, 21600);
  return {display_order: value.keys, order_revision: value.revision};
}

function findJob_(id) {
  if (!UUID.test(id || '')) throw new Error('잘못된 작업번호');
  const files = jobsFolder_().getFilesByName(id + '.json');
  if (!files.hasNext()) return null;
  const file = files.next();
  if (files.hasNext()) throw jobRecordError_('JOB_RECORD_INVALID', '중복 작업 기록. 관리자 확인 필요');
  const read = () => file.getBlob().getDataAsString('UTF-8');
  let text = read();
  if (text === '') {
    const modified = file.getLastUpdated().getTime();
    if (file.getSize() === 0 && Date.now() - modified >= EMPTY_JOB_GRACE_MS) {
      text = read();
      if (text === '' && file.getSize() === 0 && file.getLastUpdated().getTime() === modified) {
        throw jobRecordError_('JOB_RECORD_EMPTY', '작업 기록 파일이 비어 있어 이 작업의 실행을 확인할 수 없습니다.');
      }
    }
    if (text === '') throw jobRecordError_('SERVICE_TEMPORARY', '작업 기록을 다시 확인 중입니다. 잠시 후 새로고침해 주세요.', true);
  }
  let job;
  try { job = JSON.parse(text); } catch (_) { /* Invalid records stay fenced. */ }
  if (!job || job.id !== id || !job.payload || typeof job.payload !== 'object' || Array.isArray(job.payload)
      || !Array.isArray(job.nonces)
      || !['queued', 'running', ...TERMINAL].includes(job.state)) {
    throw jobRecordError_('JOB_RECORD_INVALID', '작업 기록 형식을 확인할 수 없습니다. 관리자 확인이 필요합니다.');
  }
  job._fileId = file.getId();
  return job;
}
function trackedJob_(key, forMonitor = false) {
  const props = props_(), id = props.getProperty(key);
  if (!id) return null;
  try { return findJob_(id); }
  catch (error) {
    if (error.bridgeCode === 'JOB_RECORD_EMPTY') {
      // A verified empty file holds no usable lease. Preserve it and release only its pointers.
      for (const name of ['ACTIVE_JOB_ID', 'STARTUP_RETRY_JOB_ID']) {
        if (props.getProperty(name) === id) props.deleteProperty(name);
      }
      return null;
    }
    if (forMonitor && error.jobRecordUnavailable) return null;
    throw error;
  }
}
function saveJob_(job) {
  const value = Object.assign({}, job);
  delete value._fileId;
  if (job._fileId) DriveApp.getFileById(job._fileId).setContent(JSON.stringify(value));
  else job._fileId = saveJson_(jobsFolder_(), job.id + '.json', value);
  CacheService.getScriptCache().remove('job-summary:' + job.id);
}
function displayJob_(id, recover, manifest) {
  try {
    const job = findJob_(id);
    return publicJob_(recover ? recoverJob_(job) : job);
  } catch (error) {
    if (!error.jobRecordUnavailable) throw error;
    return unreadableJob_(id, error, manifest || current_());
  }
}
function unreadableJob_(id, error, manifest, active = false) {
  const job = {id: id, kind: '작업 기록', payload: {}, state: active ? 'running' : 'interrupted', message: error.message};
  if (manifest.job_id === id && manifest.outcome && ['completed', 'issues', 'stopped'].includes(manifest.outcome.state)) {
    progress_(job, manifest.outcome, true);
    Object.assign(job, {state: manifest.outcome.state, response: manifest.response, finished_at: manifest.created_at});
  }
  return {...publicJob_(job), job_record_unavailable: true};
}
function summaryJob_(id, manifest) {
  const cache = CacheService.getScriptCache();
  const cached = cache.get('job-summary:' + id);
  if (cached) return JSON.parse(cached);
  const job = displayJob_(id, false, manifest);
  delete job.logs;
  delete job.response;
  job.remote_log = true;
  if (TERMINAL.includes(job.state) && !job.job_record_unavailable) cache.put('job-summary:' + id, JSON.stringify(job), 300);
  return job;
}
function recentJobIds_() {
  try {
    const ids = JSON.parse(props_().getProperty('RECENT_JOB_IDS') || '[]');
    if (Array.isArray(ids)) return ids.filter(id => typeof id === 'string' && UUID.test(id)).slice(0, 30);
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
  }
  console.error(JSON.stringify({event:'recent_job_index_invalid'}));
  return [];
}
function publicJob_(job) {
  if (!job) return {state: 'idle', message: '대기 중', total: 0, completed: 0, logs: []};
  return {id: job.id, kind: job.kind, state: job.state, date: job.payload.date || null,
    catalog_review: job.catalog_review || null,
    scheduled_date: job.scheduled_date || null, retry_count: job.retry_count || 0,
    change_review_requested: job.payload.change_review === true, change_review: job.change_review || null,
    ai_monitor_requested: job.payload.ai_monitor === true, ai_review_requested: job.payload.ai_review === true,
    source_job_id: job.catalog_source_job_id || job.payload.source_job_id || null, ai_review: job.ai_review || null,
    unpublished_review: ['failed','interrupted'].includes(job.state) ? (job.unpublished_review || null) : null,
    started_at: job.started_at, finished_at: job.finished_at || null,
    message: job.message, total: job.total || 0, completed: job.completed || 0,
    normal: job.normal || 0, issues: job.issues || 0, logs: job.logs || [],
    response: job.response || null};
}
function failJob_(job, message, finishedAt) {
  Object.assign(job, {state: 'failed', message: message.slice(0, 600), finished_at: finishedAt || iso_()});
  job.logs = (job.logs || []).concat([{time: job.finished_at, text: job.message}]).slice(-150);
  saveJob_(job);
  if (props_().getProperty('ACTIVE_JOB_ID') === job.id) props_().deleteProperty('ACTIVE_JOB_ID');
}
function recoverJob_(job) {
  if (!job || TERMINAL.includes(job.state)) return job;
  const manifest = current_();
  // Recover a crash after publishing the snapshot but before recording completion.
  if (manifest.job_id === job.id) {
    progress_(job, manifest.outcome, true);
    Object.assign(job, {state: manifest.outcome.state, response: manifest.response, finished_at: manifest.created_at, published_manifest: setting_('CURRENT_MANIFEST_ID')});
    saveJob_(job);
    return job;
  }
  const age = Date.now() - Date.parse(job.heartbeat || job.started_at);
  const startup = job.startup_recovery && !job.worker_started;
  const queueAge = Date.now() - Date.parse(job.started_at);
  const verifiedWaiting = ['queued', 'in_progress', 'waiting', 'pending', 'requested'].includes(job.github_status)
    && Date.now() - Date.parse(job.github_checked_at || '') < 5 * 60 * 1000;
  const targetDay = job.scheduled_date || ((job.catalog_source_job_id || job.payload.today_only === true) && job.payload.date);
  const dateExpired = targetDay && targetDay !== iso_().slice(0,10);
  const missedStart = dateExpired && !job.worker_started;
  const expired = missedStart || (job.state === 'queued'
    ? queueAge > QUEUE_MAX_MS || (!verifiedWaiting && queueAge > QUEUE_UNVERIFIED_MS)
    : age > (startup ? 15 : 5) * 60 * 1000);
  if (expired) {
    const reason = missedStart ? '예약 수집 대상 날짜가 지나 시작하지 않았습니다.' : job.state === 'queued'
      ? 'GitHub 실행 대기 한도를 초과했습니다. 객실 수집은 시작하지 않았습니다.'
      : (job.worker_started ? '수집 중 클라우드 연결이 끊겼습니다.' : '수집 시작 전 클라우드 연결 대기 시간을 초과했습니다.');
    const message = reason + ' 마지막 저장 결과는 유지됩니다.';
    Object.assign(job, {state: 'interrupted', message: message, finished_at: iso_()});
    job.logs = (job.logs || []).concat([{time: job.finished_at, text: message}]).slice(-150);
    saveJob_(job);
  }
  return job;
}
function active_() {
  const job = recoverJob_(trackedJob_('ACTIVE_JOB_ID'));
  if (job && TERMINAL.includes(job.state)) props_().deleteProperty('ACTIVE_JOB_ID');
  return job;
}
// Project archived sales receipts without changing their saved snapshot.
function legacySalesLedger_(sales, day) {
  if (!sales || sales.price_basis === 'ledger') return;
  const rows = sales.rooms;
  sales.priced_reserved = 0;
  sales.revenue = sales.reserved === 0 && sales.total > 0 ? 0 : null;
  if (!Array.isArray(rows) || sales.date !== day || !/^\d{4}-\d\d-\d\d$/.test(day) || day >= '9999-12-31') return;
  const stamp = Date.parse(day + 'T00:00:00Z');
  if (!Number.isFinite(stamp) || new Date(stamp).toISOString().slice(0,10) !== day) return;
  const next = new Date(stamp + 86400000).toISOString().slice(0,10);
  if (rows.length !== sales.total || sales.total === 0 || sales.available + sales.reserved !== sales.total
      || !rows.every(room => room && datedRoomLink_(room.source_url,room.item_key,day,next) &&
        (room.availability_state === 'available' && room.sale_confirmed === false ||
         room.availability_state === 'closed' && room.sale_confirmed === true))
      || new Set(rows.map(room => room.item_key)).size !== rows.length) return;
  const booked = rows.filter(room => room.sale_confirmed);
  if (booked.length !== sales.reserved) return;
  for (const room of rows) {
    if (!['manual','catalog_high'].includes(room.price_source) || !legacyUnitPrice_(room.price_amount)) {
      room.price_amount = null;
      room.price_source = null;
    }
  }
  const priced = booked.filter(room => room.price_amount !== null);
  sales.price_basis = 'ledger';
  sales.priced_reserved = priced.length;
  sales.revenue = priced.length === booked.length ? priced.reduce((sum,room) => sum + room.price_amount, 0) : null;
}
function compactState_(state) {
  // Raw page text remains in the private snapshot; the editor needs labels only.
  (state.entries || []).forEach(entry => {
    legacySalesLedger_(entry.result && entry.result.selected_day_sales, entry.result && entry.result.date);
    Object.keys(entry.item_groups || {}).forEach(group => {
      entry.item_groups[group] = entry.item_groups[group].map(item => {
        const small = {};
        ['itemKey', 'title', 'decision', 'reason', 'mode', 'room_name', 'target_key'].forEach(k => small[k] = item[k]);
        return small;
      });
    });
  });
  return state;
}
// A legacy release stored raw status labels separately from its per-room checks.
// Project only this immutable collection's verified receipts into the owner view.
function datedRoomLink_(url, key, day, next) {
  const match = /^https:\/\/(?:m\.)?booking\.naver\.com(\/booking\/\d+\/bizes\/\d+\/items\/\d+)\?([^#]*)(?:#.*)?$/.exec(url || '');
  if (!match || 'product:' + match[1] !== key) return false;
  const dates = {startDate: [], endDate: []};
  try {
    for (const pair of match[2].split('&')) {
      const split = pair.indexOf('=');
      const name = decodeURIComponent(split < 0 ? pair : pair.slice(0, split));
      if (Object.prototype.hasOwnProperty.call(dates, name))
        dates[name].push(decodeURIComponent(split < 0 ? '' : pair.slice(split + 1)));
    }
  } catch (_) { return false; }
  return dates.startDate.length === 1 && dates.startDate[0] === day && dates.endDate.length === 1 && dates.endDate[0] === next;
}

function legacyDayJob_(job, outcome) {
  if (!job || !outcome || !job.id || job.kind !== 'collect' || !['completed','issues'].includes(job.state)
      || job.result_saved !== true || !Number.isSafeInteger(job.total) || job.total < 1 || job.completed !== job.total
      || !job.finished_at || !job.started_at || job.finished_at < job.started_at
      || !['id','kind','state','date','started_at','finished_at','result_saved','total','completed'].every(k => outcome[k] === job[k])) return null;
  const day = job.date;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || day === '9999-12-31') return null;
  const stamp = Date.parse(day + 'T00:00:00Z');
  return Number.isFinite(stamp) && new Date(stamp).toISOString().slice(0,10) === day
    ? {day:day, next:new Date(stamp + 86400000).toISOString().slice(0,10), start:job.started_at, end:job.finished_at} : null;
}

function legacyRoomName_(name) {
  return String(name || '').replace(/[\s\u200b]/g,'').toLowerCase();
}

function legacyOnlyOne_(rows, key) {
  // A duplicate item ID or normalized title makes every occurrence ambiguous.
  const found = new Map();
  for (const row of rows) {
    const value = key(row);
    if (value) found.set(value, found.has(value) ? null : row);
  }
  return found;
}

function legacyGroupedTitle_(title) {
  // A bracketed zone range can prefix a different, unique pitch identifier.
  // The terminal pitch (e.g. "[데크C1-4] 데크C-01") is the unit in that case.
  title = String(title || '').replace(/^\[[^\],，~～〜–—]+\]\s*(?=[a-z가-힣]+\s*[-_]\d+\s*$)/i,'');
  return /통\s*대관|전체\s*(?:구역\s*)?대관|구역\s*전체\s*(?:를\s*)?대관/.test(title) ||
    /\d+\s*[~～〜–—,，]\s*(?:[a-z]\s*[-_]?)?\d+|[a-z]\d+\s*-\s*(?:[a-z]\s*)?\d+/i.test(title);
}

function legacyIndividualCard_(card, registered, boundRoster) {
  const title = String(card.title || ''), body = String(card.text || '');
  if (card.schemaVersion !== 3 || card.unitEvidence !== true || card.overnightEvidence !== true
      || !title || card.ratePlanEvidence || card.stayEvidence || card.inventoryUnitCount || card.occupancyScope === 'room_type'
      || (card.inventoryUnits || []).length > 1 || (card.stayMembers || []).length > 1 || legacyGroupedTitle_(title)
      || /랜덤|임의\s*배정|현장\s*배정|객실\s*(?:타입|유형)|룸\s*타입|사이트\s*타입|(?:객실|사이트)\s*\d+\s*(?:개|실)\s*(?:중|보유)|최소\s*(?:[2-9]|\d{2,})\s*박|선착순\s*배정|무작위\s*배정|지정\s*불가(?:능)?|사이트\s*(?:지정\s*)?불가|(?:현장|랜덤|임의)\s*(?:지정|추첨)|(?:복수|다수)\s*(?:객실|사이트)|(?:사이트|객실|데크|호실)\s*(?:번호\s*)?미지정/.test(body)
      || /연박|특가|패키지|할인|프로모션|얼리버드|이벤트|평일\s*전용|주말\s*전용|\d+\s*박\s*(?:전용|상품)|\b(?:PKG|PACKAGE)\b|[[(]\s*(?:[2-9]|\d{2,})\s*박/i.test(title)
      || !body.split('\n').some(line => legacyRoomName_(line) === legacyRoomName_(title))) return false;
  return boundRoster && registered || card.singleUnit === true ||
    /(?:^|[\s(\[])[a-z]\s*[-_]?\d{1,3}\s*(?:카라반|글램핑|사이트|객실|캐빈|캠핑하우스)|(?:^|[\s(\[])\d{1,3}봉\s*(?=$|[\[(])|^(?:[a-z]|[가-힣]{1,8})동(?=\s*(?:$|[\[(]))/i.test(title) ||
    /(?:^|[\s(\[-])(?:[A-Z]\d{0,3}|\d{1,3})\s*(?:번|호|동)?(?:$|[\s,):\]-])|(?:단독|독채)\s*(?:한\s*동|1\s*동)|(?:데크|강자갈|강돌|파쇄석|잔디|카라반|글램핑|사이트|객실|캐빈)\s*[-_]?\s*\d+|[a-z가-힣]+[-_]\d+|\d+\s*(?:번|호|동)|[a-z가-힣]+\s*\d{1,3}$|[a-z가-힣]+\s*\d{1,3}\s*\(\s*[a-z가-힣]+\s*\d{1,3}\s*\)$|[a-z가-힣]+\s*(?:구역|존)\s*\/[^*/\n]*?\d{1,3}\s*\*/i.test(title) ||
    (registered && /^\s*독채\s*[,，]\s*기준\s*\d+\s*인/m.test(body)) ||
    (registered && legacyRoomName_(body).includes('캠핑사이트') && /\d+(?:\.\d+)?\s*m\s*[x×]\s*\d+(?:\.\d+)?\s*m/i.test(body));
}

function legacyDatedState_(card, check) {
  const closed = ['마감','예약마감','매진','예약완료','예매완료','판매완료'];
  const restricted = ['휴무','휴장','미운영','운영중단','운영중지','판매중지','예약불가','예약접수종료','예약접수마감','판매종료'];
  const state = card ? card.availabilityState : check.availability_state;
  const labels = (card ? (card.statusLabels || []).concat(card.detailCheck === 'verified' ? card.detailStatusLabels || [] : [])
    : (check.source_status_labels || []).concat(check.detail_check === 'verified' ? check.detail_status_labels || [] : [])).map(legacyRoomName_);
  const weather = /^(?:오늘|당일)?(?:우천|폭우|호우|강풍|폭설|태풍|기상악화|악천후)(?:(?:으)?로(?:인한|인해)?|때문에)?(?:임시)?(?:휴장|휴무|미운영|운영중단|운영중지|예약중단)$/;
  if ((check && check.availability_state !== state) || restricted.some(s => labels.includes(s))
      || labels.some(s => weather.test(s)) || String(card && card.text || '').split('\n').some(line => weather.test(legacyRoomName_(line)))
      || [card && card.detailAvailability, check && check.detail_availability].some(x => ['restricted','conflict'].includes(x))) return null;
  if (state === 'available' && (!card || card.availabilityEvidence === true)
      && !(card && (card.saleConfirmed || card.detailAvailability === 'sold'))
      && !(check && (check.sale_confirmed || check.detail_availability === 'sold')) && !closed.some(s => labels.includes(s))) return state;
  if (state === 'closed' && !labels.includes('예약가능') && !(card && (card.availabilityEvidence || card.detailAvailability === 'available'))
      && !(check && check.detail_availability === 'available') && closed.some(s => labels.includes(s))
      && (!card || labels.includes('마감') || labels.includes('예약마감') || card.saleConfirmed !== false)) return state;
  return null;
}

function legacyUnitPrice_(v) {
  return Number.isSafeInteger(v) && v > 0 && v <= 100000000 ? v : null;
}

function legacyCatalogPrice_(record, id, day) {
  if (!record || record.basis !== 'catalog_high' || !legacyUnitPrice_(record.amount) || !legacyUnitPrice_(record.min_amount)
      || record.max_amount !== record.amount || record.min_amount > record.amount || !String(record.title || '').trim()
      || !/(?:Z|[+-]\d\d:\d\d)$/.test(record.checked_at || '')) return null;
  const merchant = id.split('/items/')[0].slice(8);
  const source = /^https:\/\/(?:m\.)?booking\.naver\.com(\/booking\/\d+\/bizes\/\d+)(?:\/items)?\/?(?:\?([^#]+))?$/.exec(record.source_url || '');
  if (!source) return null;
  const seen = new Set();
  for (const pair of source[2] ? source[2].split('&') : []) {
    if (!/^(?:lang=(?:ko|en)|theme=place|area=pll|tab=(?:items|rooms|details)|page=[1-9]\d{0,4})$/.test(pair)) return null;
    const key = pair.split('=')[0];
    if (seen.has(key)) return null;
    seen.add(key);
  }
  const time = Date.parse(record.checked_at);
  return source && source[1] === merchant && (!record.merchant_path || record.merchant_path === merchant)
    && Number.isFinite(time) && new Date(time + 9*3600000).toISOString().slice(0,10) <= day ? record.amount : null;
}

function legacySalesRow_(entry, card, check, period, state) {
  const id = check ? check.identity_item_key : card.itemKey;
  let observed = check && !check.observed_price_issue ? legacyUnitPrice_(check.observed_price_amount) : null;
  let origin = observed ? check.observed_price_origin : null;
  if (!check && !card.detailPriceConflict) {
    // A new unit has no saved price check. Accept an unambiguous one-night quote only.
    const lines = String(card.text || '').split('\n').map(line => line.trim()).filter(line => /\d[\d,]*\s*원/.test(line));
    const values = lines.map(line => /^(?:1박\s*(?:당|기준|요금|가격)?\s*[:：]?\s*)?(\d[\d,]*)\s*원(?:\s*(?:Npay|네이버페이)\s*\+?)?$/i.exec(line));
    if (values.length && values.every(Boolean)) {
      const quotes = new Set(values.map(m => Number(m[1].replace(/,/g,''))));
      if (quotes.size === 1) { observed = legacyUnitPrice_(Array.from(quotes)[0]); origin = observed && 'listing'; }
    }
  }
  const manual = check && check.price_source === 'manual' && legacyUnitPrice_(check.price_amount);
  const catalog = legacyCatalogPrice_((entry.catalog_prices || {})[id] || (check && check.catalog_price), id, period.day);
  return {room:check ? check.room : card.title, item_key:id, source_url:check ? check.source_url : card.itemUrl,
    availability_state:state, sale_confirmed:state === 'closed', registered:!!check,
    price_amount:manual || catalog || null, price_source:manual ? 'manual' : catalog ? 'catalog_high' : null,
    observed_price_amount:observed, observed_price_origin:origin || null,
    observed_price_issue:observed ? null : (check && check.observed_price_issue || (state === 'closed' ? 'closed_hidden' : 'missing'))};
}

function legacySalesForEntry_(entry, work, peers, period) {
  const r = entry.result, raw = (work.results || {})[entry.key], company = (work.catalogs || {})[entry.company_id];
  const pending = entry.pending_collection || entry.changed || entry.review_recollection_pending;
  if (entry.held || entry.archived || r.legacy || r.superseded || !raw || !company || !r.fingerprint || r.parser_stale_only
      || r.date !== period.day || r.date !== raw.date || !r.checked_at || r.checked_at !== raw.checked_at
      || r.checked_at < period.start || r.checked_at > period.end || r.fingerprint !== raw.fingerprint
      || !entry.rules_revision || entry.rules_revision !== raw.rules_revision || r.rules_revision !== raw.rules_revision
      || (pending || r.stale) && !(entry.review_identity_attempted && entry.review_recollection_attempted &&
           r.review_recollection_token && r.review_recollection_token === raw.review_recollection_token)
      || r.occupancy_scope === 'room_type' || !Array.isArray(raw.room_checks)) return null;
  const snap = company.snapshot || {};
  if (snap.checkin_date !== period.day || snap.listingStable !== true || snap.strictRoomCards !== true ||
      snap.occupancy_evidence !== 'verified' || !Array.isArray(snap.roomCards) || entry.items_checked_at !== company.checked_at) return null;
  const sameCapture = company.checked_at === r.checked_at;
  const fact = raw.reservation_fact;
  // A later split-category capture can replace the shared page. In that case
  // only the earlier category's complete, dated per-room receipts are usable.
  if (!sameCapture && (peers.length < 2 || company.checked_at < r.checked_at || company.checked_at > period.end
      || raw.inventory_verified !== true || !fact || fact.total !== entry.rooms.length
      || !peers.some(p => p.key !== entry.key && p.result && p.result.date === r.date && p.result.checked_at === company.checked_at))) return null;
  const names = legacyOnlyOne_(entry.rooms, legacyRoomName_), checks = raw.room_checks;
  const checkIds = legacyOnlyOne_(checks, c => c.identity_item_key), checkNames = legacyOnlyOne_(checks, c => legacyRoomName_(c.room));
  const cards = legacyOnlyOne_(snap.roomCards, c => c.itemKey), titles = legacyOnlyOne_(snap.roomCards, c => legacyRoomName_(c.title));
  const groups = entry.item_groups || {}, included = legacyOnlyOne_(groups.room || [], c => c.itemKey);
  const blockedIds = new Set([...(groups.excluded || []), ...(groups.review || []),
    ...(groups.room || []).filter(c => c.target_key && c.target_key !== entry.key)].map(c => c.itemKey));
  const parkedNames = new Set(), parkedIds = new Set();
  const blockedNames = new Set([...(entry.room_inventory || []).map(i => i.room), ...Object.keys(r.excluded_group_offers || {}),
    ...Object.keys(r.group_offer_reviews || {}), ...Object.keys(r.duplicate_rate_plans || {})].map(legacyRoomName_));
  for (const peer of peers.filter(p => p.key !== entry.key)) {
    const bindings = (work.room_bindings || {})[peer.key] || {};
    for (const room of peer.rooms || []) {
      const name = legacyRoomName_(room);
      (peer.archived ? parkedNames : blockedNames).add(name);
    }
    const excluded = peer.archived ? parkedIds : blockedIds;
    for (const id of Object.values(bindings)) excluded.add(id);
    for (const c of (peer.result || {}).room_checks || []) if (c.matched) excluded.add(c.identity_item_key);
  }
  const rows = [], merchants = new Set();
  const receipts = (entry.catalog_match || {}).rooms || {};
  const perEntryBinding = (work.room_bindings || {})[entry.key] || {};
  for (const check of checks) {
    const id = check.identity_item_key, name = legacyRoomName_(check.room), rule = included.get(id);
    if (!check.matched || !names.get(name) || checkIds.get(id) !== check || checkNames.get(name) !== check || blockedIds.has(id)
        || blockedNames.has(name) || legacyGroupedTitle_(check.room) || !datedRoomLink_(check.source_url, id, period.day, period.next)
        || (perEntryBinding[name] && perEntryBinding[name] !== id)
        || ((parkedIds.has(id) || parkedNames.has(name)) && !(perEntryBinding[name] === id && rule && rule.mode === 'include'))) continue;
    let card = null;
    if (sameCapture) {
      card = cards.get(id);
      if (!card || titles.get(legacyRoomName_(card.title)) !== card || blockedNames.has(legacyRoomName_(card.title)) ||
          !rule || rule.mode === 'exclude' || !datedRoomLink_(card.itemUrl,id,period.day,period.next) ||
          !legacyIndividualCard_(card,true)) continue;
    } else {
      const receipt = receipts[check.room], identityCard = cards.get(id);
      // The sibling's copy can corroborate the product's physical identity, never
      // its earlier price or availability. Those come only from the saved check.
      if (!identityCard || !rule || rule.mode === 'exclude' || titles.get(legacyRoomName_(identityCard.title)) !== identityCard ||
          !datedRoomLink_(identityCard.itemUrl,id,period.day,period.next) || !legacyIndividualCard_(identityCard,true) ||
          !receipt || receipt.item_key !== id || receipt.checkin !== period.day || receipt.source_checked_at !== r.checked_at
          || typeof check.reserved !== 'boolean' || check.reserved !== (check.availability_state === 'closed')
          || check.detail_only_source || !Array.isArray(check.source_status_labels)) continue;
    }
    const state = legacyDatedState_(card,check);
    if (!state) continue;
    merchants.add(id.split('/items/')[0]);
    rows.push(legacySalesRow_(entry,card,check,period,state));
  }
  if (merchants.size !== 1) return null;
  if (sameCapture && !Object.prototype.hasOwnProperty.call(r,'group_offer_checks')) {
    const offerChecks = [];
    for (const room of Object.keys(raw.group_offer_reviews || {})) {
      const name = legacyRoomName_(room), id = perEntryBinding[name], card = cards.get(id), rule = included.get(id);
      if (!names.get(name) || !card || !rule || rule.mode === 'exclude' || blockedIds.has(id) ||
          legacyRoomName_(card.title) !== name || titles.get(name) !== card || !merchants.has(id.split('/items/')[0])
          || !datedRoomLink_(card.itemUrl,id,period.day,period.next) || card.schemaVersion !== 3 ||
          card.overnightEvidence !== true || card.unitEvidence !== true || !legacyGroupedTitle_(room)) continue;
      const state = legacyDatedState_(card,null);
      if (!state) continue;
      const price = legacySalesRow_(entry,card,null,period,state);
      offerChecks.push({room:room, matched:true, identity_item_key:id, source_url:card.itemUrl,
        availability_state:state, sale_confirmed:state === 'closed', source_status_labels:card.statusLabels || [],
        observed_price_amount:price.observed_price_amount, observed_price_origin:price.observed_price_origin,
        observed_price_issue:price.observed_price_issue, price_amount:price.price_amount, price_source:price.price_source});
    }
    if (offerChecks.length) r.group_offer_checks = offerChecks;
  }
  const proposal = entry.proposal || {};
  if (sameCapture && peers.filter(p => !p.archived).length === 1 &&
      (proposal.verified_change === true || proposal.manual_new === true) && proposal.checked_at >= period.start && proposal.checked_at <= r.checked_at) {
    // Only an observed restoration/new-unit candidate from this collection.
    const added = new Set((proposal.added || []).map(legacyRoomName_));
    for (const [id, card] of cards) {
      if (!card || parkedIds.has(id) || parkedNames.has(legacyRoomName_(card.title)) || !added.has(legacyRoomName_(card.title)) || checkIds.has(id) || names.has(legacyRoomName_(card.title))
          || titles.get(legacyRoomName_(card.title)) !== card || blockedIds.has(id) || blockedNames.has(legacyRoomName_(card.title))
          || !merchants.has(id.split('/items/')[0]) || !included.get(id) || included.get(id).mode === 'exclude'
          || !datedRoomLink_(card.itemUrl,id,period.day,period.next) || !legacyIndividualCard_(card,false)) continue;
      const state = legacyDatedState_(card,null);
      if (state) rows.push(legacySalesRow_(entry,card,null,period,state));
    }
  }
  if (!rows.length) return null;
  const booked = rows.filter(x => x.sale_confirmed), priced = booked.filter(x => x.price_amount !== null);
  if (!sameCapture && (rows.length !== fact.total || booked.length !== fact.reserved)) return null;
  return {date:period.day, reserved:booked.length, available:rows.length-booked.length, total:rows.length,
    registered:entry.rooms.length, added:rows.filter(x => !x.registered).length, priced_reserved:priced.length, price_basis:'ledger',
    revenue:priced.length === booked.length ? priced.reduce((sum,row) => sum + row.price_amount,0) : null, rooms:rows};
}

function datedResultCandidate_(entry) {
  const r = entry.result;
  return r && r.checked_at && !entry.archived && !entry.held && !r.legacy && !r.superseded &&
    !r.parser_stale_only && !r.error && !/^(?:오류\s*[:：]|접근 제한|접속 실패|수집 실패)/.test(r.status || '') &&
    !(entry.proposal || {}).changed && !(entry.proposal || {}).error &&
    Array.isArray(entry.rooms) && entry.rooms.length > 0 &&
    (!(entry.changed || r.stale || entry.pending_collection || entry.review_recollection_pending) ||
      entry.review_recollection_attempted === true && entry.review_identity_attempted === true && r.review_recollection_token);
}

function storedRosterCandidate_(entry) {
  const sales = (entry.result || {}).selected_day_sales;
  return datedResultCandidate_(entry) && (!sales || !sales.count_basis && sales.total < sales.registered);
}

function groupedMembers_(entry, room) {
  if (!legacyGroupedTitle_(room) || /통\s*대관|전체\s*대관/.test(room)) return [];
  const hint = (entry.room_inventory || []).find(r => r.room === room);
  if (hint && Array.isArray(hint.units)) return hint.units;
  const m = /^(\d{1,3})\s*[,，]\s*(\d{1,3})\s+([^,，\d]*(?:글램핑|캐빈|카라반|객실|사이트|방갈로))$/.exec(room.trim());
  return m && +m[1] > 0 && +m[1] < +m[2] ? [m[1] + ' ' + m[3], m[2] + ' ' + m[3]] : [];
}

function groupedProductState_(card) {
  const labels = [...(card.statusLabels || []), ...(card.detailCheck === 'verified' ? card.detailStatusLabels || [] : [])].map(legacyRoomName_);
  const sold = labels.some(s => /^(?:마감|예약마감|매진|예약완료|예매완료|판매완료)$/.test(s));
  const open = labels.includes('예약가능') || card.availabilityEvidence === true || card.detailAvailability === 'available';
  const weather = /^(?:오늘|당일)?(?:우천|폭우|호우|강풍|폭설|태풍|기상악화|악천후)(?:(?:으)?로(?:인한|인해)?|때문에)?(?:임시)?(?:휴장|휴무|미운영|운영중단|운영중지|예약중단)$/;
  if (card.bookingDisabled || ['restricted','conflict'].includes(card.detailAvailability) ||
      ['not_operating','unavailable'].includes(card.availabilityState) ||
      labels.some(s => /^(?:휴무|휴장|미운영|운영중단|운영중지|판매중지|예약불가|예약접수종료|예약접수마감|판매종료)$/.test(s)) ||
      [...labels, ...String(card.text || '').split('\n').map(legacyRoomName_)].some(s => weather.test(s)) ||
      sold && (open || card.availabilityState === 'available') || card.availabilityState === 'closed' && !sold) return 'unknown';
  if (sold) return 'closed';
  if (open && (card.saleConfirmed || card.detailAvailability === 'sold')) return 'unknown';
  if (open) return 'available';
  return card.saleConfirmed || card.reserved || card.detailAvailability === 'sold' ? 'unknown' : 'no_closure';
}

function storedGroupedProducts_(entry, work, period, owners, merchants) {
  const r = entry.result, raw = (work.results || {})[entry.key], capture = (work.dated_sources || {})[entry.company_id];
  if (!raw || !capture || raw.date !== period.day || r.checked_at !== capture.checked_at || raw.checked_at !== r.checked_at ||
      !r.fingerprint || raw.fingerprint !== r.fingerprint || !entry.rules_revision || raw.rules_revision !== entry.rules_revision ||
      r.rules_revision !== raw.rules_revision || r.review_recollection_token !== raw.review_recollection_token || !Array.isArray(raw.room_checks)) return [];
  const snap = capture.snapshot || {}, source = historicalListing_(snap.registeredRosterSource || snap.selectedSaleSource, period.day, period.next);
  if (!source || source.company_id !== entry.company_id || merchants.get(source.merchant_path) !== entry.company_id ||
      snap.checkin_date !== period.day || snap.occupancy_evidence !== 'verified' || snap.availabilityNotice || snap.occupancy_issue ||
      !Array.isArray(snap.roomCards) || snap.strictRoomCards !== true || snap.listingStable !== true) return [];
  const prefix = 'product:' + source.merchant_path + '/items/';
  if (snap.roomCards.some(c => !c || typeof c.itemKey === 'string' && c.itemKey.startsWith('product:') && !c.itemKey.startsWith(prefix))) return [];
  const cards = legacyOnlyOne_(snap.roomCards, c => c.itemKey), titles = legacyOnlyOne_(snap.roomCards, c => legacyRoomName_(c.title));
  const checks = legacyOnlyOne_(raw.room_checks, c => legacyRoomName_(c.room));
  const roster = legacyOnlyOne_(entry.rooms, legacyRoomName_), bindings = (work.room_bindings || {})[entry.key] || {};
  const excluded = new Set(((entry.item_groups || {}).excluded || []).map(c => c.itemKey));
  const rows = [];
  for (const [name,room] of roster) {
    if (!room) continue;
    const members = groupedMembers_(entry, room), card = titles.get(name), check = checks.get(name);
    if (!members.length || !card || !check) continue;
    const id = card.itemKey;
    if (typeof id !== 'string' || !id.startsWith(prefix) || cards.get(id) !== card || excluded.has(id) ||
        owners.has(id) && owners.get(id) !== entry.key || [bindings[name],check.identity_item_key].some(x => x && x !== id) ||
        check.source_url && !historicalInferredItem_({item_key:id,source_url:check.source_url},source,period.day,period.next) ||
        !historicalInferredItem_({item_key:id,source_url:card.itemUrl},source,period.day,period.next) ||
        card.schemaVersion !== 3 || card.overnightEvidence !== true || card.unitEvidence !== true ||
        card.ratePlanEvidence || card.stayEvidence || /(?:최소|연박|\[|\()\s*(?:[2-9]|\d{2,})\s*박/.test(card.text || '') ||
        !String(card.text || '').split('\n').some(line => legacyRoomName_(line) === name)) continue;
    const overlaps = new Set(members.map(legacyRoomName_));
    const amount = ['manual','catalog_high'].includes(check.price_source) ? legacyUnitPrice_(check.price_amount) : null;
    rows.push({room:room, item_key:id, source_url:card.itemUrl, listing_url:source.url, date:r.date, checked_at:r.checked_at,
      availability_state:groupedProductState_(card), price_amount:amount, price_source:amount ? check.price_source : null,
      overlaps_registered:entry.rooms.filter(n => overlaps.has(legacyRoomName_(n))), product_count:1, structure:'one_sale_product',
      physical_count:null, counted:false});
  }
  return rows;
}

// Restore only independently attributable, dated booking evidence from this immutable backup.
function storedRosterSales_(entry, work, period, owners, merchants) {
  const r = entry.result, raw = (work.results || {})[entry.key], capture = (work.dated_sources || {})[entry.company_id];
  if (!raw || !capture || !period || raw.date !== period.day || r.checked_at !== capture.checked_at ||
      raw.checked_at !== r.checked_at || !r.fingerprint || raw.fingerprint !== r.fingerprint ||
      !entry.rules_revision || raw.rules_revision !== entry.rules_revision || r.rules_revision !== raw.rules_revision ||
      r.review_recollection_token !== raw.review_recollection_token || !Array.isArray(raw.room_checks) ||
      (entry.room_inventory || []).length || r.occupancy_scope === 'room_type' ||
      [raw.group_offer_reviews,raw.duplicate_rate_plans,raw.excluded_group_offers].some(x => Object.keys(x || {}).length)) return null;
  const snap = capture.snapshot || {}, source = historicalListing_(snap.registeredRosterSource || snap.selectedSaleSource, period.day, period.next);
  if (!source || source.company_id !== entry.company_id || merchants.get(source.merchant_path) !== entry.company_id ||
      snap.checkin_date !== period.day || snap.occupancy_evidence !== 'verified' || snap.availabilityNotice || snap.occupancy_issue ||
      snap.listingStable !== true || snap.strictRoomCards !== true || !Array.isArray(snap.roomCards)) return null;
  if (snap.roomCards.some(c => !c || (typeof c.itemKey === 'string' && c.itemKey.startsWith('product:/booking/') &&
      !c.itemKey.startsWith('product:' + source.merchant_path + '/items/')))) return null;
  const cards = legacyOnlyOne_(snap.roomCards, c => c.itemKey), titles = legacyOnlyOne_(snap.roomCards, c => legacyRoomName_(c.title));
  const checks = legacyOnlyOne_(raw.room_checks, c => legacyRoomName_(c.room));
  const rules = legacyOnlyOne_((entry.item_groups || {}).room || [], c => c.itemKey);
  const roster = legacyOnlyOne_(entry.rooms, legacyRoomName_), bindings = (work.room_bindings || {})[entry.key] || {}, rows = [];
  if (roster.size !== entry.rooms.length || raw.room_checks.length !== roster.size) return null;
  for (const [name, room] of roster) {
    const id = bindings[name], card = cards.get(id), rule = rules.get(id), check = checks.get(name);
    if (!room || typeof id !== 'string' || !id.startsWith('product:' + source.merchant_path + '/items/') ||
        owners.get(id) !== entry.key || !card || !rule || rule.mode === 'exclude' || rule.target_key && rule.target_key !== entry.key ||
        !check || check.identity_item_key !== id || legacyRoomName_(card.title) !== name || titles.get(name) !== card ||
        !datedRoomLink_(card.itemUrl,id,period.day,period.next) || !datedRoomLink_(check.source_url,id,period.day,period.next)) return null;
    // Changing the original denominator would turn a mixed or multi-night offer into a historical vacancy.
    if (!legacyIndividualCard_(card,true,true)) return null;
    const state = legacyDatedState_(card,check);
    // Missing action buttons on a verified card are eligible. A failed page, an explicit closure of operations,
    // ambiguous labels, or a contradictory inventory receipt cannot establish an available site.
    if (!state && (card.availabilityState !== 'unknown' || check.availability_state !== 'unknown' ||
        card.saleConfirmed || card.reserved || card.bookingDisabled || card.availabilityEvidence || check.sale_confirmed ||
        (card.statusLabels || []).length || (card.detailStatusLabels || []).length || (check.source_status_labels || []).length ||
        (check.detail_status_labels || []).length || [card.detailAvailability,check.detail_availability].some(x => x && x !== 'unknown') ||
        /^(?:오늘|당일)?\s*(?:(?:우천|폭우|강풍|태풍|폭설|기상악화).*)?(?:휴장|휴무|미운영|운영중지|판매중지|예약중단|예약불가)\s*$/m.test(card.text || ''))) return null;
    const manual = check.price_source === 'manual' && legacyUnitPrice_(check.price_amount);
    const catalog = legacyCatalogPrice_((entry.catalog_prices || {})[id] || check.catalog_price,id,period.day);
    rows.push({room, item_key:id, source_url:card.itemUrl, registered:true, sale_confirmed:state === 'closed',
      availability_state:state || 'available', status_basis:state ? 'observed' : 'no_closure',
      price_amount:manual || catalog || null, price_source:manual ? 'manual' : catalog ? 'catalog_high' : null});
  }
  if (!rows.length) return null;
  const booked = rows.filter(i => i.sale_confirmed), priced = booked.filter(i => i.price_amount !== null);
  return {date:period.day,count_basis:'registered_closure',registered:rows.length,total:rows.length,reserved:booked.length,
    available:rows.length-booked.length,inferred_available:rows.filter(i => i.status_basis === 'no_closure').length,
    unknown:0,added:0,rooms:rows,listing_source:source,price_basis:'ledger',priced_reserved:priced.length,
    revenue:priced.length === booked.length ? priced.reduce((sum,i) => sum+i.price_amount,0) : null};
}

function restoreLegacyBookingLabels_(state, workspaceId, outcome) {
  if (!workspaceId) return;
  const candidates = (state.entries || []).filter(e => {
    const r = e.result;
    return !e.archived && !e.changed && !e.pending_collection && !e.review_recollection_pending && !(e.proposal || {}).changed
      && r && ['정상','예약마감 관측 · 실제 매진 미확인'].includes(r.status) && !r.reservation_fact && !r.legacy && !r.superseded && (!r.stale || r.parser_stale_only === true)
      && r.inventory_verified === true && r.occupancy_scope !== 'room_type' && !(e.room_inventory || []).length
      && !Object.keys(r.group_offer_reviews || {}).length && !Object.keys(r.duplicate_rate_plans || {}).length
      && !Object.keys(r.excluded_group_offers || {}).length && Array.isArray(r.room_checks) && r.room_checks.some(c =>
        c && c.matched === true && c.availability_state === 'closed' && !Object.prototype.hasOwnProperty.call(c, 'source_status_labels'));
  });
  // The head may be a partial collection, a catalog refresh or an owner edit.
  // Verify each booking against its own completed collection in this bundle.
  const terminal = outcome && ['completed','issues'].includes(outcome.state);
  const tracked = outcome && (outcome.id || outcome.kind);
  const headMatches = terminal && (!tracked || state.job && ['id','kind','state','date','started_at','finished_at','total','completed'].every(k =>
    (state.job[k] || null) === (outcome[k] || null)));
  const project = outcome ? (state.entries || []).filter(e => e.result &&
    !Object.prototype.hasOwnProperty.call(e.result, 'selected_day_sales')) : [];
  for (const entry of project) entry.result.selected_day_sales = null;
  const hasCollection = headMatches && (legacyDayJob_(state.job,outcome) ||
    (state.jobs || []).some(job => legacyDayJob_(job,job)));
  const dated = hasCollection ? (state.entries || []).filter(storedRosterCandidate_) : [];
  const grouped = hasCollection ? (state.entries || []).filter(e => datedResultCandidate_(e) &&
    !Array.isArray(e.result.grouped_sale_products) && e.rooms.some(room => groupedMembers_(e, room).length)) : [];
  if (!candidates.length && !(hasCollection && project.length) && !dated.length && !grouped.length) return;
  let work;
  try { work = json_(workspaceId); }
  catch (_) { return; } // The saved editor and its original uncertainty remain available during a Drive read failure.
  const catalogs = work.catalogs || {};
  if (headMatches && (project.length || dated.length || grouped.length)) {
    const jobs = legacyOnlyOne_(work.jobs || [], j => j.id);
    const periods = (state.jobs || []).map(job => legacyDayJob_(job,jobs.get(job.id))).filter(Boolean);
    const head = legacyDayJob_(state.job,outcome);
    if (head && !periods.some(p => p.start === head.start && p.end === head.end && p.day === head.day)) periods.push(head);
    const owners = new Map(), merchants = new Map();
    for (const e of (state.entries || []).filter(e => !e.archived)) {
      for (const id of Object.values((work.room_bindings || {})[e.key] || {})) {
        const match = /^product:(\/booking\/\d+\/bizes\/\d+)\/items\/\d+$/.exec(id);
        if (!match) continue;
        owners.set(id, owners.has(id) && owners.get(id) !== e.key ? null : e.key);
        const path = match[1];
        merchants.set(path, merchants.has(path) && merchants.get(path) !== e.company_id ? null : e.company_id);
      }
    }
    for (const e of grouped) {
      const r = e.result, matched = periods.filter(p => p.day === r.date && p.start <= r.checked_at && r.checked_at <= p.end);
      if (matched.length !== 1) continue;
      const rows = storedGroupedProducts_(e,work,matched[0],owners,merchants);
      if (rows.length) r.grouped_sale_products = rows;
    }
    for (const e of dated) {
      const r = e.result, periodsForRow = periods.filter(p => p.day === r.date && p.start <= r.checked_at && r.checked_at <= p.end);
      if (periodsForRow.length !== 1) continue;
      const restored = storedRosterSales_(e, work, periodsForRow[0], owners, merchants);
      if (restored) {
        r.selected_day_sales = restored;
        r.registered_sales_replayed = true;
      }
    }
    for (const e of project) {
      const r = e.result;
      if (r.selected_day_sales) continue;
      const periodsForRow = periods.filter(p => p.day === r.date && p.start <= r.checked_at && r.checked_at <= p.end);
      if (periodsForRow.length !== 1) continue;
      const peers = state.entries.filter(p => p.company_id === e.company_id);
      r.selected_day_sales = legacySalesForEntry_(e,work,peers,periodsForRow[0]);
    }
  }
  const owners = new Map();
  for (const e of state.entries.filter(e => !e.archived)) {
    for (const c of (e.result || {}).room_checks || []) {
      if (c && c.matched === true && c.identity_item_key)
        owners.set(c.identity_item_key, (owners.get(c.identity_item_key) || 0) + 1);
    }
  }
  for (const entry of candidates) {
    const r = entry.result, catalog = catalogs[entry.company_id], day = r.date;
    if (!catalog || !r.checked_at || catalog.checked_at !== r.checked_at || (entry.items_checked_at && entry.items_checked_at !== r.checked_at)
        || !/^\d{4}-\d{2}-\d{2}$/.test(day || '')) continue;
    const stamp = Date.parse(day + 'T00:00:00Z');
    if (!Number.isFinite(stamp) || new Date(stamp).toISOString().slice(0,10) !== day || day === '9999-12-31') continue;
    const next = new Date(stamp + 86400000).toISOString().slice(0,10), snap = catalog.snapshot || {};
    if (snap.checkin_date !== day || snap.strictRoomCards !== true || snap.listingStable !== true
        || snap.occupancy_evidence !== 'verified' || !Array.isArray(snap.roomCards)) continue;
    const cards = new Map();
    for (const c of snap.roomCards) {
      if (c && c.itemKey) cards.set(c.itemKey, cards.has(c.itemKey) ? null : c);
    }
    const names = new Set(entry.rooms || []), observed = new Set(), prices = [], receipts = [];
    for (const check of r.room_checks) {
      if (!check || check.matched !== true || !names.has(check.room) || observed.has(check.room)) continue;
      const id = check.identity_item_key, card = cards.get(id);
      if (owners.get(id) !== 1 || !card || !datedRoomLink_(check.source_url, id, day, next)
          || !datedRoomLink_(card.itemUrl, id, day, next) || card.schemaVersion !== 3 || card.unitEvidence !== true
          || card.overnightEvidence !== true || card.stayEvidence || card.ratePlanEvidence || card.occupancyScope === 'room_type'
          || (card.stayMembers || []).length > 1 || (card.inventoryUnits || []).length > 1 || card.inventoryUnitCount > 1
          || /(?:\d+\s*(?:~|～|[-–—]|[,·/&])\s*(?:[A-Za-z]\s*[-_]?)?\d+)/.test(card.title || '')
          || /(?:[[(]\s*(?:[2-9]|\d{2,})\s*박|최소\s*(?:[2-9]|\d{2,})\s*박)/.test(String(card.title || '') + '\n' + String(card.text || ''))
          || ['restricted','conflict'].includes(card.detailAvailability) || ['restricted','conflict'].includes(check.detail_availability)) continue;
      const labels = new Set([...(Array.isArray(card.statusLabels) ? card.statusLabels : []),
        ...(card.detailCheck === 'verified' && Array.isArray(card.detailStatusLabels) ? card.detailStatusLabels : [])]
        .filter(s => typeof s === 'string').map(s => s.replace(/[\s\u200b]/g, '')));
      if (['휴장','휴무','미운영','운영중단','운영중지','판매중지','예약불가','예약접수종료','예약접수마감','판매종료'].some(s => labels.has(s))) continue;
      const label = ['예약마감','마감'].find(s => labels.has(s));
      if (check.availability_state === 'closed' && card.availabilityState === 'closed' && card.availabilityEvidence !== true
          && !labels.has('예약가능') && card.detailAvailability !== 'available' && (label || check.sale_confirmed === true)) {
        if (label) receipts.push([check,label]);
        prices.push(['manual','catalog_high'].includes(check.price_source) ? check.price_amount : null);
      } else if (check.availability_state !== 'available' || card.availabilityState !== 'available'
                 || card.availabilityEvidence !== true || check.sale_confirmed === true || card.saleConfirmed === true
                 || card.detailAvailability === 'sold' || label || ['매진','예약완료','예매완료','판매완료'].some(s => labels.has(s))) continue;
      observed.add(check.room);
    }
    const raw = r.raw_observation;
    if (!receipts.length || !names.size || names.size !== entry.rooms.length || observed.size !== names.size || r.room_checks.length !== names.size
        || (r.physical_room_count != null && r.physical_room_count !== names.size)
        || (raw && (raw.closed !== prices.length || raw.total !== names.size))) continue;
    for (const [check,label] of receipts) {
      check.sale_confirmed = true; check.sale_basis = 'booking_closed'; check.source_status_labels = [label];
    }
    const sum = prices.every(p => Number.isSafeInteger(p) && p > 0) ? prices.reduce((a,b) => a+b,0) : null;
    r.reservation_fact = {reserved:prices.length, total:names.size, price_basis:'ledger', revenue:Number.isSafeInteger(sum) ? sum : null};
    r.booking_labels_revalidated = true;
    if (raw) raw.confirmed_sold = prices.length;
    if (r.status === '예약마감 관측 · 실제 매진 미확인') {
      r.status = sum === null ? '예약 완료 확인 · 마감 객실 단가 확인 필요' : '예약 완료 원본 확인 · 재집계 대기';
      if (sum === null) entry.review_reason_type = 'pricing';
    }
  }
}

function state_(knownManifest, knownJobs) {
  const snapshot = locked_(() => {
    let job, unreadableActive;
    try { job = active_(); } catch (error) {
      if (!error.jobRecordUnavailable) throw error;
      unreadableActive = {id: props_().getProperty('ACTIVE_JOB_ID'), error: error};
    }
    return {job: job, unreadableActive: unreadableActive, manifestId: setting_('CURRENT_MANIFEST_ID'),
      ids: recentJobIds_(), order: listOrder_(),
      dailyId: props_().getProperty('LAST_DAILY_COLLECTION_JOB_ID'), dailyDate: props_().getProperty('DAILY_COLLECTION_DATE')};
  });
  const {job, manifestId, ids} = snapshot;
  // Immutable snapshot files and old job summaries do not need the worker lock.
  const manifest = manifest_(manifestId);
  const state = knownManifest === manifestId ? {not_modified: true} : compactState_(json_(manifest.files['state.json']));
  if (!state.not_modified) restoreLegacyBookingLabels_(state, manifest.files['workspace.json'], manifest.outcome);
  state.manifest = manifestId;
  state.ai_monitor = optionalAiMonitor_();
  state.supports_catalog_booking_chain = true;
  state.display_order = snapshot.order.keys;
  state.order_revision = snapshot.order.revision;
  state.jobs_key = JSON.stringify(ids);
  if (knownJobs !== state.jobs_key) state.jobs = ids.slice(0, 1).map(id => summaryJob_(id, manifest));
  else delete state.jobs;
  const blocked = snapshot.unreadableActive;
  state.job = job ? publicJob_(job) : blocked ? unreadableJob_(blocked.id, blocked.error, manifest, true)
    : (ids.length ? summaryJob_(ids[0], manifest) : publicJob_(null));
  delete state.job.logs;
  delete state.job.response;
  state.job.remote_log = !!state.job.id;
  state.daily_review_job = snapshot.dailyId && snapshot.dailyId !== state.job.id
    ? summaryJob_(snapshot.dailyId, manifest) : state.job;
  if (state.daily_review_job.job_record_unavailable && snapshot.dailyId === state.daily_review_job.id && snapshot.dailyDate) {
    state.daily_review_job = {...state.daily_review_job, scheduled_date: snapshot.dailyDate, kind: 'collect'};
  }
  if (!state.daily_review_job.scheduled_date) state.daily_review_job = null;
  state.daily_warning = dailyWarning_(state.daily_review_job);
  state.busy = !!blocked || !!job && !TERMINAL.includes(job.state);
  state.cloud = true;
  if (!state.not_modified && !state.version) state.version = '2.9.2';
  state.folder = 'Google Drive';
  state.today = Utilities.formatDate(new Date(), 'Asia/Seoul', 'yyyy-MM-dd');
  state.drive_url = 'https://drive.google.com/drive/folders/' + setting_('ROOT_FOLDER_ID');
  state.downloads = {db: fileUrl_(manifest.files['db.xlsx']), result: fileUrl_(manifest.files['result.xlsx'])};
  return state;
}

function doGet(e) {
  try {
    owner_();
    if (e?.parameter?.setup === 'daily') {
      if (!dailySetupAllowed_()) return HtmlService.createHtmlOutput('이 배포에서는 예약 수집 설정을 열 수 없습니다.');
      return dailySetupPage_();
    }
    return HtmlService.createHtmlOutputFromFile('Index').setTitle('캠핑 인사이트 | 클라우드')
      .addMetaTag('viewport', 'width=device-width, initial-scale=1');
  } catch (_) { return HtmlService.createHtmlOutput('소유자 Google 계정으로 로그인해 주세요.'); }
}

function dailySetupAllowed_() {
  return props_().getProperty('GH_REPO') === 'hwarim371-ops/day';
}

function dailySetupPage_() {
  return HtmlService.createHtmlOutput(`<!doctype html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <style>
    body { margin: 0; background: #f5f7f4; color: #14261b; font: 1rem/1.6 system-ui, sans-serif; }
    main { max-width: 28rem; margin: 8vh auto 0; padding: 1.5rem; }
    h1 { font-size: 1.5rem; line-height: 1.3; }
    button { width: 100%; min-height: 3rem; padding: .75rem 1rem; border: 0; border-radius: .6rem;
      background: #17613c; color: white; font: inherit; font-weight: 650; cursor: pointer; }
    button:disabled { background: #65776c; cursor: default; }
    #status { min-height: 3em; }
  </style>
</head>
<body>
  <main>
    <h1>예약 자동 수집 설정</h1>
    <p>한국 시간 22시부터 5분마다 확인하고, 22시 15분부터는 예비 타이머도 10분마다 확인합니다. 아래 버튼을 누르면 GitHub의 당일 누락 복구도 허용됩니다. 수집기 배포가 최신 버전이어야 복구할 수 있습니다.</p>
    <button type="button" id="install">기본·예비 타이머 등록 확인</button>
    <p id="status" role="status" aria-live="polite"></p>
    <h2 style="font-size:1rem">최근 자동 수집 점검 · 한국시간</h2>
    <p style="white-space:pre-line;font-size:.92rem">${dailyDiagnostics_()}</p>
  </main>
  <script>
    const button = document.getElementById('install');
    const statusText = document.getElementById('status');
    button.addEventListener('click', () => {
      if (button.disabled) return;
      button.disabled = true;
      statusText.textContent = '타이머 등록 상태를 확인하고 있습니다.';
      google.script.run.withSuccessHandler(result => {
        statusText.textContent = result.message;
        button.disabled = result.status === 'ready';
      }).withFailureHandler(() => {
        statusText.textContent = '타이머를 확인하지 못했습니다. 잠시 후 다시 눌러 주세요.';
        button.disabled = false;
      }).confirmDailyCollectionSetup();
    });
  </script>
</body>
</html>`).setTitle('예약 자동 수집 설정').addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

function historicalListing_(source, day, next) {
  if (!source || source.date !== day || typeof source.company_id !== 'string' || !/^\d+$/.test(source.company_id) ||
      !/^\/booking\/\d+\/bizes\/\d+$/.test(source.merchant_path || '')) return null;
  const link = /^https:\/\/(?:m\.)?(booking|place)\.naver\.com(\/[^?#]+)\?([^#]+)$/.exec(source.url || '');
  if (!link) return null;
  const booking = link[1] === 'booking', path = link[2].replace(/\/$/, '');
  if (booking ? path !== source.merchant_path + '/items' :
      !new RegExp('^/(?:accommodation|place|camping)/' + source.company_id + '/(?:room|booking)$').test(path)) return null;
  const allowed = booking ? ['startDate','endDate','guests','area','entry','lang','theme'] :
    ['checkin','checkout','guest','businessCategory','entry','lang','theme','from','entryDate','level'];
  const query = new Map();
  try {
    for (const field of link[3].split('&')) {
      const pos = field.indexOf('='), key = decodeURIComponent(pos < 0 ? field : field.slice(0, pos));
      if (!allowed.includes(key) || query.has(key)) return null;
      query.set(key, decodeURIComponent(pos < 0 ? '' : field.slice(pos + 1)));
    }
  } catch (_) { return null; }
  const dated = booking ? query.get('startDate') === day && query.get('endDate') === next && query.get('guests') === '2' :
    query.get('checkin') === day.replace(/-/g, '') && query.get('checkout') === next.replace(/-/g, '') &&
      (!query.has('guest') || query.get('guest') === '2') && (!query.has('level') || query.get('level') === 'top');
  return dated ? {company_id:source.company_id, merchant_path:source.merchant_path, date:day, url:source.url} : null;
}

function historicalInferredItem_(item, source, day, next) {
  if (!source || !item || typeof item.item_key !== 'string' || !item.item_key.startsWith('product:' + source.merchant_path + '/items/') ||
      !datedRoomLink_(item.source_url, item.item_key, day, next) || item.source_url.includes('#')) return false;
  const guestFields = new Set();
  try {
    for (const pair of item.source_url.split('?')[1].split('&')) {
      const split = pair.indexOf('='), key = decodeURIComponent(split < 0 ? pair : pair.slice(0,split));
      if (key !== 'guest' && key !== 'guests') continue;
      if (guestFields.has(key) || split < 0 || decodeURIComponent(pair.slice(split + 1)) !== '2') return false;
      guestFields.add(key);
    }
  } catch (_) { return false; }
  return true;
}

function historicalSales_(sales, day) {
  if (!sales || sales.date !== day || !/^\d{4}-\d\d-\d\d$/.test(day) || day >= '9999-12-31') return null;
  const stamp = Date.parse(day + 'T00:00:00Z');
  if (!Number.isFinite(stamp) || new Date(stamp).toISOString().slice(0,10) !== day) return null;
  const next = new Date(stamp + 86400000).toISOString().slice(0,10);
  if (!['registered','total','added','reserved','available','priced_reserved'].every(k => Number.isSafeInteger(sales[k]) && sales[k] >= 0)
      || !sales.registered || !sales.total || sales.priced_reserved > sales.reserved) return null;
  const source = historicalListing_(sales.listing_source, day, next);
  if (sales.listing_source && !source) return null;
  let {reserved, available, priced_reserved, revenue} = sales;
  let inferred = sales.inferred_available === undefined ? 0 : sales.inferred_available;
  let ledger = sales.price_basis === 'ledger';
  const partial = sales.count_basis === 'registered_partial';
  let inferredItems = sales.inferred_items, knownRevenue = sales.known_revenue;
  if (Array.isArray(sales.rooms)) {
    const rows = sales.rooms.filter(r => r && r.registered === true);
    const ids = new Set(), names = new Set();
    inferredItems = [];
    for (const room of rows) {
      const name = legacyRoomName_(room.room), id = room.item_key;
      if (typeof room.room !== 'string' || !name || names.has(name) || (id && (typeof id !== 'string' || ids.has(id)))) return null;
      names.add(name);
      if (id) ids.add(id);
      const noClosure = room.status_basis === 'no_closure';
      if (source && id && !id.startsWith('product:' + source.merchant_path + '/items/')) return null;
      if (noClosure && (!source || (!partial && sales.count_basis !== 'registered_closure') ||
          room.availability_state !== 'available' || (partial && !id))) return null;
      if (partial && noClosure) inferredItems.push({item_key:id,source_url:room.source_url});
      if (!(noClosure && !id && room.source_url === source.url) && !datedRoomLink_(room.source_url, id, day, next)) return null;
      if (!(room.availability_state === 'available' && room.sale_confirmed === false ||
            room.availability_state === 'closed' && room.sale_confirmed === true)) return null;
    }
    const booked = rows.filter(r => r.sale_confirmed);
    const prices = booked.filter(r => ['manual','catalog_high'].includes(r.price_source) && legacyUnitPrice_(r.price_amount));
    reserved = booked.length;
    available = rows.length - reserved;
    inferred = rows.filter(r => r.status_basis === 'no_closure').length;
    priced_reserved = prices.length;
    revenue = prices.length === reserved ? prices.reduce((sum,r) => sum + r.price_amount, 0) : null;
    ledger = true;
    knownRevenue = revenue;
  } else {
    if (sales.rooms != null || sales.added || (sales.count_basis ?
        !['registered_closure','registered_partial'].includes(sales.count_basis) || sales.total !== sales.registered ||
        sales.unknown !== sales.registered - available - reserved : sales.total !== available + reserved)) return null;
  }
  const unknown = sales.registered - reserved - available;
  if (unknown < 0 || !reserved && !available || !Number.isSafeInteger(inferred) || inferred < 0 || inferred > available ||
      inferred && (!source || (!partial && sales.count_basis !== 'registered_closure')) ||
      sales.count_basis === 'registered_closure' && unknown) return null;
  if (partial && inferred) {
    if (!Array.isArray(inferredItems) || inferredItems.length !== inferred ||
        !inferredItems.every(item => historicalInferredItem_(item, source, day, next)) ||
        new Set(inferredItems.map(item => item.item_key)).size !== inferred) return null;
  }
  const heldScope = sales.physical_scope_unknown === true;
  const heldRooms = heldScope && Array.isArray(sales.scope_hold_rooms)
    ? [...new Set(sales.scope_hold_rooms.filter(name => typeof name === 'string' && name.trim()))] : [];
  if (ledger && priced_reserved === reserved && !unknown && !heldScope) knownRevenue = revenue;
  if (!ledger || priced_reserved !== reserved || (!reserved && unknown) ||
      !Number.isSafeInteger(knownRevenue) || (reserved ? knownRevenue <= 0 || knownRevenue > reserved * 100000000 : knownRevenue !== 0)) knownRevenue = null;
  return {date:day, reserved, available, total:sales.registered, registered:sales.registered, unknown, added:0,
    count_basis:unknown || sales.count_basis === 'registered_partial' ? 'registered_partial' : 'registered_closure', inferred_available:inferred,
    price_basis:ledger ? 'ledger' : null, priced_reserved:ledger ? priced_reserved : 0,
    known_revenue:knownRevenue,
    ...(heldScope ? {physical_scope_unknown:true, scope_hold_rooms:heldRooms} : {}),
    ...(partial && inferred ? {inferred_items:inferredItems} : {}),
    revenue:unknown || heldScope ? null : !reserved ? 0 :
      ledger && priced_reserved === reserved && Number.isSafeInteger(revenue) && revenue > 0 ? revenue : null,
    ...(source ? {listing_source:source} : {})};
}

function deskHistory_(date) {
  const stamp = Date.parse(date + 'T00:00:00Z');
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || date < '0001-01-01' || !Number.isFinite(stamp)
      || new Date(stamp).toISOString().slice(0, 10) !== date) throw new Error('조회 날짜를 확인해 주세요.');
  const start = new Date(Math.max(Date.parse('0001-01-01T00:00:00Z'), stamp - 13 * 86400000)).toISOString().slice(0, 10);
  const id = setting_('CURRENT_MANIFEST_ID'), manifest = manifest_(id), history = json_(manifest.files['history.json']);
  const pick = (row, fields) => Object.fromEntries(fields.filter(k => Object.prototype.hasOwnProperty.call(row, k)).map(k => [k, row[k]]));
  const historyByKey = {}, missing = [];
  for (const [key, records] of Object.entries(history)) {
    if (!/^[a-f0-9]{20}$/.test(key)) continue;
    const days = new Map();
    for (const record of records) {
      if (!record || !(start <= record.date && record.date <= date)) continue;
      const row = pick(record, ['date', 'reserved', 'total', 'revenue', 'occupancy_evidence', 'counting_eligible',
        'pricing_verified', 'price_basis', 'observation_reason', 'review_recollection_pending']);
      if (record.business_adjustment) row.business_adjustment = pick(record.business_adjustment,
        ['policy_version', 'date', 'reason', 'assumed_closed', 'day_type', 'sufficient', 'weekday_rate', 'weekend_rate']);
      if (record.reservation_fact) row.reservation_fact = pick(record.reservation_fact, ['reserved', 'total', 'revenue', 'price_basis']);
      if (Object.prototype.hasOwnProperty.call(record, 'selected_day_sales')) {
        row.selected_day_sales = historicalSales_(record.selected_day_sales, record.date);
        if (record.checked_at && (!record.selected_day_sales ||
            !record.selected_day_sales.count_basis && record.selected_day_sales.registered > record.selected_day_sales.total))
          missing.push({key, row, stamp:record.checked_at});
      }
      if (record.raw_observation) row.raw_observation = pick(record.raw_observation, ['closed', 'total', 'confirmed_sold']);
      days.set(record.date, row);
    }
    if (days.size) historyByKey[key] = Array.from(days.values()).sort((a, b) => a.date.localeCompare(b.date));
  }
  if (missing.length) {
    const state = json_(manifest.files['state.json']);
    const entries = new Map((state.entries || []).map(e => [e.key,e]));
    const matching = missing.filter(({key, row, stamp}) => {
      const e = entries.get(key);
      return e && e.result && e.result.date === row.date && e.result.checked_at === stamp && storedRosterCandidate_(e);
    });
    if (matching.length) {
      restoreLegacyBookingLabels_(state, manifest.files['workspace.json'], manifest.outcome);
      for (const {key,row} of matching) {
        const sale = entries.get(key).result.selected_day_sales;
        if (sale && sale.count_basis === 'registered_closure') row.selected_day_sales = historicalSales_(sale,row.date);
      }
    }
  }
  return {date, start, manifest:id, historyByKey};
}

function uiRequest(path, payload, requestId) {
  try {
    owner_();
    if (path === '/api/state') return {ok: true, value: state_(payload && payload.manifest, payload && payload.jobs_key)};
    if (path === '/api/jobs') {
      const ids = recentJobIds_();
      return {ok: true, value: {jobs: ids.map(id => summaryJob_(id))}};
    }
    if (path.startsWith('/api/desk-history?date=')) {
      return {ok: true, value: deskHistory_(path.slice('/api/desk-history?date='.length))};
    }
    if (path.startsWith('/api/history?key=')) {
      const key = decodeURIComponent(path.split('=')[1]);
      if (!/^[a-f0-9]{20}$/.test(key)) throw new Error('잘못된 항목번호');
      return {ok: true, value: {history: json_(current_().files['history.json'])[key] || []}};
    }
    const value = locked_(() => {
      if (path === '/api/list-order') return saveListOrder_(payload);
      if (path === '/api/job') return displayJob_(payload.id, true);
      if (path === '/api/stop') {
        const job = active_();
        if (!job || TERMINAL.includes(job.state)) return {message: '진행 중인 작업이 없습니다.'};
        job.stopRequested = true;
        job.message = '중지 요청됨. 현재 항목 처리 후 저장합니다.';
        if (job.state === 'queued') Object.assign(job, {state: 'stopped', finished_at: iso_()});
        saveJob_(job);
        return {message: job.message};
      }
      const routes = {'/api/start': payload && payload.kind, '/api/apply': 'apply', '/api/archive': 'archive', '/api/hold': 'hold', '/api/room-rules': 'room-rules', '/api/approve-review': 'approve-review', '/api/business-refresh': 'business-refresh'};
      const kind = routes[path];
      if (!['collect', 'catalog', 'scan', 'discover', 'verify', 'apply', 'archive', 'hold', 'room-rules', 'approve-review', 'business-refresh'].includes(kind)) throw new Error('알 수 없는 요청');
      return dispatch_(kind, payload, requestId);
    });
    return {ok: true, value: value};
  } catch (error) { return {ok: false, error: String(error.message).slice(0, 600)}; }
}

function selectedCompanies_(entries, keys) {
  if (!Array.isArray(keys) || !keys.length || keys.length > 5000 || keys.some(k => typeof k !== 'string')
      || new Set(keys).size !== keys.length) throw new Error('처리할 업체를 선택해 주세요.');
  const active = entries.filter(e => !e.archived), selected = new Set(keys);
  const rows = active.filter(e => selected.has(e.key));
  const companies = new Set(rows.map(e => e.company_id || e.key));
  if (rows.length !== selected.size || active.some(e => companies.has(e.company_id || e.key) && !selected.has(e.key)))
    throw new Error('선택 업체의 분류가 바뀌었습니다. 목록을 새로고침하고 업체를 다시 선택해 주세요.');
  return rows;
}

function dispatch_(kind, payload, requestId, origin) {
  if (!UUID.test(requestId || '')) throw new Error('새 화면에서 다시 요청해 주세요.');
  if (!payload || typeof payload !== 'object' || JSON.stringify(payload).length > 1500000) throw new Error('요청 크기가 너무 큽니다.');
  if (payload.desk_batch === true && (kind !== 'apply' || payload.desk_request_id !== requestId ||
      payload.collect_after !== false || payload.review_edit !== true || payload.force_manual === true))
    throw new Error('일괄 저장 요청이 올바르지 않습니다.');
  if (payload.ai_review === true && (!origin || !origin.ai_receipt || origin.ai_source_manifest !== setting_('CURRENT_MANIFEST_ID')))
    throw new Error('Codex 원본 점검 파일이 승인된 작업만 재수집할 수 있습니다.');
  if (payload.collect_today_after_catalog === true && (kind !== 'catalog' || payload.ai_monitor !== true || payload.all !== true))
    throw new Error('당일 예약 조회는 전체 AI 상품 원장 수집 후에만 연결할 수 있습니다.');
  const existing = findJob_(requestId);
  // Old open tabs send a combined request. Only a previously admitted job or
  // its official startup recovery can retain the original booking follow-up.
  if (payload.collect_today_after_catalog === true && !existing?.payload.collect_today_after_catalog && !origin?.retry_of) {
    payload = {...payload};
    delete payload.collect_today_after_catalog;
  }
  if (payload.today_only === true) {
    if (kind !== 'collect' || payload.all !== true || payload.review_all || payload.review_batch || payload.ai_monitor || payload.ai_review)
      throw new Error('오늘 전체 수집 범위를 다시 확인해 주세요.');
    const day = existing && existing.payload.today_only ? existing.payload.date
      : Utilities.formatDate(new Date(), 'Asia/Seoul', 'yyyy-MM-dd');
    payload = {...payload, date:day};
  }
  const recovery = origin && origin.retry_of;
  if (payload.ai_monitor === true && (payload.all !== true || payload.ai_review === true || (kind !== 'catalog' && !(recovery && kind === 'collect'))))
    throw new Error('새 화면의 AI 자동 수집에서 날짜 없는 사이트·단가 목록을 요청해 주세요.');
  if (kind === 'catalog' && (Object.prototype.hasOwnProperty.call(payload, 'date') || payload.change_review || payload.review_all
      || payload.review_batch || !((payload.ai_monitor === true && payload.all === true && !payload.keys)
        || (payload.ai_review === true && payload.all === false && Array.isArray(payload.keys) && payload.keys.length))))
    throw new Error('AI 자동 수집은 날짜를 선택하지 않고 사이트 목록과 기준 단가를 확인합니다.');
  if (existing) {
    if (existing.kind !== kind || JSON.stringify(existing.payload) !== JSON.stringify(payload)) throw new Error('중복 요청 내용이 다릅니다.');
    if (existing.state === 'failed') throw new Error(existing.message);
    return {job_id: existing.id, queued: true, ...(payload.today_only ? {date:payload.date} : {}),
      ...(payload.collect_today_after_catalog ? {booking_date:existing.started_at.slice(0,10)} : {})};
  }
  if (payload.ai_monitor === true && !origin) {
    const old = readAiMonitor_();
    if (pendingBookingObservation_(old)) throw new Error('먼저 요청한 당일 예약 조회를 처리 중입니다.');
    if (pendingAiMonitor_(old)) {
      if (old.state === 'waiting' && old.schema_type !== 'catalog')
        saveAiMonitor_(old,'stale','날짜 지정 AI 점검을 마치고 날짜 없는 사이트·단가 수집으로 전환합니다.');
      else if (old.expires_at <= Date.now()) saveAiMonitor_(old,'failed','이전 점검 확인 기한이 지났습니다.');
      else if (old.state === 'waiting' && old.base_manifest !== setting_('CURRENT_MANIFEST_ID') &&
          !(old.schema_type === 'catalog' && (current_().outcome || {}).kind === 'collect'))
        saveAiMonitor_(old,'stale','새 원장이 저장되어 이전 점검을 종료했습니다.');
      else throw new Error('요청한 AI 점검이 진행 중입니다. 운영 현황에서 진행 상태를 확인해 주세요.');
    }
  }
  const active = active_();
  if (active && !TERMINAL.includes(active.state)) throw new Error('다른 작업이 진행 중입니다.');
  if (payload.ai_monitor === true && !origin) installAiMonitorTimer_();
  const manifest = current_();
  // Admission and dispatch share the same script lock and immutable snapshot.
  const state = origin?.daily_state || json_(manifest.files['state.json']);
  if (payload.create_company === true) {
    const edit = Array.isArray(payload.edits) && payload.edits.length === 1 && payload.edits[0];
    if (kind !== 'apply' || !edit || edit.key || edit.rooms_only || edit.from_proposal || payload.force_manual ||
        payload.desk_batch || payload.review_edit || payload.from_proposal || !/^\d{5,15}$/.test(edit.company_id) ||
        typeof edit.major !== 'string' || !edit.major.trim() || typeof edit.sheet_title !== 'string' || !edit.sheet_title.trim())
      throw new Error('신규 캠핑장 한 곳의 이름과 업체번호를 입력해 주세요.');
    if (state.entries.some(e => String(e.company_id) === String(edit.company_id)))
      throw new Error('이미 등록된 업체번호입니다. 원장 전체, 보류 또는 보관한 항목에서 확인해 주세요.');
    if (state.entries.some(e => String(e.sheet_title).trim().toLowerCase() === edit.sheet_title.trim().toLowerCase()))
      throw new Error('사용 중인 분류명입니다. 다른 분류명을 입력해 주세요.');
  }
  const manualForce = kind === 'apply' && payload.force_manual === true && Array.isArray(payload.edits)
    && payload.edits.length > 0 && payload.edits.every(e => e && e.room_authority === 'manual');
  if (payload.revision !== state.revision && !manualForce) throw new Error('DB가 변경되었습니다. 새로고침 후 다시 선택해 주세요.');
  if (kind === 'hold' && (payload.company_scope !== true || typeof payload.held !== 'boolean'))
    throw new Error('업체의 보류 또는 해제 상태를 선택해 주세요.');
  if (payload.company_scope === true) {
    if (!['hold', 'archive', 'collect'].includes(kind) || (kind === 'archive' && payload.archived !== true)
        || payload.all || payload.review_all || payload.review_batch) throw new Error('선택 업체 작업 범위를 확인해 주세요.');
    const rows = selectedCompanies_(state.entries, payload.keys);
    if (kind === 'collect' && rows.some(e => e.held)) throw new Error('보류한 업체는 보류를 해제한 후 수집해 주세요.');
  }
  if (kind === 'collect' && payload.review_all === true) {
    if (payload.review_batch === true || payload.all === true) throw new Error('일괄 재수집 범위를 하나만 선택해 주세요.');
    // The worker resolves this scope from current inventory. Old snapshots lack review_kind.
    const active = state.entries.filter(e => !e.archived && !e.held);
    if (active.every(e => e.review_kind !== undefined) &&
        !active.some(e => e.review_recollection_pending === true || e.review_kind === 'source' || e.review_kind === 'inventory')) {
      throw new Error('확인이 필요한 항목이 없습니다. 목록을 새로고침해 주세요.');
    }
  } else if (kind === 'collect' && payload.review_batch === true) {
    const requested = new Set(Array.isArray(payload.keys) ? payload.keys : []);
    if (payload.all === true || !state.entries.some(e => !e.archived && !e.held && e.review_recollection_pending === true && requested.has(e.key))) {
      throw new Error('저장 후 재수집을 기다리는 항목이 없습니다. 목록을 새로고침해 주세요.');
    }
  } else if (['collect', 'catalog', 'scan'].includes(kind)) {
    const keys = state.entries.filter(e => !e.archived && !e.held).map(e => e.key);
    if (payload.all === true && !keys.length) throw new Error('수집할 활성 업체가 없습니다.');
    if (payload.all !== true && (!Array.isArray(payload.keys) || !payload.keys.length || payload.keys.some(k => !keys.includes(k)))) throw new Error('수집할 항목을 선택해 주세요.');
  }
  const repo = setting_('GH_REPO');
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) throw new Error('GH_REPO 설정 오류');
  const token = setting_('GH_TOKEN');
  const branch = props_().getProperty('GH_BRANCH') || 'main';
  const job = {id: requestId, kind: kind, payload: payload, state: 'queued',
    message: 'GitHub 실행 대기 중', started_at: iso_(), heartbeat: iso_(), logs: [],
    base_manifest: setting_('CURRENT_MANIFEST_ID'), total: 0, completed: 0, nonces: [], stopRequested: false};
  if (origin) {
    job.scheduled_date = origin.scheduled_date;
    if (origin.source) job.daily_source = origin.source;
    job.retry_count = origin.retry_count || 0;
    job.retry_of = origin.retry_of;
    if (origin.ai_receipt) {
      job.ai_receipt = origin.ai_receipt;
      job.ai_source_manifest = origin.ai_source_manifest;
      job.ai_receipt_manifest = origin.ai_receipt_manifest || origin.ai_source_manifest;
    }
    if (job.retry_of) {
      job.message = '수집 시작 전 실패 자동복구 1/1 · GitHub 실행 대기 중';
      job.logs.push({time: iso_(), text: job.message});
    }
  }
  // A matching independent full or scheduled run can supply the observation on the published catalog.
  const monitor = kind === 'collect' && payload.all === true &&
    (job.scheduled_date ? optionalAiMonitor_() : readAiMonitor_());
  const booking = monitor && monitor.booking_observation;
  if (booking && booking.date === payload.date && booking.date === job.started_at.slice(0,10) && !payload.review_all && !payload.review_batch && !payload.ai_monitor && !payload.ai_review &&
      ((booking.state === 'waiting' && job.base_manifest === monitor.base_manifest) ||
       (booking.state === 'running' && origin && origin.retry_of === booking.job_id))) {
    job.catalog_source_job_id = monitor.source_job_id;
  }
  if (origin && origin.catalog_booking_source_id && job.catalog_source_job_id !== origin.catalog_booking_source_id)
    throw new Error('요청 날짜 또는 상품 원장이 바뀌어 오늘 예약 조회를 시작하지 않았습니다.');
  if (origin?.source === 'github' && iso_().slice(11,16) >= '23:35')
    throw new Error('당일 복구 시작 시간이 지났습니다.');
  if (job.scheduled_date && job.scheduled_date !== iso_().slice(0,10))
    throw new Error('예약 수집 대상 날짜가 지나 실행을 요청하지 않았습니다.');
  props_().deleteProperty('STARTUP_RETRY_JOB_ID');
  saveJob_(job);
  if (payload.ai_monitor === true || payload.ai_review === true) props_().deleteProperty('AI_REVIEW_ACTIVE_CHECK_AFTER');
  if (payload.ai_monitor === true) startAiMonitor_(job);
  if (payload.ai_review === true) {
    const monitor = readAiMonitor_();
    if (monitor && monitor.source_job_id === payload.source_job_id && monitor.base_manifest === (job.ai_receipt_manifest || job.base_manifest))
      saveAiMonitor_(monitor,'working', kind === 'catalog' ? 'Codex가 선택한 사이트 목록과 표시 최고가를 재검증합니다.' : 'Codex가 지정한 분류의 예약 원본을 다시 확인합니다.',
        {review_job_id:job.id, target_count:payload.keys.length, receipt_file:job.ai_receipt});
  }
  props_().setProperty('ACTIVE_JOB_ID', job.id);
  if (job.catalog_source_job_id) saveBookingObservation_(monitor,'running','오늘 개별 사이트 예약 조회 중',{job_id:job.id});
  if (job.scheduled_date) props_().setProperty('LAST_DAILY_COLLECTION_JOB_ID', job.id);
  props_().setProperty('JOB_MONITOR_AFTER', String(Date.now() + 120000));
  // The display index is not part of the worker lease. An optional write must
  // not strand a newly created Drive record before the GitHub request.
  try {
    props_().setProperty('RECENT_JOB_IDS', JSON.stringify([job.id].concat(recentJobIds_()).slice(0, 30)));
  } catch (_) { console.error(JSON.stringify({event:'recent_job_index_write_failed'})); }
  if (job.scheduled_date && job.scheduled_date !== iso_().slice(0,10)) {
    failJob_(job, '예약 수집 대상 날짜가 지나 실행을 요청하지 않았습니다.');
    throw new Error(job.message);
  }
  try {
    const response = UrlFetchApp.fetch('https://api.github.com/repos/' + repo + '/actions/workflows/collect.yml/dispatches', {
      method: 'post', contentType: 'application/json', muteHttpExceptions: true,
      headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'},
      payload: JSON.stringify({ref: branch, return_run_details: true, inputs: {job_id: job.id,
        needs_browser: String(!['apply', 'archive', 'hold', 'room-rules', 'approve-review', 'business-refresh'].includes(kind) || (kind === 'apply' && !payload.review_edit && payload.collect_after === true))}})
    });
    if (![200, 204].includes(response.getResponseCode())) {
      Object.assign(job, {state: 'failed', message: 'GitHub 실행 요청 실패 (' + response.getResponseCode() + '). 저장소와 Actions 권한을 확인해 주세요.', finished_at: iso_()});
      saveJob_(job);
      props_().deleteProperty('ACTIVE_JOB_ID');
      throw new Error(job.message);
    }
    if (response.getResponseCode() === 200) {
      const details = JSON.parse(response.getContentText());
      if (Number.isSafeInteger(details.workflow_run_id) && details.workflow_run_id > 0) {
        job.github_run_id = String(details.workflow_run_id);
        job.github_status = 'queued';
        job.github_checked_at = iso_();
        saveJob_(job);
      }
    }
  } catch (error) {
    if (job.state !== 'failed') {
      job.message = 'GitHub 요청 응답 확인 중. 중복 실행하지 않고 실행 상태를 기다립니다.';
      saveJob_(job);
      if (job.scheduled_date) return {job_id:job.id, queued:true, uncertain:true};
    } else throw error;
  }
  return {job_id: job.id, queued: true, ...(payload.today_only ? {date:payload.date} : {}),
    ...(payload.collect_today_after_catalog ? {booking_date:job.started_at.slice(0,10)} : {})};
}

function installDailyCollection() {
  owner_();
  return locked_(() => {
    const triggers = ScriptApp.getProjectTriggers();
    const handlers = triggers.map(t => t.getHandlerFunction());
    const primary = triggers.filter(t => t.getHandlerFunction() === 'scheduledDailyCollection_');
    const current = props_().getProperty('DAILY_PRIMARY_5M');
    if (!primary.length || (primary.length === 1 && primary[0].getEventType() === ScriptApp.EventType.CLOCK &&
        primary[0].getUniqueId() !== current)) {
      // Migrate the minute timer once. Never remove an existing timer if creating
      // or recording its replacement failed.
      const timer = ScriptApp.newTrigger('scheduledDailyCollection_').timeBased().everyMinutes(5).create();
      try { props_().setProperty('DAILY_PRIMARY_5M', timer.getUniqueId()); }
      catch (error) { ScriptApp.deleteTrigger(timer); throw error; }
      if (primary.length) ScriptApp.deleteTrigger(primary[0]);
    }
    if (!handlers.includes('dailyCollectionWatchdog_'))
      ScriptApp.newTrigger('dailyCollectionWatchdog_').timeBased().everyMinutes(10).create();
    // Keep the old backup until its replacement is installed successfully.
    triggers.filter(t => t.getHandlerFunction() === 'dailyCollectionBackup_').forEach(t => ScriptApp.deleteTrigger(t));
    if (!props_().getProperty('DAILY_INSTALLED_ON')) props_().setProperty('DAILY_INSTALLED_ON', iso_().slice(0,10));
    if (dailySetupAllowed_()) props_().setProperty('DAILY_GITHUB_RESCUE','enabled');
    return '한국시간 매일 22시 자동 집계와 22시 15분 이후 10분 간격 예비 점검이 등록되어 있습니다.';
  });
}

function confirmDailyCollectionSetup() {
  try {
    owner_();
    if (!dailySetupAllowed_()) return {status:'unavailable', message:'이 배포에서는 예약 수집을 설정할 수 없습니다.'};
    dailyOwner_();
  } catch (_) {
    return {status:'unavailable', message:'소유자 Google 계정으로 로그인해 주세요.'};
  }
  try {
    installDailyCollection();
    const triggers = ScriptApp.getProjectTriggers();
    const primary = triggers.filter(t => t.getHandlerFunction() === 'scheduledDailyCollection_');
    const backup = triggers.filter(t => t.getHandlerFunction() === 'dailyCollectionWatchdog_');
    if (primary.length !== 1 || backup.length !== 1) {
      return {status:'attention', message:`타이머 확인이 필요합니다. 기본 ${primary.length}개, 예비 ${backup.length}개가 등록돼 있습니다.`};
    }
    if ([...primary, ...backup].some(t => t.getEventType() !== ScriptApp.EventType.CLOCK)) {
      return {status:'attention', message:'기본과 예비 작업의 시간 기반 실행 설정을 확인해 주세요.'};
    }
    return {status:'ready', message:'기본 타이머 1개(5분), 예비 타이머 1개(10분)를 확인했습니다. 등록 상태이며 수집 결과는 실행 후 확인할 수 있습니다.'};
  } catch (_) {
    return {status:'unverified', message:'타이머 등록을 확인하지 못했습니다. 잠시 후 다시 눌러 주세요.'};
  }
}

// The private handlers cannot be invoked through google.script.run.
function dailyOwner_() {
  const email = Session.getEffectiveUser().getEmail().toLowerCase();
  if (!email || email !== setting_('OWNER_EMAIL').toLowerCase()) throw new Error('자동 집계는 소유자 계정에서 설정해야 합니다.');
}

function scheduledDailyCollection_() { return dailyCollectionTick_('primary'); }
function dailyCollectionWatchdog_() { return dailyCollectionTick_('backup'); }

function dailyCollectionTick_(source) {
  const stamp = iso_(), date = stamp.slice(0, 10);
  const hour = stamp.slice(11, 16), start = source === 'primary' ? '22:00' : '22:15';
  if (hour >= '21:00') recordPulse_(date, source, stamp);
  const needsDispatch = hour >= start && props_().getProperty('DAILY_COLLECTION_DATE') !== date;
  const needsMonitor = (props_().getProperty('ACTIVE_JOB_ID') || props_().getProperty('STARTUP_RETRY_JOB_ID'))
    && Date.now() >= Number(props_().getProperty('JOB_MONITOR_AFTER') || 0);
  // Do not parse optional catalog state before admitting the daily job.
  const needsAi = source === 'primary' && !needsDispatch && pendingAiWork_(optionalAiMonitor_());
  if (!needsDispatch && !needsMonitor && !needsAi) return;
  try { dailyOwner_(); }
  catch (error) {
    if (needsDispatch) recordDailyCheck_(date, source, 'owner');
    throw error;
  }
  if (needsMonitor) {
    try { monitorActiveJob_(); }
    catch (error) {
      if (!needsDispatch) throw error;
      // Admission still checks the active lease under the lock. Never assume the worker stopped.
      console.error(JSON.stringify({event:'daily_monitor_deferred', date}));
    }
  }
  if (needsDispatch) return admitDailyCollection_(date, source);
  if (needsAi) runAiMonitorTick_();
}

function dailyCollectionBackup_() {
  const stamp = iso_();
  if (stamp.slice(11, 13) < '22') return;
  dailyOwner_();
  return admitDailyCollection_(stamp.slice(0,10), 'backup');
}

// Per-source slots keep a late backup from erasing the primary timer's evidence.
// Only fixed codes, dates and times are retained, never errors or request bodies.
function dailySlot_(date, source) {
  return 'DAILY_TRACE_' + source + '_' + (Date.parse(date + 'T00:00:00Z') / 86400000 % 8);
}
function readDailyTrace_(date, source) {
  try {
    const row = JSON.parse(props_().getProperty(dailySlot_(date,source)) || 'null');
    if (row && row.date === date) return row;
  } catch (_) { /* Missing diagnostics cannot affect collection. */ }
  return {date};
}
function recordPulse_(date, source, stamp, reason) {
  try {
    const row = readDailyTrace_(date,source);
    row.last = stamp.slice(11,16);
    if (row.last >= '22:00' && !row.first) row.first = row.last;
    if (reason && !(reason === 'existing' && ['submitted','dispatch','uncertain'].includes(row.reason))) {
      row.reason = reason;
      row.checked = row.last;
    }
    props_().setProperty(dailySlot_(date,source), JSON.stringify(row));
  } catch (_) { console.error(JSON.stringify({event:'daily_pulse_failed',date})); }
}
const DAILY_MESSAGES = {
  owner:'소유자 실행 권한 확인 필요', busy:'다른 작업 진행 중', no_targets:'수집할 활성 업체 없음',
  unreadable:'기존 작업 기록 확인 불가', missing_record:'접수 표시와 작업 기록이 일치하지 않습니다.',
  lock:'다른 요청으로 잠금 대기', job_lookup:'작업 기록 조회 실패', active_check:'진행 중인 작업 확인 실패',
  inventory:'업체 목록 조회 실패', dispatch:'실행 요청 단계 오류', expired:'당일 실행 시간 경과',
  existing:'기존 작업 유지', submitted:'수집 요청 전송', uncertain:'GitHub 접수 확인 필요',
  manual:'22시 이후 당일 전체 수동 수집 결과가 이미 저장되었습니다.'
};
function dailyDiagnostics_() {
  const result = [];
  const day = Date.parse(iso_().slice(0,10) + 'T00:00:00Z');
  for (let n = 0; n < 3; n++) {
    const date = new Date(day - n * 86400000).toISOString().slice(0,10);
    const lines = [];
    for (const [source,label] of [['primary','기본'],['backup','예비'],['github','GitHub 복구']]) {
      const row = readDailyTrace_(date,source);
      const valid = v => typeof v === 'string' && /^\d\d:\d\d$/.test(v);
      if (!valid(row.last)) continue;
      const reason = Object.prototype.hasOwnProperty.call(DAILY_MESSAGES,row.reason) && DAILY_MESSAGES[row.reason];
      lines.push(label + ' · 마지막 동작 ' + row.last +
        (reason && valid(row.checked) ? ' / ' + row.checked + ' ' + reason : ''));
    }
    const empty = !n && iso_().slice(11,16) < '21:00' ? '21시부터 타이머 점검 기록을 남깁니다.' : '점검 기록 없음';
    result.push(date + '\n' + (lines.join('\n') || empty));
  }
  return result.join('\n\n');
}

function recordDailyCheck_(date, source, reason) {
  // A diagnostic write must never prevent admission or make a submitted job look unsuccessful.
  const record = {date, source, reason, checked_at:iso_()};
  try { props_().setProperty('DAILY_LAST_CHECK', JSON.stringify(record)); }
  catch (_) { console.error(JSON.stringify({event:'daily_check_write_failed', date})); }
  recordPulse_(date, source, record.checked_at, reason);
  if (!['submitted','existing'].includes(reason))
    console.error(JSON.stringify({event:'daily_collection_check', ...record}));
}

function rescueEnabled_() {
  return !!props_().getProperty('DAILY_INSTALLED_ON') && props_().getProperty('DAILY_GITHUB_RESCUE') === 'enabled';
}

function manualNightlyResult_(manifest, date) {
  const outcome = manifest.outcome || {};
  if (outcome.kind !== 'collect' || outcome.date !== date || !['completed','issues'].includes(outcome.state) ||
      !outcome.total || outcome.completed !== outcome.total || !UUID.test(manifest.job_id || '')) return false;
  const job = findJob_(manifest.job_id);
  return job && !job.scheduled_date && job.kind === 'collect' && job.payload.all === true &&
    job.payload.date === date && !job.payload.review_all && !job.payload.review_batch && !job.payload.ai_review &&
    typeof job.started_at === 'string' && job.started_at.slice(0,10) === date && job.started_at.slice(11,16) >= '22:00';
}

function admitDailyCollection_(date, source, nonce) {
  const note = reason => {
    recordDailyCheck_(date, source, reason);
    if (source === 'github') return {date, reason};
  };
  let stage = 'lock';
  try {
    return locked_(() => {
      if (iso_().slice(0,10) !== date) return note('expired');
      if (source === 'github') {
        const now = iso_().slice(11,16);
        if (now < '22:10' || now >= '23:35') return note('expired');
        if (!rescueEnabled_()) return {date, reason:'disabled'};
        const used = JSON.parse(props_().getProperty('DAILY_RESCUE_NONCES') || '[]');
        if (used.includes(nonce)) throw bridgeError_('REPLAY_REJECTED','이미 처리한 복구 요청입니다.');
        props_().setProperty('DAILY_RESCUE_NONCES',JSON.stringify(used.concat(nonce).slice(-64)));
      }
      const marked = props_().getProperty('DAILY_COLLECTION_DATE') === date;
      if (marked && source === 'primary') return;
      stage = 'job_lookup';
      const id = stableJobId_('daily-collection:' + date);
      let existing;
      try { existing = findJob_(id); }
      catch (error) {
        if (error.jobRecordUnavailable) return note('unreadable');
        throw error;
      }
      if (existing) {
        let lastId = id;
        if (existing.retry_job_id) {
          try { if (findJob_(existing.retry_job_id)) lastId = existing.retry_job_id; }
          catch (error) {
            if (!error.jobRecordUnavailable) throw error;
            lastId = existing.retry_job_id;
          }
        }
        props_().setProperty('LAST_DAILY_COLLECTION_JOB_ID', lastId);
        props_().setProperty('DAILY_COLLECTION_DATE', date);
        return note('existing');
      }
      // A lost record is not proof that the job never started.
      const retryId = stableJobId_('startup-retry:' + id);
      const last = props_().getProperty('LAST_DAILY_COLLECTION_JOB_ID');
      if (marked || last === id || last === retryId || findJob_(retryId)) return note('missing_record');
      stage = 'active_check';
      const active = active_();
      if (active && !TERMINAL.includes(active.state)) return note('busy');
      stage = 'inventory';
      const manifest = current_();
      if ([id,retryId].includes(manifest.job_id)) return note('missing_record');
      if (manualNightlyResult_(manifest,date)) return note('manual');
      const state = json_(manifest.files['state.json']);
      if (!state.entries.some(e => !e.archived && !e.held)) return note('no_targets');
      if (iso_().slice(0,10) !== date) return note('expired');
      stage = 'dispatch';
      const result = dispatch_('collect', {kind:'collect', date, all:true, revision:state.revision}, id,
        {scheduled_date:date, daily_state:state, source});
      props_().setProperty('DAILY_COLLECTION_DATE', date);
      const status = note(result.uncertain ? 'uncertain' : 'submitted');
      return source === 'github' ? status : result;
    });
  } catch (error) {
    if (error.bridgeCode !== 'REPLAY_REJECTED') note(stage);
    throw error;
  }
}

function dailyWarning_(daily) {
  const now = iso_(), today = now.slice(0,10);
  const due = now.slice(11,16) >= '22:10' ? today
    : new Date(Date.parse(today + 'T00:00:00Z') - 86400000).toISOString().slice(0,10);
  const installed = props_().getProperty('DAILY_INSTALLED_ON');
  let check;
  try { check = JSON.parse(props_().getProperty('DAILY_LAST_CHECK') || 'null'); }
  catch (_) { /* A missing diagnostic never blocks the owner dashboard. */ }
  if (daily && daily.scheduled_date >= due) {
    if (daily.job_record_unavailable) return daily.scheduled_date + ' 자동 수집 작업 기록을 읽을 수 없습니다.';
    if (['queued','running'].includes(daily.state) && Date.now() - Date.parse(daily.started_at) >= 30 * 60000)
      return daily.scheduled_date + ' 자동 수집을 요청한 지 30분이 지났습니다. 저장 완료를 확인해 주세요.';
    if (['completed','issues'].includes(daily.state) && daily.total > 0 && daily.completed < daily.total)
      return daily.scheduled_date + ' 자동 수집 중 일부만 처리됐습니다. 수집 기록을 확인해 주세요.';
    if (['completed','issues'].includes(daily.state) && !completeDailyResult_(daily))
      return daily.scheduled_date + ' 자동 수집 결과에 점검이 필요한 항목이 있습니다. 수집 기록을 확인해 주세요.';
    if (['failed','interrupted','stopped'].includes(daily.state))
      return daily.scheduled_date + ' 자동 수집이 완료되지 않았습니다. 수집 기록을 확인해 주세요.';
    return '';
  }
  const reason = check && check.date === due && check.reason;
  if (!daily && !reason && !installed) return '22시 자동 수집 등록 기록이 없습니다. 소유자 계정에서 자동 실행 설정을 확인해 주세요.';
  if (!daily && !reason && installed > due) return '';
  const detail = Object.prototype.hasOwnProperty.call(DAILY_MESSAGES,reason) ? DAILY_MESSAGES[reason] :
    '기본·예비 타이머의 실행 기록을 확인해 주세요.';
  if (reason === 'manual') return due + ' ' + detail + ' 자동 수집은 건너뛰었습니다.';
  return due + ' 22시 자동 수집 기록이 확인되지 않습니다. ' + detail;
}

function completeDailyResult_(job) {
  return job.state === 'completed' && job.total > 0 && job.completed === job.total && !job.issues;
}

// Runs on the existing timer, including when the owner's browser and PC are closed.
function monitorActiveJob_() {
  const snapshot = locked_(() => {
    props_().setProperty('JOB_MONITOR_AFTER', String(Date.now() + 120000));
    const key = props_().getProperty('ACTIVE_JOB_ID') ? 'ACTIVE_JOB_ID' : 'STARTUP_RETRY_JOB_ID';
    return trackedJob_(key, true);
  });
  if (!snapshot || (TERMINAL.includes(snapshot.state) && props_().getProperty('STARTUP_RETRY_JOB_ID') !== snapshot.id)) return;
  let run = null;
  try {
    const repo = setting_('GH_REPO');
    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) throw new Error('Invalid repository');
    const runId = /^[0-9]+:[0-9]+$/.test(snapshot.execution || '') ? snapshot.execution.split(':')[0] : snapshot.github_run_id;
    const path = runId ? '/actions/runs/' + runId : '/actions/workflows/collect.yml/runs?event=workflow_dispatch&per_page=30';
    const response = UrlFetchApp.fetch('https://api.github.com/repos/' + repo + path, {
      muteHttpExceptions: true,
      headers: {Authorization: 'Bearer ' + setting_('GH_TOKEN'), Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
    });
    if (response.getResponseCode() === 200) {
      const value = JSON.parse(response.getContentText());
      run = runId ? value : (value.workflow_runs || []).find(r => r.display_title === 'Camping job ' + snapshot.id);
      if (run && (!Number.isSafeInteger(run.id) || (runId && String(run.id) !== runId))) run = null;
    }
  } catch (_) { console.error(JSON.stringify({event: 'job_monitor_unavailable'})); }
  return locked_(() => {
    const key = props_().getProperty('ACTIVE_JOB_ID') === snapshot.id ? 'ACTIVE_JOB_ID' : 'STARTUP_RETRY_JOB_ID';
    if (props_().getProperty(key) !== snapshot.id) return;
    const job = trackedJob_(key, true);
    if (!job || job.execution !== snapshot.execution) return;
    // A published snapshot takes precedence over a runner/network failure.
    if (current_().job_id === job.id) {
      props_().deleteProperty('STARTUP_RETRY_JOB_ID'); active_(); return;
    }
    if (run) {
      job.github_run_id = String(run.id);
      job.github_status = run.status;
      job.github_checked_at = iso_();
      if (job.state === 'queued' && run.status !== 'completed') {
        const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(job.started_at)) / 60000));
        job.message = 'GitHub ' + (run.status === 'in_progress' ? '실행 환경 준비 중' : '서버 배정 대기 중')
          + ' · ' + minutes + '분 경과 · 객실 수집 전';
      }
      saveJob_(job);
    }
    if (run && run.status === 'completed') {
      const stage = job.worker_started ? '수집 또는 저장 중' : '수집 시작 전 연결 단계';
      const outcome = ['failure', 'cancelled', 'timed_out', 'success'].includes(run.conclusion) ? run.conclusion : 'unknown';
      if (!TERMINAL.includes(job.state))
        failJob_(job, stage + '에서 실행이 종료되었습니다. 마지막 저장 결과는 유지됩니다. [GITHUB_' + outcome.toUpperCase() + '; 실행 ' + run.id + ']');
      props_().deleteProperty('STARTUP_RETRY_JOB_ID');
      retryUnstartedJob_(job, run);
      return;
    }
    if (TERMINAL.includes(job.state)) {
      if (Date.now() - Date.parse(job.finished_at || job.started_at) > 30 * 60 * 1000)
        props_().deleteProperty('STARTUP_RETRY_JOB_ID');
      return;
    }
    active_();
  });
}

// Only a confirmed ended runner that never started work may be replaced, once.
function retryUnstartedJob_(job, run) {
  const today = Utilities.formatDate(new Date(), 'Asia/Seoul', 'yyyy-MM-dd');
  if (!['collect','catalog'].includes(job.kind) || (job.kind === 'collect' ? job.payload.date : job.started_at.slice(0,10)) !== today || job.worker_started || job.stopRequested
      || (job.retry_count || 0) >= 1 || !['failed', 'interrupted'].includes(job.state)
      || !['failure', 'timed_out'].includes(run.conclusion)
      || (job.startup_failure_code && !STARTUP_RETRY_CODES.includes(job.startup_failure_code))
      || job.base_manifest !== setting_('CURRENT_MANIFEST_ID') || props_().getProperty('ACTIVE_JOB_ID')) return;
  const id = stableJobId_('startup-retry:' + job.id);
  if (findJob_(id)) return;
  job.logs = (job.logs || []).concat([{time: iso_(), text: '객실 수집 전 실패 확인 · 자동복구 1/1 요청'}]).slice(-150);
  job.retry_job_id = id;
  saveJob_(job);
  dispatch_(job.kind, job.payload, id, {retry_count: 1, retry_of: job.id, scheduled_date: job.scheduled_date,
    ai_receipt:job.ai_receipt, ai_source_manifest:job.ai_source_manifest, ai_receipt_manifest:job.ai_receipt_manifest});
}

function decode_(body) {
  if (typeof body !== 'string' || body.length > 16000000) throw new Error('Invalid envelope');
  const env = JSON.parse(body);
  if (!Number.isInteger(env.timestamp) || Math.abs(Date.now() / 1000 - env.timestamp) > 300 || !UUID.test(env.nonce || '')) throw new Error('Expired envelope');
  if (typeof env.payload !== 'string' || !/^[a-f0-9]{64}$/.test(env.signature || '')) throw new Error('Invalid signature');
  const secret = setting_('BRIDGE_SECRET');
  if (secret.length < 32) throw new Error('Bridge not configured');
  const expected = hex_(Utilities.computeHmacSha256Signature(env.timestamp + '\n' + env.nonce + '\n' + env.payload, secret));
  if (!same_(expected, env.signature)) throw new Error('Invalid signature');
  const payload = JSON.parse(Utilities.newBlob(Utilities.base64Decode(env.payload)).getDataAsString('UTF-8'));
  return {payload: payload, nonce: env.nonce};
}
// Verify publication using the immutable manifest, not the last progress heartbeat.
// A later manual run may already have replaced the active snapshot.
function dailyReceipt_(date) {
  const id = stableJobId_('daily-collection:' + date);
  const retry = stableJobId_('startup-retry:' + id);
  const current = current_();
  for (const jobId of [retry,id]) {
    const job = findJob_(jobId);
    if (!job || job.scheduled_date !== date || job.kind !== 'collect' || job.payload.all !== true ||
        job.payload.date !== date || (jobId === retry && job.retry_of !== id)) continue;
    const manifest = current.job_id === jobId ? current : job.published_manifest && manifest_(job.published_manifest);
    if (!manifest || manifest.job_id !== jobId || !manifest.files?.['result.xlsx'] || !manifest.files['history.json']) continue;
    const outcome = manifest.outcome || {};
    const {total,completed,normal,issues} = outcome;
    if (outcome.kind !== 'collect' || outcome.date !== date || (outcome.scheduled_date && outcome.scheduled_date !== date) ||
        ![total,completed,normal,issues].every(n => Number.isSafeInteger(n) && n >= 0) ||
        normal === 0 || total !== completed || normal + issues !== total ||
        outcome.state !== (issues ? 'issues' : 'completed')) return {date,reason:'incomplete'};
    for (const name of ['result.xlsx','history.json']) {
      const file = DriveApp.getFileById(manifest.files[name]);
      if (file.isTrashed() || file.getSize() <= 0) return {date,reason:'incomplete'};
    }
    return {date,reason:issues ? 'issues' : 'saved',total,normal,issues};
  }
  return {date,reason:'unverified'};
}

// The only mutating operation is today's normal whole-ledger collection.
// No caller can select a scope, revision, branch or past observation date.
function signedDailyRequest_(payload, nonce) {
  const today = iso_().slice(0,10);
  const date = payload.date;
  const receipt = payload.action === 'daily_receipt';
  const probe = payload.action === 'daily_health';
  const yesterday = new Date(Date.parse(today + 'T00:00:00Z') - 86400000).toISOString().slice(0,10);
  const id = probe || receipt ? '00000000-0000-0000-0000-000000000000' : stableJobId_('daily-collection:' + today);
  if (!dailySetupAllowed_() || (props_().getProperty('GH_BRANCH') || 'main') !== 'main' ||
      (date !== today && !(receipt && date === yesterday)) || payload.job_id !== id ||
      !/^[1-9]\d*:[1-9]\d*$/.test(payload.execution || '') || payload.lease !== null ||
      Object.keys(payload).some(k => !['action','date','job_id','execution','lease'].includes(k))) {
    throw bridgeError_('INVALID_RESCUE','당일 자동 수집 복구 조건을 확인해 주세요.');
  }
  dailyOwner_();
  if (receipt) return dailyReceipt_(date);
  if (probe) {
    const timers = ScriptApp.getProjectTriggers();
    const primary = timers.filter(t => t.getHandlerFunction() === 'scheduledDailyCollection_');
    const backup = timers.filter(t => t.getHandlerFunction() === 'dailyCollectionWatchdog_');
    const ready = rescueEnabled_() && primary.length === 1 && backup.length === 1 &&
      primary[0].getUniqueId() === props_().getProperty('DAILY_PRIMARY_5M') &&
      [primary[0],backup[0]].every(t => t.getEventType() === ScriptApp.EventType.CLOCK);
    return {date,reason:ready ? 'ready' : 'attention'};
  }
  return admitDailyCollection_(date,'github',nonce);
}
function doPost(event) {
  let result, decoded;
  const context = {stage: 'authenticate'};
  try {
    decoded = decode_(event && event.postData && event.postData.contents);
    if (['daily_rescue','daily_health','daily_receipt'].includes(decoded.payload.action)) {
      context.stage = decoded.payload.action;
      result = {ok:true, value:signedDailyRequest_(decoded.payload,decoded.nonce)};
    } else {
      context.stage = 'lock';
      result = {ok: true, value: locked_(() => worker_(decoded.payload, decoded.nonce, context))};
    }
  } catch (error) {
    let code = 'AUTH_REJECTED', message = '수집기 인증에 실패했습니다. 연결 설정을 확인해 주세요.', retryable = false;
    if (decoded) {
      code = error.bridgeCode || 'INTERNAL_ERROR';
      message = error.bridgeCode ? error.message : '클라우드 내부 처리 오류입니다. 오류 코드와 참조번호를 확인해 주세요.';
      retryable = error.retryable === true;
      if (!error.bridgeCode) {
        const detail = String(error.message || '');
        if (/too many times in a short time|service unavailable|temporarily|try again|internal error|timed out|timeout/i.test(detail)) {
          code = 'SERVICE_TEMPORARY'; message = 'Google 서비스 응답이 지연되어 자동으로 다시 연결합니다.'; retryable = true;
        } else if (/quota|limit exceeded|too many times|maximum execution time/i.test(detail)) {
          code = 'SERVICE_LIMIT'; message = 'Google 서비스 사용 한도에 도달했습니다. 잠시 후 다시 실행해 주세요.';
        }
      }
    }
    const reference = Utilities.getUuid();
    // Log only controlled metadata, never credentials, envelopes or workbook contents.
    console.error(JSON.stringify({event: 'worker_error', reference: reference, code: code,
      stage: context.stage, retryable: retryable}));
    result = {ok: false, code: code, error: message, retryable: retryable, stage: context.stage, reference: reference};
  }
  return ContentService.createTextOutput(JSON.stringify(result)).setMimeType(ContentService.MimeType.JSON);
}

function progress_(job, progress, published) {
  // A worker heartbeat can precede a failed Drive commit. Report handled changes only once published.
  const report = progress.change_review;
  const fields = ['pending', 'auto_handled', 'needs_action', 'collection_failed', 'new'];
  if (report && fields.every(k => Number.isSafeInteger(report[k]) && report[k] >= 0 && report[k] <= 100000)
      && report.auto_handled + report.needs_action + report.collection_failed === report.pending) {
    if (published) {
      job.change_review = {};
      fields.forEach(k => job.change_review[k] = report[k]);
      delete job.unpublished_review;
    } else if (TERMINAL.includes(progress.state)) {
      job.unpublished_review = {pending: report.pending, collection_failed: report.collection_failed};
    }
  }
  if (published && job.kind === 'catalog' && progress.kind === 'catalog' && progress.date == null) {
    const summary = catalogSummary_(progress);
    if (summary) job.catalog_review = summary;
  }
  const audit = progress.ai_review;
  const counts = ['total', 'processed', 'normal', 'needs_review', 'unprocessed', 'changed_entries', 'verified_after_fix'];
  if (published && audit && job.payload.ai_review === true && audit.source_job_id === job.payload.source_job_id
      && counts.every(k => Number.isSafeInteger(audit[k]) && audit[k] >= 0 && audit[k] <= 100000)
      && audit.processed + audit.unprocessed === audit.total && audit.normal + audit.needs_review === audit.processed
      && audit.changed_entries <= audit.total && audit.verified_after_fix <= Math.min(audit.changed_entries, audit.normal)) {
    job.ai_review = {source_job_id: audit.source_job_id};
    counts.forEach(k => job.ai_review[k] = audit[k]);
  }
  ['completed', 'total', 'normal', 'issues'].forEach(k => {
    if (Number.isInteger(progress[k]) && progress[k] >= 0 && progress[k] <= 100000) job[k] = progress[k];
  });
  if (typeof progress.message === 'string') job.message = progress.message.slice(0, 600);
  if (Array.isArray(progress.logs)) job.logs = progress.logs.slice(-150).map(l => ({time: String(l.time).slice(0, 30), text: String(l.text).slice(0, 600)}));
  job.heartbeat = iso_();
}

function worker_(payload, nonce, context) {
  context = context || {};
  context.stage = 'load_job';
  const job = recoverJob_(findJob_(payload.job_id));
  if (!job) throw bridgeError_('JOB_NOT_FOUND', '작업 기록을 찾지 못했습니다. 화면을 새로고침해 주세요.');
  if (job.nonces.includes(nonce)) throw bridgeError_('REPLAY_REJECTED', '이미 처리된 인증 요청입니다.');
  job.nonces = job.nonces.concat([nonce]).slice(-512);
  context.stage = 'save_nonce';
  saveJob_(job);
  if (payload.action === 'startup_fail') {
    if (!/^[0-9]+:[0-9]+$/.test(payload.execution || '') || (job.execution && job.execution !== payload.execution))
      throw bridgeError_('INVALID_EXECUTION', '수집기 실행번호가 일치하지 않습니다.');
    if (TERMINAL.includes(job.state)) return {recorded: true};
    if (job.worker_started || props_().getProperty('ACTIVE_JOB_ID') !== job.id)
      throw bridgeError_('JOB_NOT_ACTIVE', '초기 연결 실패를 기록할 수 없는 작업입니다.');
    const allowed = ['INVALID_JSON', 'RESPONSE_URL_EXPIRED', 'TIMEOUT', 'NETWORK_ERROR', 'CONNECTION_RESET',
      'SERVICE_TEMPORARY', 'BUSY', 'AUTH_REJECTED', 'HTTP_401', 'HTTP_403', 'TLS_ERROR'];
    const code = allowed.includes(payload.code) ? payload.code : 'CONNECTION_ERROR';
    job.execution = payload.execution;
    job.startup_failure_code = code;
    failJob_(job, '수집 시작 전 Google 연결 복구에 실패했습니다. 객실 수집은 시작하지 않았으며 이전 자료를 유지합니다. [' + code + '; claim]');
    if (['collect','catalog'].includes(job.kind) && !job.retry_count && STARTUP_RETRY_CODES.includes(code))
      props_().setProperty('STARTUP_RETRY_JOB_ID', job.id);
    return {recorded: true};
  }
  if (payload.action === 'claim') {
    if (TERMINAL.includes(job.state)) return {terminal: true, state: job.state,
      saved: ['completed', 'issues'].includes(job.state) && current_().job_id === job.id,
      ...(job.scheduled_date ? {daily_complete: completeDailyResult_(job)} : {})};
    if (props_().getProperty('ACTIVE_JOB_ID') !== job.id) throw bridgeError_('JOB_NOT_ACTIVE', '현재 실행 중인 작업이 아닙니다.');
    if (!/^[0-9]+:[0-9]+$/.test(payload.execution || '')) throw bridgeError_('INVALID_EXECUTION', '수집기 실행번호가 올바르지 않습니다.');
    if (job.execution && job.execution !== payload.execution) throw bridgeError_('ALREADY_CLAIMED', '다른 수집기가 이미 처리 중인 작업입니다.');
    if (!job.lease) {
      Object.assign(job, {state: 'running', execution: payload.execution,
        lease: Utilities.getUuid() + Utilities.getUuid(), heartbeat: iso_(), message: '클라우드 수집기 연결됨'});
      context.stage = 'save_claim';
    }
    job.startup_recovery = payload.startup_recovery === true;
    job.heartbeat = iso_();
    saveJob_(job);
    context.stage = 'read_bundle';
    const manifest = json_(job.base_manifest);
    const bundle = DriveApp.getFileById(manifest.bundle_id).getBlob().getBytes();
    // Already-open review dialogs can still submit the old combined action.
    const saveReview = job.kind === 'approve-review' || (job.kind === 'apply' && job.payload.review_edit === true);
    const workerPayload = saveReview ? Object.assign({}, job.payload, {collect_after: false}) : job.payload;
    return {lease: job.lease, job: {kind: job.kind, payload: workerPayload,
      ...(job.scheduled_date ? {scheduled_date: job.scheduled_date} : {})}, bundle: Utilities.base64Encode(bundle), sha256: manifest.sha256,
      catalog_history_as_of: job.kind === 'catalog' && job.payload.all === true ? job.started_at.slice(0, 10) : null};
  }
  if (!same_(job.lease, payload.lease) || job.execution !== payload.execution) throw bridgeError_('INVALID_LEASE', '이 작업을 처리할 실행 권한이 일치하지 않습니다.');
  if (payload.action === 'commit' && current_().job_id === job.id) return {saved: true,
    ...(job.scheduled_date ? {daily_complete: completeDailyResult_(job)} : {})};
  if (TERMINAL.includes(job.state) || props_().getProperty('ACTIVE_JOB_ID') !== job.id) throw bridgeError_('JOB_NOT_ACTIVE', '종료되거나 중단된 작업입니다. 화면에서 새 작업을 시작해 주세요.');
  if (payload.action === 'catalog_history') {
    if (job.kind !== 'catalog' || job.payload.all !== true || !job.worker_started || ![1, 2, 3].includes(payload.week))
      throw bridgeError_('INVALID_ACTION', 'AI 정보수집에서만 이전 객실 목록을 대조할 수 있습니다.');
    if (job.stopRequested) return {stopRequested: true};
    context.stage = 'catalog_history';
    return weeklyCatalogBundle_(job, payload.week);
  }
  if (payload.action === 'progress') {
    context.stage = 'save_progress';
    job.worker_started = true;
    progress_(job, payload.progress || {});
    saveJob_(job);
    return {stopRequested: job.stopRequested};
  }
  if (payload.action === 'fail') {
    context.stage = 'save_failure';
    if (!job.worker_started) job.startup_failure_code = 'EXECUTION_ERROR';
    failJob_(job, String(payload.message || '수집 실패'));
    return {recorded: true};
  }
  if (payload.action !== 'commit') throw bridgeError_('INVALID_ACTION', '지원하지 않는 수집기 요청입니다.');
  if (setting_('CURRENT_MANIFEST_ID') !== job.base_manifest) throw bridgeError_('STALE_COMMIT', '새 자료가 이미 저장되어 이전 실행의 덮어쓰기를 차단했습니다.');
  if (!['completed', 'issues', 'stopped'].includes((payload.progress || {}).state)) throw bridgeError_('INVALID_OUTCOME', '저장할 작업 결과가 올바르지 않습니다.');
  context.stage = 'validate_bundle';
  const bytes = Utilities.base64Decode(payload.bundle);
  if (!same_(sha_(bytes), payload.sha256)) throw bridgeError_('CHECKSUM_MISMATCH', '전송된 결과의 무결성 검증에 실패했습니다.');
  context.stage = 'store_bundle';
  const manifest = storeBundle_(bytes, job.id, payload.progress, payload.response || {});
  // This pointer is the only publication step. Earlier snapshots remain unchanged.
  props_().setProperty('CURRENT_MANIFEST_ID', manifest.id);
  context.stage = 'publish_completion';
  progress_(job, payload.progress, true);
  Object.assign(job, {state: payload.progress.state, response: payload.response || {}, finished_at: iso_(), published_manifest:manifest.id});
  saveJob_(job);
  props_().deleteProperty('ACTIVE_JOB_ID');
  if (job.payload.ai_monitor === true || job.payload.ai_review === true || job.catalog_source_job_id) {
    // Publication is complete. The minute timer can recover this notification independently.
    try {
      const monitor = readAiMonitor_(), published = {job_id:job.id, outcome:payload.progress};
      if (monitor && monitor.state === 'collecting' && monitor.source_job_id === job.id)
        waitForAiReceipt_(monitor,job,manifest.id,published);
      else if (monitor && monitor.state === 'working' && monitor.review_job_id === job.id)
        aiOutcome_(monitor,job,published);
      else if (job.catalog_source_job_id && monitor && job.catalog_source_job_id === monitor.source_job_id)
        finishBookingObservation_(monitor,job,manifest.id,published);
    } catch (error) { console.error(JSON.stringify({event:'ai_review_publish_notification_deferred'})); }
  }
  return {saved: true, ...(job.scheduled_date ? {daily_complete: completeDailyResult_(job)} : {})};
}

function weeklyCatalogBundle_(job, week) {
  // Prefer a weekend inventory, falling back to a nearby full collection in the same window.
  const anchor = new Date(job.started_at.slice(0, 10) + 'T00:00:00Z'), dayMs = 86400000;
  const target = anchor.getTime() - ((anchor.getUTCDay() + 1) % 7 + 7 * week) * dayMs;
  const boundary = offset => new Date(target + offset * dayMs - 9 * 3600000).toISOString();
  const folder = DriveApp.getFolderById(setting_('SNAPSHOTS_FOLDER_ID'));
  const folders = folder.searchFolders("trashed = false and createdDate >= '" + boundary(-3)
    + "' and createdDate < '" + boundary(4) + "'");
  const candidates = [];
  for (let i = 0; i < 100 && folders.hasNext(); i++) {
    const found = folders.next(), name = found.getName();
    const match = /^(\d{4})(\d{2})(\d{2})_\d{6}_([0-9a-f-]{36})$/.exec(name);
    if (!match || !UUID.test(match[4])) continue;
    const day = match[1] + '-' + match[2] + '-' + match[3];
    const distance = Math.abs(Date.parse(day + 'T00:00:00Z') - target);
    if (distance <= 3 * dayMs) candidates.push({folder: found, distance, name, day, id: match[4]});
  }
  candidates.sort((a, b) => a.distance - b.distance || b.name.localeCompare(a.name));
  for (const candidate of candidates.slice(0, 12)) {
    let old;
    try { old = findJob_(candidate.id); }
    catch (error) {
      if (['JOB_RECORD_EMPTY', 'JOB_RECORD_INVALID'].includes(error.bridgeCode)) continue;
      throw error;
    }
    if (!old || old.kind !== 'collect' || old.payload.all !== true || old.payload.date !== candidate.day
        || !['completed', 'issues'].includes(old.state)) continue;
    const manifests = candidate.folder.getFilesByName('manifest.json');
    if (!manifests.hasNext()) continue;
    const file = manifests.next();
    if (manifests.hasNext() || file.getSize() > 300000) continue;
    const contents = file.getBlob().getDataAsString('UTF-8');
    let manifest;
    try { manifest = JSON.parse(contents); } catch (_) { continue; }
    if (!manifest) continue;
    const outcome = manifest.outcome || {};
    if (manifest.schema !== 1 || manifest.job_id !== candidate.id || !/^[a-f0-9]{64}$/.test(manifest.sha256 || '')
        || outcome.kind !== 'collect' || outcome.date !== old.payload.date || outcome.state !== old.state
        || !Number.isSafeInteger(outcome.total) || outcome.total < 1 || outcome.completed !== outcome.total) continue;
    const bundles = candidate.folder.getFilesByName('snapshot.zip');
    if (!bundles.hasNext()) continue;
    const bundle = bundles.next();
    if (bundles.hasNext() || bundle.getId() !== manifest.bundle_id || bundle.getSize() > MAX_ZIP) continue;
    const bytes = bundle.getBlob().getBytes();
    if (!same_(sha_(bytes), manifest.sha256)) continue;
    return {bundle: Utilities.base64Encode(bytes), sha256: manifest.sha256};
  }
  return {missing: true};
}

function storeBundle_(bytes, jobId, outcome, response) {
  if (bytes.length > MAX_ZIP) throw new Error('Bundle too large');
  const blob = Utilities.newBlob(bytes, 'application/zip', 'snapshot.zip');
  const parts = Utilities.unzip(blob);
  const names = parts.map(p => p.getName());
  if (names.length !== ROLES.length || new Set(names).size !== names.length || names.some(n => !ROLES.includes(n))) throw new Error('Invalid bundle files');
  if (parts.reduce((n, p) => n + p.getBytes().length, 0) > MAX_EXPANDED) throw new Error('Bundle too large');
  const statePart = parts.find(p => p.getName() === 'state.json');
  const state = JSON.parse(statePart.getDataAsString('UTF-8'));
  if (!Array.isArray(state.entries) || !same_(state.revision, sha_(parts.find(p => p.getName() === 'db.xlsx').getBytes()))) throw new Error('DB revision mismatch');
  ['history.json', 'catalog.json', 'workspace.json'].forEach(n => JSON.parse(parts.find(p => p.getName() === n).getDataAsString('UTF-8')));
  const folder = DriveApp.getFolderById(setting_('SNAPSHOTS_FOLDER_ID')).createFolder(Utilities.formatDate(new Date(), 'Asia/Seoul', 'yyyyMMdd_HHmmss') + '_' + jobId);
  const files = {};
  parts.forEach(p => {
    const role = p.getName();
    if (role === 'db.xlsx') p.setName('객실_DB.xlsx');
    if (role === 'result.xlsx') p.setName('예약현황_Result.xlsx');
    p.setContentType(role.endsWith('.xlsx') ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'application/json');
    files[role] = folder.createFile(p).getId();
  });
  const manifest = {schema: 1, job_id: jobId, created_at: iso_(), bundle_id: folder.createFile(blob).getId(),
    sha256: sha_(bytes), files: files, outcome: outcome, response: response};
  const id = saveJson_(folder, 'manifest.json', manifest);
  return {id: id};
}

// An owner-approved receipt selects categories. Only the collector decides what its source proves.
// Keep the corrupt property for diagnosis. AI writes still require the strict reader.
function optionalAiMonitor_() {
  try { return readAiMonitor_(); }
  catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    console.error(JSON.stringify({event:'ai_monitor_invalid'}));
    return null;
  }
}
function readAiMonitor_() {
  const text = props_().getProperty('AI_REVIEW_MONITOR');
  return text ? JSON.parse(text) : null;
}
function saveAiMonitor_(previous, state, message, detail) {
  const next = Object.assign({}, previous, detail || {}, {state, message, updated_at: iso_()});
  props_().setProperty('AI_REVIEW_MONITOR', JSON.stringify(next));
  return next;
}
function pendingAiMonitor_(monitor) {
  return !!monitor && ['collecting', 'waiting', 'working'].includes(monitor.state);
}
function pendingBookingObservation_(monitor) {
  const booking = monitor && monitor.booking_observation;
  return !!booking && ['awaiting_catalog','waiting','running'].includes(booking.state);
}
function pendingAiWork_(monitor) {
  return pendingAiMonitor_(monitor) || pendingBookingObservation_(monitor);
}
function saveBookingObservation_(monitor, state, message, fields) {
  return saveAiMonitor_(monitor,monitor.state,monitor.message,{
    booking_observation:{...monitor.booking_observation,...fields,state,message}
  });
}
function startAiMonitor_(job) {
  const previous = readAiMonitor_();
  const earlier = pendingAiMonitor_(previous) && previous.source_job_id !== job.id && previous.source_job_id !== job.retry_of
    ? {source_job_id:previous.source_job_id, date:previous.date, state:'stale', message:'새 정기 전체 수집이 이전 원본의 점검을 대체했습니다.'} : null;
  return saveAiMonitor_({}, 'collecting', job.kind === 'catalog' ? '상품 소개에서 사이트명·개수·사이트별 최고가를 수집합니다.' : '전체 수집 결과를 기다리고 있습니다.', {
    schema_type:job.kind,
    ...(job.payload.collect_today_after_catalog === true ? {booking_observation:{state:'awaiting_catalog',
      date:job.started_at.slice(0,10),message:'상품 원장 저장 후 오늘의 사이트별 예약을 조회합니다.'}} : {}),
    superseded_review:earlier, source_job_id: job.id, review_job_id: null, base_manifest: null, date: job.payload.date || null,
    scheduled_date:job.scheduled_date || null,
    target_count: 0, expires_at: Date.now() + 26 * 3600000
  });
}
function installAiMonitorTimer_() {
  const triggers = ScriptApp.getProjectTriggers();
  if (!triggers.some(t => ['scheduledDailyCollection_', 'monitorAiReviewTimer_'].includes(t.getHandlerFunction()))) {
    // A manual review may run before a daily schedule has been installed.
    ScriptApp.newTrigger('monitorAiReviewTimer_').timeBased().everyMinutes(1).create();
  }
}
function monitorAiReviewTimer_() {
  const monitor = readAiMonitor_();
  const email = Session.getEffectiveUser().getEmail().toLowerCase();
  if (!email || email !== setting_('OWNER_EMAIL').toLowerCase()) return;
  if (pendingAiWork_(monitor)) {
    const tracked = props_().getProperty('ACTIVE_JOB_ID') || props_().getProperty('STARTUP_RETRY_JOB_ID');
    if (tracked && (pendingBookingObservation_(monitor) || [monitor.source_job_id,monitor.review_job_id].includes(tracked)) &&
        Date.now() >= Number(props_().getProperty('JOB_MONITOR_AFTER') || 0)) monitorActiveJob_();
    runAiMonitorTick_();
  } else {
    locked_(() => {
      if (!pendingAiWork_(readAiMonitor_())) {
        ScriptApp.getProjectTriggers().filter(t => t.getHandlerFunction() === 'monitorAiReviewTimer_')
          .forEach(t => ScriptApp.deleteTrigger(t));
      }
    });
  }
}
function catalogSummary_(out) {
  const report = out.catalog_review;
  const fields = ['total','processed','normal','needs_review','unprocessed','changed_entries','verified_after_fix','prices_saved'];
  if (!report || !fields.every(k => Number.isSafeInteger(report[k]) && report[k] >= 0)
      || report.total !== out.total || report.processed !== out.completed || report.normal !== out.normal
      || report.needs_review !== out.issues || report.processed + report.unprocessed !== report.total
      || report.normal + report.needs_review !== report.processed || report.changed_entries > report.processed
      || report.processed === 0 && report.prices_saved !== 0
      || report.verified_after_fix > Math.min(report.normal,report.changed_entries)) return null;
  const summary = Object.fromEntries(fields.map(k => [k, report[k]]));
  if (report.unprocessed && ['time_budget','access_limited','stopped','interrupted'].includes(report.defer_reason))
    summary.defer_reason = report.defer_reason;
  return summary;
}
function incompleteCatalogMessage_(summary, stopped) {
  const reasons = {time_budget:'수집 시간 한도 도달', access_limited:'예약 원본 접근 제한',
    stopped:'사용자가 수집을 중지함', interrupted:'수집 실행 중단'};
  const reason = stopped ? reasons.stopped : reasons[summary.defer_reason] || '미처리 사유 미확인';
  return 'Drive에 수집 기록 저장 · 처리 ' + summary.processed + '/' + summary.total + '개 분류 · 정상 '
    + summary.normal + '개 · AI 원본 재점검 대상 ' + summary.needs_review + '개 · 미처리 ' + summary.unprocessed
    + '개 · 기준 단가 ' + summary.prices_saved + '건 저장 · ' + reason;
}
function waitForAiReceipt_(monitor, job, manifestId, manifest) {
  const out = manifest.outcome || {}, catalog = job && job.kind === 'catalog' ? catalogSummary_(out) : null;
  if (!job || job.id !== monitor.source_job_id || job.payload.ai_monitor !== true || job.payload.all !== true
      || manifest.job_id !== job.id || !manifestId || out.kind !== job.kind || job.state !== out.state
      || !Number.isSafeInteger(out.total) || out.total <= 0
      || (job.kind === 'catalog' ? !['completed','issues','stopped'].includes(out.state)
        || !catalog || job.payload.date != null || out.date != null
        : job.kind !== 'collect' || !['completed','issues'].includes(out.state) || !job.payload.date
        || job.payload.date !== out.date || out.completed !== out.total))
    return saveAiMonitor_(monitor, 'failed', '원본 작업과 저장 스냅샷의 처리 결과를 대조할 수 없습니다.');
  const canObserve = out.state !== 'stopped' && !['access_limited','stopped','interrupted'].includes(catalog && catalog.defer_reason);
  const booking = monitor.booking_observation ? {booking_observation:{...monitor.booking_observation,
    state:canObserve ? 'waiting' : 'stopped', message:canObserve ? '원장 저장 완료 · 오늘 예약 조회 대기'
      : '원장 조회가 제한되거나 중지되어 당일 예약 조회를 시작하지 않았습니다.'}} : {};
  if (catalog && (catalog.unprocessed || out.state === 'stopped'))
    return saveAiMonitor_(monitor, 'issues', incompleteCatalogMessage_(catalog, out.state === 'stopped'),
      {base_manifest:manifestId, source_total:out.total, source_issues:out.issues, source_catalog:catalog,...booking});
  const message = catalog ? '사이트 목록 확인 · 기준 단가 ' + catalog.prices_saved + '건 저장 · Codex 점검 대기'
    : '수집 결과가 저장됐습니다. Codex의 원본 점검 결과를 기다립니다.';
  return saveAiMonitor_(monitor, 'waiting', message, {
    base_manifest: manifestId, source_total: manifest.outcome.total, source_issues: manifest.outcome.issues,
    ...booking,
    source_catalog: catalog, expires_at: Date.now() + 24 * 3600000
  });
}
function aiReceipt_(monitor) {
  const files = jobsFolder_().getFilesByName('codex-review-' + monitor.source_job_id + '.json');
  if (!files.hasNext()) return null;
  const file = files.next();
  if (files.hasNext() || file.getSize() > 100000) throw bridgeError_('INVALID_AI_RECEIPT', '점검 파일이 중복되었거나 허용 크기를 초과했습니다.');
  const owner = setting_('OWNER_EMAIL').toLowerCase(), fileOwner = file.getOwner();
  if (!fileOwner || fileOwner.getEmail().toLowerCase() !== owner ||
      file.getEditors().some(user => user.getEmail().toLowerCase() !== owner) ||
      file.getSharingPermission() === DriveApp.Permission.EDIT && file.getSharingAccess() !== DriveApp.Access.PRIVATE)
    throw bridgeError_('INVALID_AI_RECEIPT', '점검 파일 작성자 또는 편집 권한이 소유자 전용 조건과 다릅니다.');
  let receipt;
  try { receipt = JSON.parse(file.getBlob().getDataAsString('UTF-8')); }
  catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    throw bridgeError_('INVALID_AI_RECEIPT', '점검 파일 JSON을 해석할 수 없습니다.');
  }
  const fields = ['version', 'source_job_id', 'base_manifest', 'kind', 'keys', 'checked'];
  if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt) || Object.keys(receipt).some(k => !fields.includes(k))
      || receipt.version !== 2 || receipt.checked !== true || receipt.source_job_id !== monitor.source_job_id
      || receipt.base_manifest !== monitor.base_manifest || receipt.kind !== 'catalog'
      || !Array.isArray(receipt.keys) || receipt.keys.length > 1000 || !receipt.keys.every(k => typeof k === 'string' && /^[a-f0-9]{20}$/.test(k))
      || new Set(receipt.keys).size !== receipt.keys.length)
    throw bridgeError_('INVALID_AI_RECEIPT', '상품 원장 수집 기록·점검 대상 또는 파일 형식이 일치하지 않습니다.');
  return {keys: receipt.keys, id: file.getId()};
}
function aiReviewId_(sourceId) {
  return stableJobId_('codex-source-review-v1:' + sourceId);
}
function stableJobId_(seed) {
  const h = sha_(Utilities.newBlob(seed).getBytes()).slice(0,32);
  return [h.slice(0,8),h.slice(8,12),h.slice(12,16),h.slice(16,20),h.slice(20)].join('-');
}
function aiOutcome_(monitor, job, manifest) {
  const out = manifest.outcome || {}, report = out.ai_review;
  const catalog = monitor.schema_type === 'catalog';
  const catalogSummary = catalog ? catalogSummary_(out) : null;
  if (manifest.job_id !== job.id || out.kind !== (catalog ? 'catalog' : 'collect') || job.kind !== out.kind
      || (catalog ? out.date != null || !catalogSummary : out.date !== monitor.date)
      || !(['completed','issues'].includes(out.state) || catalog && out.state === 'stopped')
      || out.state !== job.state || !report || report.source_job_id !== monitor.source_job_id ||
      !['total','processed','normal','needs_review','unprocessed','changed_entries','verified_after_fix'].every(k => Number.isSafeInteger(report[k]) && report[k] >= 0)
      || report.total !== monitor.target_count || out.total !== report.total || out.completed !== report.processed
      || report.processed + report.unprocessed !== report.total || report.normal + report.needs_review !== report.processed
      || report.normal !== out.normal || report.needs_review !== out.issues || report.changed_entries > report.processed
      || report.verified_after_fix > Math.min(report.normal,report.changed_entries)
      || catalog && (catalogSummary.changed_entries !== report.changed_entries || catalogSummary.verified_after_fix !== report.verified_after_fix))
    return saveAiMonitor_(monitor, 'issues', '재수집된 원본과 작업별 수정 결과를 확인할 수 없습니다.');
  const summary = {};
  for (const key of ['total','processed','normal','needs_review','unprocessed','changed_entries','verified_after_fix']) summary[key] = report[key];
  if (catalog) {
    summary.prices_saved = catalogSummary.prices_saved;
    if (catalogSummary.defer_reason) summary.defer_reason = catalogSummary.defer_reason;
    if (catalogSummary.unprocessed || out.state === 'stopped')
      return saveAiMonitor_(monitor,'issues','Codex 점검 후 ' + incompleteCatalogMessage_(catalogSummary, out.state === 'stopped')
        + ' · 원장 수정 ' + report.changed_entries + '개', {result:summary, result_manifest:setting_('CURRENT_MANIFEST_ID')});
  }
  return saveAiMonitor_(monitor, report.needs_review || report.unprocessed || out.state === 'issues' ? 'issues' : 'completed',
    'Codex 점검 후 재수집 · 처리 ' + report.processed + '/' + report.total + ' · 정상 ' + report.normal
    + ' · 원장 수정 ' + report.changed_entries
    + (catalog ? ' · 기준 단가 저장 ' + summary.prices_saved + '건 · AI 원본 재점검 대상 ' : ' · 확인 필요 ')
    + report.needs_review, {result:summary, result_manifest:setting_('CURRENT_MANIFEST_ID')});
}
// Booking observations have their own dated manifest. The Codex receipt always refers to the undated catalog.
function finishBookingObservation_(monitor, job, id, manifest) {
  const booking = monitor.booking_observation, out = manifest.outcome || {};
  if (!booking || booking.state !== 'running' || booking.job_id !== job.id) return;
  if (job.catalog_source_job_id !== monitor.source_job_id || job.base_manifest !== monitor.base_manifest ||
      job.kind !== 'collect' || job.payload.all !== true || job.payload.date !== booking.date ||
      manifest.job_id !== job.id || out.kind !== 'collect' || out.date !== booking.date || job.state !== out.state ||
      !['completed','issues','stopped'].includes(out.state) || ![out.total,out.completed,out.normal,out.issues].every(n =>
        Number.isSafeInteger(n) && n >= 0) || !out.total || out.completed > out.total || out.normal + out.issues !== out.completed)
    return saveBookingObservation_(monitor,'failed','당일 예약 작업과 저장된 집계 결과를 대조할 수 없습니다.');
  const state = out.state === 'completed' && (out.completed < out.total || out.issues) ? 'issues' : out.state;
  return saveBookingObservation_(monitor,state,booking.date + ' 예약 조회 저장 · 처리 ' + out.completed + '/' + out.total +
    ' · 정상 ' + out.normal + ' · 확인 필요 ' + out.issues,
    {manifest:id,completed:out.completed,total:out.total,normal:out.normal,issues:out.issues,unprocessed:out.total-out.completed});
}
function advanceBookingObservation_(monitor) {
  const booking = monitor.booking_observation, props = props_();
  if (booking.state === 'awaiting_catalog') {
    if (monitor.state !== 'collecting') saveBookingObservation_(monitor,'failed','상품 원장의 저장 결과를 확인할 수 없습니다.');
    return;
  }
  if (booking.state === 'running') {
    if (props.getProperty('STARTUP_RETRY_JOB_ID') === booking.job_id) return;
    const job = recoverJob_(findJob_(booking.job_id));
    if (job && !TERMINAL.includes(job.state)) return;
    if (job && job.retry_job_id) {
      const retry = findJob_(job.retry_job_id);
      if (retry && retry.retry_of === job.id && retry.catalog_source_job_id === monitor.source_job_id)
        return saveBookingObservation_(monitor,'running','오늘 예약 조회 시작 재시도 중',{job_id:retry.id});
    }
    if (!job || ['failed','interrupted'].includes(job.state))
      return saveBookingObservation_(monitor,'failed',job ? job.message : '당일 예약 조회 작업기록을 찾지 못했습니다.');
    if (job.state === 'stopped' && !job.published_manifest && current_().job_id !== job.id)
      return saveBookingObservation_(monitor,'stopped','오늘 예약 조회를 중지했습니다. 마지막 저장 결과를 유지합니다.');
    const id = job.published_manifest || setting_('CURRENT_MANIFEST_ID');
    return finishBookingObservation_(monitor,job,id,manifest_(id));
  }
  if (iso_().slice(0,10) !== booking.date)
    return saveBookingObservation_(monitor,'stale','요청한 한국 날짜가 지나 당일 예약 조회를 시작하지 않았습니다.');
  if (props.getProperty('STARTUP_RETRY_JOB_ID')) return;
  const active = active_();
  if (active && !TERMINAL.includes(active.state)) {
    if (active.catalog_source_job_id === monitor.source_job_id)
      return saveBookingObservation_(monitor,'running','접수된 오늘 예약 조회를 확인 중',{job_id:active.id});
    return;
  }
  if (setting_('CURRENT_MANIFEST_ID') !== monitor.base_manifest)
    return saveBookingObservation_(monitor,'stale','상품 원장이 변경되어 이전 원장의 예약 조회를 종료했습니다.');
  // Let the independent 22:00 job own its usual ID and change-review behavior when that slot is due.
  if (iso_().slice(11,13) >= '22' && props.getProperty('DAILY_COLLECTION_DATE') !== booking.date &&
      ScriptApp.getProjectTriggers().some(t => t.getHandlerFunction() === 'scheduledDailyCollection_')) return;
  const state = json_(current_().files['state.json']);
  const id = stableJobId_('catalog-today-bookings:' + monitor.source_job_id);
  const existing = findJob_(id);
  if (existing) {
    if (existing.catalog_source_job_id !== monitor.source_job_id || existing.base_manifest !== monitor.base_manifest)
      return saveBookingObservation_(monitor,'failed','기존 예약 조회 작업과 요청한 원장이 일치하지 않습니다.');
    return saveBookingObservation_(monitor,'running','접수된 오늘 예약 조회를 확인 중',{job_id:id});
  }
  dispatch_('collect',{kind:'collect',all:true,today_only:true,revision:state.revision},id,
    {catalog_booking_source_id:monitor.source_job_id});
}
function runAiMonitorTick_() {
  // A transient review-inbox/Drive fault cannot stop the regular collection or its startup recovery.
  try { return locked_(() => {
    const monitor = readAiMonitor_();
    if (pendingBookingObservation_(monitor)) {
      try { advanceBookingObservation_(monitor); }
      catch (error) {
        if (!error.jobRecordUnavailable || error.retryable) throw error;
        saveBookingObservation_(monitor,'failed',error.message);
      }
    }
    return aiMonitorTick_();
  }); }
  catch (error) { console.error(JSON.stringify({event:'ai_review_monitor_deferred', code:error.bridgeCode || 'SERVICE_TEMPORARY'})); }
}
// A daily booking observation can be published while Codex reviews a catalog.
// Reuse the review only while the registered units, prices, rules and source receipts still match.
function sameCatalogLedger_(now, original) {
  if (!original.revision || now.revision !== original.revision || !Array.isArray(now.entries)
      || !Array.isArray(original.entries) || now.entries.length !== original.entries.length) return false;
  const fields = ['company_id','sheet_title','rooms','archived','held','room_authority','rules_revision',
    'unit_prices','price_amount','price_policy','catalog_prices'];
  // The editor's action flag can change when dated room evidence is refreshed.
  // Authenticate the original catalog result across old and new state projections.
  const sourceReview = receipt => {
    if (!receipt) return receipt;
    const {source_needs_review, user_action_required, ...source} = receipt;
    if (typeof source_needs_review === 'boolean') source.needs_review = source_needs_review;
    return source;
  };
  const previous = new Map(original.entries.map(e => [e.key,e]));
  return now.entries.every(e => {
    const old = previous.get(e.key);
    return old && fields.every(k => JSON.stringify(e[k]) === JSON.stringify(old[k])) &&
      JSON.stringify(sourceReview(e.catalog_review)) === JSON.stringify(sourceReview(old.catalog_review));
  });
}
function aiMonitorTick_() {
  const monitor = readAiMonitor_();
  if (!pendingAiMonitor_(monitor)) return;
  if (monitor.state === 'waiting' && pendingBookingObservation_(monitor)) return;
  if (monitor.state === 'waiting' && monitor.schema_type !== 'catalog')
    return saveAiMonitor_(monitor,'stale','이전 버전의 날짜 지정 검토가 종료됐습니다. AI 자동 수집으로 사이트·단가를 점검하세요.');
  if (monitor.expires_at <= Date.now())
    return saveAiMonitor_(monitor, 'failed', '점검 결과 확인 기한이 지났습니다. 수집 기록에서 마지막 작업을 확인하세요.');
  const props = props_(), manifestId = setting_('CURRENT_MANIFEST_ID');
  if (monitor.state === 'collecting' || monitor.state === 'working') {
    const id = monitor.state === 'collecting' ? monitor.source_job_id : monitor.review_job_id;
    if (props.getProperty('STARTUP_RETRY_JOB_ID') === id) return;
    if (props.getProperty('ACTIVE_JOB_ID') === id) {
      if (Date.now() - Date.parse(monitor.updated_at) < 60000 || Date.now() < Number(props.getProperty('AI_REVIEW_ACTIVE_CHECK_AFTER') || 0)) return;
      const active = active_();
      if (active && !TERMINAL.includes(active.state)) {
        props.setProperty('AI_REVIEW_ACTIVE_CHECK_AFTER',String(Date.now() + 300000));
        return;
      }
    }
    const job = findJob_(id);
    const stoppedCatalog = job && job.kind === 'catalog' && job.state === 'stopped';
    if (!job || !(['completed','issues'].includes(job.state) || stoppedCatalog)) {
      const reason = job && job.message || '작업기록을 확인할 수 없습니다.';
      return saveAiMonitor_(monitor, 'failed', String(reason).slice(0,400));
    }
    const publishedId = (monitor.state === 'collecting' && job.published_manifest) || manifestId;
    const manifest = manifest_(publishedId);
    if (manifest.job_id !== id) {
      if (stoppedCatalog) return saveAiMonitor_(monitor,'failed','수집이 중지됐습니다. 현재 Drive 스냅샷에서 이 작업의 저장 결과를 확인할 수 없습니다.');
      return saveAiMonitor_(monitor, 'stale', '더 최근 원장이 저장되어 이전 원본의 점검을 종료했습니다.');
    }
    return monitor.state === 'collecting' ? waitForAiReceipt_(monitor,job,publishedId,manifest) : aiOutcome_(monitor,job,manifest);
  }
  if (monitor.base_manifest !== manifestId) {
    const manifest = manifest_(manifestId);
    if (manifest.job_id === aiReviewId_(monitor.source_job_id)) {
      const published = findJob_(manifest.job_id);
      if (published && published.ai_receipt && (published.ai_receipt_manifest || published.base_manifest) === monitor.base_manifest &&
          published.payload.ai_review === true && published.payload.source_job_id === monitor.source_job_id) {
        return aiOutcome_({...monitor,review_job_id:published.id,target_count:published.payload.keys.length,
          receipt_file:published.ai_receipt},published,manifest);
      }
    }
    if (monitor.schema_type !== 'catalog' || (manifest.outcome || {}).kind !== 'collect')
      return saveAiMonitor_(monitor, 'stale', '새 원장이 저장되어 이전 점검 대상의 재수집을 종료했습니다.');
  }
  if (props.getProperty('STARTUP_RETRY_JOB_ID')) return;
  if (props.getProperty('ACTIVE_JOB_ID')) {
    const active = active_();
    if (active && !TERMINAL.includes(active.state)) return;
  }
  let receipt;
  try { receipt = aiReceipt_(monitor); }
  catch (error) {
    if (error.bridgeCode === 'INVALID_AI_RECEIPT') return saveAiMonitor_(monitor, 'failed', error.message);
    throw error;
  }
  if (!receipt) return;
  const manifest = manifest_(manifestId), source = manifest_(monitor.base_manifest);
  if (source.job_id !== monitor.source_job_id) return saveAiMonitor_(monitor,'stale','원본 작업이 변경되었습니다.');
  const state = json_(manifest.files['state.json']);
  if (manifestId !== monitor.base_manifest && !sameCatalogLedger_(state, json_(source.files['state.json'])))
    return saveAiMonitor_(monitor,'stale','사이트 목록이나 단가 원장이 변경되어 이전 검토를 종료했습니다.');
  if (!receipt.keys.length) return saveAiMonitor_(monitor, 'completed', 'Codex 검토 완료 · 추가 수정 대상 0개' +
    (monitor.source_catalog ? ' · 기준 단가 ' + monitor.source_catalog.prices_saved + '건 저장' : '') +
    (monitor.source_issues == null ? '' : (monitor.source_catalog ? ' · 원본 수집 당시 AI 재점검 대상 ' : ' · 원본 수집 당시 확인 필요 ') + monitor.source_issues + '개 분류'),
    {target_count:0, receipt_file:receipt.id});
  const activeKeys = new Set(state.entries.filter(e => !e.archived && !e.held).map(e => e.key));
  if (receipt.keys.some(key => !activeKeys.has(key)))
    return saveAiMonitor_(monitor, 'failed', '점검 대상에 삭제·보류되었거나 현재 원장에 없는 분류가 있습니다.');
  const id = aiReviewId_(monitor.source_job_id);
  const payload = {kind:'catalog', revision:state.revision, all:false, keys:receipt.keys,
    ai_review:true, source_job_id:monitor.source_job_id};
  const origin = {ai_receipt:receipt.id, ai_source_manifest:manifestId, ai_receipt_manifest:monitor.base_manifest};
  // Recover a saved job even if the monitor property update was interrupted.
  const existing = findJob_(id);
  if (existing) {
    if (existing.ai_receipt !== receipt.id || existing.base_manifest !== manifestId || JSON.stringify(existing.payload) !== JSON.stringify(payload))
      return saveAiMonitor_(monitor,'failed','기존 재점검 요청과 현재 요청이 일치하지 않습니다.');
    const detail = {review_job_id:id,target_count:receipt.keys.length,receipt_file:receipt.id};
    if (TERMINAL.includes(existing.state)) return saveAiMonitor_(monitor,'failed','재점검 작업이 종료되었습니다. 저장된 작업기록을 확인하세요.',detail);
    return saveAiMonitor_(monitor,'working','이미 접수된 재점검 작업의 결과를 확인합니다.',detail);
  }
  dispatch_(payload.kind,payload,id,origin);
}

// Run once in the Apps Script editor after setting the documented properties.
function setup() {
  owner_();
  return locked_(() => {
    if (props_().getProperty('CURRENT_MANIFEST_ID')) return '이미 초기화되어 있습니다. 기존 자료를 유지합니다.';
    const folder = root_();
    if (!props_().getProperty('SNAPSHOTS_FOLDER_ID')) props_().setProperty('SNAPSHOTS_FOLDER_ID', folder.createFolder('데이터_백업').getId());
    if (!props_().getProperty('JOBS_FOLDER_ID')) props_().setProperty('JOBS_FOLDER_ID', folder.createFolder('작업기록').getId());
    if (!props_().getProperty('BRIDGE_SECRET')) props_().setProperty('BRIDGE_SECRET', Utilities.getUuid() + Utilities.getUuid());
    const bytes = DriveApp.getFileById(setting_('SEED_FILE_ID')).getBlob().getBytes();
    const manifest = storeBundle_(bytes, 'initial', {state: 'completed', message: '기존 자료 가져오기 완료'}, {});
    props_().setProperty('CURRENT_MANIFEST_ID', manifest.id);
    return '초기 자료 저장 완료';
  });
}
