"""Download a gallery's own still and motion resources, bound by the source item index."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
import urllib.parse as url
import uuid

from . import local_store, share_video as media

CDN = {
    "douyin": ("douyinpic.com", "douyinvod.com", "douyin.com", "byteimg.com"),
    "xhs": ("xhscdn.com", "xiaohongshu.com"),
}


def first_url(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        v = value[0]
        return v.get("url") or v.get("src") if isinstance(v, dict) else v
    if isinstance(value, dict):
        return first_url(
            value.get("url_list") or value.get("urlList") or value.get("url")
        )
    return None


def resources(site, item):
    if not isinstance(item, dict):
        raise ValueError("图集含非对象条目")
    if site == "douyin":
        still = first_url(
            item.get("download_url_list")
            or item.get("downloadUrlList")
            or item.get("url_list")
            or item.get("urlList")
        )
        video = item.get("video") or {}
        motion = first_url(
            video.get("download_addr")
            or video.get("play_addr")
            or video.get("playAddr")
        )
        marked = bool(
            video
            or item.get("live_photo")
            or item.get("is_live_photo")
            or (
                isinstance(item.get("livePhotoType"), int) and item["livePhotoType"] > 0
            )
            or item.get("livePhoto")
        )
    else:
        still = first_url(
            item.get("original")
            or item.get("url_size_large")
            or item.get("urlDefault")
            or item.get("url")
        )
        live = item.get("livePhoto") or item.get("live_photo")
        streams = item.get("stream") or {}
        if isinstance(live, dict):
            streams = (
                (live.get("media") or {}).get("stream") or live.get("stream") or streams
            )
        tracks = (
            [
                v
                for group in streams.values()
                if isinstance(group, list)
                for v in group
                if isinstance(v, dict) and (v.get("masterUrl") or v.get("master_url"))
            ]
            if isinstance(streams, dict)
            else []
        )
        best = max(
            tracks,
            key=lambda v: (int(v.get("height") or 0), int(v.get("width") or 0)),
            default={},
        )
        motion = best.get("masterUrl") or best.get("master_url") or item.get("liveUrl")
        marked = bool(live or tracks or motion or item.get("live_photo_file_id"))
    return still, motion, marked


def post_id(site, link):
    parsed = media.parsed(link)
    path = url.unquote(parsed.path)
    if site == "douyin" and path.startswith("/user/self/search/"):
        ids = url.parse_qs(parsed.query).get("modal_id", [])
        if len(ids) != 1 or not re.fullmatch(r"[0-9]{10,22}", ids[0]):
            raise ValueError("抖音搜索弹窗必须有唯一有效的 modal_id")
        return ids[0]
    reg = (
        r"/(?:share/)?(?:note|slides|video)/(\d{10,22})/?"
        if site == "douyin"
        else r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?"
    )
    m = re.fullmatch(reg, path)
    return m[1] if m else None


def declared_state(site, page):
    # Only the normal public share page's declared JSON. No script execution or session secrets.
    key = "__INITIAL_STATE__" if site == "xhs" else "_ROUTER_DATA"
    match = re.search(r"(?:window\.)?" + key + r"\s*=\s*", page)
    if not match:
        raise ValueError("公开分享页没有可读取的作品资料")
    raw = page[match.end() :].split("</script>", 1)[0].strip().rstrip(";")
    raw = re.sub(
        r'"(?:\\.|[^"\\])*"|\bundefined\b',
        lambda m: "null" if m[0] == "undefined" else m[0],
        raw,
    )
    return json.loads(raw)


def public_note(site, page, ident):
    pending = [declared_state(site, page)]
    while pending:
        row = pending.pop()
        if isinstance(row, dict):
            rid = (
                row.get("noteId")
                or row.get("note_id")
                or row.get("aweme_id")
                or row.get("awemeId")
            )
            if str(rid) == ident and any(
                row.get(k)
                for k in (
                    "images",
                    "imageList",
                    "images_list",
                    "video",
                    "video_info_v2",
                )
            ):
                return row
            pending.extend(row.values())
        elif isinstance(row, list):
            pending.extend(row)
    raise ValueError("公开页面没有返回与作品 ID 匹配的内容")


def load_note(link, site, key, tmp, budget):
    ident = post_id(site, link)
    if site == "douyin" and media.parsed(link).path.startswith("/user/self/search/"):
        link = "https://www.douyin.com/note/" + ident
    short = media.parsed(link).hostname in (
        "v.douyin.com",
        "xhslink.com",
        "xhslink.cn",
        "www.xhslink.com",
        "www.xhslink.cn",
    )
    if not ident and not short:
        raise ValueError("需要单个图文作品或它的分享短链")
    if not key or short:
        file = tmp / "share-page"
        final = media.fetch(
            link, file, media.PLATFORMS[site], budget, 4 * 1024 * 1024, head=bool(key)
        )
        ident = ident or post_id(site, final)
        if not ident or (post_id(site, final) not in (None, ident)):
            raise ValueError("分享链接未到达可核对编号的作品页")
        if not key:
            return ident, public_note(site, file.read_text(), ident)
    if site == "douyin":
        path = "douyin/web/fetch_one_video_by_share_url"
        query = {"share_url": link}
    else:
        path = "xiaohongshu/app_v2/get_image_note_detail"
        query = {"note_id": ident}
    budget["provider_requests"] = 1
    data = media.read_json(
        "https://api.tikhub.io/api/v1/" + path + "?" + url.urlencode(query),
        ("api.tikhub.io",),
        tmp,
        budget,
        key,
    )
    if data.get("code") != 200 or not isinstance(data.get("data"), dict):
        raise ValueError("TikHub 未返回作品；本次可能计费")
    if site == "douyin":
        row = data["data"].get("aweme_detail") or {}
        if str(row.get("aweme_id")) == ident:
            return ident, row
    else:
        for part in data["data"].get("data") or []:
            for row in part.get("note_list") or []:
                if row.get("id") == ident and row.get("type") == "normal":
                    return ident, row
    raise ValueError("返回的作品或图集类型不匹配，停止重试")


def download(link, key, tmp, authorized=False, page_note=None, source=None):
    from PIL import Image

    site = media.platform(link)
    if site not in CDN:
        raise ValueError("实况照片目前只适配小红书和抖音")
    budget = {"requests": 0, "deadline": time.monotonic() + 240}
    if page_note is not None:
        ident = post_id(site, link)
        if not ident or ident != str(
            page_note.get("noteId") or page_note.get("awemeId") or ""
        ):
            raise ValueError("本地公开页清单的作品 ID 与输入不一致")
        note = page_note
    elif source == "browser":
        page_link = link
        if media.parsed(link).hostname in (
            "v.douyin.com",
            "xhslink.com",
            "xhslink.cn",
            "www.xhslink.com",
            "www.xhslink.cn",
        ):
            page_link = media.fetch(
                link,
                tmp / "short-link",
                media.PLATFORMS[site],
                budget,
                1024 * 1024,
                head=True,
                stop_at=lambda target: bool(post_id(site, target)),
            )
        ident = post_id(site, page_link)
        note = browser_note(page_link, site, ident, budget)
    else:
        ident, note = load_note(link, site, key, tmp, budget)
    if (
        note.get("forbid_save")
        or note.get("disable_save")
        or note.get("allow_download") is False
        or (note.get("video_control") or {}).get("allow_download") is False
    ):
        raise ValueError("作品已关闭保存")
    if site == "xhs" and note.get("type") == "video":
        raise ValueError("这是一条普通视频笔记，不是实况图集")
    author_allows = (
        note.get("allow_download") is True
        or (note.get("video_control") or {}).get("allow_download") is True
    )
    if not (authorized or author_allows):
        raise ValueError("已识别作品，但缺少发布者允许保存的标记或明确授权")
    items = note.get("images") or note.get("imageList") or note.get("images_list")
    if not isinstance(items, list) or not 1 <= len(items) <= 36:
        raise ValueError("没有可验证的有序图集，或超过36张")
    out = tmp / "album"
    out.mkdir()
    delivery = local_store.root() / ("gallery_" + uuid.uuid4().hex)
    entries = []
    remaining = media.LIMIT
    for index, item in enumerate(items, 1):
        still, motion, marked = resources(site, item)
        entry = {
            "index": index,
            "source_item_id": item.get("fileId") or item.get("uri"),
            "type": "live_photo" if marked else "still",
        }
        for field, location in (("still", still), ("motion", motion)):
            if not location:
                if field == "still" or marked:
                    entry[field] = {"status": "missing"}
                continue
            target = out / f"{index:02d}-{field}"
            try:
                if remaining <= 0:
                    raise ValueError("本次作品下载大小达到上限")
                location = (
                    location.replace("http://", "https://", 1)
                    if location.startswith("http://")
                    else location
                )
                media.fetch(
                    location,
                    target,
                    CDN[site],
                    budget,
                    remaining,
                    public_headers={
                        "Referer": "https://www.douyin.com/"
                        if site == "douyin"
                        else "https://www.xiaohongshu.com/"
                    },
                )
                remaining -= target.stat().st_size
                if field == "still":
                    with Image.open(target) as image:
                        fmt = image.format
                        if (
                            fmt not in ("JPEG", "PNG", "WEBP", "AVIF")
                            or image.width * image.height > 40_000_000
                        ):
                            raise ValueError("静图格式或像素数不支持")
                        image.load()
                        spec = {
                            "width": image.width,
                            "height": image.height,
                            "format": fmt,
                        }
                    suffix = {
                        "JPEG": ".jpg",
                        "PNG": ".png",
                        "WEBP": ".webp",
                        "AVIF": ".avif",
                    }[fmt]
                else:
                    spec = media.metadata(target)
                    suffix = (
                        ".mp4"
                        if "mp4" in spec["container"].split(",")
                        else ".webm"
                        if "webm" in spec["container"].split(",")
                        else None
                    )
                    if not suffix:
                        raise ValueError("实况动轨容器不支持")
                    subprocess.run(
                        [
                            "ffmpeg",
                            "-v",
                            "error",
                            "-xerror",
                            "-nostdin",
                            "-protocol_whitelist",
                            "file,pipe",
                            "-i",
                            str(target),
                            "-map",
                            "0:v:0",
                            "-map",
                            "0:a?",
                            "-f",
                            "null",
                            "-",
                        ],
                        check=True,
                        capture_output=True,
                        timeout=90,
                    )
                renamed = target.with_suffix(suffix)
                target.replace(renamed)
                entry[field] = {
                    "status": "saved",
                    "file": str(delivery / renamed.name),
                    "bytes": renamed.stat().st_size,
                    "sha256": hashlib.sha256(renamed.read_bytes()).hexdigest(),
                    **spec,
                }
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                target.unlink(missing_ok=True)
                entry[field] = {"status": "missing", "reason": str(exc)[:220]}
        entries.append(entry)
    complete = sum(
        e["type"] == "live_photo"
        and e["still"]["status"] == e["motion"]["status"] == "saved"
        for e in entries
    )
    missing = [
        e["index"]
        for e in entries
        if any(isinstance(f, dict) and f.get("status") == "missing" for f in e.values())
    ]
    if not any(
        part.get("status") == "saved"
        for entry in entries
        for part in entry.values()
        if isinstance(part, dict)
    ):
        raise ValueError(
            "没有取得可解码素材："
            + str(entries[0].get("still", {}).get("reason", "没有静图地址"))
        )
    result = {
        "platform": site,
        "source_url": url.urlunsplit((*url.urlsplit(link)[:3], "", ""))
        if site == "xhs"
        else link,
        "metadata_source": source or ("tikhub" if key else "public"),
        "work_id": ident,
        "title": note.get("title") or note.get("desc"),
        "directory": str(delivery),
        "items": entries,
        "paired_count": complete,
        "missing_indices": missing,
        "delivery": "partial" if missing or not complete else "complete",
        "requests": budget["requests"],
        "browser_requests": budget.get("browser_requests", 0),
        "provider_requests": budget.get("provider_requests", 0),
    }
    (out / "manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    out.replace(delivery)
    return result


def browser_note(link, site, ident, budget):
    import ipaddress
    import socket
    import sys

    if not ident:
        raise ValueError("普通浏览器读取需要可核对编号的具体作品页")
    host = "www.douyin.com" if site == "douyin" else "www.xiaohongshu.com"
    target = "https://" + host + "/note/" + ident if site == "douyin" else link
    ips = [i[4][0] for i in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not ips or not all(ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("公开浏览器拒绝非公网地址")
    ip = next((i for i in ips if ":" not in i), "[" + ips[0] + "]")
    params = {
        "link": target,
        "id": ident,
        "site": site,
        "ip": ip,
        "renderer": str(Path(sys.prefix).parent / "renderer"),
    }
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("read_public_gallery.cjs"))],
        input=json.dumps(params),
        capture_output=True,
        text=True,
        timeout=50,
    )
    if result.returncode or len(result.stdout) > 4 * 1024 * 1024:
        raise ValueError("独立浏览器未取得本帖媒体；可使用正常已打开页面导出的同帖清单")
    value = json.loads(result.stdout)
    budget["requests"] += value["requests"]
    budget["browser_requests"] = value["requests"]
    return value["note"]
