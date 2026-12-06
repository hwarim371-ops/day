/* Local edits stay in this browser until an explicit, revision-checked batch save. */
"use strict";
window.BookingDeskDrafts = (() => {
  const copy = value => JSON.parse(JSON.stringify(value));
  const own = (obj, key) => Object.hasOwn(obj || {}, key);
  const cleanRooms = text => String(text ?? "").split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const roomIdentity = text => text.normalize("NFC").replace(/[\s\u200b]/g, "").toLowerCase();
  const same = (a,b) => JSON.stringify(a) === JSON.stringify(b);
  const sortedPrices = prices => Object.fromEntries(Object.entries(prices || {}).sort(([a], [b]) => a.localeCompare(b)));
  function baseline(e) {
    return {company_id:e.company_id, major:e.major || "", sheet_title:e.sheet_title, region:e.region || "",
      rooms:[...e.rooms], price:String(e.price ?? ""), unit_prices:sortedPrices(e.unit_prices),
      room_authority:e.room_authority || "auto", price_policy:e.price_policy?.mode || ""};
  }
  function initial(e) {
    const price = e.price_policy?.mode === "auto_max" ? ""
      : Number.isSafeInteger(e.price_amount) && e.price_amount > 0 ? String(e.price_amount) : String(e.price ?? "");
    return {rooms:e.rooms.join("\n"), price, unit_prices:{...e.unit_prices}, removed_confirmed:false,
      region:e.region || "", major:e.major || "", sheet_title:e.sheet_title};
  }
  function amount(s) {
    const text = String(s ?? "").trim();
    if (!text) return null;
    const digits = text.replace(/원$/, "").trim();
    if (!/^(?:\d+|\d{1,3}(?:,\d{3})+)$/.test(digits)) throw Error("금액은 1원부터 1억 원까지 원 단위로 입력하세요.");
    const n = Number(digits.replace(/,/g, ""));
    if (!Number.isSafeInteger(n) || n < 1 || n > 100000000) throw Error("금액은 1원부터 1억 원까지 원 단위로 입력하세요.");
    return n;
  }
  function editable(e, form, archiving = false) {
    const raw = {...initial(e), ...form}, rooms = cleanRooms(raw.rooms);
    const emptyArchive = archiving && !e.rooms.length && !rooms.length;
    if (!emptyArchive && String(raw.rooms).split(/\r?\n/).some(room => !room.trim())) throw Error("객실명을 입력하거나 빈 줄을 삭제해 주세요.");
    if ((!rooms.length && !emptyArchive) || rooms.length > 2000) throw Error("객실명은 한 줄에 하나씩, 1~2,000개를 입력하세요.");
    if (rooms.some(room => [...room].length > 180 || /[\x00-\x1f]/.test(room))) throw Error("객실명은 각 180자 이내의 한 줄 텍스트로 입력하세요.");
    if (new Set(rooms.map(roomIdentity)).size !== rooms.length) throw Error("중복된 객실명이 있습니다.");
    const existing = new Set(rooms);
    if (!raw.removed_confirmed && e.rooms.some(room => !existing.has(room))) throw Error("삭제되거나 이름이 바뀌는 기존 객실을 확인해 주세요.");
    const title = String(raw.sheet_title).trim();
    if (!title || title.length > 31 || /[\\/*?:\[\]]/.test(title)) throw Error("분류명은 엑셀 시트에 쓸 수 있는 1~31자로 입력하세요.");
    if (String(raw.region).trim().length > 150 || String(raw.major).trim().length > 120) throw Error("지역은 150자, 업체명은 120자 이내로 입력하세요.");
    const edit = {key:e.key, company_id:e.company_id, major:String(raw.major).trim(), sheet_title:title,
      region:String(raw.region).trim(), rooms, price:String(e.price ?? ""), unit_prices:{}};
    for (const room of rooms) {
      const n = amount(own(raw.unit_prices, room) ? raw.unit_prices[room] : "");
      if (n !== null) Object.defineProperty(edit.unit_prices, room, {value:n, enumerable:true});
    }
    if (!same(rooms,e.rooms)) edit.room_authority = "manual";
    if (String(raw.price).trim() !== initial(e).price) {
      const n = amount(raw.price);
      edit.price = n === null ? "" : n < 1000 ? n + "원" : String(n);
      edit.price_mode = n === null ? "auto" : "manual";
    }
    return edit;
  }
  function validate(e, form) {
    try { editable(e, form, form?.archive_planned); return ""; } catch (error) { return error.message; }
  }
  function comparable(raw) {
    const p = Object.fromEntries(Object.entries(raw.unit_prices || {}).filter(([,value]) => String(value ?? "").trim())
      .map(([key,value]) => [key,String(value).trim()]));
    return [raw.rooms, String(raw.price ?? "").trim(), sortedPrices(p), raw.region, raw.major, raw.sheet_title];
  }

  function create(state, storage) {
    const scope = "camping-desk-drafts-v1:" + (state.drive_url || state.folder || location.pathname);
    let warning = "", inflight = null, sending = null, checking = null, lastCheck = 0;
    const rows = new Map(), approvals = new Map();
    let lastWritten = {rows:[], approvals:[], inflight:null};
    if (storage === undefined) {
      try { storage = window.localStorage; } catch (_) { storage = null; }
      if (!storage) try { storage = window.sessionStorage; } catch (_) { storage = null; }
    }
    const warn = () => { warning = "브라우저에 초안을 보관할 수 없습니다. 일괄 저장할 때까지 이 화면을 열어 두세요."; };
    if (storage) {
      try {
        const saved = JSON.parse(storage.getItem(scope) || "{}");
        for (const [k,v] of saved.rows || []) rows.set(k,v);
        for (const [k,v] of saved.approvals || []) approvals.set(k,v);
        inflight = saved.inflight || null;
        lastWritten = copy({rows:[...rows], approvals:[...approvals], inflight});
      } catch (_) { warn(); }
    } else warn();
    function mergeLocal(previous, current, onDisk) {
      const was = new Map(previous), now = new Map(current), merged = new Map(onDisk);
      for (const [k,v] of now) if (!same(was.get(k),v)) merged.set(k,v);
      for (const [k,v] of was) if (!now.has(k) && same(merged.get(k),v)) merged.delete(k);
      return [...merged];
    }
    function persist() {
      if (!storage) return;
      try {
        const disk = JSON.parse(storage.getItem(scope) || "{}");
        const local = {rows:[...rows], approvals:[...approvals], inflight};
        const merged = {rows:mergeLocal(lastWritten.rows, local.rows, disk.rows || []),
          approvals:mergeLocal(lastWritten.approvals, local.approvals, disk.approvals || []), inflight:disk.inflight || null};
        if (!same(lastWritten.inflight, inflight) && (inflight || disk.inflight?.body.desk_request_id === lastWritten.inflight?.body.desk_request_id)) merged.inflight = inflight;
        if (!merged.rows.length && !merged.inflight) storage.removeItem(scope);
        else storage.setItem(scope, JSON.stringify(merged));
        lastWritten = copy(local);
      } catch (_) { warn(); }
    }
    const conflict = e => rows.has(e.key) && !same(rows.get(e.key).before,baseline(e));
    const source = key => [...approvals.values()].find(a => a.keys.includes(key));
    function put(e, form) {
      const raw = {...initial(e), ...copy(form)};
      delete raw.assigned_source;
      delete raw.archive_planned;
      if (!source(e.key) && same(comparable(initial(e)),comparable(raw)) && !conflict(e)) rows.delete(e.key);
      else rows.set(e.key, {before:rows.get(e.key)?.before || baseline(e), original:rows.get(e.key)?.original || initial(e), raw});
    }
    function problem(e) {
      const record = rows.get(e.key);
      if (!record) return "";
      if (e.archived || conflict(e)) return "원장 내용이 변경되었습니다. 최신 원장과 초안을 다시 대조해 주세요.";
      const group = source(e.key);
      if (group && (e.rules_revision !== group.payload.rules_revision || e.items_checked_at !== group.payload.items_checked_at)) {
        return "원본 상품 목록이나 분류 기준이 변경되었습니다. 상품 배정을 다시 확인해 주세요.";
      }
      if (group && !same(cleanRooms(record.raw.rooms),group.rooms[e.key])) return "편집한 객실명과 원본 상품 배정이 다릅니다. 상품 배정을 다시 확인해 주세요.";
      return validate(e, {...record.raw, archive_planned:group?.payload.archive_empty_keys?.includes(e.key)});
    }
    function stageApproval(e, payload, snapshot) {
      const members = snapshot.entries.filter(m => !m.archived && m.company_id === e.company_id);
      if (!members.length || !members.some(m=>m.key===e.key) || payload.revision !== snapshot.revision || payload.items_checked_at !== e.items_checked_at ||
          payload.rules_revision !== e.rules_revision || members.some(conflict)) throw Error("원장이 변경되었습니다. 원본 상품 배정을 다시 열어 주세요.");
      const grouped = Object.fromEntries(members.map(m=>[m.key,[]]));
      const names = new Set();
      for (const choice of payload.decisions) {
        if (choice.mode === "exclude") continue;
        const name = String(choice.room_name || "").trim(), n = roomIdentity(name);
        if (choice.mode !== "include" || !own(grouped,choice.target_key) || !n || names.has(n)) throw Error("모든 상품의 분류와 중복 객실명을 확인해 주세요.");
        names.add(n); grouped[choice.target_key].push(name);
      }
      const empty = members.filter(m=>!grouped[m.key].length);
      if (empty.length === members.length || !same(empty.map(m=>m.key).sort(),[...(payload.archive_empty_keys||[])].sort())) throw Error("객실이 없는 분류의 보관 여부를 확인해 주세요.");
      // Check the entire group before staging any entry.
      for (const m of members) {
        const existing = rows.get(m.key), previous = source(m.key);
        const rooms = grouped[m.key].length ? grouped[m.key] : m.rooms;
        if (existing && !same(cleanRooms(existing.raw.rooms),previous?.rooms[m.key] || m.rooms) &&
            !same(cleanRooms(existing.raw.rooms),rooms)) throw Error(m.sheet_title + "의 입력 중인 객실명과 다릅니다. 객실명 초안 또는 원본 배정을 먼저 조정해 주세요.");
        if (existing && Object.entries(existing.raw.unit_prices).some(([room,value]) => !rooms.includes(room) &&
            String(value ?? "") !== String(existing.before.unit_prices[room] ?? ""))) {
          throw Error(m.sheet_title + "에 직접 입력한 단가의 객실이 배정에서 빠집니다. 해당 객실명과 단가를 먼저 확인해 주세요.");
        }
        grouped[m.key] = rooms;
      }
      const previous = approvals.get(e.company_id);
      const before = previous?.before || Object.fromEntries(members.map(m=>[m.key, rows.has(m.key) ? copy(rows.get(m.key)) : null]));
      approvals.set(e.company_id,{company:e.company_id, keys:members.map(m=>m.key), payload:copy(payload), rooms:grouped, before});
      for (const m of members) put(m,{...(rows.get(m.key)?.raw || initial(m)), rooms:grouped[m.key].join("\n"), removed_confirmed:true});
      persist(); return members.map(m=>m.key);
    }
    function prepare(snapshot) {
      if (snapshot.busy) throw Error("진행 중인 작업이 끝난 뒤 일괄 저장해 주세요.");
      if (!rows.size) throw Error("저장할 수정 내용이 없습니다.");
      const entries = new Map(snapshot.entries.map(e => [e.key,e]));
      const edits = [];
      for (const [key,record] of rows) {
        const e = entries.get(key);
        if (!e || e.archived) throw Error((record.before.sheet_title || "항목") + " 분류가 삭제되거나 보관됐습니다. 해당 초안을 확인해 주세요.");
        const issue = problem(e);
        if (issue) throw Error(e.sheet_title + " · " + issue);
        edits.push({...editable(e,record.raw,source(key)?.payload.archive_empty_keys?.includes(key)), baseline:record.before});
      }
      const body = {revision:snapshot.revision, review_edit:true, desk_batch:true, collect_after:false,
        desk_request_id:crypto.randomUUID(), edits,
        source_approvals:[...approvals.values()].map(g=>({...g.payload, revision:snapshot.revision}))};
      return {body, originals:Object.fromEntries([...rows].map(([k,r])=>[k,JSON.stringify(r.raw)]))};
    }
    function finish(reply) {
      const sent = inflight, keys = Object.keys(sent.originals);
      if (!Array.isArray(reply?.saved_keys) || !same([...reply.saved_keys].sort(),keys.sort())) throw Error("모든 항목의 저장 확인을 기다리고 있습니다. 초안은 보관됩니다.");
      const sentGroups = new Map(sent.body.source_approvals.map(p=>[sent.body.edits.find(e=>e.key===p.key)?.company_id,p]));
      for (const edit of sent.body.edits) {
        const key = edit.key, g = approvals.get(edit.company_id), p = sentGroups.get(edit.company_id);
        const groupUnchanged = (!g && !p) || (g && p && same({...g.payload,revision:p.revision},p));
        if (groupUnchanged && JSON.stringify(rows.get(key)?.raw) === sent.originals[key]) rows.delete(key);
      }
      for (const approval of sent.body.source_approvals) {
        const company = sent.body.edits.find(e=>e.key===approval.key)?.company_id;
        const current = approvals.get(company);
        if (current && same({...current.payload, revision:approval.revision},approval)) approvals.delete(company);
      }
      inflight = null; persist(); return reply;
    }
    async function checkPending(api) {
      let job;
      try { job = await api("/api/job",{id:inflight.body.desk_request_id}); }
      catch (error) {
        if (error.code === "JOB_NOT_FOUND") return null;
        throw error;
      }
      // The authentic bridge returns idle for an absent ID. Only an explicit
      // submit can replay this ID; opening the page only checks its status.
      if (job.state === "idle") return null;
      if (job.state === "completed") return finish(job.response);
      if (["failed","interrupted","stopped","issues"].includes(job.state)) {
        inflight = null; persist(); throw Error(job.message || "일괄 저장을 완료하지 못했습니다. 초안은 보관됩니다.");
      }
      return null;
    }
    async function submit(snapshot, api) {
      if (sending) return sending;
      sending = (async () => {
        if (checking) {
          const reply = await checking;
          if (reply) return reply;
        }
        if (inflight && snapshot.cloud) {
          const reply = await checkPending(api);
          if (reply) return reply;
        }
        if (!inflight) { inflight = prepare(snapshot); persist(); }
        try {
          const result = await api("/api/apply",inflight.body);
          return finish(result);
        } catch (error) {
          if (!snapshot.cloud || error.deskTerminal) { inflight = null; persist(); }
          else if (error.deskRejected) {
            // A rejected response can occur after the server created the job.
            // Release the stable ID only after its absence or failure is confirmed.
            const status = await api("/api/job",{id:inflight.body.desk_request_id});
            if (status.state === "completed") return finish(status.response);
            if (["idle","failed","interrupted","stopped"].includes(status.state)) { inflight = null; persist(); }
          }
          throw error;
        }
      })();
      try { return await sending; } finally { sending = null; }
    }
    return {
      get size(){return rows.size;}, get saving(){return !!sending;}, get pending(){return !!inflight;},
      get storageWarning(){return warning;}, keys:()=>[...rows.keys()], has:key=>rows.has(key),
      approvalFor(key){const group = source(key); return group ? copy(group.payload) : null;},
      get(key){const r=rows.get(key); if(!r) return; const g=source(key); return {...copy(r.raw),
        assigned_source:!!g, archive_planned:g?.payload.archive_empty_keys?.includes(key) || false};},
      set(e, form){put(e,form); persist();},
      remove(key){
        const group = source(key);
        if (group) {
          // Source decisions apply to the whole vendor; restore ordinary drafts of its other categories.
          approvals.delete(group.company);
          for (const k of group.keys) {
            const existing = rows.get(k), earlier = group.before[k];
            rows.delete(k);
            if (k === key || !existing) continue;
            const raw = {...(earlier?.raw || existing.original)};
            for (const field of ["price", "region", "major", "sheet_title", "unit_prices"]) raw[field] = existing.raw[field];
            if (!same(comparable(raw), comparable(existing.original))) rows.set(k, {...existing, raw});
          }
        } else rows.delete(key);
        persist();
      },
      rebase(e){
        const r=rows.get(e.key); if(!r) return;
        if(source(e.key)) throw Error("원본 배정이 포함된 초안은 원본 상품을 다시 선택해 주세요.");
        const before=r.before, next=initial(e), current=baseline(e), old=r.original;
        if(same(cleanRooms(r.raw.rooms),before.rooms)) r.raw.rooms=next.rooms;
        for(const k of ["region","major","sheet_title","price"]) if(r.raw[k]===old[k]) r.raw[k]=next[k];
        const prices={...next.unit_prices};
        for(const name of new Set([...Object.keys(old.unit_prices),...Object.keys(r.raw.unit_prices)])) {
          if (String(old.unit_prices[name] ?? "") === String(r.raw.unit_prices[name] ?? "")) continue;
          if (own(r.raw.unit_prices,name)) Object.defineProperty(prices,name,{value:r.raw.unit_prices[name],enumerable:true,configurable:true,writable:true});
          else delete prices[name];
        }
        r.raw.unit_prices=prices;
        if(!same(current.rooms,before.rooms)) r.raw.removed_confirmed=false;
        r.before=current; r.original=next; persist();
      },
      problem, conflict, stageApproval, submit,
      async reconcile(snapshot,api){
        if (!inflight || sending || !snapshot.cloud || checking) return null;
        const job = snapshot.job;
        if (job?.id === inflight.body.desk_request_id && ["queued","running"].includes(job.state)) return null;
        if (Date.now() - lastCheck < 10000) return null;
        lastCheck = Date.now();
        checking = checkPending(api);
        try { return await checking; } finally { checking = null; }
      },
    };
  }
  return {create, initial, validate};
})();
