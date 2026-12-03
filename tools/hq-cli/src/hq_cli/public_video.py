"""Anonymous metadata extraction with host-pinned HTTPS transport and no user configuration."""

import io
import json
import re
from urllib.parse import urlsplit

from . import share_video as shared

HOSTS = {
    "youtube": (
        "youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
        "googlevideo.com",
        "ytimg.com",
        "youtubei.googleapis.com",
    ),
    "vimeo": ("vimeo.com", "vimeocdn.com", "akamaized.net"),
    "bilibili": shared.PLATFORMS["bilibili"] + shared.BILI_CDN + ("hdslb.com",),
    "douyin": ("douyin.com", "iesdouyin.com", "douyinvod.com", "douyinpic.com"),
    "xhs": ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhscdn.com"),
    "tiktok": ("tiktok.com", "tiktokcdn.com", "tiktokv.com"),
}
EXTRACTORS = {
    "youtube": "Youtube",
    "vimeo": "Vimeo",
    "bilibili": "BiliBili",
    "douyin": "Douyin",
    "xhs": "XiaoHongShu",
    "tiktok": "TikTok",
}


def public_source(link, tmp, budget):
    try:
        from yt_dlp import YoutubeDL
    except ImportError as exc:
        raise ValueError("公开解析需要安装本地 media 扩展 yt-dlp") from exc
    from yt_dlp.networking import Response
    from yt_dlp.networking.exceptions import TransportError
    from yt_dlp.utils import DownloadError

    name = shared.platform(link)
    hosts = HOSTS[name]
    if urlsplit(link).hostname in {
        "youtu.be",
        "b23.tv",
        "v.douyin.com",
        "xhslink.com",
        "xhslink.cn",
        "v.kuaishou.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "t.co",
    }:
        link = shared.fetch(
            link,
            tmp / "redirect",
            shared.PLATFORMS[name],
            budget,
            4 * 1024 * 1024,
            head=True,
        )

    class PublicDL(YoutubeDL):
        def urlopen(self, request):
            if budget["requests"] >= 15:
                raise TransportError("已达作品解析请求上限")
            if request.method not in ("HEAD", "GET", "POST"):
                raise TransportError("不支持该请求方法")
            if request.data is not None and (
                not isinstance(request.data, bytes) or len(request.data) > 256 * 1024
            ):
                raise TransportError("元数据请求体无效")
            # Extractors run anonymously. Cookies, app tokens and user auth never transfer to another origin.
            headers = {
                k: v
                for k, v in request.headers.items()
                if k.lower()
                in ("accept", "content-type", "origin", "referer", "user-agent")
            }
            dest = tmp / "extractor-response"
            try:
                target = shared.fetch(
                    request.url,
                    dest,
                    hosts,
                    budget,
                    5 * 1024 * 1024,
                    head=request.method == "HEAD",
                    public_headers=headers,
                    post_data=request.data,
                )
            except (ValueError, OSError) as exc:
                raise TransportError(str(exc)) from exc
            return Response(io.BytesIO(dest.read_bytes()), target, {})

    import logging

    logger = logging.Logger("hq-yt-dlp", level=logging.CRITICAL + 1)
    opts = {
        "logger": logger,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cachedir": False,
        "noplaylist": True,
        "geo_bypass": False,
        "socket_timeout": 10,
        "retries": 0,
        "extractor_retries": 0,
        "js_runtimes": {},
        "remote_components": set(),
    }
    try:
        with PublicDL(opts) as ydl:
            key = EXTRACTORS[name]
            ie = ydl.get_info_extractor(key)
            if not ie.suitable(link):
                raise ValueError(name + " 无受支持的具体作品链接")
            info = ydl.extract_info(link, download=False, process=False, ie_key=key)
    except (DownloadError, KeyError, ImportError) as exc:
        # Extractor messages can contain signed CDN URLs. Keep those out of receipts.
        reason = re.sub(r"https?://\S+", "[URL]", str(exc))[:350]
        raise ValueError(f"{name} 未取得许可媒体：{reason}") from None
    if (
        info.get("_type", "video") != "video"
        or info.get("is_live")
        or info.get("availability") not in (None, "public", "unlisted")
    ):
        raise ValueError("不是单个免费公开的完整作品")
    if not info.get("title") or not info.get("id") or not info.get("duration"):
        raise ValueError("缺少可核对的作品编号、标题或完整时长")
    formats = [
        f
        for f in info.get("formats", [])
        if not f.get("has_drm")
        and not f.get("fragments")
        and not f.get("is_from_start")
        and (f.get("url") or "").startswith("https://")
        and f.get("protocol", "https") == "https"
    ]
    if name in ("tiktok", "douyin"):
        formats = [f for f in formats if f.get("format_id", "").startswith("download")]
    if name == "vimeo":
        formats = [
            f
            for f in formats
            if f.get("format_id", "").lower() in ("original", "source")
        ]
    videos = [f for f in formats if f.get("vcodec") != "none" and f.get("height")]
    if not videos:
        raise ValueError("平台未返回可独立下载的完整直链轨道")
    rank = lambda f: (
        f.get("height") or 0,
        f.get("width") or 0,
        f.get("fps") or 0,
        f.get("tbr") or 0,
    )
    v = max(videos, key=rank)
    higher = [
        f
        for f in (
            formats
            if name in ("vimeo", "douyin", "tiktok")
            else info.get("formats", [])
        )
        if not f.get("has_drm") and rank(f)[:2] > rank(v)[:2]
    ]
    if higher:
        raise ValueError("更高清版本只有分段流，本次不能核实最高许可规格")
    files = [v["url"]]
    if v.get("acodec") == "none":
        audio = [
            f
            for f in formats
            if f.get("vcodec") == "none" and f.get("acodec") != "none"
        ]
        if not audio:
            raise ValueError("缺少同作品完整音轨")
        files.append(max(audio, key=lambda f: f.get("abr") or f.get("tbr") or 0)["url"])
    return (
        str(info["id"]),
        info["title"],
        files,
        hosts,
        {
            "duration": info["duration"],
            "format_id": v.get("format_id"),
            "quality_source": "匿名可下载的最高可验证画幅",
            "license": info.get("license"),
            "source_page": link,
        },
    )
