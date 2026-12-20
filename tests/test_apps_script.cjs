/* Apps Script service boundaries are mocked; crypto and application code are real. */
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const code = fs.readFileSync(path.join(__dirname, '../cloud/apps_script/Code.gs'), 'utf8');
const sha = bytes => crypto.createHash('sha256').update(Buffer.from(bytes)).digest('hex');
const secret = 'test-only-secret-not-valid-in-production-123456789';
const requestId = () => crypto.randomUUID();

function harness() {
  const props = new Map(), files = new Map(), cache = new Map(), triggers = [];
  let counter = 0, clock = Date.now(), failCreate = false, failJobWrite = false, dispatchCode = 204, dispatches = 0;
  let lockBusy = false, lockHeld = false;
  let githubRun = null, monitorCode = 200, monitorReads = 0, dispatchDetails = {};
  const reads = [], errors = [], dispatchInputs = [];
  class Blob {
    constructor(bytes, type = '', name = '') { this.bytes = Buffer.from(bytes); this.type = type; this.name = name; }
    getBytes() { return [...this.bytes]; }
    getDataAsString() { return this.bytes.toString('utf8'); }
    getName() { return this.name; }
    setName(name) { this.name = name; return this; }
    setContentType(type) { this.type = type; return this; }
  }
  class File {
    constructor(name, bytes) {
      this.id = String(++counter); this.name = name; this.bytes = Buffer.from(bytes);
      this.modified = clock; files.set(this.id, this);
    }
    getId() { return this.id; }
    getName() { return this.name; }
    getOwner() { return {getEmail: () => this.owner || 'owner@example.com'}; }
    getEditors() { return (this.editors || []).map(email => ({getEmail: () => email})); }
    getSharingPermission() { return this.sharingPermission || 'NONE'; }
    getSharingAccess() { return this.sharingAccess || 'PRIVATE'; }
    getLastUpdated() { return new Date(this.modified); }
    getSize() { return this.bytes.length; }
    isTrashed() { return !!this.trashed; }
    getBlob() { reads.push({name: this.name, locked: lockHeld}); return new Blob(this.bytes, '', this.name); }
    setContent(text) {
      if (failJobWrite && this.name.endsWith('.json') && /^[a-f0-9]{8}-/.test(this.name)) throw Error('simulated write failure');
      this.bytes = Buffer.from(text); this.modified = clock; return this;
    }
  }
  class Folder extends File {
    constructor(name) { super(name, ''); this.children = []; }
    createFolder(name) { const folder = new Folder(name); this.children.push(folder); return folder; }
    searchFolders(query) {
      const [, first, end] = /createdDate >= '([^']+)' and createdDate < '([^']+)'/.exec(query);
      const selected = this.children.filter(f => f instanceof Folder && Date.parse(first) <= f.modified && f.modified < Date.parse(end));
      return {hasNext: () => selected.length > 0, next: () => selected.shift()};
    }
    createFile(name, text) {
      if (failCreate) throw Error(typeof failCreate === 'string' ? failCreate : 'simulated Drive outage');
      const file = name instanceof Blob ? new File(name.name, name.bytes) : new File(name, text);
      this.children.push(file); return file;
    }
    getFilesByName(name) {
      const matches = this.children.filter(f => !(f instanceof Folder) && f.name === name);
      return {hasNext: () => matches.length > 0, next: () => matches.shift()};
    }
  }
  const root = new Folder('test root');
  const db = Buffer.from('mock workbook bytes');
  const state = {revision: sha(db), entries: [{key: 'a'.repeat(20), rooms: ['A-1'], archived: false}], jobs: [], job: {state: 'idle'}};
  const bundle = Buffer.from(JSON.stringify({'db.xlsx': [...db], 'result.xlsx': [1, 2, 3],
    'catalog.json': [...Buffer.from('{}')], 'workspace.json': [...Buffer.from('{}')],
    'state.json': [...Buffer.from(JSON.stringify(state))], 'history.json': [...Buffer.from('{}')]}));
  const seed = root.createFile(new Blob(bundle, 'application/zip', 'seed.zip'));
  props.set('OWNER_EMAIL', 'owner@example.com'); props.set('ROOT_FOLDER_ID', root.id);
  props.set('SEED_FILE_ID', seed.id); props.set('BRIDGE_SECRET', secret);
  props.set('GH_REPO', 'example/camping'); props.set('GH_TOKEN', 'test-token');
  let email = 'owner@example.com';
  const context = vm.createContext({
    Date: class extends Date { constructor(...args) { super(...(args.length ? args : [clock])); } static now() { return clock; } },
    PropertiesService: {getScriptProperties: () => ({getProperty: k => props.get(k) || null,
      setProperty: (k, v) => props.set(k, v), deleteProperty: k => props.delete(k)})},
    LockService: {getScriptLock: () => ({tryLock: () => {if (lockBusy) return false; assert.equal(lockHeld, false); lockHeld = true; return true;}, releaseLock: () => {lockHeld = false;}})},
    console: {error: value => errors.push(JSON.parse(value))},
    CacheService: {getScriptCache: () => ({get: key => cache.get(key), put: (key, value) => cache.set(key, value), remove: key => cache.delete(key)})},
    Session: {getActiveUser: () => ({getEmail: () => email}), getEffectiveUser: () => ({getEmail: () => email})},
    ScriptApp: {EventType:{CLOCK:'CLOCK'}, getProjectTriggers: () => triggers, deleteTrigger:t => triggers.splice(triggers.indexOf(t),1), newTrigger: handler => ({timeBased() {return this;},
      atHour(hour) {assert.equal(hour,22); return this;}, nearMinute(minute) {assert.equal(minute,30); return this;},
      everyDays(n) {assert.equal(n,1); return this;}, inTimezone(zone) {assert.equal(zone,'Asia/Seoul'); return this;},
      everyMinutes(value) {assert.equal(value, handler === 'dailyCollectionWatchdog_' ? 10 : handler === 'scheduledDailyCollection_' ? 5 : 1); return this;},
      create() {
        const uid = requestId(), timer = {getHandlerFunction: () => handler, getEventType: () => 'CLOCK', getUniqueId: () => uid};
        triggers.push(timer);
        return timer;
      }})},
    DriveApp: {Permission:{EDIT:'EDIT'}, Access:{PRIVATE:'PRIVATE'}, getFileById: id => {if (!files.has(id)) throw Error('missing file'); return files.get(id);}, getFolderById: id => files.get(id)},
    Utilities: {
      DigestAlgorithm: {SHA_256: 'SHA_256'}, getUuid: requestId,
      computeDigest: (_, bytes) => [...crypto.createHash('sha256').update(Buffer.from(bytes)).digest()],
      computeHmacSha256Signature: (text, key) => [...crypto.createHmac('sha256', key).update(text).digest()],
      base64Decode: text => [...Buffer.from(text, 'base64')], base64Encode: bytes => Buffer.from(bytes).toString('base64'),
      newBlob: (bytes, type, name) => new Blob(bytes, type, name),
      unzip: blob => Object.entries(JSON.parse(blob.bytes.toString())).map(([name, bytes]) => new Blob(bytes, '', name)),
      formatDate: (date, zone, pattern) => {
        assert.equal(zone, 'Asia/Seoul');
        const korea = new Date(date.getTime() + 9 * 3600000).toISOString();
        if (pattern === 'yyyyMMdd_HHmmss') return korea.slice(0, 10).replaceAll('-', '') + '_' + korea.slice(11, 19).replaceAll(':', '');
        return pattern === 'yyyy-MM-dd HH' ? korea.slice(0, 10) + ' ' + korea.slice(11, 13) : korea.slice(0, 10);
      }
    },
    UrlFetchApp: {fetch: (url, options) => {
      if (options.method === 'post') {
        const dispatch = JSON.parse(options.payload);
        assert.equal(dispatch.return_run_details, true);
        dispatchInputs.push(dispatch.inputs);
        dispatches++; return {getResponseCode: () => dispatchCode, getContentText: () => JSON.stringify(dispatchDetails)};
      }
      assert.equal(lockHeld, false); monitorReads++;
      return {getResponseCode: () => monitorCode, getContentText: () => JSON.stringify(
        url.includes('?') ? {workflow_runs: githubRun ? [githubRun] : []} : githubRun)};
    }},
    ContentService: {MimeType: {JSON: 'json'}, createTextOutput: text => ({text, setMimeType() {return this;}})},
    HtmlService: {createHtmlOutput: text => ({text, setTitle() {return this;}, addMetaTag() {return this;}}),
      createHtmlOutputFromFile: name => ({name, setTitle() {return this;}, addMetaTag() {return this;}})}
  });
  vm.runInContext(code, context);
  context.setup();
  function env(payload, nonce = requestId(), timestamp = Math.floor(clock / 1000)) {
    const data = Buffer.from(JSON.stringify(payload)).toString('base64');
    return {timestamp, nonce, payload: data, signature: crypto.createHmac('sha256', secret).update(`${timestamp}\n${nonce}\n${data}`).digest('hex')};
  }
  const postEnvelope = e => JSON.parse(context.doPost({postData: {contents: JSON.stringify(e)}}).text);
  const post = (payload, nonce) => postEnvelope(env(payload, nonce));
  const start = (id = requestId()) => {
    const payload = {kind: 'collect', date: '2026-09-11', all: true, revision: state.revision};
    return {id, payload, result: context.uiRequest('/api/start', payload, id)};
  };
  const claim = id => post({action: 'claim', job_id: id, execution: '100:1'});
  const action = (id, lease, verb, extra = {}) => post({action: verb, job_id: id, execution: '100:1', lease, ...extra});
  return {context, props, files, state, bundle, env, post, postEnvelope, start, claim, action,
    setEmail: value => email = value, advance: ms => clock += ms, setClock: value => clock = Date.parse(value),
    failCreate: value => failCreate = value, failJobWrite: value => failJobWrite = value,
    dispatchCode: value => dispatchCode = value, dispatchCount: () => dispatches, dispatchInputs,
    lockBusy: value => lockBusy = value, reads, errors,
    githubRun: value => githubRun = value, monitorCode: value => monitorCode = value,
    monitorReads: () => monitorReads, dispatchDetails: value => dispatchDetails = value};
}

const storedJobFile = (h, id) => [...h.files.values()].find(file => file.name === id + '.json');
let tests = 0;
function test(name, fn) { fn(); tests++; console.log('PASS ' + name); }
test('AI catalog reads validated historic full collections; daily booking jobs cannot import catalog history', () => {
  const h = harness();
  function archive(at, all) {
    h.setClock(at);
    const day = at.slice(0, 10), previous = requestId();
    h.context.saveJob_({id: previous, kind: 'collect', state: 'issues', nonces: [], payload: {all, date: day}});
    return h.context.storeBundle_([...h.bundle], previous, {kind: 'collect', date: day, state: 'issues', completed: 4, total: 4}, {});
  }
  const good = archive('2026-11-28T22:00:00+09:00', true);
  archive('2026-11-28T23:12:00+09:00', false);
  h.setClock('2026-12-06T22:00:00+09:00');
  const daily = h.start().id, dailyClaim = h.claim(daily).value;
  assert.equal(dailyClaim.catalog_history_as_of, null);
  h.action(daily, dailyClaim.lease, 'progress', {progress: {}});
  assert.equal(h.action(daily, dailyClaim.lease, 'catalog_history', {week: 1}).code, 'INVALID_ACTION');
  h.action(daily, dailyClaim.lease, 'fail', {message: 'test complete'});
  const id = requestId();
  h.context.uiRequest('/api/start', {kind:'catalog', all:true, ai_monitor:true, revision:h.state.revision}, id);
  const claim = h.claim(id).value;
  assert.equal(claim.catalog_history_as_of, '2026-12-06');
  assert.equal(h.action(id, claim.lease, 'catalog_history', {week: 1}).code, 'INVALID_ACTION');
  h.action(id, claim.lease, 'progress', {progress: {}});
  assert.equal(h.action(id, 'wrong', 'catalog_history', {week: 1}).code, 'INVALID_LEASE');
  assert.equal(h.action(id, claim.lease, 'catalog_history', {week: 4}).code, 'INVALID_ACTION');
  const found = h.action(id, claim.lease, 'catalog_history', {week: 1}).value;
  assert.equal(found.sha256, sha(h.bundle));
  assert.equal(found.bundle, h.bundle.toString('base64'));
  assert.equal(h.action(id, claim.lease, 'catalog_history', {week: 2}).value.missing, true);
  // Neither the manifest nor the worker can direct a read to a file outside the dated folder.
  const file = h.files.get(good.id), altered = JSON.parse(file.bytes);
  altered.bundle_id = h.props.get('SEED_FILE_ID');
  file.setContent(JSON.stringify(altered));
  assert.equal(h.action(id, claim.lease, 'catalog_history', {week: 1, bundle_id: altered.bundle_id}).value.missing, true);
});
test('new campground registration is an insert and rejects existing, held and archived companies', () => {
  const h=harness(), get=()=>h.context.current_();
  const change={company_id:'874923611',major:'등록 테스트',sheet_title:'등록 테스트',price:'',rooms:[],room_authority:'auto'};
  const body=edit=>({revision:h.state.revision,create_company:true,edits:[edit]});
  for (const extra of [{},{held:true},{archived:true}]) {
    h.files.get(get().files['state.json']).setContent(JSON.stringify({...h.state,entries:[{...change,...extra}]}));
    assert.equal(h.context.uiRequest('/api/apply',body({...change,sheet_title:'다른 분류'}),requestId()).ok,false);
  }
  assert.equal(h.context.uiRequest('/api/apply',body({...change,company_id:'874923612'}),requestId()).ok,false);
  h.files.get(get().files['state.json']).setContent(JSON.stringify(h.state));
  for (const bad of [{...body(change),force_manual:true},body({...change,key:'a'.repeat(20)})]) {
    assert.equal(h.context.uiRequest('/api/apply',bad,requestId()).ok,false);
  }
  const result=h.context.uiRequest('/api/apply',body(change),requestId());
  assert.equal(result.ok,true);assert.equal(h.dispatchCount(),1);
  assert.equal(h.claim(result.value.job_id).value.job.payload.create_company,true);
});
test('only owner can install timers and repeated setup keeps one primary and one backup', () => {
  const h = harness(); h.setEmail('other@example.com');
  assert.throws(() => h.context.installDailyCollection(), /소유자/);
  assert.equal(h.context.ScriptApp.getProjectTriggers().length, 0);
  h.setEmail('owner@example.com'); h.context.ScriptApp.newTrigger('dailyCollectionBackup_').create();
  h.context.installDailyCollection(); h.context.installDailyCollection();
  const timers = h.context.ScriptApp.getProjectTriggers();
  assert.deepEqual(timers.map(t=>t.getHandlerFunction()),['scheduledDailyCollection_','dailyCollectionWatchdog_']);
  h.context.ScriptApp.deleteTrigger(timers[1]); h.context.installDailyCollection();
  assert.equal(timers.length,2);
  assert.equal(h.dispatchCount(), 0);
});
test('the setup GET is owner and repository gated and never installs timers', () => {
  const h = harness(), event = {parameter:{setup:'daily'}};
  assert.equal(h.context.doGet().name,'Index');
  assert.equal(h.context.doGet({parameter:{setup:'other'}}).name,'Index');
  assert.match(h.context.doGet(event).text,/이 배포에서는/);
  assert.equal(h.context.confirmDailyCollectionSetup().status,'unavailable');
  h.props.set('GH_REPO','hwarim371-ops/day');
  h.setEmail('other@example.com');
  assert.match(h.context.doGet(event).text,/소유자/);
  assert.equal(h.context.confirmDailyCollectionSetup().status,'unavailable');
  h.setEmail('owner@example.com');
  assert.match(h.context.doGet(event).text,/기본·예비 타이머 등록 확인/);
  assert.equal(h.context.ScriptApp.getProjectTriggers().length,0);
  assert.equal(h.props.has('DAILY_INSTALLED_ON'),false);
  assert.equal(h.dispatchCount(),0);
});
test('the setup click verifies actual trigger counts and suppresses internal errors', () => {
  const h = harness(); h.props.set('GH_REPO','hwarim371-ops/day');
  assert.equal(h.context.confirmDailyCollectionSetup().status,'ready');
  assert.equal(h.context.confirmDailyCollectionSetup().status,'ready');
  h.context.ScriptApp.newTrigger('scheduledDailyCollection_').create();
  const duplicate = h.context.confirmDailyCollectionSetup();
  assert.equal(duplicate.status,'attention');
  assert.match(duplicate.message,/기본 2개, 예비 1개/);
  const triggers = h.context.ScriptApp.getProjectTriggers();
  h.context.ScriptApp.deleteTrigger(triggers[2]);
  triggers[0].getEventType = () => 'ON_OPEN';
  assert.match(h.context.confirmDailyCollectionSetup().message,/시간 기반/);
  h.setEmail('other@example.com');
  assert.equal(h.context.confirmDailyCollectionSetup().status,'unavailable');
  h.setEmail('owner@example.com');
  h.context.ScriptApp.getProjectTriggers = () => {throw new Error('internal-detail');};
  const failed = h.context.confirmDailyCollectionSetup();
  assert.equal(failed.status,'unverified');
  assert.doesNotMatch(failed.message,/internal-detail/);
  assert.equal(h.dispatchCount(),0);
});
test('the setup page only calls the installer on an explicit click and ignores repeated clicks', () => {
  const h = harness(); h.props.set('GH_REPO','hwarim371-ops/day');
  const html = h.context.doGet({parameter:{setup:'daily'}}).text;
  const [, script] = /<script>([\s\S]+)<\/script>/.exec(html);
  let click, success, failure, calls = 0;
  const button = {disabled:false, addEventListener(name, handler) {assert.equal(name,'click'); click = handler;}};
  const status = {textContent:''};
  const run = {
    withSuccessHandler(handler) {success = handler; return this;},
    withFailureHandler(handler) {failure = handler; return this;},
    confirmDailyCollectionSetup() {calls++;}
  };
  vm.runInNewContext(script, {document:{getElementById:id => id === 'install' ? button : status}, google:{script:{run}}});
  assert.equal(calls,0);
  click(); click();
  assert.equal(calls,1);
  failure(new Error('internal-detail'));
  assert.doesNotMatch(status.textContent,/internal-detail/);
  click(); success({status:'ready',message:'타이머 등록 확인'}); click();
  assert.equal(calls,2);
  assert.equal(button.disabled,true);
  assert.equal(status.textContent,'타이머 등록 확인');
});
function rescueFixture(when = '2026-12-20T22:25:00+09:00') {
  const h = harness();
  h.props.set('GH_REPO','hwarim371-ops/day');
  h.setClock(when);
  h.context.installDailyCollection();
  const date = '2026-12-20';
  const id = h.context.stableJobId_('daily-collection:' + date);
  const payload = {action:'daily_rescue',job_id:id,date,execution:'501:1',lease:null};
  return {h,date,id,payload};
}
test('a signed health probe checks both clocks without touching jobs, markers or Drive', () => {
  const {h,payload,date} = rescueFixture('2026-12-20T21:07:00+09:00');
  const probe = {...payload, action:'daily_health',job_id:'00000000-0000-0000-0000-000000000000'};
  const before = [...h.props];
  h.reads.length=0;
  assert.deepEqual(h.post(probe),{ok:true,value:{date,reason:'ready'}});
  assert.deepEqual([...h.props],before);
  assert.equal(h.reads.length,0);
  assert.match(h.context.dailyDiagnostics_(),/점검 기록 없음/);
  h.setClock('2026-12-20T07:00:00+09:00');
  assert.match(h.context.dailyDiagnostics_(),/21시부터/);
  assert.equal(h.post({...probe,job_id:payload.job_id}).code,'INVALID_RESCUE');
  h.context.ScriptApp.deleteTrigger(h.context.ScriptApp.getProjectTriggers()[0]);
  assert.equal(h.post(probe).value.reason,'attention');
  h.setClock('2026-12-20T22:12:00+09:00');
  h.props.delete('DAILY_GITHUB_RESCUE');
  assert.equal(h.post(payload).value.reason,'disabled');
  assert.equal(h.dispatchCount(),0);
});
test('a manual full collection saved after 22:00 is not silently collected a second time', () => {
  const {h,date,payload} = rescueFixture();
  const id = requestId();
  h.context.uiRequest('/api/start',{kind:'collect',date,all:true,revision:h.state.revision},id);
  const lease=h.claim(id).value.lease;
  const result=h.action(id,lease,'commit',{bundle:h.bundle.toString('base64'),sha256:sha(h.bundle),
    progress:{state:'completed',kind:'collect',date,total:1,completed:1,normal:1,issues:0}});
  assert.equal(result.value.saved,true);
  assert.equal(h.post(payload).value.reason,'manual');
  h.context.scheduledDailyCollection_(); h.context.dailyCollectionWatchdog_();
  assert.match(h.context.dailyWarning_(),/수동 수집/);
  assert.equal(h.dispatchCount(),1);
});
test('a completion check reads only the matching published result and history, even after a newer job', () => {
  const {h,date,id} = rescueFixture();
  const probe={action:'daily_receipt',date,execution:'200:1',lease:null,job_id:'00000000-0000-0000-0000-000000000000'};
  assert.equal(h.post(probe).value.reason,'unverified');
  h.context.scheduledDailyCollection_();
  const lease=h.claim(id).value.lease;
  const progress={state:'issues',kind:'collect',date,scheduled_date:date,total:34,completed:34,normal:31,issues:3};
  h.action(id,lease,'progress',{progress});
  assert.equal(h.post(probe).value.reason,'unverified');
  assert.equal(h.action(id,lease,'commit',{bundle:h.bundle.toString('base64'),sha256:sha(h.bundle),progress}).value.saved,true);
  const receipt = {date,reason:'issues',total:34,normal:31,issues:3};
  const previous = h.context.current_();
  const snapshot = h.context.findJob_(id);
  assert.deepEqual(h.post(probe).value,receipt);
  assert.deepEqual(h.context.findJob_(id),snapshot);
  const newer = h.context.storeBundle_([...h.bundle],requestId(),{},{}).id;
  h.props.set('CURRENT_MANIFEST_ID',newer);
  h.setClock('2026-12-21T03:29:54+09:00');
  assert.deepEqual(h.post(probe).value,receipt);
  h.files.get(previous.files['history.json']).trashed=true;
  assert.equal(h.post(probe).value.reason,'incomplete');
  assert.equal(h.post({...probe,date:'2026-12-19'}).code,'INVALID_RESCUE');
  assert.equal(h.dispatchCount(),1);
});
test('the 12/20 missing-job path uses one signed, date-bound dispatch through the same lock', () => {
  const {h,id,date,payload} = rescueFixture();
  const nonce = requestId();
  assert.deepEqual(h.post(payload,nonce),{ok:true,value:{date,reason:'submitted'}});
  assert.equal(h.context.findJob_(id).daily_source,'github');
  assert.equal(h.context.findJob_(id).payload.all,true);
  assert.equal(h.context.findJob_(id).scheduled_date,date);
  assert.equal(h.post(payload,nonce).code,'REPLAY_REJECTED');
  assert.deepEqual(h.post(payload),{ok:true,value:{date,reason:'existing'}});
  h.context.scheduledDailyCollection_();
  h.context.dailyCollectionWatchdog_();
  assert.equal(h.dispatchCount(),1);
  assert.match(h.context.dailyDiagnostics_(), /GitHub 복구/);
  assert.doesNotMatch(h.context.dailyDiagnostics_(), /test-token|owner@|lease|revision/);
});
test('signed recovery rejects arbitrary scope, wrong day, wrong id, unsigned traffic and wrong owner', () => {
  const {h,payload} = rescueFixture();
  for (const change of [{date:'2026-12-19'},{job_id:requestId()},{execution:'local:1'},{lease:'fake'},
                         {all:true},{revision:'fake'},{kind:'hold'},{keys:[]}]) {
    assert.equal(h.post({...payload,...change}).code,'INVALID_RESCUE');
  }
  const envelope = h.env(payload);
  envelope.signature='0'.repeat(64);
  assert.equal(h.postEnvelope(envelope).code,'AUTH_REJECTED');
  h.props.set('GH_BRANCH','other'); assert.equal(h.post(payload).code,'INVALID_RESCUE');
  h.props.delete('GH_BRANCH'); h.props.set('GH_REPO','other/camping');
  assert.equal(h.post(payload).code,'INVALID_RESCUE');
  h.props.set('GH_REPO','hwarim371-ops/day'); h.setEmail('other@example.com');
  assert.equal(h.post(payload).ok,false);
  h.setEmail('owner@example.com'); h.props.delete('DAILY_INSTALLED_ON');
  assert.equal(h.post(payload).value.reason,'disabled');
  assert.equal(h.dispatchCount(),0);
});
test('same-day recovery closes before midnight even if GitHub is hours late', () => {
  for (const [clock,expected] of [['22:09:59','expired'],['22:10:00','submitted'],['23:34:59','submitted'],['23:35:00','expired']]) {
    const {h,payload} = rescueFixture('2026-12-20T'+clock+'+09:00');
    assert.equal(h.post(payload).value.reason,expected);
    assert.equal(h.dispatchCount(),expected==='submitted'?1:0);
  }
  const {h,payload} = rescueFixture('2026-12-21T02:51:14+09:00');
  assert.equal(h.post(payload).code,'INVALID_RESCUE');
  assert.equal(h.dispatchCount(),0);
});
test('recovery never repeats a stopped job, a busy lease or a missing receipt', () => {
  const {h,payload,id,date} = rescueFixture();
  h.lockBusy(true); assert.equal(h.post(payload).code,'BUSY'); h.lockBusy(false);
  h.props.set('DAILY_COLLECTION_DATE',date);
  assert.equal(h.post(payload).value.reason,'missing_record');
  h.props.delete('DAILY_COLLECTION_DATE'); h.props.set('LAST_DAILY_COLLECTION_JOB_ID',id);
  assert.equal(h.post(payload).value.reason,'missing_record');
  h.props.delete('LAST_DAILY_COLLECTION_JOB_ID');
  h.start(); assert.equal(h.post(payload).value.reason,'busy');
  h.context.uiRequest('/api/stop',{});
  h.context.scheduledDailyCollection_();
  h.context.uiRequest('/api/stop',{});
  assert.equal(h.post(payload).value.reason,'existing');
  storedJobFile(h,id).setContent(''); h.advance(130000);
  assert.equal(h.post(payload).value.reason,'unreadable');
  assert.equal(h.dispatchCount(),2);
});
test('a published snapshot or orphaned retry is also a duplicate fence', () => {
  for(const existing of ['snapshot','retry']) {
    const {h,payload,id} = rescueFixture();
    const retry = h.context.stableJobId_('startup-retry:'+id);
    if (existing === 'snapshot') {
      const m = h.context.current_();
      const pointer = h.context.saveJson_(h.context.root_(),'manifest.json',{...m,job_id:id});
      h.props.set('CURRENT_MANIFEST_ID',pointer);
    } else {
      h.context.saveJob_({id:retry,kind:'collect',state:'failed',nonces:[],payload:{all:true}});
    }
    assert.equal(h.post(payload).value.reason,'missing_record');
    assert.equal(h.dispatchCount(),0);
  }
});
test('the timer upgrade replaces only the known primary clock and remains idempotent', () => {
  const h = harness(), timers=h.context.ScriptApp;
  const old = timers.newTrigger('scheduledDailyCollection_').create();
  const backup = timers.newTrigger('dailyCollectionWatchdog_').create();
  const other = timers.newTrigger('anotherTask').create();
  h.context.installDailyCollection();
  const next = [...timers.getProjectTriggers()];
  assert.equal(next.length,3);
  assert.ok(next.includes(other) && next.includes(backup) && !next.includes(old));
  h.context.installDailyCollection();
  assert.deepEqual(timers.getProjectTriggers(),next);
  assert.equal(h.dispatchCount(),0);
});
test('clock evidence survives a later tick, invalid optional history and a failed owner check', () => {
  const {h,id} = rescueFixture();
  h.setEmail('someone@example.com');
  assert.throws(()=>h.context.scheduledDailyCollection_(), /소유자/);
  assert.match(h.context.dailyDiagnostics_(),/소유자 실행 권한/);
  h.setEmail('owner@example.com');
  h.props.set('RECENT_JOB_IDS','corrupt-private-value');
  h.context.dailyCollectionWatchdog_();
  h.advance(600000);
  h.context.dailyCollectionWatchdog_();
  assert.equal(h.dispatchCount(),1);
  assert.deepEqual(JSON.parse(h.props.get('RECENT_JOB_IDS')),[id]);
  const trace = h.context.dailyDiagnostics_();
  assert.match(trace,/예비 · 마지막 동작 22:35 . 22:25 수집 요청 전송/);
  assert.match(trace,/기본 · 마지막 동작 22:25/);
  assert.doesNotMatch(trace,/corrupt-private-value|someone@/);
  h.setClock('2026-12-28T22:00:00+09:00');
  assert.doesNotMatch(h.context.dailyDiagnostics_(), /수집 요청 전송/);
});
test('watchdog retries admission when the primary timer is absent and the first check is busy', () => {
  const h = harness(); h.setClock('2026-12-12T22:14:59+09:00');
  h.context.dailyCollectionWatchdog_(); assert.equal(h.dispatchCount(),0);
  const manual = h.start();
  h.setClock('2026-12-12T22:18:00+09:00'); h.context.dailyCollectionWatchdog_();
  assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).reason,'busy');
  h.context.uiRequest('/api/stop', {}); assert.equal(h.context.findJob_(manual.id).state,'stopped');
  h.setClock('2026-12-12T22:28:00+09:00');
  const {job_id:id} = h.context.dailyCollectionWatchdog_();
  assert.equal(h.context.findJob_(id).scheduled_date,'2026-12-12');
  h.setClock('2026-12-12T22:38:00+09:00'); h.context.dailyCollectionWatchdog_();
  assert.equal(h.dispatchCount(),2);
});
test('a missing primary trigger is caught and the backup admits only that Korean day once', () => {
  const h = harness(); h.setClock('2026-12-11T16:00:00+09:00'); h.context.installDailyCollection();
  const state = () => h.context.uiRequest('/api/state').value;
  h.setClock('2026-12-12T21:59:59+09:00'); h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(), 0);
  h.setClock('2026-12-12T22:11:00+09:00'); assert.match(state().daily_warning, /2026-12-12.*기록이 확인되지/);
  assert.equal(h.dispatchCount(), 0);
  h.setClock('2026-12-12T22:30:00+09:00');
  const job = h.context.dailyCollectionBackup_();
  assert.equal(job.job_id, h.context.stableJobId_('daily-collection:2026-12-12'));
  assert.equal(h.context.findJob_(job.job_id).payload.date,'2026-12-12');
  assert.equal(state().daily_warning, '');
  assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).source, 'backup');
  h.context.scheduledDailyCollection_(); h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(), 1);
  h.context.uiRequest('/api/stop', {}); h.context.dailyCollectionBackup_();
  assert.match(state().daily_warning, /완료되지/);
  h.setClock('2026-12-13T00:10:00+09:00'); h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(), 1);
});
test('backup and primary share the owner boundary, lock and marker after a partial write', () => {
  const h = harness(); h.setClock('2026-12-12T22:05:00+09:00');
  h.setEmail('other@example.com'); assert.throws(() => h.context.dailyCollectionBackup_(), /소유자/);
  h.setEmail('owner@example.com'); h.lockBusy(true);
  assert.throws(() => h.context.dailyCollectionBackup_(), /다른 요청/);
  assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).reason, 'lock');
  h.lockBusy(false); const {job_id:id} = h.context.scheduledDailyCollection_();
  h.props.delete('DAILY_COLLECTION_DATE'); h.context.dailyCollectionBackup_();
  assert.equal(h.props.get('DAILY_COLLECTION_DATE'),'2026-12-12');
  assert.equal(h.props.get('LAST_DAILY_COLLECTION_JOB_ID'), id);
  assert.equal(h.dispatchCount(), 1);
});
test('a conflicting admission marker or unreadable file never authorizes a repeat', () => {
  const h = harness(); h.setClock('2026-12-12T22:30:00+09:00');
  h.props.set('DAILY_COLLECTION_DATE','2026-12-12');
  h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(), 0);
  assert.match(h.context.uiRequest('/api/state').value.daily_warning, /일치하지/);
  h.props.delete('DAILY_COLLECTION_DATE');
  const {job_id:id} = h.context.scheduledDailyCollection_();
  storedJobFile(h,id).setContent(''); h.advance(125000); h.context.dailyCollectionBackup_();
  assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).reason,'unreadable');
  assert.equal(h.dispatchCount(),1);
});
test('no eligible targets or a manual lease explains the wait and remains retryable', () => {
  const h = harness(); h.setClock('2026-12-12T22:22:00+09:00');
  const file = h.files.get(h.context.current_().files['state.json']);
  const original = file.bytes.toString();
  file.setContent(JSON.stringify({...h.state, entries:[{held:true},{archived:true}]}));
  h.context.scheduledDailyCollection_();
  assert.match(h.context.uiRequest('/api/state').value.daily_warning,/활성 업체/);
  file.setContent(original);
  h.start(); h.context.dailyCollectionBackup_();
  assert.match(h.context.uiRequest('/api/state').value.daily_warning,/다른 작업/);
  assert.equal(h.dispatchCount(), 1); h.context.uiRequest('/api/stop', {});
  h.context.scheduledDailyCollection_(); assert.equal(h.dispatchCount(), 2);
});
test('a corrupt optional catalog monitor cannot block the daily trigger or expose private contents', () => {
  const h = harness(); h.setClock('2026-12-12T22:00:00+09:00');
  h.props.set('AI_REVIEW_MONITOR','private-user-data-do-not-log');
  const {job_id:id} = h.context.scheduledDailyCollection_();
  assert.equal(h.context.uiRequest('/api/state').value.daily_review_job.id,id);
  assert.equal(h.props.get('AI_REVIEW_MONITOR'),'private-user-data-do-not-log');
  assert.throws(() => h.context.readAiMonitor_());
  h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(),1);
  assert.doesNotMatch(JSON.stringify(h.errors),/private-user-data-do-not-log/);
});
test('a failed prior monitor does not prevent safe admission, and Drive failure leaves a diagnostic', () => {
  const h = harness(); h.setClock('2026-12-12T22:00:00+09:00');
  h.props.set('STARTUP_RETRY_JOB_ID',requestId());
  h.context.monitorActiveJob_ = () => {throw new Error('private-user-data-do-not-log');};
  h.failCreate(true); assert.throws(()=>h.context.scheduledDailyCollection_(),/Drive outage/);
  assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).reason,'dispatch');
  assert.equal(h.dispatchCount(),0); assert.equal(h.props.has('DAILY_COLLECTION_DATE'),false);
  assert.doesNotMatch(JSON.stringify(h.errors),/private-user-data-do-not-log/);
  h.failCreate(false); h.context.scheduledDailyCollection_(); assert.equal(h.dispatchCount(),1);
});
test('admission is not completion and a partial result is flagged separately', () => {
  const h = harness(); h.setClock('2026-12-12T22:31:00+09:00');
  const daily = {scheduled_date:'2026-12-12', started_at:'2026-12-12T22:00:00+09:00',state:'queued'};
  assert.match(h.context.dailyWarning_(daily),/30분/);
  assert.match(h.context.dailyWarning_({...daily,state:'issues',completed:1,total:3}),/일부/);
  assert.match(h.context.dailyWarning_({...daily,state:'issues',completed:3,total:3}),/점검이 필요한/);
  assert.equal(h.context.dailyWarning_({...daily,state:'completed',completed:3,total:3}),'');
});

test('a dashboard without any installed or recorded nightly schedule surfaces setup', () => {
  const h = harness(); h.setClock('2026-12-12T22:20:00+09:00');
  assert.match(h.context.uiRequest('/api/state').value.daily_warning,/등록 기록이 없습니다/);
  assert.equal(h.dispatchCount(),0);
});

test('date change during admission prevents a backdated dispatch', () => {
  const h = harness(); h.setClock('2026-12-12T23:59:59+09:00');
  const active = h.context.active_;
  h.context.active_ = () => { h.advance(2000); return active(); };
  h.context.dailyCollectionBackup_();
  assert.equal(h.dispatchCount(),0); assert.equal(JSON.parse(h.props.get('DAILY_LAST_CHECK')).reason,'expired');
});
test('yesterday without a timer tick remains visible the next morning, even for a cached dashboard', () => {
  const h = harness(); h.setClock('2026-12-11T22:00:00+09:00');
  h.context.scheduledDailyCollection_(); h.context.uiRequest('/api/stop', {});
  h.setClock('2026-12-13T09:00:00+09:00');
  const state = h.context.uiRequest('/api/state',{manifest:h.props.get('CURRENT_MANIFEST_ID')}).value;
  assert.equal(state.not_modified,true);
  assert.match(state.daily_warning,/2026-12-12.*기록이 확인되지/);
  assert.equal(h.dispatchCount(),1);
});
test('daily trigger waits for 22:00 Korea time without reading Drive', () => {
  const h = harness();
  h.setClock('2026-10-09T21:59:00+09:00'); h.reads.length = 0;
  h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 0); assert.equal(h.reads.length, 0);
});
test('daily trigger collects all entries once using the current Korean date', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00');
  const first = h.context.scheduledDailyCollection_();
  const job = h.context.findJob_(first.job_id);
  assert.equal(job.kind, 'collect'); assert.equal(job.payload.date, '2026-10-09');
  assert.equal(job.payload.all, true); assert.equal(job.payload.revision, h.state.revision);
  assert.equal(job.payload.change_review, undefined);
  const publicJob = h.context.uiRequest('/api/state').value.daily_review_job;
  assert.equal(publicJob.id, first.job_id);
  assert.equal(publicJob.change_review_requested, false); assert.equal(publicJob.change_review, null);
  assert.equal(h.claim(first.job_id).value.job.payload.change_review, undefined);
  h.reads.length = 0; h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 1); assert.equal(h.reads.length, 0);
});
test('daily trigger waits for another job instead of overlapping or losing its slot', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00');
  const manual = h.start(); h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 1); assert.equal(h.props.has('DAILY_COLLECTION_DATE'), false);
  h.context.uiRequest('/api/stop', {}); h.advance(60000);
  h.context.scheduledDailyCollection_(); assert.equal(h.dispatchCount(), 2);
});
test('daily trigger recovers missing date marker without duplicate dispatch', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00');
  h.context.scheduledDailyCollection_(); h.props.delete('DAILY_COLLECTION_DATE');
  h.context.scheduledDailyCollection_(); assert.equal(h.dispatchCount(), 1);
  assert.equal(h.props.get('DAILY_COLLECTION_DATE'), '2026-10-09');
});
test('daily dispatch failure is reported once and does not retry failed collection', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00'); h.dispatchCode(403);
  assert.throws(() => h.context.scheduledDailyCollection_(), /GitHub/);
  h.context.scheduledDailyCollection_(); assert.equal(h.dispatchCount(), 1);
});
test('daily trigger requires owner and an available lock', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00');
  h.setEmail('other@example.com'); assert.throws(() => h.context.scheduledDailyCollection_(), /소유자/);
  h.setEmail('owner@example.com'); h.lockBusy(true);
  assert.throws(() => h.context.scheduledDailyCollection_(), /다른 요청/);
  assert.equal(h.dispatchCount(), 0);
});
test('daily trigger starts a new job next evening but not after midnight', () => {
  const h = harness(); h.setClock('2026-10-09T22:00:00+09:00');
  h.context.scheduledDailyCollection_(); h.context.uiRequest('/api/stop', {});
  h.setClock('2026-10-10T00:01:00+09:00'); h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 1);
  h.setClock('2026-10-10T22:00:00+09:00');
  const second = h.context.scheduledDailyCollection_();
  assert.equal(h.context.findJob_(second.job_id).payload.date, '2026-10-10');
  assert.equal(h.dispatchCount(), 2);
});
test('startup recovery refreshes the same lease without launching another worker', () => {
  const h = harness(), {id} = h.start();
  const claim = () => h.post({action: 'claim', job_id: id, execution: '100:1', startup_recovery: true});
  const lease = claim().value.lease;
  h.advance(6 * 60000);
  assert.equal(claim().value.lease, lease);
  h.advance(6 * 60000);
  assert.equal(h.context.uiRequest('/api/state').value.busy, true);
  assert.equal(h.dispatchCount(), 1);
  h.action(id, lease, 'progress', {progress: {completed: 0}});
  h.advance(6 * 60000);
  assert.equal(h.context.uiRequest('/api/state').value.job.state, 'interrupted');
});
test('startup failure records the actual cause and preserves the last snapshot', () => {
  for (const claimed of [false, true]) {
    const h = harness(), {id} = h.start(), pointer = h.props.get('CURRENT_MANIFEST_ID');
    if (claimed) h.claim(id);
    const result = h.post({action: 'startup_fail', job_id: id, execution: '100:1', code: 'INVALID_JSON'});
    assert.equal(result.ok, true);
    const job = h.context.uiRequest('/api/job', {id}).value;
    assert.equal(job.state, 'failed'); assert.match(job.message, /INVALID_JSON/);
    assert.match(job.logs.at(-1).text, /시작하지 않았/);
    assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
    assert.equal(h.props.has('ACTIVE_JOB_ID'), false);
  }
});
test('startup reports cannot terminate another execution or a collecting job', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  assert.equal(h.post({action: 'startup_fail', job_id: id, execution: '101:1'}).code, 'INVALID_EXECUTION');
  h.action(id, lease, 'progress', {progress: {completed: 1}});
  assert.equal(h.post({action: 'startup_fail', job_id: id, execution: '100:1'}).code, 'JOB_NOT_ACTIVE');
  assert.equal(h.context.findJob_(id).state, 'running');
});
test('timer detects a failed unclaimed runner without opening the web app', () => {
  const h = harness(); h.setClock('2026-10-14T09:00:00+09:00');
  const {id} = h.start(), pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.githubRun({id: 123, display_title: 'Camping job ' + id, status: 'completed', conclusion: 'failure'});
  h.context.scheduledDailyCollection_(); assert.equal(h.monitorReads(), 0);
  h.advance(120000); h.context.scheduledDailyCollection_();
  assert.equal(h.monitorReads(), 1);
  assert.equal(h.context.findJob_(id).state, 'failed');
  assert.match(h.context.findJob_(id).message, /GITHUB_FAILURE/);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.dispatchCount(), 1);
});
test('monitor keeps running jobs and cannot match another queued job', () => {
  const h = harness(), {id} = h.start();
  h.githubRun({id: 123, display_title: 'Camping job ' + requestId(), status: 'completed', conclusion: 'failure'});
  h.context.monitorActiveJob_(); assert.equal(h.context.findJob_(id).state, 'queued');
  h.githubRun({id: 100, display_title: 'Camping job ' + id, status: 'in_progress', conclusion: null});
  h.claim(id); h.context.monitorActiveJob_();
  assert.equal(h.context.findJob_(id).state, 'running');
});
test('monitor service errors never mark a live job failed', () => {
  const h = harness(), {id} = h.start(); h.monitorCode(403);
  h.context.monitorActiveJob_(); assert.equal(h.context.findJob_(id).state, 'queued');
});
test('a verified long GitHub queue survives polling and permits a late claim', () => {
  const h = harness(), {id} = h.start();
  h.githubRun({id: 100, display_title: 'Camping job ' + id, status: 'queued', conclusion: null});
  h.advance(37 * 60000); h.context.monitorActiveJob_();
  assert.equal(h.context.uiRequest('/api/state').value.job.state, 'queued');
  assert.match(h.context.findJob_(id).message, /37분/);
  assert.equal(h.claim(id).ok, true);
  assert.equal(h.context.findJob_(id).state, 'running');
});
test('dispatch run id tracks a queue before its dynamic title is available', () => {
  const h = harness(); h.dispatchCode(200); h.dispatchDetails({workflow_run_id: 100});
  const {id} = h.start();
  assert.equal(h.context.findJob_(id).github_run_id, '100');
  h.githubRun({id: 100, display_title: 'Camping cloud job', status: 'queued', conclusion: null});
  h.advance(55 * 60000); h.context.monitorActiveJob_();
  assert.equal(h.context.uiRequest('/api/state').value.job.state, 'queued');
  assert.equal(h.claim(id).ok, true);
});
test('unexpected dispatch detail response never sends a duplicate request', () => {
  const h = harness(); h.dispatchCode(200); h.dispatchDetails({workflow_run_id: 'invalid'});
  const {id} = h.start();
  assert.equal(h.context.findJob_(id).github_run_id, undefined);
  assert.equal(h.dispatchCount(), 1);
});
test('long queue cannot be kept alive forever by GitHub monitoring', () => {
  const h = harness(), {id} = h.start();
  h.githubRun({id: 100, display_title: 'Camping job ' + id, status: 'queued', conclusion: null});
  h.advance(121 * 60000); h.context.monitorActiveJob_();
  assert.equal(h.context.findJob_(id).state, 'interrupted');
  assert.equal(h.claim(id).value.saved, false);
});
test('unverified queue has a bounded 45 minute fallback', () => {
  const h = harness(), {id} = h.start(); h.monitorCode(503);
  h.advance(37 * 60000); h.context.monitorActiveJob_();
  assert.equal(h.context.findJob_(id).state, 'queued');
  h.advance(9 * 60000); h.context.monitorActiveJob_();
  assert.equal(h.context.findJob_(id).state, 'interrupted');
});
test('scheduled collection never starts for yesterday after midnight', () => {
  const h = harness(); h.setClock('2026-11-16T23:50:00+09:00');
  const {job_id: id} = h.context.scheduledDailyCollection_();
  h.advance(11 * 60000);
  assert.equal(h.claim(id).value.state, 'interrupted');
  assert.equal(h.props.get('DAILY_COLLECTION_DATE'), '2026-11-16');
});
test('midnight rejects a leased job that has not started but accepts observations already collected', () => {
  for (const started of [false, true]) {
    const h = harness(); h.setClock('2026-12-12T23:58:00+09:00');
    const {job_id:id} = h.context.scheduledDailyCollection_();
    const claim = h.claim(id).value;
    assert.equal(claim.job.scheduled_date,'2026-12-12');
    if (started) h.action(id, claim.lease, 'progress', {progress:{completed:1}});
    const previous = h.props.get('CURRENT_MANIFEST_ID');
    h.setClock('2026-12-13T00:01:00+09:00');
    const commit = h.action(id, claim.lease, 'commit', commitPayload(h));
    if (started) {
      assert.equal(commit.value.saved,true);
      assert.equal(commit.value.daily_complete,false);
      assert.notEqual(h.props.get('CURRENT_MANIFEST_ID'),previous);
      assert.equal(h.claim(id).value.daily_complete,false);
    } else {
      assert.equal(commit.code,'JOB_NOT_ACTIVE');
      assert.equal(h.context.findJob_(id).state,'interrupted');
      assert.equal(h.props.get('CURRENT_MANIFEST_ID'),previous);
    }
  }
});
test('pre-start GitHub failure retries once with a new id and fences the old runner', () => {
  const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
  const {job_id: first} = h.context.scheduledDailyCollection_();
  const pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.githubRun({id: 100, display_title: 'Camping job ' + first, status: 'completed', conclusion: 'failure'});
  h.advance(120000); h.context.scheduledDailyCollection_();
  const second = h.props.get('ACTIVE_JOB_ID');
  assert.notEqual(second, first); assert.equal(h.dispatchCount(), 2);
  assert.equal(h.context.findJob_(second).retry_count, 1);
  assert.equal(h.context.uiRequest('/api/state').value.daily_review_job.id, second);
  assert.equal(h.context.findJob_(second).payload.change_review, undefined);
  assert.equal(h.context.findJob_(second).scheduled_date, '2026-11-16');
  assert.equal(h.claim(first).value.saved, false);
  assert.equal(h.context.findJob_(first).retry_job_id, second);
  h.githubRun({id: 101, display_title: 'Camping job ' + second, status: 'completed', conclusion: 'failure'});
  h.advance(120000); h.context.scheduledDailyCollection_();
  h.advance(120000); h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 2); assert.equal(h.props.get('ACTIVE_JOB_ID'), undefined);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});
test('work that started is never retried even with zero completed rooms', () => {
  const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
  const {job_id: id} = h.context.scheduledDailyCollection_(), lease = h.claim(id).value.lease;
  h.action(id, lease, 'progress', {progress: {completed: 0}});
  h.githubRun({id: 100, status: 'completed', conclusion: 'failure'});
  h.context.monitorActiveJob_();
  assert.equal(h.dispatchCount(), 1); assert.equal(h.context.findJob_(id).state, 'failed');
});
test('transient startup failure waits for runner termination before one retry', () => {
  const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
  const {job_id: id} = h.context.scheduledDailyCollection_();
  h.post({action: 'startup_fail', job_id: id, execution: '100:1', code: 'TIMEOUT'});
  h.context.uiRequest('/api/state');
  assert.equal(h.props.get('STARTUP_RETRY_JOB_ID'), id);
  h.githubRun({id: 100, status: 'in_progress'}); h.context.monitorActiveJob_();
  assert.equal(h.dispatchCount(), 1);
  h.githubRun({id: 100, status: 'completed', conclusion: 'failure'}); h.context.monitorActiveJob_();
  assert.equal(h.dispatchCount(), 2); assert.equal(h.props.get('STARTUP_RETRY_JOB_ID'), undefined);
});
test('authorization failure, cancellation and apparent success are not retried', () => {
  for (const code of ['AUTH_REJECTED', 'HTTP_401', 'HTTP_403', 'TLS_ERROR']) {
    const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
    const {job_id: id} = h.context.scheduledDailyCollection_();
    h.post({action: 'startup_fail', job_id: id, execution: '100:1', code});
    h.githubRun({id: 100, status: 'completed', conclusion: 'failure'}); h.context.monitorActiveJob_();
    assert.equal(h.dispatchCount(), 1); assert.equal(h.props.get('STARTUP_RETRY_JOB_ID'), undefined);
  }
  for (const conclusion of ['cancelled', 'success']) {
    const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
    const {job_id: id} = h.context.scheduledDailyCollection_();
    h.githubRun({id: 100, display_title: 'Camping job ' + id, status: 'completed', conclusion});
    h.context.monitorActiveJob_(); assert.equal(h.dispatchCount(), 1);
  }
});
test('new manual job cancels pending startup recovery', () => {
  const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
  const {job_id: id} = h.context.scheduledDailyCollection_();
  h.post({action: 'startup_fail', job_id: id, execution: '100:1', code: 'TIMEOUT'});
  h.start(); assert.equal(h.props.get('STARTUP_RETRY_JOB_ID'), undefined);
  h.githubRun({id: 100, status: 'completed', conclusion: 'failure'}); h.context.monitorActiveJob_();
  assert.equal(h.dispatchCount(), 2);
});
test('monitor respects stop and published snapshots even if GitHub failed afterward', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  const old = h.context.findJob_(id);
  h.action(id, lease, 'commit', commitPayload(h)); h.context.saveJob_(old); h.props.set('ACTIVE_JOB_ID', id);
  h.githubRun({id: 100, status: 'completed', conclusion: 'failure'});
  const pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.context.monitorActiveJob_();
  assert.equal(h.context.findJob_(id).state, 'issues');
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.props.has('ACTIVE_JOB_ID'), false);
});
test('a previously opened review dialog also saves without starting a collection', () => {
  const h = harness(), id = requestId();
  const payload = {revision: h.state.revision, collect_after: true, date: '2026-09-27', decisions: []};
  assert.equal(h.context.uiRequest('/api/approve-review', payload, id).ok, true);
  const claim = h.claim(id);
  assert.equal(claim.ok, true);
  assert.equal(claim.value.job.kind, 'approve-review');
  assert.equal(claim.value.job.payload.collect_after, false);
  assert.equal(h.dispatchInputs[0].needs_browser, 'false');
  assert.equal(h.dispatchCount(), 1);
});
test('a batch dispatch requires a saved active review and an explicit selection', () => {
  const h = harness();
  const key = h.state.entries[0].key;
  const payload = {revision: h.state.revision, kind: 'collect', keys: [key], review_batch: true, change_review: true};
  const start = extra => h.context.uiRequest('/api/start', {...payload, ...extra}, requestId());
  const stateFile = h.files.get(h.context.current_().files['state.json']);
  const publish = flags => stateFile.setContent(JSON.stringify({...h.state, entries: [{...h.state.entries[0], ...flags}]}));
  publish({pending_collection: true});
  assert.equal(start().ok, false);
  publish({review_recollection_pending: true, archived: true});
  assert.equal(start().ok, false);
  publish({review_recollection_pending: true});
  assert.equal(start({all: true}).ok, false);
  assert.equal(h.dispatchCount(), 0);
  assert.equal(start().ok, true);
  assert.equal(h.dispatchInputs[0].needs_browser, 'true');
});
test('all outstanding reviews is distinct from a saved-only batch and from collecting every entry', () => {
  const h = harness();
  const file = h.files.get(h.context.current_().files['state.json']);
  const entry = h.state.entries[0];
  const put = (entries) => file.setContent(JSON.stringify({...h.state, entries}));
  const payload = {kind:'collect', revision:h.state.revision, review_all:true, change_review:true, all:false, keys:[]};
  const start = extra => h.context.uiRequest('/api/start', {...payload, ...extra}, requestId());
  put([{...entry, review_kind:null}, {...entry, key:'b'.repeat(20), archived:true, review_kind:'source'}]);
  assert.equal(start().ok, false);
  put([{...entry, review_kind:'source'}]);
  assert.equal(start({all:true}).ok, false);
  assert.equal(start({review_batch:true}).ok, false);
  assert.equal(h.dispatchCount(), 0);
  assert.equal(start().ok, true);
  assert.equal(h.dispatchCount(), 1);
});
test('bulk company actions require complete current groups and use the matching worker', () => {
  const a = 'a'.repeat(20), b = 'b'.repeat(20), c = 'c'.repeat(20);
  for (const [route, mode, extra] of [['/api/hold', 'hold', {held:true}], ['/api/hold', 'hold', {held:false}],
    ['/api/archive', 'archive', {archived:true}], ['/api/start', 'collect', {kind:'collect'}]]) {
    const h = harness(), file = h.files.get(h.context.current_().files['state.json']);
    file.setContent(JSON.stringify({...h.state, entries: [{key:a, company_id:'first'}, {key:b, company_id:'first'},
      {key:'x'.repeat(20), company_id:'first', archived:true}, {key:c, company_id:'other'}]}));
    const payload = {company_scope:true, revision:h.state.revision, keys:[a,b], ...extra};
    const send = (changes, id = requestId()) => h.context.uiRequest(route, {...payload, ...changes}, id);
    for (const changes of [{keys:[]}, {keys:[a]}, {keys:[a,c]}, {keys:[a,a,b]}, {keys:[a,b,'gone']},
                           {all:true}, {review_batch:true}, {revision:'stale'}]) assert.equal(send(changes).ok, false);
    if (mode === 'hold') assert.equal(send({held:'true'}).ok, false);
    if (mode === 'archive') assert.equal(send({archived:false}).ok, false);
    h.setEmail('reader@example.com'); assert.equal(send({}).ok, false); h.setEmail('owner@example.com');
    assert.equal(h.dispatchCount(), 0);
    const id = requestId();
    assert.equal(send({},id).ok, true); assert.equal(send({},id).ok, true);
    assert.equal(h.dispatchCount(), 1);
    assert.equal(h.claim(id).value.job.kind, mode);
    assert.equal(h.dispatchInputs[0].needs_browser, mode === 'collect' ? 'true' : 'false');
  }
});
test('held companies are excluded from manual, saved-review and scheduled collections', () => {
  const h = harness(), file = h.files.get(h.context.current_().files['state.json']);
  const key = h.state.entries[0].key, entry = {key, company_id:'held', held:true, review_kind:'source',
    review_recollection_pending:true};
  const put = entries => file.setContent(JSON.stringify({...h.state, entries}));
  put([entry]);
  const send = payload => h.context.uiRequest('/api/start', {revision:h.state.revision, kind:'collect', ...payload}, requestId());
  for (const payload of [{keys:[key]}, {keys:[key],company_scope:true}, {kind:'scan',keys:[key]}, {all:true},
                         {review_all:true}, {keys:[key],review_batch:true}]) assert.equal(send(payload).ok, false);
  h.setClock('2026-12-06T22:00:00+09:00');
  h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 0);
  put([entry, {key:'c'.repeat(20), company_id:'active'}]);
  const result = h.context.scheduledDailyCollection_();
  assert.equal(h.claim(result.job_id).value.job.payload.all, true);
  assert.equal(h.dispatchCount(), 1);
});
test('business refresh is owner and revision protected, with one authenticated job', () => {
  const h = harness(), revision = h.context.uiRequest('/api/state').value.revision;
  h.setEmail('not-owner@example.com');
  assert.equal(h.context.uiRequest('/api/business-refresh',{revision},requestId()).ok,false);
  h.setEmail('owner@example.com');
  assert.equal(h.context.uiRequest('/api/business-refresh',{revision:'old'},requestId()).ok,false);
  const id = requestId(), payload = {revision,date:'2026-11-15'};
  assert.equal(h.context.uiRequest('/api/business-refresh',payload,id).ok,true);
  assert.equal(h.context.uiRequest('/api/business-refresh',payload,id).ok,true);
  assert.equal(h.dispatchCount(),1);
  assert.equal(h.claim(id).value.job.kind,'business-refresh');
});
test('review approval never uses the manual revision bypass', () => {
  const h = harness();
  const response = h.context.uiRequest('/api/approve-review', {revision: 'old', force_manual: true,
    edits: [{room_authority: 'manual'}]}, requestId());
  assert.equal(response.ok, false);
  assert.equal(h.dispatchCount(), 0);
});
test('explicit manual edits can dispatch against a newer DB without bypassing owner checks', () => {
  const h = harness();
  const payload = {revision: 'old', force_manual: true, edits: [{key: 'a'.repeat(20), room_authority: 'manual', rooms: ['A-1']}]};
  h.setEmail('not-owner@example.com');
  assert.equal(h.context.uiRequest('/api/apply', payload, requestId()).ok, false);
  assert.equal(h.dispatchCount(), 0);
  h.setEmail('owner@example.com');
  assert.equal(h.context.uiRequest('/api/apply', payload, requestId()).ok, true);
  assert.equal(h.dispatchCount(), 1);
});
test('automatic and mixed stale edits cannot use manual force', () => {
  const h = harness();
  for (const edits of [[], [{room_authority: 'auto'}], [{room_authority: 'manual'}, {}]]) {
    assert.equal(h.context.uiRequest('/api/apply', {revision: 'old', force_manual: true, edits}, requestId()).ok, false);
  }
  assert.equal(h.dispatchCount(), 0);
});
test('desk batches use a stable request ID and can never dispatch a collection or force a revision', () => {
  const h = harness(), id = requestId(), key = h.state.entries[0].key;
  const payload = {desk_batch:true, desk_request_id:id, collect_after:false, review_edit:true,
    revision:h.state.revision, edits:[{key,room_authority:'manual'}], source_approvals:[]};
  assert.equal(h.context.uiRequest('/api/job',{id}).value.state, 'idle');
  assert.equal(h.context.uiRequest('/api/apply',payload,requestId()).ok,false);
  assert.equal(h.context.uiRequest('/api/apply',{...payload,collect_after:true},id).ok,false);
  assert.equal(h.context.uiRequest('/api/apply',{...payload,force_manual:true},id).ok,false);
  assert.equal(h.context.uiRequest('/api/apply',{...payload,revision:'expired'},id).ok,false);
  assert.equal(h.dispatchCount(),0);
  assert.equal(h.context.uiRequest('/api/apply',payload,id).value.job_id,id);
  assert.equal(h.context.uiRequest('/api/apply',payload,id).value.job_id,id);
  assert.equal(h.dispatchCount(),1);
  assert.equal(h.claim(id).value.job.payload.collect_after,false);
});
test('manual force cannot start over another active job', () => {
  const h = harness();
  h.start();
  assert.equal(h.context.uiRequest('/api/apply', {revision: 'old', force_manual: true,
    edits: [{room_authority: 'manual', rooms: ['A-1']}]}, requestId()).ok, false);
  assert.equal(h.dispatchCount(), 1);
});
test('unchanged idle polling does not reread Drive history or snapshots', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  h.action(id, lease, 'commit', commitPayload(h));
  const initial = h.context.uiRequest('/api/state').value;
  h.reads.length = 0;
  const next = h.context.uiRequest('/api/state', {manifest: initial.manifest, jobs_key: initial.jobs_key}).value;
  assert.equal(next.jobs, undefined);
  assert.equal(next.job.id, id);
  assert.equal(next.job.remote_log, true);
  assert.equal(next.job.logs, undefined);
  assert.equal(h.reads.length, 0);
});
test('the cloud UI reports the published collector version across cached refreshes', () => {
  const h = harness(), file = h.files.get(h.context.current_().files['state.json']);
  file.setContent(JSON.stringify({...h.state, version: '2.12.3'}));
  const first = h.context.uiRequest('/api/state').value;
  assert.equal(first.version, '2.12.3');
  const cached = h.context.uiRequest('/api/state', {manifest:first.manifest, jobs_key:first.jobs_key}).value;
  assert.equal(cached.not_modified, true);
  assert.equal(cached.version, undefined);
});
test('compact editor projection keeps identity and removes large raw page text', () => {
  const h = harness();
  const value = h.context.compactState_({entries: [{item_groups: {room: [
    {itemKey: 'one', title: 'A-1', decision: 'room', reason: 'room', mode: 'auto', text: 'large private page text'}]}}]});
  assert.equal(value.entries[0].item_groups.room[0].text, undefined);
  assert.equal(value.entries[0].item_groups.room[0].itemKey, 'one');
});
test('initial view loads one recent job and full history remains available on demand', () => {
  const h = harness();
  for (let n = 0; n < 3; n++) {
    const {id} = h.start(), lease = h.claim(id).value.lease;
    h.action(id, lease, 'fail', {message: 'fixture'});
  }
  assert.equal(h.context.uiRequest('/api/state').value.jobs.length, 1);
  assert.equal(h.context.uiRequest('/api/jobs').value.jobs.length, 3);
});
test('owner identity is required even on anonymous deployment', () => {
  const h = harness();
  for (const email of ['', 'someone@example.com']) {
    h.setEmail(email);
    assert.equal(h.context.uiRequest('/api/state').ok, false);
    assert.match(h.context.doGet().text, /로그인/);
    assert.throws(() => h.context.setup());
  }
});
test('setup is idempotent and does not replace existing data', () => {
  const h = harness(), before = h.props.get('CURRENT_MANIFEST_ID');
  h.context.setup(); assert.equal(h.props.get('CURRENT_MANIFEST_ID'), before);
});
test('old revisions and invalid selections cannot enqueue work', () => {
  const h = harness();
  assert.equal(h.context.uiRequest('/api/start', {kind: 'collect', revision: 'old', all: true}, requestId()).ok, false);
  assert.equal(h.context.uiRequest('/api/start', {kind: 'collect', revision: h.state.revision, keys: ['bad']}, requestId()).ok, false);
  assert.equal(h.dispatchCount(), 0);
});
test('one active job and idempotent dispatch', () => {
  const h = harness(), first = h.start();
  assert.equal(first.result.ok, true);
  assert.equal(h.start().result.ok, false);
  assert.equal(h.context.uiRequest('/api/start', first.payload, first.id).ok, true);
  assert.equal(h.dispatchCount(), 1);
});
test('GitHub authorization failure records failure without changing data', () => {
  const h = harness(), pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.dispatchCode(403); assert.equal(h.start().result.ok, false);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.props.has('ACTIVE_JOB_ID'), false);
});
test('tampered, expired and replayed HMAC envelopes rejected', () => {
  const h = harness(), {id} = h.start();
  const body = h.env({action: 'claim', job_id: id, execution: '100:1'});
  assert.equal(h.postEnvelope({...body, signature: '0'.repeat(64)}).ok, false);
  assert.equal(h.postEnvelope({...body, timestamp: 1}).ok, false);
  assert.equal(h.postEnvelope(body).ok, true);
  assert.equal(h.postEnvelope(body).ok, false);
});
test('claim retry works but another execution cannot take the lease', () => {
  const h = harness(), {id} = h.start(), claim = h.claim(id);
  assert.equal(h.claim(id).value.lease, claim.value.lease);
  assert.equal(h.post({action: 'claim', job_id: id, execution: '101:1'}).ok, false);
  assert.equal(h.action(id, 'bad-lease', 'progress').ok, false);
});
test('queued stop never launches collection', () => {
  const h = harness(), {id} = h.start();
  assert.equal(h.context.uiRequest('/api/stop', {}).ok, true);
  assert.equal(h.claim(id).value.terminal, true);
});
test('running stop reaches worker heartbeat', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  h.context.uiRequest('/api/stop', {});
  assert.equal(h.action(id, lease, 'progress').value.stopRequested, true);
});
function commitPayload(h) {
  return {bundle: h.bundle.toString('base64'), sha256: sha(h.bundle), response: {keys: ['a'.repeat(20)]},
    progress: {id: 'local-worker-id', state: 'issues', message: '확인 필요 1건', completed: 1, total: 1}};
}
test('commit verifies hash and publishes only complete snapshots', () => {
  const h = harness(), pointer = h.props.get('CURRENT_MANIFEST_ID'), {id} = h.start(), lease = h.claim(id).value.lease;
  const input = commitPayload(h);
  assert.equal(h.action(id, lease, 'commit', {...input, sha256: '0'.repeat(64)}).ok, false);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.action(id, lease, 'commit', input).value.saved, true);
  assert.notEqual(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.context.uiRequest('/api/state').value.job.state, 'issues');
});
test('lost completion response is idempotent, not a recollection', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  assert.equal(h.action(id, lease, 'commit', commitPayload(h)).ok, true);
  const pointer = h.props.get('CURRENT_MANIFEST_ID');
  assert.equal(h.action(id, lease, 'commit', commitPayload(h)).value.saved, true);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(h.claim(id).value.terminal, true);
});
test('daily review numbers appear only after publication and survive later manual jobs', () => {
  const h = harness(); h.setClock('2026-11-16T22:00:00+09:00');
  const {job_id: id} = h.context.scheduledDailyCollection_(), lease = h.claim(id).value.lease;
  const base = commitPayload(h);
  const report = {pending: 7, auto_handled: 4, needs_action: 2, collection_failed: 1, new: 3};
  const progress = {...base.progress, change_review: {...report, raw_room_details: 'private fixture'}};
  h.action(id, lease, 'progress', {progress});
  assert.equal(h.context.uiRequest('/api/state').value.daily_review_job.change_review, null);
  h.failCreate(true);
  assert.equal(h.action(id, lease, 'commit', {...base, progress}).ok, false);
  assert.equal(h.context.uiRequest('/api/state').value.daily_review_job.change_review, null);
  h.failCreate(false);
  const priorJob = h.context.findJob_(id);
  assert.equal(h.action(id, lease, 'commit', {...base, progress}).value.saved, true);
  h.context.saveJob_(priorJob); h.props.set('ACTIVE_JOB_ID', id);
  assert.deepEqual({...h.context.uiRequest('/api/state').value.daily_review_job.change_review}, report);
  h.start();
  const changed = h.context.uiRequest('/api/state').value;
  assert.notEqual(changed.job.id, id); assert.equal(changed.job.change_review_requested, false);
  assert.equal(changed.daily_review_job.id, id);
  assert.deepEqual({...changed.daily_review_job.change_review}, report);
  const history = h.context.uiRequest('/api/jobs').value.jobs.find(row => row.id === id);
  assert.deepEqual({...history.change_review}, report); assert.equal(history.logs, undefined);
  assert.equal(history.scheduled_date, '2026-11-16');
});
test('unpublished worker failures expose observed failed rows without claiming successful DB changes', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  const progress = {state:'failed',change_review:{pending:5,auto_handled:3,needs_action:1,collection_failed:1,new:2}};
  h.action(id, lease, 'progress', {progress});
  assert.equal(h.context.uiRequest('/api/job', {id}).value.unpublished_review, null);
  h.action(id, lease, 'fail', {message:'검증 저장 실패'});
  const job = h.context.uiRequest('/api/job', {id}).value;
  assert.equal(job.change_review, null);
  assert.deepEqual({...job.unpublished_review}, {pending:5, collection_failed:1});
});
test('missing or inconsistent worker review counts preserve the snapshot without reporting invented totals', () => {
  const h = harness();
  for (const invalid of [undefined, {}, {pending: 1,auto_handled: 2,needs_action: 0,collection_failed: 0,new: 0}]) {
    const {id} = h.start(), lease = h.claim(id).value.lease, input = commitPayload(h);
    input.progress.change_review = invalid;
    assert.equal(h.action(id, lease, 'commit', input).value.saved, true);
    assert.equal(h.context.uiRequest('/api/job', {id}).value.change_review, null);
  }
});
test('Drive outage before publication preserves canonical pointer', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease, pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.failCreate(true);
  assert.equal(h.action(id, lease, 'commit', commitPayload(h)).ok, false);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});
test('crash after publication recovers outcome without replacing cloud job ID', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  // Simulate the narrower crash: canonical manifest already published, job remains running.
  const old = h.context.findJob_(id);
  h.action(id, lease, 'commit', commitPayload(h));
  h.context.saveJob_(old);
  h.props.set('ACTIVE_JOB_ID', id);
  const state = h.context.uiRequest('/api/state').value;
  assert.equal(state.job.id, id);
  assert.equal(state.job.state, 'issues');
  assert.equal(state.busy, false);
});

test('an empty active job is fenced during the grace period and unrelated owner operations recover afterward', () => {
  const h = harness(), pointer = h.props.get('CURRENT_MANIFEST_ID');
  const previous = h.start().id;
  h.action(previous, h.claim(previous).value.lease, 'fail', {message: '이전 작업 기록'});
  const {id, payload} = h.start(), file = storedJobFile(h, id);
  file.setContent('');
  h.props.set('STARTUP_RETRY_JOB_ID', id);
  h.props.set('LAST_DAILY_COLLECTION_JOB_ID', id);
  h.props.set('DAILY_COLLECTION_DATE', '2026-09-11');
  const fresh = h.context.uiRequest('/api/state').value;
  assert.equal(fresh.busy, true); assert.equal(fresh.job.id, id);
  assert.equal(h.claim(id).code, 'SERVICE_TEMPORARY');
  assert.equal(h.start().result.ok, false);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), id);

  h.advance(121000);
  const claim = h.claim(id);
  assert.equal(claim.code, 'JOB_RECORD_EMPTY'); assert.equal(claim.stage, 'load_job');
  assert.equal(claim.retryable, false);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), id, 'closed worker requests do not alter authority');
  const recovered = h.context.uiRequest('/api/state').value;
  assert.equal(recovered.busy, false); assert.equal(recovered.job.id, id);
  assert.equal(recovered.job.state, 'interrupted'); assert.equal(recovered.job.job_record_unavailable, true);
  assert.equal(recovered.daily_review_job.id, id); assert.equal(recovered.daily_review_job.scheduled_date, '2026-09-11');
  assert.equal(h.props.has('ACTIVE_JOB_ID'), false); assert.equal(h.props.has('STARTUP_RETRY_JOB_ID'), false);
  assert.deepEqual(Array.from(h.context.uiRequest('/api/jobs').value.jobs, job => job.id), [id, previous]);
  assert.equal(h.context.uiRequest('/api/job', {id}).value.job_record_unavailable, true);
  assert.equal(h.context.uiRequest('/api/start', payload, id).ok, false);
  const next = h.start();
  assert.equal(next.result.ok, true);
  assert.equal(h.claim(next.id).ok, true);
  assert.equal(h.claim(id).code, 'JOB_RECORD_EMPTY');
  assert.equal(h.props.get('ACTIVE_JOB_ID'), next.id);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(file.getSize(), 0); assert.equal(h.dispatchCount(), 3);
});

test('a brief zero-byte observation or ambiguous record never releases a live job', () => {
  const h = harness(), {id} = h.start(), file = storedJobFile(h, id);
  const blob = file.getBlob.bind(file), size = file.getSize.bind(file);
  h.advance(121000);
  let readCount = 0;
  file.getBlob = () => ++readCount === 1 ? {getDataAsString: () => ''} : blob();
  file.getSize = () => 0;
  assert.equal(h.context.uiRequest('/api/state').value.busy, true);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), id);
  assert.equal(h.start().result.ok, false);
  file.getSize = size;
  file.getBlob = () => {throw new Error('Drive temporarily unavailable');};
  assert.equal(h.claim(id).code, 'SERVICE_TEMPORARY');
  assert.throws(() => h.context.monitorActiveJob_(), /temporarily unavailable/);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), id);
  file.getBlob = blob;
  file.setContent('{invalid');
  assert.equal(h.claim(id).code, 'JOB_RECORD_INVALID');
  assert.equal(h.context.uiRequest('/api/state').value.busy, true);
  assert.equal(h.start().result.ok, false);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), id);
});

test('recent or scheduled unreadable history is isolated from a healthy live job', () => {
  const h = harness();
  h.setClock('2026-10-08T22:00:00+09:00');
  const {job_id: old} = h.context.scheduledDailyCollection_();
  h.action(old, h.claim(old).value.lease, 'fail', {message:'테스트 종료'});
  storedJobFile(h, old).setContent('');
  h.advance(121000);
  const newJob = h.start();
  assert.equal(newJob.result.ok, true); assert.equal(h.claim(newJob.id).ok, true);
  const state = h.context.uiRequest('/api/state').value;
  assert.equal(state.busy, true); assert.equal(state.job.id, newJob.id);
  assert.equal(state.daily_review_job.id, old); assert.equal(state.daily_review_job.job_record_unavailable, true);
  assert.equal(state.daily_review_job.scheduled_date, '2026-10-08');
  assert.equal(h.context.uiRequest('/api/jobs').value.jobs[1].job_record_unavailable, true);
  assert.equal(h.props.get('ACTIVE_JOB_ID'), newJob.id);
});

test('an empty prior record permits an official next-day job without recreating the scheduled ID', () => {
  const h = harness(), pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.setClock('2026-10-08T22:00:00+09:00');
  const {job_id: old} = h.context.scheduledDailyCollection_();
  storedJobFile(h, old).setContent('');
  h.props.delete('DAILY_COLLECTION_DATE');
  h.advance(121000);
  h.context.scheduledDailyCollection_();
  assert.equal(h.dispatchCount(), 1); assert.equal(h.props.get('DAILY_COLLECTION_DATE'), undefined);
  h.setClock('2026-10-09T22:00:00+09:00');
  const next = h.context.scheduledDailyCollection_();
  assert.ok(next.job_id && next.job_id !== old);
  assert.equal(h.dispatchCount(), 2); assert.equal(h.claim(next.job_id).ok, true);
  assert.equal(storedJobFile(h, old).getSize(), 0);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});

test('the scheduled trigger can start a separate job after confirming an empty earlier record', () => {
  const h = harness(), pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.setClock('2026-10-08T21:55:00+09:00');
  const {id: old} = h.start(), lease = h.claim(old).value.lease;
  const file = storedJobFile(h, old), oldRecord = file.getBlob().getDataAsString();
  file.setContent('');
  h.setClock('2026-10-08T22:00:00+09:00');
  const next = h.context.scheduledDailyCollection_();
  assert.ok(next.job_id && next.job_id !== old);
  assert.equal(h.dispatchCount(), 2); assert.equal(h.claim(next.job_id).ok, true);
  assert.equal(file.getSize(), 0);

  // Even an externally restored job can no longer publish under an earlier lease.
  file.setContent(oldRecord);
  const priorCommit = h.action(old, lease, 'commit', commitPayload(h));
  assert.ok(['JOB_NOT_ACTIVE', 'INVALID_LEASE'].includes(priorCommit.code));
  assert.equal(h.props.get('ACTIVE_JOB_ID'), next.job_id);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});

test('published manifest supplies outcome for an empty job without reconstructing lease or job payload', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  const commit = commitPayload(h);
  assert.equal(h.action(id, lease, 'commit', commit).value.saved, true);
  const pointer = h.props.get('CURRENT_MANIFEST_ID');
  const file = storedJobFile(h, id);
  file.setContent('');
  h.props.set('ACTIVE_JOB_ID', id);
  h.advance(121000);
  const status = h.context.uiRequest('/api/state').value.job;
  assert.equal(status.state, commit.progress.state);
  assert.equal(status.completed, commit.progress.completed);
  assert.equal(status.job_record_unavailable, true);
  assert.equal(h.context.uiRequest('/api/job', {id}).value.state, commit.progress.state);
  assert.equal(h.claim(id).code, 'JOB_RECORD_EMPTY');
  assert.equal(h.action(id, lease, 'commit', commit).code, 'JOB_RECORD_EMPTY');
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
  assert.equal(file.getSize(), 0);
});

test('cloud state retains approved aliases with product ID while omitting raw page content', () => {
  const h = harness(), manifest = h.context.current_();
  const room = {itemKey:'product:/booking/3/bizes/123/items/456', title:'출처 A-2', decision:'room',
    reason:'사용자가 객실로 확인한 상품', mode:'include', room_name:'저장 별칭', target_key:'a'.repeat(20)};
  h.files.get(manifest.files['state.json']).setContent(JSON.stringify({...h.state, entries:[{
    ...h.state.entries[0], item_groups:{room:[{...room, text:'private text', itemUrl:'private URL'}]},
  }]}));
  const state = h.context.uiRequest('/api/state').value;
  assert.deepEqual({...state.entries[0].item_groups.room[0]}, room);
});

test('missing heartbeat invalidates late worker commits', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease, pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.advance(6 * 60 * 1000);
  assert.equal(h.context.uiRequest('/api/state').value.job.state, 'interrupted');
  assert.equal(h.action(id, lease, 'commit', commitPayload(h)).ok, false);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});
test('failed job keeps prior result and reports the failure', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease, pointer = h.props.get('CURRENT_MANIFEST_ID');
  h.action(id, lease, 'fail', {message: '수집기 오류'});
  const state = h.context.uiRequest('/api/state').value;
  assert.equal(state.job.state, 'failed'); assert.equal(state.job.message, '수집기 오류');
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), pointer);
});
test('unchanged snapshots do not resend the entire catalog', () => {
  const h = harness();
  const initial = h.context.uiRequest('/api/state').value;
  const next = h.context.uiRequest('/api/state', {manifest: initial.manifest}).value;
  assert.equal(next.not_modified, true);
  assert.equal(next.entries, undefined);
  assert.equal(next.manifest, initial.manifest);
});
test('history list is compact and details are loaded separately', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  h.action(id, lease, 'progress', {progress: {logs: [{time: '2026-09-11T09:00:00', text: 'test progress'}]}});
  const state = h.context.uiRequest('/api/state').value;
  assert.equal(state.jobs[0].logs, undefined);
  assert.equal(state.jobs[0].remote_log, true);
  assert.equal(h.context.uiRequest('/api/job', {id}).value.logs.length, 1);
});
test('lock contention is retryable and cannot grant a lease', () => {
  const h = harness(), {id} = h.start();
  h.lockBusy(true);
  const result = h.claim(id);
  assert.equal(result.code, 'BUSY'); assert.equal(result.retryable, true);
  assert.equal(h.context.findJob_(id).lease, undefined);
  h.lockBusy(false);
  assert.equal(h.claim(id).ok, true);
});
test('authentication and lease failures remain non-retryable', () => {
  const h = harness(), {id} = h.start();
  const env = h.env({action: 'claim', job_id: id, execution: '100:1'});
  const denied = h.postEnvelope({...env, signature: '0'.repeat(64)});
  assert.equal(denied.code, 'AUTH_REJECTED'); assert.equal(denied.retryable, false);
  h.claim(id);
  const wrongLease = h.action(id, 'bad-lease', 'progress');
  assert.equal(wrongLease.code, 'INVALID_LEASE'); assert.equal(wrongLease.retryable, false);
});
test('temporary Drive failure retries commit without replacing old data', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  const before = h.props.get('CURRENT_MANIFEST_ID');
  h.failCreate('Service unavailable: try again later');
  const failed = h.action(id, lease, 'commit', commitPayload(h));
  assert.equal(failed.code, 'SERVICE_TEMPORARY'); assert.equal(failed.retryable, true);
  assert.equal(failed.stage, 'store_bundle');
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'), before);
  h.failCreate(false);
  assert.equal(h.action(id, lease, 'commit', commitPayload(h)).value.saved, true);
});
test('unexpected errors have a safe reference without leaking exception text', () => {
  const h = harness(), {id} = h.start(), lease = h.claim(id).value.lease;
  h.failCreate('private-user-data-do-not-log');
  const result = h.action(id, lease, 'commit', commitPayload(h));
  assert.equal(result.code, 'INTERNAL_ERROR'); assert.equal(result.retryable, false);
  assert.ok(result.reference);
  assert.doesNotMatch(JSON.stringify([result, h.errors]), /private-user-data-do-not-log|test-only-secret/);
});
test('large read-only snapshots and history are read outside the worker lock', () => {
  const h = harness();
  h.reads.length = 0;
  assert.equal(h.context.uiRequest('/api/state').ok, true);
  const stateReads = h.reads.filter(r => r.name === 'state.json');
  assert.ok(stateReads.length); assert.ok(stateReads.every(r => !r.locked));
  h.lockBusy(true);
  assert.equal(h.context.uiRequest('/api/history?key=' + 'a'.repeat(20)).ok, true);
});
function legacyClosedSource() {
  const day = '2026-12-06', checked = '2026-12-06T12:55:04';
  const path = n => '/booking/3/bizes/12/items/' + n;
  const checks = [1,2].map(n => ({room:'객실 '+n, matched:true, identity_item_key:'product:'+path(n),
    source_url:'https://m.booking.naver.com'+path(n)+'?startDate='+day+'&endDate=2026-12-07',
    availability_state:n === 1 ? 'closed' : 'available', sale_confirmed:false, price_amount:n === 1 ? null : 75000}));
  const cards = checks.map((c,i) => ({schemaVersion:3, unitEvidence:true, overnightEvidence:true, title:c.room,
    text:'객실 안내', itemKey:c.identity_item_key, itemUrl:c.source_url, statusLabels:i ? [] : ['예약 마감'],
    availabilityState:c.availability_state, availabilityEvidence:!!i}));
  const entry = {company_id:'c', rooms:checks.map(c=>c.room), items_checked_at:checked,
    result:{date:day, checked_at:checked, inventory_verified:true, status:'예약마감 관측 · 실제 매진 미확인',
      room_checks:checks, raw_observation:{closed:1,total:2,confirmed_sold:0}}};
  const catalog = {checked_at:checked,snapshot:{strictRoomCards:true,listingStable:true,occupancy_evidence:'verified',
    checkin_date:day,roomCards:cards}};
  return {entry,catalog,cards,checks};
}
test('a saved stable dated list can restore unmarked registered rooms without changing the source', () => {
  const h=harness(), day='2026-12-06', next='2026-12-07', owner='37755291';
  const key='b'.repeat(20), checked=day+'T21:01:03', merchant='/booking/3/bizes/870502';
  const job={id:'saved',kind:'collect',state:'issues',date:day,total:1,completed:1,result_saved:true,
    started_at:day+'T21:00:00',finished_at:day+'T21:10:00'};
  function project(change) {
    const item=merchant+'/items/4951886', id='product:'+item;
    const url='https://m.booking.naver.com'+item+'?startDate='+day+'&endDate='+next;
    const card={schemaVersion:3,unitEvidence:true,overnightEvidence:true,itemKey:id,itemUrl:url,title:'오페라 1',
      text:'오페라 1\n글램핑, 기준 2인\n최소 1박',availabilityState:'unknown',statusLabels:[]};
    const check={room:card.title,matched:false,identity_item_key:id,source_url:url,availability_state:'unknown'};
    const snap={checkin_date:day,occupancy_evidence:'verified',strictRoomCards:true,listingStable:true,roomCards:[card],
      selectedSaleSource:{company_id:owner,merchant_path:merchant,date:day,url:'https://m.place.naver.com/accommodation/'+owner+
        '/room?level=top&guest=2&checkin=20261206&checkout=20261207'}};
    const result={status:'객실명 매칭 실패',date:day,checked_at:checked,selected_day_sales:null,stale:true,
      fingerprint:'fp',rules_revision:'rules',review_recollection_token:'token',room_checks:[check]};
    const entry={key,company_id:owner,rules_revision:'rules',review_recollection_pending:true,review_recollection_attempted:true,
      review_identity_attempted:true,rooms:[card.title],result,item_groups:{room:[{itemKey:id,mode:'include'}]}};
    const state={entries:[entry],job,jobs:[job]}, work={jobs:[job],results:{[key]:{...result}},room_bindings:{[key]:{'오페라1':id}},
      dated_sources:{[owner]:{checked_at:checked,snapshot:snap}}};
    if (change) change({card,check,snap,entry,work,owner,key});
    const text=JSON.stringify(work), file=h.files.get(h.context.current_().files['workspace.json']);
    file.setContent(text);
    h.context.restoreLegacyBookingLabels_(state,file.id,job);
    assert.equal(file.getBlob().getDataAsString('UTF-8'),text);
    return entry.result.selected_day_sales;
  }
  const ok=project(); assert.equal(ok.reserved,0);assert.equal(ok.total,1);assert.equal(ok.inferred_available,1);assert.equal(ok.revenue,0);
  for (const mutate of [
    f=>f.snap.roomCards=[], f=>f.snap.listingStable=false, f=>f.snap.availabilityNotice='cutoff',
    f=>f.snap.occupancy_evidence='unknown', f=>f.snap.selectedSaleSource.date=next, f=>f.snap.selectedSaleSource.company_id='37755292',
    f=>f.snap.roomCards.push({...f.card,itemKey:'product:/booking/3/bizes/99999/items/1'}), f=>f.card.bookingDisabled=true,
    f=>f.card.statusLabels=['휴무'], f=>f.card.text+='\n최소 2박', f=>f.work.results[key].fingerprint='different',
    f=>f.work.results[key].review_recollection_token='older', f=>f.entry.review_recollection_attempted=false,
    f=>f.entry.result.status='오류: 접속 차단', f=>f.work.dated_sources[owner].checked_at=day+'T20:00:00',
    f=>f.work.room_bindings[key]={}, f=>f.check.source_url=f.check.source_url.replace(day,'2026-12-05')
  ]) assert.equal(project(mutate),null,String(mutate));
});
test('selected-day legacy close proofs hydrate from the same manifest once and leave saved prices and source files unchanged', () => {
  const h=harness(), manifest=h.context.current_(), id=h.props.get('CURRENT_MANIFEST_ID');
  const f=legacyClosedSource();
  const source=h.files.get(manifest.files['workspace.json']), db=h.files.get(manifest.files['state.json']);
  const original=JSON.stringify({...h.state,entries:[f.entry]});
  db.setContent(original); source.setContent(JSON.stringify({catalogs:{c:f.catalog}}));
  h.reads.length=0;
  const response=h.context.uiRequest('/api/state');
  assert.equal(response.ok,true);
  const row=response.value.entries[0], r=row.result;
  assert.equal(r.room_checks[0].sale_confirmed,true);
  assert.equal(r.room_checks[0].sale_basis,'booking_closed');
  assert.deepEqual([...r.room_checks[0].source_status_labels],['예약마감']);
  assert.equal(r.room_checks[1].sale_confirmed,false);
  assert.deepEqual(JSON.parse(JSON.stringify(r.reservation_fact)),{reserved:1,total:2,revenue:null,price_basis:'ledger'});
  assert.equal(r.raw_observation.confirmed_sold,1);assert.equal(row.review_reason_type,'pricing');
  assert.equal(r.room_checks[0].price_amount,null);assert.equal(r.room_checks[1].price_amount,75000);
  assert.equal(r.booking_labels_revalidated,true);
  assert.deepEqual(h.reads.filter(s=>s.name==='workspace.json'),[{name:'workspace.json',locked:false}]);
  assert.equal(db.getBlob().getDataAsString('UTF-8'),original);
  h.reads.length=0; assert.equal(h.context.uiRequest('/api/state',{manifest:id}).value.not_modified,true);
  assert.ok(!h.reads.some(s=>s.name==='workspace.json'));
  f.entry.result.room_checks[0].source_status_labels=['예약마감']; db.setContent(JSON.stringify({...h.state,entries:[f.entry]}));
  h.reads.length=0; h.context.uiRequest('/api/state'); assert.ok(!h.reads.some(s=>s.name==='workspace.json'));
});
test('legacy display rejects mismatched dates, product or run, restrictions, duplicate or non-individual units', () => {
  const h=harness(), manifest=h.context.current_(), source=h.files.get(manifest.files['workspace.json']);
  for (const change of [
    f=>f.catalog.checked_at+='x', f=>f.catalog.snapshot.checkin_date='2026-12-07', f=>f.catalog.snapshot.listingStable=false,
    f=>f.entry.changed=true, f=>f.entry.review_recollection_pending=true, f=>f.entry.result.superseded=true,
    f=>f.checks[0].matched=false, f=>f.checks[0].source_url+='&startDate=2026-12-06',
    f=>f.cards[0].itemUrl=f.checks[1].source_url, f=>f.cards[0].itemUrl=f.cards[0].itemUrl.replace('12-07','12-08'),
    f=>f.cards[0].statusLabels=['예약불가'], f=>f.cards[0].statusLabels=['예약마감','판매중지'],
    f=>f.cards[0].statusLabels=['예약마감','휴장'], f=>f.cards[0].statusLabels=['이전일 예약마감'],
    f=>f.cards[0].detailAvailability='restricted', f=>f.cards[0].availabilityEvidence=true,
    f=>f.cards[1].statusLabels=['매진'], f=>f.cards[1].saleConfirmed=true, f=>f.cards[0].detailAvailability='available',
    f=>f.cards[0].unitEvidence=false, f=>f.cards[0].overnightEvidence=false, f=>f.cards[0].title='A1–A6',
    f=>f.cards[0].ratePlanEvidence=true, f=>f.cards[0].text='최소 2박', f=>f.cards.push(f.cards[0]),
    f=>f.entry.result.raw_observation.closed=0, f=>f.entry.result.physical_room_count=3,
    f=>f.entry.result.occupancy_scope='room_type', f=>f.entry.rooms[0]='다른 객실'
  ]) {
    const f=legacyClosedSource(); change(f);
    source.setContent(JSON.stringify({catalogs:{c:f.catalog}}));
    h.context.restoreLegacyBookingLabels_({entries:[f.entry]},source.id);
    assert.equal(f.checks[0].sale_confirmed,false, String(change)); assert.equal(f.entry.result.reservation_fact,undefined,String(change));
  }
  const f=legacyClosedSource(); f.cards[0].statusLabels=['마감'];f.checks[0].price_amount=12345;f.checks[0].price_source='manual';
  source.setContent(JSON.stringify({catalogs:{c:f.catalog}}));
  h.context.restoreLegacyBookingLabels_({entries:[f.entry]},source.id);
  assert.equal(f.entry.result.reservation_fact.revenue,12345);
});
test('dated projected rates on archived results use per-room ledger receipts without carrying a booking-site quote', () => {
  const h=harness(), m=h.context.current_(), key='b'.repeat(20), day='2026-12-06';
  const item='/booking/3/bizes/12/items/100';
  const room={room:'A',item_key:'product:'+item,source_url:'https://m.booking.naver.com'+item+'?startDate='+day+'&endDate=2026-12-07',
    registered:true,availability_state:'closed',sale_confirmed:true,price_amount:75000,price_source:'selected_date'};
  const sales={date:day,total:1,reserved:1,available:0,priced_reserved:1,revenue:75000,registered:1,added:0,rooms:[room]};
  const file=h.files.get(m.files['history.json']), url='/api/desk-history?date='+day;
  function history() {
    const original=JSON.stringify({[key]:[{date:day,selected_day_sales:sales}]});
    file.setContent(original);
    const value=h.context.uiRequest(url).value.historyByKey[key][0].selected_day_sales;
    assert.equal(file.getBlob().getDataAsString('UTF-8'),original);
    return value;
  }
  let saved=history();
  assert.equal(saved.reserved,1);assert.equal(saved.revenue,null);assert.equal(saved.priced_reserved,0);
  room.price_source='catalog_high';room.price_amount=80000;
  saved=history();assert.equal(saved.revenue,80000);assert.equal(saved.price_basis,'ledger');
  delete sales.rooms;assert.equal(history().revenue,null);
});
test('desk history returns a single read from the current snapshot for the selected 14 calendar days', () => {
  const h = harness(), id = h.props.get('CURRENT_MANIFEST_ID'), manifest = h.context.current_();
  const key = 'a'.repeat(20), url = '/api/desk-history?date=2026-12-06';
  const rows = ['2026-12-06', '2026-11-22', '2026-11-23', '2026-12-07'].map(date =>
    ({date, total:2, reserved:0, revenue:0, private_details:'omit'}));
  rows.push({date:'2026-12-06', occupancy_evidence:'unknown', counting_eligible:false,
    raw_observation:{closed:2,total:2,confirmed_sold:0, extra:'omit'}});
  h.files.get(manifest.files['history.json']).setContent(JSON.stringify({[key]:rows}));
  h.reads.length = 0;
  const got = h.context.uiRequest(url);
  assert.equal(got.ok, true);
  const result = JSON.parse(JSON.stringify(got.value));
  assert.equal(result.start, '2026-11-23');
  assert.equal(result.manifest, id);
  assert.deepEqual(result.historyByKey[key], [{date:'2026-11-23',total:2,reserved:0,revenue:0},
    {date:'2026-12-06',occupancy_evidence:'unknown',counting_eligible:false,raw_observation:{closed:2,total:2,confirmed_sold:0}}]);
  assert.deepEqual(h.reads, [{name:'history.json',locked:false}]);
  h.reads.length = 0;
  assert.equal(h.context.uiRequest('/api/desk-history?date=2026-02-29').ok, false);
  h.setEmail('other@example.com');
  assert.equal(h.context.uiRequest(url).ok, false);
  assert.deepEqual(h.reads, []);
});
test('booking history keeps each dated roster and distinguishes unresolved from inferred vacancies', () => {
  const h=harness(), key='b'.repeat(20), day='2026-12-06', next='2026-12-07';
  const file=h.files.get(h.context.current_().files['history.json']);
  const projection=(date,sales) => {
    const stored=JSON.stringify({[key]:[{date,selected_day_sales:sales}]});
    file.setContent(stored);
    const result=h.context.uiRequest('/api/desk-history?date='+date).value.historyByKey[key][0];
    assert.equal(file.getBlob().getDataAsString('UTF-8'),stored);
    return result.selected_day_sales;
  };
  const historical={date:day,registered:5,total:2,reserved:2,available:0,priced_reserved:0,revenue:null,added:0,price_basis:'ledger'};
  const prior=projection(day,historical);
  assert.equal(prior.total,5); assert.equal(prior.reserved/prior.total,0.4);
  assert.equal(prior.unknown,3); assert.equal(prior.available,0); assert.equal(prior.inferred_available,0);
  assert.equal(prior.count_basis,'registered_partial');
  const merchant='/booking/3/bizes/1187356';
  const source={company_id:'1267763026',merchant_path:merchant,date:day,
    url:'https://m.booking.naver.com'+merchant+'/items?endDate='+next+'&guests=2&startDate='+day};
  const full={...historical,total:5,available:3,unknown:0,inferred_available:3,count_basis:'registered_closure',listing_source:source};
  const after=projection(day,full);
  assert.equal(after.available,3); assert.equal(after.inferred_available,3); assert.equal(after.revenue,null);
  assert.equal(after.listing_source.url,source.url);
  const place='https://m.place.naver.com/accommodation/1267763026/room?entry=pll&businessCategory=camping&level=top&guest=2&checkin=20261206&checkout=20261207';
  assert.equal(projection(day,{...full,listing_source:{...source,url:place}}).inferred_available,3);
  assert.equal(projection(day,{...full,listing_source:{...source,url:place.replace('1267763026','1267763027')}}),null);
  assert.equal(projection(day,{...full,listing_source:{...source,url:place.replace('level=top','level=available')}}),null);
  assert.equal(projection(day,{...full,listing_source:{...source,url:place+'&availableOnly=true'}}),null);
  const partial={...full,count_basis:'registered_partial',inferred_available:0};
  assert.equal(projection(day,partial).count_basis,'registered_partial');
  assert.equal(projection(day,{...partial,listing_source:{...source,date:next}}),null);
  const wrong='/booking/3/bizes/99999/items/1';
  assert.equal(projection(day,{...partial,rooms:[{item_key:'product:'+wrong,room:'A',registered:true,
    sale_confirmed:true,availability_state:'closed',source_url:'https://m.booking.naver.com'+wrong+'?startDate='+day+'&endDate='+next}]}),null);
  assert.equal(projection(day,{...historical,revenue:160000,priced_reserved:2}).revenue,null);
  assert.equal(projection(day,{...full,listing_source:{...source,date:next}}),null);
  assert.equal(projection(day,{...full,listing_source:{...source,url:source.url+'&availableOnly=true'}}),null);
  assert.equal(projection(day,{...historical,added:1}),null);
  assert.equal(projection(day,{...historical,registered:1}),null);
  assert.equal(projection(day,{...historical,date:next}),null);
  assert.equal(projection(day,{...historical,total:0,reserved:0}),null);
});
test('partial history requires dated item evidence for vacancies and keeps only the known revenue subtotal', () => {
  const project = harness().context.historicalSales_, day='2026-12-06', next='2026-12-07', path='/booking/3/bizes/200';
  const listing={company_id:'1234',merchant_path:path,date:day,
    url:'https://m.booking.naver.com'+path+'/items?startDate='+day+'&endDate='+next+'&guests=2'};
  const room=(name,n,state)=>({room:name,registered:true,item_key:'product:'+path+'/items/'+n,
    source_url:'https://m.booking.naver.com'+path+'/items/'+n+'?startDate='+day+'&endDate='+next,
    availability_state:state,sale_confirmed:state==='closed',
    status_basis:state==='closed'?'observed':'no_closure',price_source:'manual',price_amount:70000});
  const receipt={date:day,listing_source:listing,price_basis:'ledger',count_basis:'registered_partial',
    registered:3,total:3,reserved:1,available:1,unknown:1,added:0,priced_reserved:1,inferred_available:1,
    rooms:[room('A',1,'closed'),room('B',2,'available')]};
  const compact=project(receipt,day);
  assert.equal(compact.unknown,1); assert.equal(compact.revenue,null); assert.equal(compact.known_revenue,70000);
  assert.equal(compact.inferred_items.length,1); assert.equal(compact.inferred_items[0].item_key,receipt.rooms[1].item_key);
  assert.equal(project(compact,day).known_revenue,70000);
  const held=project({...compact,registered:2,total:2,unknown:0,physical_scope_unknown:true,
    scope_hold_rooms:['A-1','A-1','A-2'],revenue:null},day);
  assert.equal(held.physical_scope_unknown,true);
  assert.equal(held.scope_hold_rooms.join(','),'A-1,A-2');
  assert.equal(held.revenue,null); assert.equal(held.known_revenue,70000);
  for (const changed of [{inferred_items:[]},{inferred_items:[{...compact.inferred_items[0],source_url:listing.url}]},
    {inferred_items:[{...compact.inferred_items[0],source_url:receipt.rooms[1].source_url+'&guests=3'}]},
    {inferred_items:[{...compact.inferred_items[0],item_key:'product:/booking/3/bizes/999/items/2'}]},
    {inferred_items:[{...compact.inferred_items[0],source_url:receipt.rooms[1].source_url.replace(next,'2026-12-08') }]}]) {
    assert.equal(project({...compact,...changed},day),null);
  }
  assert.equal(project({...compact,known_revenue:100000001},day).known_revenue,null);
  assert.equal(project({...receipt,rooms:[receipt.rooms[0],{...receipt.rooms[1],item_key:null,source_url:listing.url}]},day),null);
});
test('owner-only order writes no job or workbook and survives snapshots and cached polling', () => {
  const h = harness(), keys = ['a','b','c'].map(x=>x.repeat(20));
  const manifestId = h.props.get('CURRENT_MANIFEST_ID'), manifest = h.context.current_();
  h.files.get(manifest.files['state.json']).setContent(JSON.stringify({...h.state, entries:keys.map(key=>({key,archived:false}))}));
  const payload = {revision:h.state.revision, order_revision:'', keys:keys.slice().reverse()};
  h.setEmail('other@example.com');
  assert.equal(h.context.uiRequest('/api/list-order',payload).ok,false);
  h.setEmail('owner@example.com');
  const before = h.files.get(manifest.files['db.xlsx']).getBlob().getDataAsString();
  const saved = h.context.uiRequest('/api/list-order',payload);
  assert.equal(saved.ok,true);
  assert.deepEqual(Array.from(saved.value.display_order),payload.keys);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'),manifestId);
  assert.equal(h.dispatchCount(),0);
  assert.equal(h.files.get(manifest.files['db.xlsx']).getBlob().getDataAsString(),before);
  const state = h.context.uiRequest('/api/state').value;
  h.reads.length = 0;
  const next = h.context.uiRequest('/api/state',{manifest:state.manifest,jobs_key:state.jobs_key}).value;
  assert.equal(next.not_modified,true);
  assert.deepEqual(Array.from(next.display_order),payload.keys);
  assert.equal(h.reads.length,0);
  h.files.get(manifest.files['state.json']).setContent(JSON.stringify(h.state));
  assert.deepEqual(Array.from(h.context.uiRequest('/api/state').value.display_order),payload.keys);
});
test('list order rejects stale, malformed, missing or duplicate keys without replacing the saved order', () => {
  const h=harness(), key='a'.repeat(20), payload={revision:h.state.revision,order_revision:'',keys:[key]};
  for(const keys of [[],[key,key],['unknown'],null,[{}]]) assert.equal(h.context.uiRequest('/api/list-order',{...payload,keys}).ok,false);
  assert.equal(h.context.uiRequest('/api/list-order',{...payload,revision:'old'}).ok,false);
  const saved=h.context.uiRequest('/api/list-order',payload).value;
  assert.equal(h.context.uiRequest('/api/list-order',payload).ok,false);
  assert.equal(h.context.uiRequest('/api/state').value.order_revision,saved.order_revision);
});
test('list order caches invalidate for other devices and do not overwrite an active collection', () => {
  const h=harness(), {id}=h.start();
  const payload={revision:h.state.revision,order_revision:'',keys:['a'.repeat(20)]};
  const first=h.context.uiRequest('/api/list-order',payload).value;
  const file=h.props.get('LIST_ORDER_FILE_ID');
  const second=h.context.uiRequest('/api/list-order',{...payload,order_revision:first.order_revision}).value;
  assert.notEqual(first.order_revision,second.order_revision);
  assert.equal(h.props.get('LIST_ORDER_FILE_ID'),file);
  assert.equal(h.context.uiRequest('/api/state').value.order_revision,second.order_revision);
  assert.equal(h.props.get('ACTIVE_JOB_ID'),id);
  assert.equal(h.dispatchCount(),1);
});

test('Codex repair counts appear only after publication and are tied to the reviewed source job', () => {
  const h = harness();
  const source = 'reviewed-job';
  const job = {id: 'follow-up', kind: 'collect', payload: {ai_review: true, source_job_id: source}};
  const audit = {source_job_id: source, total: 3, processed: 2, normal: 1, needs_review: 1, unprocessed: 1,
    changed_entries: 2, verified_after_fix: 1, rows: [{key: 'detail belongs in the snapshot'}]};
  h.context.progress_(job, {ai_review: audit}, false);
  assert.equal(h.context.publicJob_(job).ai_review, null);
  h.context.progress_(job, {ai_review: {...audit, source_job_id: 'different-job'}}, true);
  h.context.progress_(job, {ai_review: {...audit, verified_after_fix: 2}}, true);
  assert.equal(h.context.publicJob_(job).ai_review, null);
  h.context.progress_(job, {ai_review: audit}, true);
  const visible = h.context.publicJob_(job);
  assert.equal(visible.ai_review.changed_entries, 2);
  assert.equal(visible.ai_review.verified_after_fix, 1);
  assert.equal(visible.ai_review_requested, true);
  assert.equal(visible.source_job_id, source);
  assert.equal(visible.ai_review.rows, undefined);
});
function publishedAiSource(options = {}) {
  const h = harness(), date = '2026-12-06';
  h.setClock(date + 'T14:00:00+09:00');
  const id = requestId(), key = 'a'.repeat(20);
  const start = h.context.uiRequest('/api/start',{kind:'catalog',all:true,revision:h.state.revision,ai_monitor:true,...options.payload},id);
  assert.equal(start.ok,true);
  if (options.previouslyAdmittedChain) {
    // Reproduce the stored pre-upgrade job, before its source snapshot is published.
    const previous=h.context.findJob_(id);
    previous.payload.collect_today_after_catalog=true;
    h.context.saveJob_(previous);
    h.context.startAiMonitor_(previous);
  }
  assert.equal(h.context.uiRequest('/api/state').value.ai_monitor.state,'collecting');
  const bundle = options.bundle ? options.bundle(h) : h.bundle;
  const catalog_review = {total:1,processed:1,normal:0,needs_review:1,unprocessed:0,changed_entries:0,verified_after_fix:0,prices_saved:2};
  const outcome = {kind:'catalog',date:null,state:'issues',completed:1,total:1,normal:0,issues:1,catalog_review,...options.outcome};
  function commit(jobId, out, body = bundle) {
    const lease = h.claim(jobId).value.lease;
    assert.ok(lease);
    const result = h.action(jobId,lease,'commit',{bundle:body.toString('base64'),sha256:sha(body),progress:out,response:{}});
    assert.equal(result.ok,true);
  }
  commit(id,outcome);
  const base = h.props.get('CURRENT_MANIFEST_ID');
  const monitor = () => h.context.uiRequest('/api/state').value.ai_monitor;
  function receipt(keys=[key], changes={}, filename='codex-review-' + id + '.json') {
    return h.context.jobsFolder_().createFile(filename,JSON.stringify({version:2,source_job_id:id,base_manifest:base,kind:'catalog',keys,checked:true,...changes}),'application/json');
  }
  return {h,id,key,date,base,commit,monitor,receipt};
}
test('undated AI catalogs receive review while the nightly job measures dated bookings',() => {
  const {h,id,date,base,monitor}=publishedAiSource();
  assert.deepEqual([monitor().state, monitor().source_job_id, monitor().base_manifest],['waiting',id,base]);
  assert.equal(h.context.uiRequest('/api/job',{id}).value.ai_monitor_requested,true);
  assert.equal(h.context.ScriptApp.getProjectTriggers().map(t=>t.getHandlerFunction()).join(),'monitorAiReviewTimer_');
  h.context.monitorAiReviewTimer_(); assert.equal(h.dispatchCount(),1);
  const ordinary=harness();ordinary.start();assert.equal(ordinary.context.uiRequest('/api/state').value.ai_monitor,null);
  const daily=harness();daily.setClock(date+'T22:00:01+09:00');daily.context.installDailyCollection();
  const job=daily.context.scheduledDailyCollection_();assert.equal(daily.context.findJob_(job.job_id).payload.ai_monitor,undefined);assert.equal(daily.context.findJob_(job.job_id).payload.date,date);
  assert.equal(daily.context.ScriptApp.getProjectTriggers().map(t=>t.getHandlerFunction()).join(),'scheduledDailyCollection_,dailyCollectionWatchdog_');
  assert.equal(daily.context.readAiMonitor_(),null);assert.equal(monitor().schema_type,'catalog');assert.equal(monitor().date,null);assert.equal(monitor().source_catalog.prices_saved,2);assert.equal(h.context.publicJob_(h.context.findJob_(id)).catalog_review.prices_saved,2);
  const unfinished=publishedAiSource({outcome:{completed:0}});
  assert.equal(unfinished.monitor().state,'failed');
});
test('partial catalog publication reports the counts and reason without dispatching a review', () => {
  for (const [reason, label, count, state] of [
    ['time_budget','수집 시간 한도',2,'issues'],
    ['access_limited','예약 원본 접근 제한',1,'issues'],
    ['stopped','사용자가 수집을 중지',0,'stopped']
  ]) {
    const summary = {total:3,processed:count,normal:0,needs_review:count,unprocessed:3-count,
      changed_entries:count ? 1 : 0,verified_after_fix:0,prices_saved:count,defer_reason:reason};
    const out = {state,total:3,completed:count,normal:0,issues:count,catalog_review:summary};
    const x = publishedAiSource({outcome:out}), status = x.monitor();
    assert.equal(status.state,'issues'); assert.equal(status.base_manifest,x.base);
    assert.equal(status.source_catalog.defer_reason,reason);
    for (const part of ['Drive에 수집 기록 저장','처리 '+count+'/3','미처리 '+(3-count)+'개',label]) assert.ok(status.message.includes(part));
    assert.equal(x.h.context.uiRequest('/api/job',{id:x.id}).value.catalog_review.unprocessed,3-count);
    x.receipt(); x.h.context.monitorAiReviewTimer_(); assert.equal(x.h.dispatchCount(),1);
    // A property write failure after the commit leaves the timer to reconcile the stopped/partial job.
    x.h.context.saveAiMonitor_(status,'collecting','저장 확인 중');
    x.h.context.runAiMonitorTick_(); assert.equal(x.monitor().state,'issues'); assert.equal(x.monitor().base_manifest,x.base);
  }
  const h=harness(), id=requestId();
  h.context.uiRequest('/api/start',{kind:'catalog',all:true,ai_monitor:true,revision:h.state.revision},id);
  h.context.uiRequest('/api/stop',{});
  h.advance(61000);
  h.context.runAiMonitorTick_();
  const stopped=h.context.readAiMonitor_();
  assert.equal(stopped.state,'failed'); assert.equal(stopped.base_manifest,null);
  assert.match(stopped.message,/저장 결과를 확인할 수 없습니다/);
});
test('partial Codex follow-up publication keeps the saved manifest and the unanswered reason', () => {
  const x=publishedAiSource(); x.receipt(); x.h.context.monitorAiReviewTimer_();
  const id=x.monitor().review_job_id;
  const report={source_job_id:x.id,total:1,processed:0,normal:0,needs_review:0,unprocessed:1,
    changed_entries:0,verified_after_fix:0,prices_saved:0,defer_reason:'time_budget'};
  x.commit(id,{kind:'catalog',date:null,state:'issues',completed:0,total:1,normal:0,issues:0,ai_review:report,catalog_review:report});
  const status=x.monitor();
  assert.equal(status.state,'issues'); assert.equal(status.result.defer_reason,'time_budget');
  assert.equal(status.result_manifest,x.h.props.get('CURRENT_MANIFEST_ID'));
  assert.match(status.message,/처리 0\/1개 분류.*미처리 1개.*수집 시간 한도/);
  x.h.context.monitorAiReviewTimer_(); assert.equal(x.h.dispatchCount(),2);
});
test('Codex receipt can verify zero changes without a write job or changing manifest; no extra daily trigger is installed',() => {
  const {h,base,monitor,receipt}=publishedAiSource();
  receipt([]); h.context.monitorAiReviewTimer_();
  assert.equal(monitor().state,'completed'); assert.match(monitor().message,/원본 수집 당시 AI 재점검 대상 1개/);
  assert.equal(h.props.get('CURRENT_MANIFEST_ID'),base);assert.equal(h.dispatchCount(),1);
  h.context.monitorAiReviewTimer_(); assert.equal(h.context.ScriptApp.getProjectTriggers().length,0);
  h.context.installDailyCollection();h.context.scheduledDailyCollection_();assert.equal(h.dispatchCount(),1);
});
test('AI correction only dispatches reviewed keys once and preserves published outstanding issues and fixes',() => {
  const {h,id,date,key,base,monitor,receipt,commit}=publishedAiSource();
  receipt();h.context.monitorAiReviewTimer_();
  const job=h.context.findJob_(monitor().review_job_id);
  assert.equal(monitor().state,'working');assert.equal(h.dispatchCount(),2);
  assert.equal(job.id,h.context.aiReviewId_(id));assert.equal(job.base_manifest,base);
  assert.equal(job.payload.source_job_id,id);assert.equal(job.payload.ai_review,true);assert.equal(job.payload.all,false);
  assert.deepEqual([...job.payload.keys],[key]);assert.equal(job.kind,'catalog');assert.equal(job.payload.date,undefined);assert.equal(job.payload.change_review,undefined);
  h.context.monitorAiReviewTimer_();assert.equal(h.dispatchCount(),2);
  const report={source_job_id:id,total:1,processed:1,normal:1,needs_review:0,unprocessed:0,changed_entries:1,verified_after_fix:1,prices_saved:3,
    rows:[{key,outcome:'fixed_verified'}]};
  commit(job.id,{kind:'catalog',date:null,state:'completed',completed:1,total:1,normal:1,issues:0,ai_review:report,catalog_review:report});
  const final=monitor();assert.equal(final.state,'completed');assert.equal(final.result.verified_after_fix,1);
  assert.equal(final.result_manifest,h.props.get('CURRENT_MANIFEST_ID'));assert.notEqual(final.result_manifest,base);
  h.context.monitorAiReviewTimer_();assert.equal(h.dispatchCount(),2);
  for (const partial of [{}, {source_job_id:requestId()}, {needs_review:1}, {verified_after_fix:2}]) {
    const x=publishedAiSource();x.receipt();x.h.context.monitorAiReviewTimer_();
    const invalid=Object.keys(partial).length===0?null:{...report,source_job_id:x.id,...partial};
    x.commit(x.monitor().review_job_id,{kind:'catalog',date:null,state:'completed',completed:1,total:1,normal:1,issues:0,ai_review:invalid,catalog_review:report});
    assert.equal(x.monitor().state,'issues');
  }
});
test('AI inbox rejects wrong ownership, shared editing, malformed data, duplicate files, stale source, or held/unknown keys',() => {
  const key='a'.repeat(20);
  for (const invalid of [
    x=>{x.receipt().owner='outside@example.com';},x=>{x.receipt().editors=['outside@example.com'];},
    x=>{const f=x.receipt();f.sharingPermission='EDIT';f.sharingAccess='ANYONE';},
    x=>{x.receipt();x.receipt();},x=>x.receipt([key,key]),x=>x.receipt(['b'.repeat(20)]),
    x=>x.receipt([key],{edits:[]}),x=>x.receipt([key],{checked:false}),x=>x.receipt([key],{source_job_id:requestId()}),
    x=>x.receipt([key],{date:'2026-12-05'}),x=>x.receipt([],{base_manifest:'previous'}),
    x=>x.receipt().setContent('{'),x=>x.receipt().setContent('X'.repeat(100001))
  ]) {
    const x=publishedAiSource();invalid(x);x.h.context.monitorAiReviewTimer_();
    assert.equal(x.monitor().state,'failed');assert.equal(x.h.dispatchCount(),1);
    x.h.context.monitorAiReviewTimer_();assert.equal(x.h.dispatchCount(),1);
  }
  for (const attribute of ['held','archived']) {
    const x=publishedAiSource({bundle(h) {
      const data=JSON.parse(h.bundle),state=JSON.parse(Buffer.from(data['state.json']));
      state.entries[0][attribute]=true;data['state.json']=[...Buffer.from(JSON.stringify(state))];return Buffer.from(JSON.stringify(data));
    }});
    x.receipt();x.h.context.monitorAiReviewTimer_();assert.equal(x.monitor().state,'failed');assert.equal(x.h.dispatchCount(),1);
  }
  const x=publishedAiSource();x.receipt();x.h.props.set('CURRENT_MANIFEST_ID',x.h.context.storeBundle_([...x.h.bundle],requestId(),{state:'completed'},{}).id);
  x.h.context.monitorAiReviewTimer_();assert.equal(x.monitor().state,'stale');assert.equal(x.h.dispatchCount(),1);
});
test('AI queue waits for other work without dispatch, expires, and the public API cannot impersonate an inbox correction',() => {
  const x=publishedAiSource();x.receipt();
  const user=x.h.context.uiRequest('/api/start',{kind:'collect',date:x.date,keys:[x.key],all:false,ai_review:true,source_job_id:x.id,revision:x.h.state.revision},requestId());
  assert.equal(user.ok,false);assert.equal(x.h.dispatchCount(),1);
  const unrelated=x.h.start();x.h.context.monitorAiReviewTimer_();
  assert.equal(x.monitor().state,'waiting');assert.equal(x.h.dispatchCount(),2);
  x.h.context.uiRequest('/api/stop',{});x.h.context.monitorAiReviewTimer_();
  assert.equal(x.monitor().state,'working');assert.equal(x.h.dispatchCount(),3);
  const expired=publishedAiSource();expired.h.advance(25*3600000);
  expired.h.context.monitorAiReviewTimer_();assert.equal(expired.monitor().state,'failed');assert.equal(expired.h.dispatchCount(),1);
});

test('a dated full run preserves the reviewed undated catalog and a pending request is deduplicated',() => {
  const x=publishedAiSource();
  const request={kind:'catalog',all:true,revision:x.h.state.revision,ai_monitor:true};
  assert.equal(x.h.context.uiRequest('/api/start',request,requestId()).ok,false);
  assert.equal(x.h.dispatchCount(),1);assert.equal(x.monitor().source_job_id,x.id);
  x.h.setClock(x.date+'T22:00:00+09:00');x.h.context.installDailyCollection();
  const daily=x.h.context.scheduledDailyCollection_();
  assert.equal(x.h.dispatchCount(),2);assert.equal(x.monitor().source_job_id,x.id);
  x.commit(daily.job_id,{kind:'collect',date:x.date,state:'completed',total:1,completed:1,normal:1,issues:0});
  const dailyManifest=x.h.props.get('CURRENT_MANIFEST_ID');
  x.receipt();x.h.context.monitorAiReviewTimer_();
  const review=x.h.context.findJob_(x.monitor().review_job_id);
  assert.equal(review.kind,'catalog');assert.equal(review.base_manifest,dailyManifest);assert.equal(review.ai_receipt_manifest,x.base);
  assert.equal(x.monitor().base_manifest,x.base);assert.equal(x.monitor().state,'working');
});
test('queued stopped manual AI source releases its pointer and reports failure without an open dashboard',() => {
  const h=harness(),date='2026-12-06';h.setClock(date+'T15:01:00+09:00');
  const r=h.context.uiRequest('/api/start',{kind:'catalog',all:true,revision:h.state.revision,ai_monitor:true},requestId());
  assert.equal(r.ok,true);h.context.uiRequest('/api/stop',{});
  h.advance(61000);h.context.monitorAiReviewTimer_();
  assert.equal(h.props.has('ACTIVE_JOB_ID'),false);
  assert.equal(JSON.parse(h.props.get('AI_REVIEW_MONITOR')).state,'failed');
});
test('today-only full collection uses the Korean calendar across UTC midnight and preserves the dispatched date on retry',() => {
  const h=harness(), id=requestId();
  h.setClock('2026-12-05T15:10:00Z');
  const payload={kind:'collect',all:true,today_only:true,date:'2026-11-12',revision:h.state.revision};
  const first=h.context.uiRequest('/api/start',payload,id);
  assert.equal(first.value.date,'2026-12-06');assert.equal(h.context.findJob_(id).payload.date,'2026-12-06');
  h.advance(24*3600000);
  assert.equal(h.context.uiRequest('/api/start',payload,id).value.date,'2026-12-06');
  assert.equal(h.dispatchCount(),1);
});
test('catalog rejects dated, mixed or unsigned scopes; review cannot overwrite a changed unit ledger',() => {
  for (const extra of [{date:'2026-12-06'},{date:null},{all:false},{change_review:true},{ai_monitor:false},{keys:['abc']},{today_only:true}]) {
    const h=harness();
    assert.equal(h.context.uiRequest('/api/start',{kind:'catalog',all:true,ai_monitor:true,revision:h.state.revision,...extra},requestId()).ok,false);
    assert.equal(h.dispatchCount(),0);
  }
  const x=publishedAiSource(), data=JSON.parse(x.h.bundle), st=JSON.parse(Buffer.from(data['state.json']));
  st.entries[0].unit_prices={A:80000};data['state.json']=[...Buffer.from(JSON.stringify(st))];
  x.h.props.set('CURRENT_MANIFEST_ID',x.h.context.storeBundle_([...Buffer.from(JSON.stringify(data))],requestId(),{kind:'collect',state:'completed'},{}).id);
  x.receipt();x.h.context.monitorAiReviewTimer_();assert.equal(x.monitor().state,'stale');
});
test('a dated change to the owner action flag retains the original AI receipt and never repeats a review',() => {
  const original={needs_review:true,verified:false,reason:'catalog page unavailable',checked_at:'2026-12-06T14:00:00',
    source_url:'https://m.booking.naver.com/booking/3/bizes/1024'};
  const projected={...original,needs_review:false,source_needs_review:true,user_action_required:false};
  function withReceipt(bundle,receipt) {
    const data=JSON.parse(bundle), state=JSON.parse(Buffer.from(data['state.json']));
    state.entries[0].catalog_review=receipt;
    data['state.json']=[...Buffer.from(JSON.stringify(state))];
    return Buffer.from(JSON.stringify(data));
  }
  for (const [current,accepted] of [
    [projected,true], [{...projected,user_action_required:true,needs_review:true},true],
    [{...projected,source_needs_review:false},false], [{...projected,reason:'new source failure'},false],
    [{...projected,checked_at:'2026-12-06T15:00:00'},false], [{...projected,source_url:''},false]
  ]) {
    const x=publishedAiSource({bundle:h=>withReceipt(h.bundle,original)}), h=x.h;
    const head=h.context.storeBundle_([...withReceipt(h.bundle,current)],requestId(),{kind:'collect',state:'completed'},{});
    h.props.set('CURRENT_MANIFEST_ID',head.id);
    x.receipt(); h.context.monitorAiReviewTimer_();
    assert.equal(x.monitor().state,accepted?'working':'stale');
    assert.equal(h.dispatchCount(),accepted?2:1);
    if (accepted) {
      const job=h.context.findJob_(x.monitor().review_job_id);
      assert.equal(job.base_manifest,head.id); assert.equal(job.ai_receipt_manifest,x.base);
      assert.equal(job.payload.source_job_id,x.id);
      h.context.monitorAiReviewTimer_(); assert.equal(h.dispatchCount(),2);
    }
  }
});
test('AI requests from both the current and old UI save only site details and prices',() => {
  for (const flag of [undefined,true]) {
    const payload=flag ? {collect_today_after_catalog:flag} : {};
    const {h,id,monitor}=publishedAiSource({payload});
    const job=h.context.findJob_(id);
    assert.equal(job.kind,'catalog');
    assert.equal(job.payload.date,undefined);
    assert.equal(job.payload.collect_today_after_catalog,undefined);
    assert.equal(monitor().booking_observation,undefined);
    h.context.monitorAiReviewTimer_();
    assert.equal(h.dispatchCount(),1);
    const replay=h.context.uiRequest('/api/start',{...job.payload,...payload},id);
    assert.equal(replay.ok,true); assert.equal(replay.value.booking_date,undefined);
    assert.equal(h.dispatchCount(),1);
  }
});
function catalogWithBookings(options={}) {
  return publishedAiSource({...options,previouslyAdmittedChain:true});
}
function datedOutcome(date, extra={}) {
  return {kind:'collect',date,state:'issues',total:2,completed:2,normal:1,issues:1,...extra};
}
test('AI catalog saves first and a separate dated run records room observations before Codex review', () => {
  const {h,id,date,base,receipt,monitor,commit}=catalogWithBookings();
  const catalog = h.context.findJob_(id);
  assert.equal(catalog.payload.date,undefined);
  assert.equal(h.context.uiRequest('/api/start',catalog.payload,id).value.booking_date,date);
  assert.deepEqual([monitor().state,monitor().booking_observation.state,monitor().booking_observation.date],['waiting','waiting',date]);
  receipt(); h.context.monitorAiReviewTimer_();
  const booking=monitor().booking_observation, job=h.context.findJob_(booking.job_id);
  assert.deepEqual([booking.state,job.kind,job.payload.date,job.payload.ai_review,job.payload.all,job.base_manifest],
    ['running','collect',date,undefined,true,base]);
  assert.equal(h.context.uiRequest('/api/job',{id:job.id}).value.source_job_id,id);
  assert.equal(monitor().state,'waiting');
  h.context.monitorAiReviewTimer_(); assert.equal(h.dispatchCount(),2);
  commit(job.id,datedOutcome(date));
  const done=monitor().booking_observation;
  assert.deepEqual([done.state,done.completed,done.normal,done.issues,done.unprocessed,done.manifest],
    ['issues',2,1,1,0,h.props.get('CURRENT_MANIFEST_ID')]);
  assert.notEqual(done.manifest,base);
  h.context.monitorAiReviewTimer_(); const review=h.context.findJob_(monitor().review_job_id);
  assert.equal(review.kind,'catalog'); assert.equal(review.payload.date,undefined);
  assert.equal(review.ai_receipt_manifest,base); assert.equal(review.base_manifest,done.manifest);
  assert.equal(monitor().booking_observation.manifest,done.manifest);
});
test('a matching independent owner or 22:00 collection supplies the observation exactly once', () => {
  for (const scheduled of [false,true]) {
    const {h,id,date,monitor,commit}=catalogWithBookings();
    let response;
    if (scheduled) {
      h.setClock(date+'T22:00:01+09:00');
      h.context.installDailyCollection(); h.context.monitorAiReviewTimer_(); assert.equal(h.dispatchCount(),1);
      response=h.context.scheduledDailyCollection_();
    } else {
      response=h.context.uiRequest('/api/start',{kind:'collect',revision:h.state.revision,today_only:true,all:true},requestId()).value;
    }
    const job=h.context.findJob_(response.job_id);
    assert.equal(job.catalog_source_job_id,id); assert.equal(monitor().booking_observation.job_id,job.id);
    if (scheduled) assert.equal(job.payload.change_review,undefined);
    commit(job.id,datedOutcome(date,{completed:1,normal:0}));
    h.context.monitorAiReviewTimer_(); if (scheduled) h.context.scheduledDailyCollection_();
    assert.equal(h.dispatchCount(),2); assert.equal(monitor().booking_observation.unprocessed,1);
  }
});
test('published partial catalog may observe today while source blocks and user stop remain final', () => {
  for (const [reason,status,expected] of [['time_budget','issues','running'],['access_limited','issues','stopped'],['stopped','stopped','stopped']]) {
    const {h,monitor}=catalogWithBookings({outcome:{state:status,completed:1,total:3,normal:0,issues:1,
      catalog_review:{total:3,processed:1,normal:0,needs_review:1,unprocessed:2,changed_entries:0,verified_after_fix:0,prices_saved:1,defer_reason:reason}}});
    h.context.monitorAiReviewTimer_();
    assert.equal(monitor().booking_observation.state,expected); assert.equal(monitor().source_catalog.unprocessed,2);
    assert.equal(h.dispatchCount(),expected==='running'?2:1);
  }
});
test('changed ledger, expired date and unpublished booking failures have explicit follow-up states', () => {
  const stale=catalogWithBookings();
  stale.h.props.set('CURRENT_MANIFEST_ID',stale.h.context.storeBundle_([...stale.h.bundle],requestId(),{kind:'apply'},{}).id);
  stale.h.context.monitorAiReviewTimer_();
  assert.equal(stale.monitor().booking_observation.state,'stale'); assert.equal(stale.h.dispatchCount(),1);
  const expired=catalogWithBookings(); expired.h.advance(11*3600000); expired.h.context.monitorAiReviewTimer_();
  assert.equal(expired.monitor().booking_observation.state,'stale'); assert.equal(expired.h.dispatchCount(),1);
  const failed=catalogWithBookings(); failed.h.dispatchCode(403); failed.h.context.monitorAiReviewTimer_();
  failed.h.context.monitorAiReviewTimer_(); const observation=failed.monitor().booking_observation;
  assert.equal(observation.state,'failed'); assert.match(observation.message,/403/); assert.equal(observation.manifest,undefined);
  assert.equal(failed.h.dispatchCount(),2);
});
test('automatic booking retry retains the catalog source and duplicates cannot create another collection', () => {
  const {h,id,date,monitor,commit}=catalogWithBookings();
  h.context.monitorAiReviewTimer_(); const first=h.context.findJob_(monitor().booking_observation.job_id);
  h.context.failJob_(first,'시작 전 실패'); h.context.retryUnstartedJob_(first,{conclusion:'failure'});
  const retry=h.context.findJob_(monitor().booking_observation.job_id);
  assert.equal(retry.retry_of,first.id); assert.equal(retry.catalog_source_job_id,id);
  commit(retry.id,datedOutcome(date,{state:'completed',normal:2,issues:0}));
  h.context.monitorAiReviewTimer_(); assert.equal(monitor().booking_observation.state,'completed');
  assert.equal(h.dispatchCount(),3);
});
console.log(`${tests} Apps Script boundary tests passed (Google services mocked).`);
