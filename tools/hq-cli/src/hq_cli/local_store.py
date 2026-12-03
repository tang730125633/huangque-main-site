"""Private CLI workspace. No connection to the historical account database."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid

from . import client


def root():
    return Path(os.environ.get("HQ_CLI_LOCAL_DIR") or Path.home() / ".local/share/hq-cli/workspace").expanduser().resolve()


def connect():
    directory = root()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(directory / "workspace.sqlite3", timeout=15)
    db.execute("PRAGMA foreign_keys=ON")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, binding TEXT NOT NULL,
            engine TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, asset_id INTEGER);
        CREATE TABLE IF NOT EXISTS job_results (id INTEGER PRIMARY KEY REFERENCES jobs(id), data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS assets (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, file TEXT UNIQUE NOT NULL, mime TEXT NOT NULL,
            sha256 TEXT NOT NULL, favorite INTEGER NOT NULL DEFAULT 0, tags TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS pending_deletes (file TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS projects (project_id TEXT PRIMARY KEY, title TEXT NOT NULL, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS local_records (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, parent TEXT REFERENCES local_records(id) ON DELETE CASCADE,
            data TEXT NOT NULL, liked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS local_requests (scope TEXT NOT NULL, key TEXT NOT NULL, binding TEXT NOT NULL,
            response TEXT NOT NULL, PRIMARY KEY(scope,key));
        CREATE TABLE IF NOT EXISTS ip_reports (project_id TEXT PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
            revision INTEGER NOT NULL, content TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS leads (lead_id TEXT PRIMARY KEY, data TEXT NOT NULL);
    """)
    purge_deleted_files(db)
    return db


def purge_deleted_files(db):
    with db:
        for row in db.execute("SELECT file FROM pending_deletes").fetchall():
            name = row["file"]
            if not re.fullmatch(r"(?:[0-9]{1,19}|[a-f0-9]{32})[.][a-z0-9-]+", name):
                raise ValueError("无效的本地副本文件名")
            (root() / name).unlink(missing_ok=True)
            db.execute("DELETE FROM pending_deletes WHERE file=?", (name,))


def new_id():
    return (1 << 50) + secrets.randbits(50)


def asset(row):
    result = dict(row)
    result.update(key="local-" + str(row["id"]), file=str(root() / row["file"]),
                  favorite=bool(row["favorite"]), tags=json.loads(row["tags"]))
    return result


def save_asset(db, kind, file, mime, digest):
    identifier = new_id()
    db.execute("INSERT INTO assets(id,kind,file,mime,sha256) VALUES(?,?,?,?,?)",
               (identifier, kind, file.name, mime, digest))
    return asset(db.execute("SELECT * FROM assets WHERE id=?", (identifier,)).fetchone())


def import_file(db, kind, path):
    opener = {"image": client._open_image, "video": client._open_video, "audio": client._open_audio}[kind]
    fd, stat, mime, expected = opener(path)
    suffix = {"quicktime": "mov", "mpeg": "mp3", "mp4": "m4a" if kind == "audio" else "mp4"}.get(mime.split("/")[1], mime.split("/")[1])
    file = root() / (uuid.uuid4().hex + "." + suffix)
    digest = hashlib.sha256()
    created = False
    try:
        with os.fdopen(fd, "rb") as src, file.open("xb") as dst:
            created = True
            remaining = stat.st_size
            while remaining:
                chunk = src.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining or src.read(1) or digest.hexdigest() != expected:
                raise ValueError("导入期间文件发生改变")
        result = save_asset(db, kind, file, mime, expected)
        db.commit()
    except BaseException:
        if created:
            file.unlink(missing_ok=True)
        raise
    return {"asset": result, "upload_id": result["key"], "scope": "local"}


def job(db, row):
    if row is None:
        raise ValueError("本地任务不存在")
    result = {key: row[key] for key in ("engine", "status", "created")}
    result["job_id"] = row["id"]
    detail = db.execute("SELECT data FROM job_results WHERE id=?", (row["id"],)).fetchone()
    if detail:
        result["result"] = json.loads(detail[0])
    if row["asset_id"]:
        record = db.execute("SELECT * FROM assets WHERE id=?", (row["asset_id"],)).fetchone()
        result["asset"] = asset(record) if record else None
    return result


def manage(db, action, p):
    if action == "task":
        return job(db, db.execute("SELECT * FROM jobs WHERE id=?", (p["job_id"],)).fetchone())
    if action == "tasks":
        categories = {"audio":("macos-say","cosyvoice-v1"), "video":("text-video-generate","collect-video"),
                      "canvas":("canvas-agent-plan",), "collect":("collect-content","collect-video","collect-transcript")}
        kind = p.get("kind")
        if kind and kind not in categories:
            raise ValueError("未支持此本地任务类型")
        engines = categories.get(kind, ())
        condition = " AND engine IN ("+",".join("?" for _ in engines)+")" if engines else ""
        limit = p.get("page_size", 20)
        rows = db.execute("SELECT * FROM jobs WHERE status!='quoted' AND created>=?" + condition +
                          " ORDER BY created DESC,rowid DESC LIMIT ? OFFSET ?",
                          (time.time()-p.get("days",30)*86400,*engines,limit,(p.get("page",1)-1)*limit))
        return {"tasks": [job(db, row) for row in rows]}
    if action == "assets":
        if p["kind"] not in {"image", "audio", "video"}:
            raise ValueError("该类原账号资产尚未迁移；本地库可查询 image、audio、video")
        rows = db.execute("SELECT * FROM assets WHERE kind=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
                          (p["kind"], p.get("limit", 60), p.get("offset", 0)))
        return {"assets": [asset(row) for row in rows]}
    if action in ("asset-favorite", "asset-tags", "asset-delete"):
        keys = p.get("keys", [p.get("key", "local-" + str(p.get("id")))])
        records = []
        for key in keys:
            row = db.execute("SELECT * FROM assets WHERE 'local-'||id=? AND kind=?", (key, p["kind"])).fetchone()
            if row is None:
                raise ValueError("本地资产不存在")
            records.append(row)
        if action == "asset-delete":
            db.executemany("INSERT INTO pending_deletes VALUES(?)", [(r["file"],) for r in records])
            db.executemany("DELETE FROM assets WHERE id=?", [(r["id"],) for r in records])
            db.commit()
            purge_deleted_files(db)
            return {"deleted": keys}
        column = "tags" if action == "asset-tags" else "favorite"
        value = json.dumps(p["tags"], ensure_ascii=False) if column == "tags" else p["favorite"]
        db.execute(f"UPDATE assets SET {column}=? WHERE id=?", (value, records[0]["id"]))
        return {column: p[column], "key": keys[0]}
    if action == "digital-ip-create":
        identifier = "local-" + uuid.uuid4().hex
        db.execute("INSERT INTO projects VALUES(?,?,1)", (identifier, p["title"]))
        return {"project_id": identifier, "title": p["title"], "revision": 1}
    if action == "digital-ip-projects":
        return {"projects": [dict(r) for r in db.execute("SELECT * FROM projects ORDER BY rowid DESC")]}
    if action.startswith("digital-ip-"):
        row = db.execute("SELECT * FROM projects WHERE project_id=?", (p["project_id"],)).fetchone()
        if row is None:
            raise ValueError("本地项目不存在")
        if action == "digital-ip-project":
            return dict(row)
        if row["revision"] != p["revision"]:
            raise ValueError("项目版本已改变，请重新读取")
        if action == "digital-ip-delete":
            db.execute("DELETE FROM projects WHERE project_id=?", (p["project_id"],))
            return {"deleted": p["project_id"]}
        db.execute("UPDATE projects SET title=?,revision=revision+1 WHERE project_id=?", (p["title"], p["project_id"]))
        return {**p, "revision": p["revision"]+1}
    if action == "leads-crm":
        rows = db.execute("SELECT data FROM leads ORDER BY rowid DESC")
        records = [json.loads(r[0]) for r in rows]
        ids = p.get("lead_ids")
        return {"leads": [r for r in records if ids is None or r["lead_id"] in ids]}
    if action == "leads-crm-upsert":
        prior = db.execute("SELECT data FROM leads WHERE lead_id=?", (p["lead_id"],)).fetchone()
        record = {**(json.loads(prior[0]) if prior else {}), **p}
        db.execute("INSERT OR REPLACE INTO leads VALUES(?,?)", (p["lead_id"], json.dumps(record)))
        return record
    if action == "leads-delete":
        for identifier in p["lead_ids"]:
            if not db.execute("DELETE FROM leads WHERE lead_id=?", (identifier,)).rowcount:
                raise ValueError("本地跟进记录不存在")
        return {"deleted": p["lead_ids"]}
    raise ValueError("未实现的本地操作")
