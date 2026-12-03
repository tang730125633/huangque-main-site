"""Collect one work and its own comment pages using the independent TikHub account."""

import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import uuid

from . import live_photos, local_store, share_video

MAX_PAGES = 2
LIMIT = 30
ENDPOINTS = {
    "douyin": ("douyin/web/fetch_one_video", "douyin/web/fetch_video_comments"),
    "xhs": ("xiaohongshu/app_v2/get_image_note_detail", "xiaohongshu/app_v2/get_note_comments"),
}
SHORT_HOSTS = {"v.douyin.com", "xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"}


def safe_error(exc):
    # A subprocess timeout may contain the full original signed share link in argv.
    return str(exc) if isinstance(exc, ValueError) else "请求超时或传输失败"


def credential():
    key = os.environ.get("HQ_CLI_TIKHUB_API_KEY") or os.environ.get("TIKHUB_API_KEY")
    if not key and sys.platform == "darwin":
        read = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "dbs-tikhub-api-key", "-w"],
            capture_output=True, text=True, timeout=10,
        )
        if read.returncode == 0:
            key = read.stdout.strip()
    return key or ""


def target(link):
    site = share_video.platform(link)
    host = share_video.parsed(link).hostname
    if site not in ENDPOINTS:
        raise ValueError("正文评论支持抖音和小红书单帖")
    ident = live_photos.post_id(site, link)
    if not ident and host not in SHORT_HOSTS:
        raise ValueError("需要具体作品直链、搜索弹窗或官方分享短链")
    return site, ident


def document(site, ident, payload):
    if site == "douyin":
        note = payload.get("aweme_detail") or {}
        if str(note.get("aweme_id")) != ident:
            raise ValueError("正文作品编号不匹配")
        text = note.get("desc") or ""
        title = note.get("item_title") or text.split("#", 1)[0].strip()
        tags = [v.get("hashtag_name") for v in note.get("text_extra") or []]
        count = (note.get("statistics") or {}).get("comment_count")
        author = (note.get("author") or {}).get("nickname")
        source = "https://www.douyin.com/" + ("note/" if note.get("images") else "video/") + ident
    else:
        notes = [n for group in payload.get("data") or [] if isinstance(group, dict)
                 for n in group.get("note_list") or [] if str(n.get("id")) == ident]
        if not notes:
            raise ValueError("正文笔记编号不匹配")
        note = notes[0]
        text, title = note.get("desc") or "", note.get("title") or ""
        tags = [v.get("name") for v in note.get("hash_tag") or []]
        count = note.get("comments_count")
        author = (note.get("user") or {}).get("nickname")
        source = "https://www.xiaohongshu.com/explore/" + ident
    if not (title or text):
        raise ValueError("本帖没有可读正文或标题")
    tags = [v for v in tags if v] or re.findall(r"#([^#\s\[]+)", text)
    return dict(work_id=ident, platform=site, source_url=source, title=title, text=text,
                tags=list(dict.fromkeys(tags)), author=author, displayed_count=count)


def comment_rows(site, ident, rows, parent=None):
    for row in rows:
        if not isinstance(row, dict):
            continue
        work = row.get("aweme_id") or row.get("note_id")
        if work and str(work) != ident:
            continue
        if site == "douyin":
            cid, text = row.get("cid"), row.get("text")
            images, children = row.get("image_list"), row.get("reply_comment")
            reply_to = row.get("reply_id")
        else:
            cid, text = row.get("id"), row.get("content")
            images, children = row.get("pictures") or row.get("images"), row.get("sub_comments")
            reply_to = (row.get("target_comment") or {}).get("id")
        if not cid:
            continue
        image_count = len(images) if isinstance(images, list) else 0
        text = text if isinstance(text, str) else ""
        if text.strip() or image_count:
            parent_id = parent or (str(reply_to) if reply_to and str(reply_to) != "0" else None)
            user = row.get("user") or row.get("user_info") or {}
            yield dict(id=str(cid), work_id=ident, parent_id=parent_id, level="reply" if parent_id else "top",
                       author=user.get("nickname") or user.get("nick_name"), text=text, image_count=image_count,
                       kind=("image_text" if text.strip() else "image") if image_count else "text")
        if not parent and isinstance(children, list):
            yield from comment_rows(site, ident, children, str(cid))


def markdown(result):
    lines = ["# " + (result["title"] or "作品正文"), "", result["source_url"], "",
             "作者　" + (result["author"] or "未知"), "", "## 正文", "", (result["text"] if result.get("body_status") == "available" else "正文未取得。" + result.get("body_error", "")), "",
             "## 评论", "", f"已取 {result['count']} 条，平台显示 {result['displayed_count'] if result['displayed_count'] is not None else '未知'} 条。",
             result["boundary"], ""]
    for c in result["comments"]:
        by = c["author"] or "未提供昵称"
        kind = "回复 " + c["parent_id"] if c["parent_id"] else "一级评论"
        lines.extend([f"### {by} · {kind}", "", c["text"], ""])
        if c["image_count"]:
            lines.extend([f"〔评论附图 {c['image_count']} 张〕", ""])
    return "\n".join(lines) + "\n"


def collect(link, key, tmp, source="tikhub", previous=None):
    site, ident = target(link)
    budget = {"requests": 0, "deadline": time.monotonic() + 90}
    if not ident:
        try:
            final = share_video.fetch(link, tmp / "short", share_video.PLATFORMS[site], budget, 1024 * 1024,
                                      head=True, stop_at=lambda u: bool(live_photos.post_id(site, u)))
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(safe_error(exc)) from None
        ident = live_photos.post_id(site, final)
        if not ident:
            raise ValueError("分享短链没有指向可核验的作品")
    if previous and (previous.get("work_id") != ident or previous.get("platform") != site or not previous.get("comments")):
        raise ValueError("复用的评论必须来自当前工作区内同一作品的采集任务")
    calls = 0
    receipts = []
    key_name = "aweme_id" if site == "douyin" else "note_id"

    def request(path, params):
        nonlocal calls
        calls += 1
        values = {key_name: ident, **params}
        if previous and site == "xhs":
            values = {"share_text": "https://www.xiaohongshu.com/explore/" + ident}
        query = urllib.parse.urlencode(values)
        data = share_video.read_json("https://api.tikhub.io/api/v1/" + path + "?" + query,
                                    ("api.tikhub.io",), tmp, budget, key)
        if not isinstance(data, dict):
            raise ValueError("TikHub 返回格式无效")
        echoed = data.get("params") or {}
        if isinstance(echoed, dict) and echoed.get(key_name) and str(echoed[key_name]) != ident:
            raise ValueError("供应商回执指向另一作品")
        receipts.append({"endpoint": path, "request_id": data.get("request_id"), "code": data.get("code")})
        if data.get("code") != 200 or not isinstance(data.get("data"), dict):
            raise ValueError("TikHub 未返回有效数据")
        return data["data"]

    detail_path, comments_path = ENDPOINTS[site]
    work_path = "www.douyin.com/video/" if site == "douyin" else "www.xiaohongshu.com/explore/"
    result = dict(work_id=ident, source_url="https://" + work_path + ident, platform=site,
                  text="", title="", tags=[], author=None, displayed_count=None)
    try:
        if source == "public":
            page = tmp / "public-page"
            direct = link if live_photos.post_id(site, link) else result["source_url"]
            final = share_video.fetch(direct, page, share_video.PLATFORMS[site], budget, 4 * 1024 * 1024)
            if live_photos.post_id(site, final) != ident:
                raise ValueError("公开页面没有返回指定作品")
            note = live_photos.public_note(site, page.read_text(encoding="utf-8"), ident)
            result.update(text=note.get("desc") or "", title=note.get("title") or "",
                          author=(note.get("user") or note.get("author") or {}).get("nickname"),
                          tags=[v["name"] for v in note.get("tagList") or [] if v.get("name")],
                          displayed_count=(note.get("interactInfo") or {}).get("commentCount"))
            if not (result["text"] or result["title"]):
                raise ValueError("没有可读正文或标题")
        else:
            result.update(document(site, ident, request(detail_path, {})))
        result["body_status"] = "available"
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result.update(body_status="unavailable", body_error=safe_error(exc))
    result["body_source"] = source
    comments = {}
    params = {"cursor": 0, "count": 20} if site == "douyin" else {"index": 0}
    boundary = f"达到本次最多 {MAX_PAGES} 页的上限。"
    pages = 0
    if previous:
        comments.update((c["id"], c) for c in previous["comments"])
        pages, boundary = previous["pages"], previous["boundary"]
        if result["displayed_count"] is None:
            result["displayed_count"] = previous["displayed_count"]
        result["comment_receipts"] = previous.get("comment_receipts") or previous.get("receipts", [])
    for _ in range(0 if previous else MAX_PAGES):
        try:
            page = request(comments_path, params)
            if site == "xhs":
                page = page.get("data")
            if not isinstance(page, dict) or not isinstance(page.get("comments"), list):
                raise ValueError("评论区未返回有效列表")
            work = page.get(key_name)
            if work and str(work) != ident:
                raise ValueError("评论列表作品编号不匹配")
            rows = list(comment_rows(site, ident, page["comments"]))
            if page["comments"] and not rows:
                raise ValueError("该页没有可归属的评论正文或图片")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            boundary = "评论读取中止：" + safe_error(exc)
            break
        if result["displayed_count"] is None:
            result["displayed_count"] = page.get("total") if site == "douyin" else page.get("comment_count")
        pages += 1
        for c in rows:
            comments.setdefault(c["id"], c)
            if len(comments) >= LIMIT:
                break
        if len(comments) >= LIMIT:
            boundary = f"达到本次 {LIMIT} 条上限。"
            break
        if page.get("has_more") in (False, 0, "0"):
            boundary = "接口返回当前评论列表末页，未另行展开回复。"
            break
        cursor = page.get("cursor")
        if not cursor or cursor == params.get("cursor"):
            boundary = "接口未提供可继续翻页的新游标。"
            break
        params = {**params, "cursor": cursor}
        if site == "xhs":
            if page.get("index") is None:
                boundary = "接口未提供下一页的评论索引。"
                break
            params.update(index=page["index"], pageArea=page.get("pageArea") or page.get("page_area") or "UNFOLDED")
    if result["body_status"] == "unavailable" and not comments:
        raise ValueError("正文与评论均未取得：" + result["body_error"] + "；" + boundary)
    entries = list(comments.values())
    readable = sum(bool(c["text"].strip()) for c in entries)
    result.update(provider="tikhub", comments=entries, count=len(entries), readable_count=readable,
                  pages=pages, limit=LIMIT, boundary=boundary, provider_requests=calls, receipts=receipts,
                  delivery="complete" if readable and result["body_status"] == "available" and not boundary.startswith("评论读取中止") else "partial")
    directory = local_store.root() / ("post_" + uuid.uuid4().hex)
    result.update(directory=str(directory), markdown_file=str(directory / "作品.md"), json_file=str(directory / "作品.json"))
    out = tmp / "post"
    out.mkdir()
    (out / "作品.md").write_text(markdown(result), encoding="utf-8")
    (out / "作品.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    out.replace(directory)
    return result
