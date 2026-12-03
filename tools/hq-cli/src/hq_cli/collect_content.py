"""Collect one work and its own comment pages using the independent TikHub account."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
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


def gate_path(link):
    path = share_video.parsed(link).path.lower()
    return any(part in ("website-login", "login", "captcha", "verify", "security") for part in path.split("/"))


def public_body(site, ident, link, tmp, budget, receipt):
    page = tmp / "public-page"
    final = share_video.fetch(link, page, share_video.PLATFORMS[site], budget, 4 * 1024 * 1024,
                              stop_at=gate_path)
    if gate_path(final):
        path = share_video.parsed(final).path
        receipt["redirect_kind"] = "login_or_verification"
        if path in ("/website-login/error", "/website-login/captcha", "/login"):
            receipt["redirect_path"] = path
        code = urllib.parse.parse_qs(share_video.parsed(final).query).get("error_code", [""])[0]
        if re.fullmatch(r"-?[0-9]{1,10}", code):
            receipt["platform_error_code"] = code
        raise ValueError("原帖请求跳转至平台登录或验证入口")
    if live_photos.post_id(site, final) != ident:
        raise ValueError("公开页面没有返回指定作品")
    raw = page.read_bytes()
    receipt["page_sha256"] = hashlib.sha256(raw).hexdigest()
    if site == "xhs":
        state = live_photos.declared_state(site, raw.decode("utf-8"))
        notes = state.get("note") if isinstance(state, dict) else None
        details = notes.get("noteDetailMap") if isinstance(notes, dict) else None
        detail = details.get(ident) if isinstance(details, dict) else None
        note = detail.get("note") if isinstance(detail, dict) else None
        if not isinstance(note, dict) or note.get("noteId") != ident:
            raise ValueError("页面未提供该笔记编号对应的原帖详情")
        receipt["body_field"] = "__INITIAL_STATE__.note.noteDetailMap[work_id].note.desc"
    else:
        note = live_photos.public_note(site, raw.decode("utf-8"), ident)
        receipt["body_field"] = "_ROUTER_DATA (matched aweme_id).desc"
    body = note.get("desc")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("该作品的正文字段为空")
    return dict(text=body, title=note.get("title") or "",
                author=(note.get("user") or note.get("author") or {}).get("nickname"),
                tags=[v["name"] for v in note.get("tagList") or [] if v.get("name")]
                     or list(dict.fromkeys(re.findall(r"#([^#\s\[]+)", body))),
                displayed_count=(note.get("interactInfo") or {}).get("commentCount"))


WEB_DETAIL = "/api/v1/xiaohongshu/web_v3/fetch_note_detail"


def web_detail_params(link):
    site, ident = target(link)
    tokens = urllib.parse.parse_qs(share_video.parsed(link).query, keep_blank_values=True).get("xsec_token", [])
    if site != "xhs" or not ident or len(tokens) != 1 or not tokens[0].strip():
        raise ValueError("Web V3 需要含唯一 xsec_token 的小红书作品直链")
    return {"note_id": ident, "xsec_token": tokens[0]}


def web_detail(link, key, tmp):
    params = web_detail_params(link)
    ident = params["note_id"]
    budget = {"requests": 0, "deadline": time.monotonic() + 45}
    receipt = {"endpoint": WEB_DETAIL, "checked_at": datetime.now(timezone.utc).isoformat(),
               "parameter_names": list(params)}
    result = dict(work_id=ident, platform="xhs", source_url="https://www.xiaohongshu.com/explore/" + ident,
                  text="", title="", author=None, tags=[], displayed_count=None, body_only=True,
                  provider="tikhub", body_source="tikhub-web-v3", comment_requests=0, source_receipt=receipt)
    page = tmp / "detail.json"
    try:
        share_video.fetch("https://api.tikhub.io" + WEB_DETAIL + "?" + urllib.parse.urlencode(params),
                          page, ("api.tikhub.io",), budget, 4 * 1024 * 1024, credential=key)
        data = json.loads(page.read_bytes())
        if not isinstance(data, dict) or data.get("code") != 200:
            raise ValueError("TikHub 未返回成功的详情回执")
        echoed = data.get("params")
        if isinstance(echoed, dict) and echoed.get("note_id", ident) != ident:
            raise ValueError("服务回执作品编号不匹配")
        payload = data.get("data")
        detail = payload.get("data") if isinstance(payload, dict) else None
        items = detail.get("items") if isinstance(detail, dict) else None
        matches = [item.get("note_card") for item in items or [] if isinstance(item, dict) and item.get("id") == ident]
        if len(matches) != 1 or not isinstance(matches[0], dict) or matches[0].get("note_id", ident) != ident:
            raise ValueError("详情列表缺少与本帖编号唯一匹配的笔记")
        card = matches[0]
        body = card.get("desc")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("该笔记未返回可读正文")
        result.update(text=body, title=card.get("title") or "", author=(card.get("user") or {}).get("nickname"),
                      tags=[tag["name"] for tag in card.get("tag_list") or [] if tag.get("name")],
                      body_status="available", delivery="complete")
        receipt["body_field"] = "data.data.items[id=work_id].note_card.desc"
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result.update(body_status="unavailable", delivery="unavailable", body_error=safe_error(exc))
    if page.is_file():
        raw = page.read_bytes()
        receipt["response_sha256"] = hashlib.sha256(raw).hexdigest()
        try:
            envelope = json.loads(raw)
        except (ValueError, UnicodeError):
            envelope = {}
        if isinstance(envelope, dict):
            if isinstance(envelope.get("detail"), dict):
                envelope = envelope["detail"]
            echoed = envelope.get("params")
            if isinstance(echoed, dict):
                receipt["note_id_matches"] = echoed.get("note_id") == ident
                receipt["share_token_matches"] = echoed.get("xsec_token") == params["xsec_token"]
            if "本次请求不会被扣费" in str(envelope.get("message_zh", "")):
                receipt["provider_billing_statement"] = "本次请求不会被扣费"
            rid = envelope.get("request_id")
            if isinstance(rid, str) and re.fullmatch(r"[a-fA-F0-9-]{32,36}", rid):
                receipt["request_id"] = rid
            if isinstance(envelope.get("code"), int):
                receipt["provider_code"] = envelope["code"]
    result["provider_requests"] = budget["requests"]
    return save(result, tmp)


def body_only(link):
    root = local_store.root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        return collect(link, "", Path(directory), "public", body_only=True)


def markdown(result):
    lines = ["# " + (result["title"] or "作品正文"), "", result["source_url"], "",
             "作者　" + (result["author"] or "未知"), "", "## 正文", "", (result["text"] if result.get("body_status") == "available" else "正文未取得。" + result.get("body_error", "")), ""]
    if result.get("body_only"):
        return "\n".join(lines) + "\n"
    lines.extend(["## 评论", "", f"已取 {result['count']} 条，平台显示 {result['displayed_count'] if result['displayed_count'] is not None else '未知'} 条。",
             result["boundary"], ""])
    for c in result["comments"]:
        by = c["author"] or "未提供昵称"
        kind = "回复 " + c["parent_id"] if c["parent_id"] else "一级评论"
        lines.extend([f"### {by} · {kind}", "", c["text"], ""])
        if c["image_count"]:
            lines.extend([f"〔评论附图 {c['image_count']} 张〕", ""])
    return "\n".join(lines) + "\n"


def collect(link, key, tmp, source="tikhub", previous=None, *, body_only=False):
    site, ident = target(link)
    budget = {"requests": 0, "deadline": time.monotonic() + 90}
    if body_only and (source != "public" or previous):
        raise ValueError("仅正文入口只允许免费公开页面")
    public_receipt = {"checked_at": datetime.now(timezone.utc).isoformat(), "http": []}
    if source == "public":
        budget["http_receipts"] = public_receipt["http"]
    if not ident:
        try:
            final = share_video.fetch(link, tmp / "short", share_video.PLATFORMS[site], budget, 1024 * 1024,
                                      head=True, stop_at=lambda u: bool(live_photos.post_id(site, u)))
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(safe_error(exc)) from None
        link = final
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
            result["source_receipt"] = public_receipt
            result.update(public_body(site, ident, link, tmp, budget, public_receipt))
        else:
            result.update(document(site, ident, request(detail_path, {})))
        result["body_status"] = "available"
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result.update(body_status="unavailable", body_error=safe_error(exc))
    result["body_source"] = source
    if body_only:
        result.update(body_only=True, provider="public", provider_requests=0, comment_requests=0,
                      delivery="complete" if result["body_status"] == "available" else "unavailable")
        return save(result, tmp)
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
    return save(result, tmp)


def save(result, tmp):
    directory = local_store.root() / ("post_" + uuid.uuid4().hex)
    result.update(directory=str(directory), markdown_file=str(directory / "作品.md"), json_file=str(directory / "作品.json"))
    out = tmp / "post"
    out.mkdir()
    (out / "作品.md").write_text(markdown(result), encoding="utf-8")
    (out / "作品.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    out.replace(directory)
    return result
