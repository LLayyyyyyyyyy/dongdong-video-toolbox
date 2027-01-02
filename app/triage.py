import csv
import io
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from pydantic import BaseModel

from app.cover_cache import (
    cache_covers_batch,
    ext_to_media_type,
    find_cached_cover_path,
    find_cached_note_frame_paths,
    find_cached_url_cover_path,
    sanitize_vid,
    save_url_cover_bytes,
)

ALLOWED_MEDIA_HOST_HINTS = (
    "douyin.com",
    "douyinpic.com",
    "byteimg.com",
    "pstatp.com",
    "iesdouyin.com",
    "douyinvod.com",
    "bytevod.com",
    "bytevcloud.com",
    "bytedcdn.com",
    "bytetcdn.com",
    "douyinstatic.com",
    "ibytedtos.com",
    "zjcdn.com",
    "volccdn.com",
    "snssdk.com",
    "amemv.com",
    "hdslb.com",
    "bilivideo.com",
    "ytimg.com",
)


class TriageImportItem(BaseModel):
    url: str
    video_id: str
    title: str = ""
    author: str = "未知作者"
    author_id: str = ""
    cover_url: str = ""
    duration: int = 0
    digg_count: int = 0
    create_time: int = 0
    kind: str = "video"
    aweme_type: int = 0
    source_kind: str = "favorite"
    source_name: str = "我的喜欢"
    collects_id: str = ""
    video_candidates: Optional[List[Dict[str, Any]]] = None
    image_urls: Optional[List[str]] = None
    live_video_urls: Optional[List[str]] = None
    audio_url: Optional[str] = None


class TriageImportRequest(BaseModel):
    items: List[TriageImportItem] = []
    folders: Optional[List[Dict[str, Any]]] = None
    sync_state: Optional[Dict[str, Any]] = None
    page_url: str = ""


class TriageMarkRequest(BaseModel):
    ids: List[int] = []
    apply_to_filtered: bool = False
    filter_q: str = ""
    filter_decision: str = "all"
    filter_category: str = ""
    filter_source: str = ""
    filter_kind: str = ""
    filter_max_duration: int = 0
    filter_date_from: str = ""
    filter_date_to: str = ""
    decision: Optional[str] = None  # pending | keep | delete
    category: Optional[str] = None


class CategoryCreateRequest(BaseModel):
    name: str


class RuleCreateRequest(BaseModel):
    keywords: str
    category: str
    action: str = "keep"


class AutoClassifyRequest(BaseModel):
    overwrite: bool = False


class TriageClearRequest(BaseModel):
    scope: str = "all"  # all | done | ids
    ids: List[int] = []


class TriageExecuteRequest(BaseModel):
    download_keep: bool = True
    uncollect_after_keep: bool = True
    unlike_after_keep: bool = True
    cleanup_delete_items: bool = True
    cleanup_dead_items: bool = True
    clean_unlike: bool = True
    clean_uncollect: bool = True
    limit_keep: Optional[int] = None
    limit_delete: Optional[int] = None
    quality: str = "best"


class TriageCleanupTrialRequest(BaseModel):
    count: int = 3
    clean_unlike: bool = True
    clean_uncollect: bool = True


class BridgeDetailResponse(BaseModel):
    video_id: str = ""
    deleted: bool = False
    error: str = ""
    title: str = ""
    author: str = ""
    author_id: str = ""
    cover_url: str = ""
    duration: int = 0
    digg_count: int = 0
    kind: str = "video"
    aweme_type: int = 0
    video_candidates: Optional[List[Dict[str, Any]]] = None
    image_urls: Optional[List[str]] = None
    live_video_urls: Optional[List[str]] = None
    audio_url: Optional[str] = None


def _is_safe_cdn_url(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https"):
            return False
        host = (u.hostname or "").lower()
        return any(h in host for h in ALLOWED_MEDIA_HOST_HINTS)
    except Exception:
        return False


def _merge_sources_str(old_val: str, new_val: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*·\s*", old_val or "") if p.strip()]
    nv = (new_val or "").strip()
    if nv and nv not in parts:
        parts.append(nv)
    return " · ".join(parts)


def build_triage_router(deps: Dict[str, Any]) -> APIRouter:
    router = APIRouter()

    BASE_DIR: Path = deps["BASE_DIR"]
    DATA_DIR: Path = deps["DATA_DIR"]
    DOWNLOAD_DIR: Path = deps["DOWNLOAD_DIR"]
    db_lock = deps["db_lock"]
    get_conn = deps["get_conn"]
    load_settings = deps["load_settings"]
    save_settings = deps["save_settings"]
    extract_hashtags = deps["extract_hashtags"]
    normalize_list_folder_name = deps["normalize_list_folder_name"]
    verify_saved_path_ready = deps["verify_saved_path_ready"]
    enqueue_cleanup_item = deps["enqueue_cleanup_item"]
    cleanup_paused_state = deps["cleanup_paused_state"]
    touch_extension = deps["touch_extension"]
    pending_detail_requests = deps["pending_detail_requests"]
    fetch_douyin_detail = deps["fetch_douyin_detail"]
    request_live_douyin_detail = deps["request_live_douyin_detail"]
    start_batch_download_fn = deps["start_batch_download_fn"]
    BatchDownloadRequest = deps["BatchDownloadRequest"]
    BatchItem = deps["BatchItem"]
    open_url_in_browser = deps["open_url_in_browser"]

    def _build_filter_sql(
        q: str = "",
        decision: str = "all",
        category: str = "",
        source_name: str = "",
        kind: str = "",
        download_status: str = "",
        max_duration: int = 0,
        date_from: str = "",
        date_to: str = "",
    ) -> Tuple[str, List[Any]]:
        clauses = ["1=1"]
        params: List[Any] = []
        if decision == "cleaned":
            clauses.append("cleanup_status = 'done'")
        else:
            clauses.append("(cleanup_status IS NULL OR cleanup_status != 'done')")
            if decision and decision != "all":
                clauses.append("decision = ?")
                params.append(decision)
        if category:
            if category == "__unset__":
                clauses.append("(category = '' OR category IS NULL)")
            else:
                clauses.append("category = ?")
                params.append(category)
        if source_name:
            clauses.append("source_name LIKE ?")
            params.append(f"%{source_name}%")
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if download_status:
            clauses.append("download_status = ?")
            params.append(download_status)
        if max_duration and max_duration > 0:
            clauses.append("duration > 0 AND duration <= ?")
            params.append(int(max_duration))
        eff_pub_sql = (
            "CASE WHEN create_time > 0 THEN create_time "
            "WHEN platform = 'Douyin' AND LENGTH(video_id) >= 18 AND video_id NOT GLOB '*[^0-9]*' "
            "THEN (CAST(video_id AS INTEGER) / 4294967296) "
            "ELSE 0 END"
        )
        if date_from:
            try:
                ts0 = int(datetime.strptime(date_from.strip(), "%Y-%m-%d").timestamp())
                clauses.append(f"({eff_pub_sql}) >= ?")
                params.append(ts0)
            except Exception:
                pass
        if date_to:
            try:
                ts1 = int(datetime.strptime(date_to.strip(), "%Y-%m-%d").timestamp()) + 86399
                clauses.append(f"({eff_pub_sql}) > 0 AND ({eff_pub_sql}) <= ?")
                params.append(ts1)
            except Exception:
                pass
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(title LIKE ? OR tags LIKE ? OR author LIKE ? OR author_id LIKE ? OR category LIKE ? OR source_name LIKE ? OR video_id LIKE ?)")
            params.extend([like] * 7)
        return " AND ".join(clauses), params

    @router.post("/api/triage/import")
    def import_triage_items(req: TriageImportRequest) -> Dict[str, Any]:
        touch_extension(req.page_url)
        now_ts = time.time()
        inserted = 0
        updated = 0

        with db_lock, get_conn() as conn:
            if req.folders:
                for idx, f in enumerate(req.folders):
                    raw_name = str(f.get("name") or "").strip()
                    clean_cat = normalize_list_folder_name(raw_name)
                    if clean_cat and clean_cat not in ("单视频下载", "我的喜欢", "观看历史", "博主主页"):
                        conn.execute(
                            "INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, ?, 'collects')",
                            (clean_cat, idx + 1),
                        )

            for it in req.items:
                vid = str(it.video_id or "").strip()
                if not vid:
                    continue
                vkey = f"douyin {vid}"
                tags = extract_hashtags(it.title)
                meta = {
                    "video_id": vid,
                    "title": it.title,
                    "author": it.author,
                    "author_id": it.author_id,
                    "kind": it.kind or "video",
                    "aweme_type": it.aweme_type or (68 if it.kind == "note" else 0),
                    "video_candidates": it.video_candidates or [],
                    "image_urls": it.image_urls or [],
                    "live_video_urls": it.live_video_urls or [],
                    "audio_url": it.audio_url,
                    "collects_id": it.collects_id or "",
                }
                meta_str = json.dumps(meta, ensure_ascii=False)

                default_cat = ""
                if it.source_kind == "collects" and it.source_name:
                    cand = normalize_list_folder_name(it.source_name)
                    if cand not in ("单视频下载", "我的收藏"):
                        default_cat = cand
                        conn.execute(
                            "INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, 50, 'collects')",
                            (cand,),
                        )

                existing = conn.execute(
                    "SELECT id, source_name, category, cover_url, author_id, duration, digg_count, create_time FROM triage_items WHERE video_key = ?",
                    (vkey,),
                ).fetchone()
                if existing:
                    merged_src = _merge_sources_str(existing["source_name"], it.source_name)
                    conn.execute(
                        """
                        UPDATE triage_items
                        SET title = CASE WHEN ? != '' THEN ? ELSE title END,
                            tags = CASE WHEN ? != '' THEN ? ELSE tags END,
                            author = CASE WHEN ? != '' AND ? != '未知作者' THEN ? ELSE author END,
                            author_id = CASE WHEN ? != '' THEN ? ELSE author_id END,
                            cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END,
                            duration = CASE WHEN ? > 0 THEN ? ELSE duration END,
                            digg_count = CASE WHEN ? > 0 THEN ? ELSE digg_count END,
                            create_time = CASE WHEN ? > 0 THEN ? ELSE create_time END,
                            source_name = ?,
                            collects_id = CASE WHEN ? != '' THEN ? ELSE collects_id END,
                            category = CASE WHEN (category = '' OR category IS NULL) AND ? != '' THEN ? ELSE category END,
                            meta_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            it.title, it.title,
                            tags, tags,
                            it.author, it.author, it.author,
                            it.author_id, it.author_id,
                            it.cover_url, it.cover_url,
                            int(it.duration or 0), int(it.duration or 0),
                            int(it.digg_count or 0), int(it.digg_count or 0),
                            int(it.create_time or 0), int(it.create_time or 0),
                            merged_src,
                            it.collects_id, it.collects_id,
                            default_cat, default_cat,
                            meta_str,
                            now_ts,
                            existing["id"],
                        ),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO triage_items (
                            video_key, platform, video_id, url, title, tags, author, author_id,
                            cover_url, duration, digg_count, create_time, kind, aweme_type,
                            source_kind, source_name, collects_id, decision, category,
                            download_status, cleanup_status, output_path, meta_json, imported_at, updated_at
                        ) VALUES (?, 'Douyin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '', '', '', ?, ?, ?)
                        """,
                        (
                            vkey,
                            vid,
                            it.url,
                            it.title,
                            tags,
                            it.author or "未知作者",
                            it.author_id or "",
                            it.cover_url or "",
                            int(it.duration or 0),
                            int(it.digg_count or 0),
                            int(it.create_time or 0),
                            it.kind or "video",
                            int(it.aweme_type or (68 if it.kind == "note" else 0)),
                            it.source_kind or "favorite",
                            it.source_name or "我的喜欢",
                            it.collects_id or "",
                            default_cat,
                            meta_str,
                            now_ts,
                            now_ts,
                        ),
                    )
                    inserted += 1

            if req.sync_state and req.sync_state.get("bucket_key"):
                st = req.sync_state
                bkey = str(st["bucket_key"])
                conn.execute(
                    """
                    INSERT INTO triage_sync_state (bucket_key, source_name, cursor, has_more, total_hint, fetched_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bucket_key) DO UPDATE SET
                        source_name = excluded.source_name,
                        cursor = excluded.cursor,
                        has_more = excluded.has_more,
                        total_hint = CASE WHEN excluded.total_hint > 0 THEN excluded.total_hint ELSE triage_sync_state.total_hint END,
                        fetched_count = excluded.fetched_count,
                        updated_at = excluded.updated_at
                    """,
                    (
                        bkey,
                        str(st.get("source_name") or ""),
                        str(st.get("cursor") or "0"),
                        1 if st.get("has_more", True) else 0,
                        int(st.get("total_hint") or 0),
                        int(st.get("fetched_count") or 0),
                        now_ts,
                    ),
                )

            total_in_db = conn.execute("SELECT COUNT(*) FROM triage_items").fetchone()[0]
            conn.commit()

        # Background-cache covers (and up to 3 images for 图文) to local disk so browsing is 100% instant & offline
        cache_batch = [
            {
                "video_id": it.video_id,
                "kind": it.kind,
                "cover_url": it.cover_url,
                "image_urls": it.image_urls or [],
            }
            for it in req.items
            if it.video_id and (it.cover_url or it.image_urls)
        ]
        if cache_batch:
            threading.Thread(
                target=lambda b=cache_batch: cache_covers_batch(DATA_DIR, b, max_workers=6, opener=_open_cdn_resilient),
                daemon=True,
            ).start()

        return {"status": "ok", "inserted": inserted, "updated": updated, "total": total_in_db}

    @router.get("/api/triage/sync-state")
    def get_triage_sync_state(bucket_key: str = "") -> Dict[str, Any]:
        with db_lock, get_conn() as conn:
            if bucket_key:
                row = conn.execute("SELECT * FROM triage_sync_state WHERE bucket_key = ?", (bucket_key,)).fetchone()
                return {"state": dict(row) if row else None}
            rows = [dict(r) for r in conn.execute("SELECT * FROM triage_sync_state ORDER BY updated_at DESC").fetchall()]
            return {"states": rows}

    @router.post("/api/triage/sync-state/reset")
    def reset_triage_sync_state(bucket_key: str = "") -> Dict[str, str]:
        with db_lock, get_conn() as conn:
            if bucket_key:
                conn.execute("DELETE FROM triage_sync_state WHERE bucket_key = ?", (bucket_key,))
            else:
                conn.execute("DELETE FROM triage_sync_state")
            conn.commit()
        return {"status": "reset"}

    @router.get("/api/triage/items")
    def list_triage_items(
        q: str = "",
        decision: str = "all",
        category: str = "",
        source_name: str = "",
        kind: str = "",
        download_status: str = "",
        max_duration: int = 0,
        date_from: str = "",
        date_to: str = "",
        sort: str = "recent",
        page: int = 1,
        page_size: int = 48,
    ) -> Dict[str, Any]:
        where_sql, params = _build_filter_sql(
            q=q,
            decision=decision,
            category=category,
            source_name=source_name,
            kind=kind,
            download_status=download_status,
            max_duration=max_duration,
            date_from=date_from,
            date_to=date_to,
        )
        eff_pub_sql = (
            "CASE WHEN create_time > 0 THEN create_time "
            "WHEN platform = 'Douyin' AND LENGTH(video_id) >= 18 AND video_id NOT GLOB '*[^0-9]*' "
            "THEN (CAST(video_id AS INTEGER) / 4294967296) "
            "ELSE 0 END"
        )
        order_map = {
            "recent": "id ASC",
            "recently_updated": "COALESCE(updated_at, 0) DESC, id DESC",
            "newest_pub": f"({eff_pub_sql}) DESC, id DESC",
            "oldest_pub": f"CASE WHEN ({eff_pub_sql}) > 0 THEN ({eff_pub_sql}) ELSE 9999999999 END ASC, id ASC",
            "shortest": "CASE WHEN duration > 0 THEN duration ELSE 999999 END ASC, id ASC",
            "most_liked": "digg_count DESC, id ASC",
        }
        order_sql = order_map.get(sort, "id ASC")
        ps = max(12, min(page_size, 200))
        pg = max(1, page)
        offset = (pg - 1) * ps

        with db_lock, get_conn() as conn:
            filtered_total = conn.execute(f"SELECT COUNT(*) FROM triage_items WHERE {where_sql}", params).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT id, video_key, platform, video_id, url, title, tags, author, author_id,
                       cover_url, duration, digg_count, ({eff_pub_sql}) AS create_time, kind, aweme_type,
                       source_kind, source_name, collects_id, decision, category,
                       download_status, cleanup_status, output_path, imported_at, updated_at,
                       synced_folder_name, synced_folder_at
                FROM triage_items
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                params + [ps, offset],
            ).fetchall()

            stat_rows = conn.execute(
                "SELECT decision, COUNT(*) as cnt FROM triage_items WHERE (cleanup_status IS NULL OR cleanup_status != 'done') GROUP BY decision"
            ).fetchall()
            dec_counts = {r["decision"]: r["cnt"] for r in stat_rows}
            dl_done = conn.execute("SELECT COUNT(*) FROM triage_items WHERE download_status = 'downloaded'").fetchone()[0]
            cl_done = conn.execute("SELECT COUNT(*) FROM triage_items WHERE cleanup_status = 'done'").fetchone()[0]
            dead_cnt = conn.execute("SELECT COUNT(*) FROM triage_items WHERE download_status = 'deleted_or_private' AND cleanup_status != 'done'").fetchone()[0]

            cat_rows = conn.execute(
                "SELECT name FROM triage_categories ORDER BY sort_order ASC, name ASC"
            ).fetchall()
            src_rows = conn.execute(
                "SELECT DISTINCT source_name FROM triage_items WHERE source_name != '' ORDER BY source_name ASC"
            ).fetchall()
            cat_count_rows = conn.execute(
                "SELECT category, COUNT(*) as cnt FROM triage_items WHERE decision = 'keep' GROUP BY category"
            ).fetchall()

        cat_counts = {r["category"] or "未分类": r["cnt"] for r in cat_count_rows}
        sources_list = []
        seen_src = set()
        for r in src_rows:
            for part in re.split(r"\s*·\s*", r["source_name"] or ""):
                p = part.strip()
                if p and p not in seen_src:
                    seen_src.add(p)
                    sources_list.append(p)

        out_items: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            vid = sanitize_vid(d.get("video_id") or "")
            local_cov = ""
            local_frames: List[str] = []
            if vid:
                if find_cached_cover_path(DATA_DIR, vid) is not None:
                    local_cov = f"/api/triage/local-cover/{vid}"
                note_paths = find_cached_note_frame_paths(DATA_DIR, vid)
                if len(note_paths) >= 2:
                    local_frames = [f"/api/triage/local-cover/{vid}/{i}" for i in range(len(note_paths))]
                else:
                    tdir = DATA_DIR / "thumbs" / vid
                    if tdir.is_dir():
                        tf = [f"/api/triage/thumb-file/{vid}/{i}.jpg" for i in range(3) if (tdir / f"{i}.jpg").is_file() and (tdir / f"{i}.jpg").stat().st_size > 100]
                        if len(tf) >= 2:
                            local_frames = tf
            d["local_cover"] = local_cov
            d["local_frames"] = local_frames
            out_items.append(d)

        return {
            "total": filtered_total,
            "page": pg,
            "page_size": ps,
            "items": out_items,
            "stats": {
                "all": sum(dec_counts.values()),
                "pending": dec_counts.get("pending", 0),
                "keep": dec_counts.get("keep", 0),
                "delete": dec_counts.get("delete", 0),
                "downloaded": dl_done,
                "cleaned": cl_done,
                "dead": dead_cnt,
            },
            "categories": [r["name"] for r in cat_rows],
            "category_counts": cat_counts,
            "sources": sources_list,
        }

    @router.post("/api/triage/mark")
    def mark_triage_items(req: TriageMarkRequest) -> Dict[str, Any]:
        if not req.apply_to_filtered and not req.ids:
            raise HTTPException(status_code=400, detail="请先勾选或筛选要标记的视频")
        sets = ["updated_at = ?"]
        vals: List[Any] = [time.time()]
        if req.decision is not None:
            if req.decision not in ("pending", "keep", "delete"):
                raise HTTPException(status_code=400, detail="无效的筛选决定")
            sets.append("decision = ?")
            vals.append(req.decision)
            if req.decision == "delete":
                sets.append("category = ''")
        if req.category is not None and req.decision != "delete":
            clean_cat = normalize_list_folder_name(req.category) if req.category.strip() else ""
            if clean_cat in ("单视频下载",):
                clean_cat = req.category.strip()
            sets.append("category = ?")
            vals.append(clean_cat)

        with db_lock, get_conn() as conn:
            if req.category and req.category.strip() and req.decision != "delete":
                conn.execute(
                    "INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, 50, 'manual')",
                    (req.category.strip(),),
                )
            if req.apply_to_filtered:
                where_sql, wparams = _build_filter_sql(
                    q=req.filter_q,
                    decision=req.filter_decision,
                    category=req.filter_category,
                    source_name=req.filter_source,
                    kind=req.filter_kind,
                    max_duration=req.filter_max_duration,
                    date_from=req.filter_date_from,
                    date_to=req.filter_date_to,
                )
                cur = conn.execute(f"UPDATE triage_items SET {', '.join(sets)} WHERE {where_sql}", vals + wparams)
            else:
                placeholders = ",".join("?" * len(req.ids))
                cur = conn.execute(
                    f"UPDATE triage_items SET {', '.join(sets)} WHERE id IN ({placeholders})",
                    vals + [int(x) for x in req.ids],
                )
            affected = cur.rowcount
            conn.commit()
        return {"status": "ok", "updated": affected}

    @router.get("/api/triage/categories")
    def get_triage_categories() -> List[Dict[str, Any]]:
        with db_lock, get_conn() as conn:
            rows = conn.execute("SELECT name, sort_order, source_type FROM triage_categories ORDER BY sort_order ASC, name ASC").fetchall()
        return [dict(r) for r in rows]

    @router.post("/api/triage/categories")
    def create_triage_category(req: CategoryCreateRequest) -> Dict[str, Any]:
        name = re.sub(r'[<>:"/\\|?*\r\n\t]', "_", (req.name or "").strip()).strip(" .")
        if not name:
            raise HTTPException(status_code=400, detail="分类文件夹名称不能为空")
        with db_lock, get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, 20, 'manual')",
                (name[:50],),
            )
            conn.commit()
        return {"status": "ok", "name": name[:50]}

    @router.delete("/api/triage/categories/{name}")
    def delete_triage_category(name: str) -> Dict[str, str]:
        with db_lock, get_conn() as conn:
            conn.execute("DELETE FROM triage_categories WHERE name = ?", (name,))
            conn.commit()
        return {"status": "deleted"}

    @router.get("/api/triage/rules")
    def get_triage_rules() -> List[Dict[str, Any]]:
        with db_lock, get_conn() as conn:
            rows = conn.execute("SELECT * FROM triage_rules ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    @router.post("/api/triage/rules")
    def create_triage_rule(req: RuleCreateRequest) -> Dict[str, Any]:
        kw = (req.keywords or "").strip()
        cat = (req.category or "").strip()
        act = req.action if req.action in ("keep", "delete") else "keep"
        if not kw or (act == "keep" and not cat):
            raise HTTPException(status_code=400, detail="请填写关键词和目标分类名")
        with db_lock, get_conn() as conn:
            if cat:
                conn.execute("INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, 30, 'manual')", (cat[:50],))
            cur = conn.execute(
                "INSERT INTO triage_rules (keywords, category, action, enabled) VALUES (?, ?, ?, 1)",
                (kw, cat[:50], act),
            )
            rid = cur.lastrowid
            conn.commit()
        return {"status": "ok", "id": rid}

    @router.delete("/api/triage/rules/{rule_id}")
    def delete_triage_rule(rule_id: int) -> Dict[str, str]:
        with db_lock, get_conn() as conn:
            conn.execute("DELETE FROM triage_rules WHERE id = ?", (rule_id,))
            conn.commit()
        return {"status": "deleted"}

    @router.post("/api/triage/auto-classify")
    def auto_classify_triage(req: Optional[AutoClassifyRequest] = None) -> Dict[str, Any]:
        overwrite = bool(req and req.overwrite)
        now_ts = time.time()
        matched_count = 0
        with db_lock, get_conn() as conn:
            rules = [dict(r) for r in conn.execute("SELECT * FROM triage_rules WHERE enabled = 1 ORDER BY id DESC").fetchall()]
            if not rules:
                return {"status": "no_rules", "matched": 0}
            parsed_rules = []
            for r in rules:
                kws = [k.strip().lower() for k in re.split(r"[,，、/\s|]+", r["keywords"] or "") if k.strip()]
                if kws:
                    parsed_rules.append((kws, r["category"], r["action"]))
            if not parsed_rules:
                return {"status": "no_rules", "matched": 0}

            where_sql = "1=1" if overwrite else "decision = 'pending'"
            rows = conn.execute(f"SELECT id, title, tags, author FROM triage_items WHERE {where_sql}").fetchall()
            updates: List[Tuple[str, str, float, int]] = []
            for row in rows:
                hay = f"{row['title'] or ''} {row['tags'] or ''} {row['author'] or ''}".lower()
                for kws, cat, act in parsed_rules:
                    if any(k in hay for k in kws):
                        updates.append((act, "" if act == "delete" else cat, now_ts, row["id"]))
                        break
            if updates:
                conn.executemany("UPDATE triage_items SET decision = ?, category = ?, updated_at = ? WHERE id = ?", updates)
                matched_count = len(updates)
                conn.commit()
        return {"status": "ok", "matched": matched_count}

    @router.post("/api/triage/clear")
    def clear_triage_items(req: TriageClearRequest) -> Dict[str, Any]:
        with db_lock, get_conn() as conn:
            if req.scope == "ids" and req.ids:
                ph = ",".join("?" * len(req.ids))
                cur = conn.execute(f"DELETE FROM triage_items WHERE id IN ({ph})", [int(x) for x in req.ids])
            elif req.scope == "done":
                cur = conn.execute(
                    "DELETE FROM triage_items WHERE download_status = 'downloaded' OR cleanup_status = 'done'"
                )
            else:
                cur = conn.execute("DELETE FROM triage_items")
                conn.execute("DELETE FROM triage_sync_state")
            deleted = cur.rowcount
            conn.commit()
        return {"status": "cleared", "deleted": deleted}

    def _open_cdn_resilient(req: urllib.request.Request, timeout: float = 12.0):
        # 1) Direct connection first (fastest on domestic networks and immune to stale/dead system proxies)
        # 2) Auto-detected reachable proxy (Clash/v2rayN/env proxy) for overseas or proxied networks
        # 3) OS default opener fallback
        attempts = [lambda: urllib.request.build_opener(urllib.request.ProxyHandler({}))]
        auto_p_fn = deps.get("get_auto_proxy")
        auto_p = ""
        if callable(auto_p_fn):
            try:
                auto_p = str(auto_p_fn() or "").strip()
            except Exception:
                auto_p = ""
        if auto_p:
            attempts.append(lambda p=auto_p: urllib.request.build_opener(urllib.request.ProxyHandler({"http": p, "https": p})))
        attempts.append(lambda: urllib.request.build_opener())

        last_err: Optional[Exception] = None
        for idx, make_opener in enumerate(attempts):
            try:
                t = min(timeout, 6.0) if idx == 0 and len(attempts) > 1 else timeout
                return make_opener().open(req, timeout=t)
            except urllib.error.HTTPError:
                raise
            except Exception as e:
                last_err = e
                continue
        if last_err is not None:
            raise last_err
        raise RuntimeError("网络连接失败")

    @router.get("/api/triage/local-cover/{vid}")
    def serve_local_cover(vid: str) -> FileResponse:
        p = find_cached_cover_path(DATA_DIR, vid)
        if p is None:
            raise HTTPException(status_code=404, detail="本地封面尚未缓存")
        return FileResponse(
            str(p),
            media_type=ext_to_media_type(p.suffix),
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @router.get("/api/triage/local-cover/{vid}/{idx}")
    def serve_local_note_frame(vid: str, idx: int) -> FileResponse:
        safe_v = sanitize_vid(vid)
        if not safe_v or idx < 0 or idx > 2:
            raise HTTPException(status_code=404, detail="本地图片不存在")
        base = DATA_DIR / "covers"
        for ext in (".jpg", ".webp", ".png", ".gif"):
            p = base / f"{safe_v}_n{idx}{ext}"
            if p.is_file() and p.stat().st_size >= 256:
                return FileResponse(
                    str(p),
                    media_type=ext_to_media_type(ext),
                    headers={"Cache-Control": "public, max-age=31536000, immutable"},
                )
        raise HTTPException(status_code=404, detail="本地图片尚未缓存")

    def _scan_cover_cache() -> Dict[str, Any]:
        cdir = (DATA_DIR / "covers").resolve()
        cdir.mkdir(parents=True, exist_ok=True)
        files = 0
        total_bytes = 0
        for root, _, fnames in os.walk(cdir):
            for fn in fnames:
                fp = Path(root) / fn
                try:
                    if fp.is_file():
                        files += 1
                        total_bytes += fp.stat().st_size
                except Exception:
                    pass
        return {
            "path": str(cdir),
            "file_count": files,
            "size_bytes": total_bytes,
            "size_mb": round(total_bytes / (1024 * 1024), 2),
        }

    @router.get("/api/triage/cover-cache/info")
    def get_cover_cache_info() -> Dict[str, Any]:
        return _scan_cover_cache()

    @router.post("/api/triage/cover-cache/open")
    def open_cover_cache_dir() -> Dict[str, Any]:
        cdir = (DATA_DIR / "covers").resolve()
        cdir.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(cdir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", str(cdir)])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(cdir)])
            return {"ok": True, "path": str(cdir)}
        except Exception as e:
            return {"ok": False, "path": str(cdir), "error": str(e)}

    @router.post("/api/triage/cover-cache/clear")
    def clear_cover_cache_dir() -> Dict[str, Any]:
        import shutil
        cdir = (DATA_DIR / "covers").resolve()
        before = _scan_cover_cache()
        removed = 0
        if cdir.is_dir():
            for child in list(cdir.iterdir()):
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
                    elif child.is_file():
                        child.unlink(missing_ok=True)
                        removed += 1
                except Exception:
                    pass
        cdir.mkdir(parents=True, exist_ok=True)
        after = _scan_cover_cache()
        return {
            "ok": True,
            "removed_entries": removed,
            "freed_mb": round(max(0.0, before["size_mb"] - after["size_mb"]), 2),
            "path": str(cdir),
            "file_count": after["file_count"],
            "size_mb": after["size_mb"],
        }

    @router.get("/api/triage/cover")
    def proxy_triage_cover(url: str) -> Response:
        if not url or not _is_safe_cdn_url(url):
            raise HTTPException(status_code=400, detail="不支持的图片地址")
        cached = find_cached_url_cover_path(DATA_DIR, url)
        if cached is not None:
            return FileResponse(
                str(cached),
                media_type=ext_to_media_type(cached.suffix),
                headers={"Cache-Control": "public, max-age=604800"},
            )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Referer": "https://www.douyin.com/",
                "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
            },
        )
        try:
            with _open_cdn_resilient(req, timeout=10) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type") or "image/jpeg"
                saved = save_url_cover_bytes(DATA_DIR, url, data, ctype)
                out_type = ext_to_media_type(saved.suffix) if saved is not None else ctype
                return Response(
                    content=data,
                    media_type=out_type,
                    headers={"Cache-Control": "public, max-age=604800"},
                )
        except Exception:
            raise HTTPException(status_code=404, detail="封面加载失败")

    @router.get("/api/triage/proxy-media")
    def proxy_triage_media(url: str, request: Request) -> Response:
        if not url or not _is_safe_cdn_url(url):
            raise HTTPException(status_code=400, detail="不支持的媒体地址")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        }
        rng = request.headers.get("range")
        if rng:
            headers["Range"] = rng
        req = urllib.request.Request(url, headers=headers)
        try:
            resp = _open_cdn_resilient(req, timeout=15)
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not ctype or ctype == "application/octet-stream":
                ctype = "video/mp4"
            out_hdrs: Dict[str, str] = {"Accept-Ranges": "bytes"}
            for hk in ("Content-Length", "Content-Range"):
                if resp.headers.get(hk):
                    out_hdrs[hk] = resp.headers[hk]

            def gen():
                try:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass

            return StreamingResponse(gen(), status_code=resp.status, media_type=ctype, headers=out_hdrs)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"播放流加载失败: {e}")

    @router.get("/api/triage/local-media")
    def serve_local_triage_media(item_id: int) -> FileResponse:
        with db_lock, get_conn() as conn:
            row = conn.execute("SELECT output_path FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        if not row or not row["output_path"]:
            raise HTTPException(status_code=404, detail="本地文件不存在")
        p = Path(row["output_path"])
        if p.is_file():
            mt, _ = mimetypes.guess_type(str(p))
            return FileResponse(str(p), media_type=mt or "video/mp4")
        raise HTTPException(status_code=404, detail="文件不存在")

    def _find_ffmpeg_bin() -> str:
        import shutil
        fn = deps.get("get_ffmpeg_path")
        if callable(fn):
            try:
                p = fn()
                if p:
                    return str(p)
            except Exception:
                pass
        sys_ff = shutil.which("ffmpeg")
        if sys_ff:
            return sys_ff
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe() or ""
        except Exception:
            return ""

    @router.get("/api/triage/thumb-file/{vid}/{idx}")
    def serve_triage_thumb_file(vid: str, idx: str) -> FileResponse:
        safe_vid = re.sub(r"[^0-9A-Za-z_-]", "", vid or "")[:64]
        if not safe_vid or idx not in ("0.jpg", "1.jpg", "2.jpg"):
            raise HTTPException(status_code=400, detail="无效缩略图路径")
        fp = DATA_DIR / "thumbs" / safe_vid / idx
        if not fp.is_file() or fp.stat().st_size == 0:
            raise HTTPException(status_code=404, detail="缩略图不存在")
        return FileResponse(
            str(fp),
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    @router.get("/api/triage/thumbs")
    def get_triage_thumbs(item_id: int, force: bool = False) -> Dict[str, Any]:
        import subprocess
        with db_lock, get_conn() as conn:
            row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="作品不存在")
        it = dict(row)
        vid = re.sub(r"[^0-9A-Za-z_-]", "", str(it.get("video_id") or item_id))[:64] or str(item_id)
        cover_url = it.get("cover_url") or ""
        cover_proxy = f"/api/triage/cover?url={urllib.parse.quote(cover_url, safe='')}" if cover_url else ""

        meta: Dict[str, Any] = {}
        if it.get("meta_json"):
            try:
                meta = json.loads(it["meta_json"])
            except Exception:
                meta = {}

        # Image-post (图文): serve local disk-cached frames instantly first
        note_paths = find_cached_note_frame_paths(DATA_DIR, vid)
        if note_paths:
            return {"frames": [f"/api/triage/local-cover/{vid}/{i}" for i in range(len(note_paths))], "source": "note_cache"}
        if it.get("kind") == "note" and meta.get("image_urls"):
            imgs = [str(u) for u in meta["image_urls"] if u]
            if imgs:
                idxs = [0, len(imgs) // 2, len(imgs) - 1]
                picked: List[str] = []
                for k in idxs:
                    u = imgs[k]
                    pu = f"/api/triage/cover?url={urllib.parse.quote(u, safe='')}"
                    if pu not in picked:
                        picked.append(pu)
                return {"frames": picked, "source": "note"}

        thumb_dir = DATA_DIR / "thumbs" / vid
        cached = [thumb_dir / f"{i}.jpg" for i in range(3)]
        if all(p.is_file() and p.stat().st_size > 100 for p in cached):
            return {
                "frames": [f"/api/triage/thumb-file/{vid}/{i}.jpg" for i in range(3)],
                "source": "cache",
            }

        # Pick local file first, else cached direct stream URL
        src = ""
        is_local = False
        out_p = it.get("output_path") or ""
        if out_p and verify_saved_path_ready(out_p) and Path(out_p).is_file():
            src = str(out_p)
            is_local = True
        elif meta.get("video_candidates"):
            cand = str(meta["video_candidates"][0].get("url") or "")
            if cand.startswith(("http://", "https://")) and _is_safe_cdn_url(cand):
                src = cand

        # Skip repeated requests for recently failed/rate-limited/dead cards (10-min cooldown, unless force=1)
        if not hasattr(get_triage_thumbs, "_fail_cache"):
            get_triage_thumbs._fail_cache = {}  # type: ignore[attr-defined]
        if not force:
            fail_entry = get_triage_thumbs._fail_cache.get(item_id)  # type: ignore[attr-defined]
            if fail_entry and (time.time() - fail_entry[0]) < 600.0:
                cached_out = dict(fail_entry[1])
                cached_out["cached_fail"] = True
                return cached_out

        # Use logged-in local CDP / extension bridge only (skip unauthenticated fetch_douyin_detail probing)
        found_author = ""
        if not src and not cover_url and it.get("video_id"):
            try:
                live = request_live_douyin_detail(str(it["video_id"]), timeout=6.0)
            except Exception:
                live = None
            if live and not live.get("deleted") and (live.get("image_urls") or live.get("video_candidates") or live.get("cover_url") or not live.get("error")):
                found_author = str(live.get("author") or found_author)
                if live.get("image_urls"):
                    imgs = [str(u) for u in live["image_urls"] if u]
                    meta["image_urls"] = imgs
                    new_cover = str(live.get("cover_url") or (imgs[0] if imgs else ""))
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            "UPDATE triage_items SET cover_url = CASE WHEN cover_url = '' THEN ? ELSE cover_url END, author = CASE WHEN author IN ('', '未知作者') AND ? != '' THEN ? ELSE author END, meta_json = ? WHERE id = ?",
                            (new_cover, found_author, found_author, json.dumps(meta, ensure_ascii=False), item_id),
                        )
                        conn.commit()
                    idxs = [0, len(imgs) // 2, len(imgs) - 1]
                    picked_live: List[str] = []
                    for k in idxs:
                        pu = f"/api/triage/cover?url={urllib.parse.quote(imgs[k], safe='')}"
                        if pu not in picked_live:
                            picked_live.append(pu)
                    return {"frames": picked_live, "source": "note_bridge", "author": found_author}
                if live.get("video_candidates"):
                    cand = str(live["video_candidates"][0].get("url") or "")
                    if cand.startswith(("http://", "https://")) and _is_safe_cdn_url(cand):
                        src = cand
                        meta["video_candidates"] = live["video_candidates"][:3]
                new_cover = str(live.get("cover_url") or "")
                if new_cover:
                    cover_url = new_cover
                    cover_proxy = f"/api/triage/cover?url={urllib.parse.quote(cover_url, safe='')}"
                if new_cover or src:
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            "UPDATE triage_items SET cover_url = CASE WHEN cover_url = '' THEN ? ELSE cover_url END, author = CASE WHEN author IN ('', '未知作者') AND ? != '' THEN ? ELSE author END, duration = CASE WHEN duration = 0 THEN ? ELSE duration END, meta_json = ? WHERE id = ?",
                            (new_cover, found_author, found_author, int(live.get("duration") or 0), json.dumps(meta, ensure_ascii=False), item_id),
                        )
                        conn.commit()
                    if not it.get("duration") and live.get("duration"):
                        it["duration"] = int(live["duration"])
            elif live and live.get("deleted"):
                dead_reason = str(live.get("error") or "原作品已删除或设为私密")
                with db_lock, get_conn() as conn:
                    conn.execute(
                        "UPDATE triage_items SET download_status = 'deleted_or_private' WHERE id = ?",
                        (item_id,),
                    )
                    conn.commit()
                out_dead = {"frames": [], "source": "deleted", "deleted": True, "error": dead_reason}
                get_triage_thumbs._fail_cache[item_id] = (time.time(), out_dead)  # type: ignore[attr-defined]
                return out_dead
            elif live and live.get("error"):
                err_txt = str(live.get("error"))
                err_low = err_txt.lower()
                if any(k in err_low for k in ("风控", "限流", "验证", "captcha", "403", "429", "verify")):
                    out_rl = {"frames": [], "source": "rate_limited", "rate_limited": True, "error": err_txt}
                    get_triage_thumbs._fail_cache[item_id] = (time.time(), out_rl)  # type: ignore[attr-defined]
                    return out_rl
            else:
                out_empty = {"frames": [], "source": "none", "error": "暂未获取到详情（10分钟内不重复请求）"}
                get_triage_thumbs._fail_cache[item_id] = (time.time(), out_empty)  # type: ignore[attr-defined]
                return out_empty

        ff = _find_ffmpeg_bin()
        if src and ff:
            dur = float(it.get("duration") or 0)
            if dur >= 3:
                times = [max(0.3, round(dur * 0.05, 2)), round(dur * 0.50, 2), max(0.5, round(dur * 0.90, 2))]
            elif dur > 0:
                times = [0.1, round(dur * 0.5, 2), max(0.2, round(dur * 0.85, 2))]
            else:
                times = [0.5, 3.0, 6.0]

            thumb_dir.mkdir(parents=True, exist_ok=True)
            out_frames: List[str] = []
            for i, ts in enumerate(times):
                dst = thumb_dir / f"{i}.jpg"
                if dst.is_file() and dst.stat().st_size > 100:
                    out_frames.append(f"/api/triage/thumb-file/{vid}/{i}.jpg")
                    continue
                cmd = [ff, "-hide_banner", "-loglevel", "error", "-y"]
                if not is_local:
                    cmd += [
                        "-headers",
                        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36\r\nReferer: https://www.douyin.com/\r\n",
                    ]
                cmd += [
                    "-ss", str(ts),
                    "-i", src,
                    "-frames:v", "1",
                    "-vf", "scale=480:-2",
                    "-q:v", "5",
                    str(dst),
                ]
                try:
                    cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.run(
                        cmd,
                        timeout=12,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        creationflags=cf,
                    )
                except Exception:
                    pass
                if dst.is_file() and dst.stat().st_size > 100:
                    out_frames.append(f"/api/triage/thumb-file/{vid}/{i}.jpg")
            if out_frames:
                return {"frames": out_frames, "source": "ffmpeg", "author": found_author}

        return {"frames": [cover_proxy] if cover_proxy else [], "source": "cover" if cover_proxy else "none", "author": found_author}

    @router.get("/api/triage/preview-stream")
    def get_triage_preview_stream(item_id: int, refresh: int = 0) -> Dict[str, Any]:
        with db_lock, get_conn() as conn:
            row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="作品不存在")
        it = dict(row)
        out_p = it.get("output_path") or ""
        if out_p and verify_saved_path_ready(out_p):
            p = Path(out_p)
            if p.is_file():
                return {"kind": "video", "stream_url": f"/api/triage/local-media?item_id={item_id}", "title": it["title"], "author": it["author"], "url": it["url"]}

        meta = {}
        if it.get("meta_json"):
            try:
                meta = json.loads(it["meta_json"])
            except Exception:
                meta = {}

        if it.get("kind") == "note" and meta.get("image_urls") and not refresh:
            return {
                "kind": "note",
                "images": [f"/api/triage/cover?url={urllib.parse.quote(u, safe='')}" for u in meta["image_urls"]],
                "audio_url": f"/api/triage/proxy-media?url={urllib.parse.quote(meta['audio_url'], safe='')}" if meta.get("audio_url") else "",
                "title": it["title"],
                "author": it["author"],
                "url": it["url"],
            }

        # Use cached candidate first for instant playback unless caller explicitly requested refresh
        stream_raw = ""
        if not refresh and meta.get("video_candidates"):
            stream_raw = meta["video_candidates"][0].get("url") or ""

        live_err = ""
        if not stream_raw and it.get("video_id"):
            live = request_live_douyin_detail(it["video_id"], timeout=11.0)
            if live:
                if live.get("deleted"):
                    dead_reason = str(live.get("error") or "原作品已删除或设为私密")
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            "UPDATE triage_items SET download_status = 'deleted_or_private' WHERE id = ?",
                            (item_id,),
                        )
                        conn.commit()
                    raise HTTPException(status_code=400, detail=f"⚠️ 已确认失效：{dead_reason}")
                if live.get("error") and not live.get("image_urls") and not live.get("video_candidates"):
                    live_err = str(live.get("error"))
                l_author = str(live.get("author") or it["author"] or "未知作者")
                l_author_id = str(live.get("author_id") or it.get("author_id") or "")
                l_cover = str(live.get("cover_url") or "")
                l_dur = int(live.get("duration") or 0)
                l_digg = int(live.get("digg_count") or 0)
                if live.get("image_urls"):
                    imgs = [str(u) for u in live["image_urls"] if u]
                    meta["image_urls"] = imgs
                    if live.get("audio_url"):
                        meta["audio_url"] = str(live["audio_url"])
                    if not l_cover and imgs:
                        l_cover = imgs[0]
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            """
                            UPDATE triage_items
                            SET kind = 'note',
                                cover_url = CASE WHEN cover_url = '' THEN ? ELSE cover_url END,
                                author = CASE WHEN author IN ('', '未知作者') AND ? != '' THEN ? ELSE author END,
                                author_id = CASE WHEN author_id = '' AND ? != '' THEN ? ELSE author_id END,
                                digg_count = CASE WHEN digg_count = 0 AND ? > 0 THEN ? ELSE digg_count END,
                                meta_json = ?
                            WHERE id = ?
                            """,
                            (l_cover, l_author, l_author, l_author_id, l_author_id, l_digg, l_digg, json.dumps(meta, ensure_ascii=False), item_id),
                        )
                        conn.commit()
                    return {
                        "kind": "note",
                        "images": [f"/api/triage/cover?url={urllib.parse.quote(u, safe='')}" for u in imgs],
                        "audio_url": f"/api/triage/proxy-media?url={urllib.parse.quote(str(live['audio_url']), safe='')}" if live.get("audio_url") else "",
                        "title": live.get("title") or it["title"],
                        "author": l_author,
                        "url": it["url"],
                    }
                if live.get("video_candidates"):
                    stream_raw = live["video_candidates"][0].get("url") or ""
                    meta["video_candidates"] = live["video_candidates"][:5]
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            """
                            UPDATE triage_items
                            SET cover_url = CASE WHEN cover_url = '' THEN ? ELSE cover_url END,
                                author = CASE WHEN author IN ('', '未知作者') AND ? != '' THEN ? ELSE author END,
                                author_id = CASE WHEN author_id = '' AND ? != '' THEN ? ELSE author_id END,
                                duration = CASE WHEN duration = 0 AND ? > 0 THEN ? ELSE duration END,
                                digg_count = CASE WHEN digg_count = 0 AND ? > 0 THEN ? ELSE digg_count END,
                                meta_json = ?
                            WHERE id = ?
                            """,
                            (l_cover, l_author, l_author, l_author_id, l_author_id, l_dur, l_dur, l_digg, l_digg, json.dumps(meta, ensure_ascii=False), item_id),
                        )
                        conn.commit()

        if not stream_raw:
            if live_err:
                raise HTTPException(status_code=400, detail=f"暂未读取到预览（非确认失效）：{live_err}")
            douyin_last = float(deps.get("extension_heartbeat", {}).get("douyin_last_seen", 0.0)) if isinstance(deps.get("extension_heartbeat"), dict) else 0.0
            raise HTTPException(
                status_code=400,
                detail="暂无法获取该作品预览地址（可能是网络环境波动、抖音风控限流，或原作品已被删除/私密）",
            )

        raw_urls: List[str] = []
        for c in (meta.get("video_candidates") or []):
            cu = str((c or {}).get("url") or "").strip()
            if cu and cu not in raw_urls:
                raw_urls.append(cu)
        if stream_raw and stream_raw not in raw_urls:
            raw_urls.insert(0, stream_raw)
        proxied_urls = [f"/api/triage/proxy-media?url={urllib.parse.quote(u, safe='')}" for u in raw_urls[:5]]

        return {
            "kind": "video",
            "stream_url": proxied_urls[0],
            "stream_urls": proxied_urls,
            "title": it["title"],
            "author": it["author"],
            "url": it["url"],
        }

    @router.get("/api/triage/export-xlsx")
    def export_triage_xlsx(
        q: str = "",
        decision: str = "all",
        category: str = "",
        source_name: str = "",
    ) -> Response:
        where_sql, params = _build_filter_sql(q=q, decision=decision, category=category, source_name=source_name)
        with db_lock, get_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM triage_items WHERE {where_sql} ORDER BY id ASC",
                params,
            ).fetchall()

        wb = Workbook()
        ws = wb.active
        ws.title = "视频整理清单"
        headers = [
            "序号(勿改)",
            "视频ID(勿改)",
            "整理决定",
            "分类文件夹",
            "标题与文案",
            "标签",
            "作者",
            "抖音号或UID",
            "时长(秒)",
            "发布时间",
            "来源",
            "当前状态",
            "作品链接",
        ]
        ws.append(headers)
        hdr_fill = PatternFill("solid", fgColor="E0ECFF")
        hdr_font = Font(bold=True, color="1E293B")
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(vertical="center")

        dec_label_map = {"pending": "待决定", "keep": "有用-下载", "delete": "没用-取消"}
        for r in rows:
            pub_str = datetime.fromtimestamp(r["create_time"]).strftime("%Y-%m-%d") if r["create_time"] else ""
            st_parts = []
            if r["download_status"] == "downloaded":
                st_parts.append("已下载")
            elif r["download_status"] == "deleted_or_private":
                st_parts.append("原作品失效")
            elif r["download_status"] == "failed":
                st_parts.append("下载失败")
            if r["cleanup_status"] == "done":
                st_parts.append("抖音已清理")
            ws.append(
                [
                    r["id"],
                    r["video_id"],
                    dec_label_map.get(r["decision"], "待决定"),
                    r["category"] or "",
                    r["title"] or "",
                    r["tags"] or "",
                    r["author"] or "",
                    r["author_id"] or "",
                    r["duration"] or 0,
                    pub_str,
                    r["source_name"] or "",
                    " / ".join(st_parts) or "未处理",
                    r["url"] or "",
                ]
            )

        max_row = max(2, len(rows) + 1)
        dv = DataValidation(type="list", formula1='"待决定,有用-下载,没用-取消"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"C2:C{max_row}")
        ws.freeze_panes = "A2"
        widths = [12, 22, 14, 18, 48, 22, 18, 16, 10, 14, 18, 16, 36]
        for idx, w in enumerate(widths, start=1):
            col_letter = ws.cell(row=1, column=idx).column_letter
            ws.column_dimensions[col_letter].width = w

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        fname = f"东东视频整理清单_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        encoded = urllib.parse.quote(fname)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=\"triage.xlsx\"; filename*=UTF-8''{encoded}"},
        )

    @router.post("/api/triage/import-xlsx")
    async def import_triage_xlsx(file: UploadFile = File(...)) -> Dict[str, Any]:
        raw_bytes = await file.read()
        if not raw_bytes:
            raise HTTPException(status_code=400, detail="上传文件为空")
        filename = (file.filename or "").lower()

        rows_data: List[Tuple[Optional[int], str, str, str]] = []

        def _norm_decision(txt: str) -> Optional[str]:
            v = (txt or "").strip().lower()
            if not v:
                return None
            if any(k in v for k in ("有用", "下载", "保留", "keep", "是", "yes", "1")):
                return "keep"
            if any(k in v for k in ("没用", "取消", "不要", "删除", "删", "delete", "del", "drop", "x")):
                return "delete"
            if any(k in v for k in ("待", "未", "pending", "0")):
                return "pending"
            return None

        if filename.endswith(".csv"):
            txt = ""
            for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
                try:
                    txt = raw_bytes.decode(enc)
                    break
                except Exception:
                    continue
            reader = list(csv.reader(io.StringIO(txt)))
            if len(reader) < 2:
                raise HTTPException(status_code=400, detail="表格中没有数据行")
            hdr = [h.strip() for h in reader[0]]
            idx_id = next((i for i, h in enumerate(hdr) if "序号" in h or h == "id"), -1)
            idx_vid = next((i for i, h in enumerate(hdr) if "视频ID" in h or "video_id" in h), -1)
            idx_dec = next((i for i, h in enumerate(hdr) if "决定" in h or "decision" in h), -1)
            idx_cat = next((i for i, h in enumerate(hdr) if "分类" in h or "category" in h), -1)
            for row in reader[1:]:
                tid_v = int(row[idx_id]) if idx_id >= 0 and idx_id < len(row) and str(row[idx_id]).isdigit() else None
                vid_v = str(row[idx_vid]).strip() if idx_vid >= 0 and idx_vid < len(row) else ""
                dec_v = _norm_decision(row[idx_dec] if idx_dec >= 0 and idx_dec < len(row) else "")
                cat_v = str(row[idx_cat]).strip() if idx_cat >= 0 and idx_cat < len(row) else ""
                if dec_v:
                    rows_data.append((tid_v, vid_v, dec_v, cat_v))
        else:
            try:
                wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
                ws = wb.active
                all_rows = list(ws.iter_rows(values_only=True))
                wb.close()
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"无法读取 Excel 文件（请确认是 .xlsx 格式）: {e}")
            if len(all_rows) < 2:
                raise HTTPException(status_code=400, detail="Excel 表格里没有数据行")
            hdr = [str(c or "").strip() for c in all_rows[0]]
            idx_id = next((i for i, h in enumerate(hdr) if "序号" in h or h == "id"), 0)
            idx_vid = next((i for i, h in enumerate(hdr) if "视频ID" in h or "video_id" in h), 1)
            idx_dec = next((i for i, h in enumerate(hdr) if "决定" in h or "decision" in h), 2)
            idx_cat = next((i for i, h in enumerate(hdr) if "分类" in h or "category" in h), 3)
            for row in all_rows[1:]:
                if not row:
                    continue
                raw_tid = row[idx_id] if idx_id < len(row) else None
                tid_v = int(raw_tid) if raw_tid is not None and str(raw_tid).strip().isdigit() else None
                vid_v = str(row[idx_vid] or "").strip() if idx_vid < len(row) else ""
                dec_v = _norm_decision(str(row[idx_dec] or "") if idx_dec < len(row) else "")
                cat_v = str(row[idx_cat] or "").strip() if idx_cat < len(row) else ""
                if dec_v:
                    rows_data.append((tid_v, vid_v, dec_v, cat_v))

        now_ts = time.time()
        updated = 0
        new_cats = set()
        with db_lock, get_conn() as conn:
            for tid_v, vid_v, dec_v, cat_v in rows_data:
                clean_cat = "" if dec_v == "delete" else re.sub(r'[<>:"/\\|?*\r\n\t]', "_", cat_v).strip(" .")[:50]
                if clean_cat:
                    new_cats.add(clean_cat)
                if tid_v is not None:
                    cur = conn.execute(
                        "UPDATE triage_items SET decision = ?, category = ?, updated_at = ? WHERE id = ?",
                        (dec_v, clean_cat, now_ts, tid_v),
                    )
                elif vid_v:
                    cur = conn.execute(
                        "UPDATE triage_items SET decision = ?, category = ?, updated_at = ? WHERE video_id = ?",
                        (dec_v, clean_cat, now_ts, vid_v),
                    )
                else:
                    continue
                updated += cur.rowcount
            for c in new_cats:
                conn.execute("INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, 40, 'manual')", (c,))
            conn.commit()
        return {"status": "ok", "updated": updated}

    def _queue_cleanup_for_triage_rows(
        conn: Any,
        rows: List[Dict[str, Any]],
        do_uncollect: bool,
        do_unlike: bool,
    ) -> int:
        if not (do_uncollect or do_unlike):
            return 0
        queued = 0
        now_ts = time.time()
        for r in rows:
            vid = str(r.get("video_id") or "")
            if not vid:
                continue
            exists = conn.execute(
                "SELECT id FROM cleanup_queue WHERE platform = 'douyin' AND video_id = ? AND status IN ('pending', 'paused')",
                (vid,),
            ).fetchone()
            if exists:
                continue
            conn.execute(
                """
                INSERT INTO cleanup_queue
                (task_id, task_item_id, platform, video_id, aweme_type, url, author, title, source_list, collects_id, output_path, do_uncollect, do_unlike, status, created_at)
                VALUES ('triage_cleanup', NULL, 'douyin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    vid,
                    int(r.get("aweme_type") or 0),
                    r.get("url") or "",
                    r.get("author") or "未知作者",
                    r.get("title") or "",
                    r.get("source_name") or "",
                    r.get("collects_id") or "",
                    r.get("output_path") or "",
                    1 if do_uncollect else 0,
                    1 if do_unlike else 0,
                    now_ts,
                ),
            )
            conn.execute(
                "UPDATE triage_items SET cleanup_status = 'queued', updated_at = ? WHERE id = ?",
                (now_ts, r["id"]),
            )
            queued += 1
        return queued

    @router.post("/api/triage/execute")
    def execute_triage_plan(req: TriageExecuteRequest) -> Dict[str, Any]:
        keep_rows: List[Dict[str, Any]] = []
        delete_rows: List[Dict[str, Any]] = []
        dead_rows: List[Dict[str, Any]] = []

        with db_lock, get_conn() as conn:
            if req.download_keep:
                lim_k = f"LIMIT {int(req.limit_keep)}" if req.limit_keep and req.limit_keep > 0 else ""
                keep_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM triage_items WHERE decision = 'keep' AND download_status NOT IN ('downloaded', 'queued') ORDER BY id ASC {lim_k}"
                    ).fetchall()
                ]
            if req.cleanup_delete_items:
                lim_d = f"LIMIT {int(req.limit_delete)}" if req.limit_delete and req.limit_delete > 0 else ""
                delete_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM triage_items WHERE decision = 'delete' AND cleanup_status != 'done' ORDER BY id ASC {lim_d}"
                    ).fetchall()
                ]
            if req.cleanup_dead_items:
                dead_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM triage_items WHERE download_status = 'deleted_or_private' AND cleanup_status != 'done' ORDER BY id ASC"
                    ).fetchall()
                ]

        task_id = ""
        if keep_rows:
            batch_items = []
            triage_ids = []
            for kr in keep_rows:
                meta = {}
                if kr.get("meta_json"):
                    try:
                        meta = json.loads(kr["meta_json"])
                    except Exception:
                        meta = {}
                triage_ids.append(kr["id"])
                batch_items.append(
                    BatchItem(
                        url=kr["url"],
                        video_id=kr["video_id"],
                        title=kr["title"],
                        author=kr["author"],
                        author_id=kr["author_id"],
                        kind=kr["kind"] or "video",
                        aweme_type=int(kr.get("aweme_type") or 0),
                        video_candidates=meta.get("video_candidates"),
                        image_urls=meta.get("image_urls"),
                        live_video_urls=meta.get("live_video_urls"),
                        audio_url=meta.get("audio_url"),
                        custom_source_list=kr.get("category") or "整理归档",
                        triage_id=kr["id"],
                    )
                )
            with db_lock, get_conn() as conn:
                ph = ",".join("?" * len(triage_ids))
                conn.execute(
                    f"UPDATE triage_items SET download_status = 'queued', updated_at = ? WHERE id IN ({ph})",
                    [time.time()] + triage_ids,
                )
                conn.commit()
            res = start_batch_download_fn(
                BatchDownloadRequest(
                    items=batch_items,
                    quality=req.quality or "best",
                    list_name="整理台批量归档",
                    uncollect_after=req.uncollect_after_keep,
                    unlike_after=req.unlike_after_keep,
                )
            )
            task_id = res.get("task_id", "")

        cleanup_queued = 0
        if delete_rows or dead_rows:
            all_clean = delete_rows + [dr for dr in dead_rows if dr["id"] not in {x["id"] for x in delete_rows}]
            with db_lock, get_conn() as conn:
                cleanup_queued = _queue_cleanup_for_triage_rows(
                    conn, all_clean, do_uncollect=req.clean_uncollect, do_unlike=req.clean_unlike
                )
                conn.commit()

        return {
            "status": "started",
            "download_count": len(keep_rows),
            "task_id": task_id,
            "cleanup_queued": cleanup_queued,
        }

    @router.post("/api/triage/cleanup-trial")
    def start_cleanup_trial(req: TriageCleanupTrialRequest) -> Dict[str, Any]:
        lim = max(1, min(req.count, 5))
        with db_lock, get_conn() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM triage_items WHERE decision = 'delete' AND cleanup_status NOT IN ('done', 'queued') ORDER BY id ASC LIMIT ?",
                    (lim,),
                ).fetchall()
            ]
            queued = _queue_cleanup_for_triage_rows(conn, rows, do_uncollect=req.clean_uncollect, do_unlike=req.clean_unlike)
            if queued == 0:
                cur = conn.execute(
                    "UPDATE cleanup_queue SET status = 'pending', error = '' WHERE id IN (SELECT id FROM cleanup_queue WHERE status = 'paused' ORDER BY id ASC LIMIT ?)",
                    (lim,),
                )
                queued = cur.rowcount
            if queued == 0:
                queued = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT id FROM cleanup_queue WHERE platform = 'douyin' AND status = 'pending' ORDER BY id ASC LIMIT ?)",
                    (lim,),
                ).fetchone()[0]
            conn.commit()
        cleanup_paused_state["paused"] = False
        cleanup_paused_state["reason"] = ""
        return {"status": "ok", "trial_count": queued}

    @router.post("/api/triage/cleanup-dead")
    def cleanup_dead_triage_items() -> Dict[str, Any]:
        with db_lock, get_conn() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM triage_items WHERE download_status = 'deleted_or_private' AND cleanup_status != 'done' ORDER BY id ASC"
                ).fetchall()
            ]
            queued = _queue_cleanup_for_triage_rows(conn, rows, do_uncollect=True, do_unlike=True)
            conn.commit()
        return {"status": "ok", "queued": queued}

    # --- Theme Wallpaper & Native Folder Picker ---
    @router.get("/api/theme/current-bg")
    def get_current_bg() -> FileResponse:
        for ext in ("jpg", "jpeg", "png", "webp"):
            custom = DATA_DIR / f"custom_wallpaper.{ext}"
            if custom.exists():
                mt, _ = mimetypes.guess_type(str(custom))
                return FileResponse(str(custom), media_type=mt or "image/jpeg", headers={"Cache-Control": "no-cache"})
        default_bg = BASE_DIR / "app" / "static" / "assets" / "default_bg.jpg"
        if default_bg.exists():
            return FileResponse(str(default_bg), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
        raise HTTPException(status_code=404, detail="背景图未找到")

    @router.post("/api/theme/wallpaper")
    async def upload_custom_wallpaper(file: UploadFile = File(...)) -> Dict[str, str]:
        ext = Path(file.filename or "bg.jpg").suffix.lower().lstrip(".")
        if ext not in ("jpg", "jpeg", "png", "webp"):
            raise HTTPException(status_code=400, detail="仅支持 JPG / PNG / WebP 图片")
        raw = await file.read()
        if len(raw) > 15 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="图片不能超过 15MB")
        for old_ext in ("jpg", "jpeg", "png", "webp"):
            (DATA_DIR / f"custom_wallpaper.{old_ext}").unlink(missing_ok=True)
        target = DATA_DIR / f"custom_wallpaper.{ext}"
        target.write_bytes(raw)
        s = load_settings()
        s["theme_bg_mode"] = "custom"
        save_settings(s)
        return {"status": "ok", "url": f"/api/theme/current-bg?t={int(time.time())}"}

    @router.delete("/api/theme/wallpaper")
    def reset_custom_wallpaper() -> Dict[str, str]:
        for old_ext in ("jpg", "jpeg", "png", "webp"):
            (DATA_DIR / f"custom_wallpaper.{old_ext}").unlink(missing_ok=True)
        s = load_settings()
        s["theme_bg_mode"] = "anime"
        save_settings(s)
        return {"status": "reset", "url": f"/api/theme/current-bg?t={int(time.time())}"}

    @router.post("/api/pick-folder")
    def pick_folder_native() -> Dict[str, str]:
        import os
        import subprocess
        if os.name != "nt":
            raise HTTPException(status_code=400, detail="非 Windows 环境请直接输入路径或保留默认目录")
        s = load_settings()
        init_dir = str(s.get("download_dir", str(DOWNLOAD_DIR))).replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = '选择视频保存位置（建议选在 D 盘等空间充足的盘）'; "
            f"if (Test-Path '{init_dir}') {{ $d.SelectedPath = '{init_dir}'; }}; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; "
            "if ($d.ShowDialog($f) -eq 'OK') { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output $d.SelectedPath }"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                timeout=120,
            )
            chosen = res.stdout.decode("utf-8", errors="ignore").strip()
            if not chosen:
                return {"status": "cancelled", "path": ""}
            Path(chosen).mkdir(parents=True, exist_ok=True)
            s["download_dir"] = chosen
            save_settings(s)
            return {"status": "ok", "path": chosen}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"打开文件夹选择器失败: {e}")

    # --- Live Extension Bridge (Detail Refresh + Cleanup Poll) ---
    @router.get("/api/bridge/poll")
    def poll_extension_bridge(page_url: str = "") -> Dict[str, Any]:
        touch_extension(page_url)
        detail_reqs = []
        for req_id, info in list(pending_detail_requests.items()):
            if not info.get("dispatched"):
                info["dispatched"] = True
                detail_reqs.append({"req_id": req_id, "video_id": info["video_id"], "url": info["url"]})
            if len(detail_reqs) >= 3:
                break

        s = load_settings()
        cleanup_payload: Dict[str, Any] = {
            "paused": bool(cleanup_paused_state.get("paused")),
            "reason": cleanup_paused_state.get("reason", ""),
            "mode": s.get("cleanup_mode", "api"),
            "delay_min": float(s.get("cleanup_delay_min", 3.0)),
            "delay_max": float(s.get("cleanup_delay_max", 5.0)),
            "items": [],
        }
        if not cleanup_payload["paused"]:
            with db_lock, get_conn() as conn:
                rows = conn.execute(
                    """
                    SELECT id, task_id, task_item_id, platform, video_id, aweme_type, url, author, title,
                           source_list, collects_id, output_path, do_uncollect, do_unlike
                    FROM cleanup_queue
                    WHERE platform = 'douyin' AND status = 'pending'
                    ORDER BY id ASC
                    LIMIT 1
                    """
                ).fetchall()
                cleanup_payload["items"] = [dict(r) for r in rows]

        return {"ok": True, "detail_requests": detail_reqs, "cleanup": cleanup_payload}

    @router.post("/api/bridge/detail/{req_id}")
    def submit_bridge_detail(req_id: str, req: BridgeDetailResponse) -> Dict[str, str]:
        touch_extension()
        entry = pending_detail_requests.get(req_id)
        if entry:
            entry["result"] = req.model_dump()
            entry["event"].set()
        return {"status": "ok"}

    return router
