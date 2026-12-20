"""Versioned, bounded snapshots. Never extract arbitrary ZIP paths."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

MAX_ZIP = 8_000_000
MAX_EXPANDED = 24_000_000
FILES = {
    "db.xlsx": "객실_DB.xlsx",
    "result.xlsx": "예약현황_Result.xlsx",
    "catalog.json": "백업/통합관리/catalog.json",
    "workspace.json": "백업/통합관리/workspace.json",
    "state.json": "state.json",
    "history.json": "history.json",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unpack(data, folder, expected_hash=None):
    if len(data) > MAX_ZIP or (expected_hash and digest(data) != expected_hash):
        raise ValueError("Snapshot size or checksum mismatch")
    with ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or set(names) != set(FILES):
            raise ValueError("Unexpected snapshot file list")
        if sum(f.file_size for f in archive.infolist()) > MAX_EXPANDED:
            raise ValueError("Expanded snapshot too large")
        contents = {name: archive.read(name) for name in names}
    state = json.loads(contents["state.json"])
    if digest(contents["db.xlsx"]) != state.get("revision"):
        raise ValueError("DB revision mismatch")
    for name, path in FILES.items():
        target = Path(folder) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents[name])
    return state


def legacy_viewer_entry(row, parser_version):
    result = row.get("result") or {}
    # Older viewers use stale for totals and stale && !legacy for the review queue.
    # Mark only a healthy observation from a previous parser as a previous record.
    if (row.get("review_kind", False) is None and not row.get("archived") and not row.get("changed")
            and not row.get("review_recollection_pending") and not row.get("pending_collection")
            and result.get("status") == "정상" and result.get("stale") is True
            and result.get("counting_eligible") is not False and result.get("pricing_verified") is not False
            and result.get("parser_stale_only") is True and not result.get("superseded")
            and not result.get("legacy") and parser_version and result.get("parser_version")
            and result["parser_version"] != parser_version):
        return {**row, "result": {**result, "legacy": True, "legacy_workbook": False}}
    return row


def dated_rows(bundle, day):
    """Count active keys covered in both views of the exact snapshot being published."""
    with ZipFile(io.BytesIO(bundle)) as archive:
        state = json.loads(archive.read("state.json"))
        history = json.loads(archive.read("history.json"))
    targets = [row for row in state["entries"] if not row.get("archived") and not row.get("held")]
    confirmed = set()
    for row in targets:
        key, result = row["key"], row.get("result") or {}
        if result.get("date") != day or result.get("superseded"):
            continue
        if any(point.get("date") == day for point in history.get(key, [])):
            confirmed.add(key)
    return {"date": day, "targets": len(targets), "recorded": len(confirmed)}


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def pack(manager):
    from booking_business import history_review_marker, reviewed_histories, workbook_bytes
    manager.store.save_meta()
    state = manager.state()
    # Carry published exclusions across workers, including saved edits with no
    # new observation yet. Verified retries clear their own dates on collection.
    catalog_only = manager.job.get("kind") == "catalog"
    # Source replay belongs to the view. Do not write it back as a fresh dated
    # observation or replace the original history marker on a later worker.
    observed_entries = [] if catalog_only else [
        entry for entry in state["entries"] if not (entry.get("result") or {}).get("registered_sales_replayed")]
    for entry in observed_entries:
        marker = history_review_marker(entry)
        if marker:
            manager.data["history_reviews"].setdefault(entry["key"], {})[marker["date"]] = marker
        else:
            result = entry.get("result") or {}
            day = result.get("date")
            days = manager.data["history_reviews"].get(entry["key"], {})
            if result.get("parser_stale_only") and days.get(day) == {"date": day, "selected_day_sales": None}:
                # A parser upgrade alone creates no review or new observation.
                del days[day]
    manager.persist()
    state.update(cloud=True, folder="Google Drive", busy=False)
    # Absolute PC paths are not useful in a cloud snapshot.
    state.pop("downloads", None)
    state["job"] = dict(state["job"])
    state["job"].pop("csv", None)
    original_history = manager.store.folder / FILES["history.json"]
    if catalog_only and original_history.is_file():
        history_bytes = original_history.read_bytes()
    else:
        history = reviewed_histories(manager.histories(), observed_entries)
        history_bytes = compact_json(history)
    viewer_state = {**state, "entries": [legacy_viewer_entry(row, state["parser_version"]) for row in state["entries"]]}
    values = {
        "db.xlsx": manager.store.db.read_bytes(),
        "result.xlsx": manager.store.result.read_bytes() if catalog_only else workbook_bytes(manager.store.result, state, history),
        "catalog.json": manager.store.meta_path.read_bytes(),
        # Keep the local file readable. Transfer the same JSON values without
        # indentation to conserve Apps Script's uncompressed snapshot budget.
        "workspace.json": compact_json(json.loads(manager.state_path.read_bytes())),
        "state.json": compact_json(viewer_state),
        "history.json": history_bytes,
    }
    expanded = sum(map(len, values.values()))
    if expanded > MAX_EXPANDED:
        raise ValueError("Snapshot exceeded Apps Script storage transfer limit")
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, data in values.items():
            archive.writestr(name, data)
    data = output.getvalue()
    if len(data) > MAX_ZIP:
        raise ValueError("Snapshot exceeds transfer limit; previous Drive data preserved")
    if max(expanded / MAX_EXPANDED, len(data) / MAX_ZIP) >= .85:
        print(f"::warning::전송 용량의 85% 이상 사용 중 · 압축 전 {expanded:,}/{MAX_EXPANDED:,} · 압축 후 {len(data):,}/{MAX_ZIP:,} 바이트")
    return data
