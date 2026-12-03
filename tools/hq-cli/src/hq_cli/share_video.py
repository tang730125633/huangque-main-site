"""Fetch owner-downloadable video files through bounded, allowlisted HTTPS requests."""

import hashlib
import html
import ipaddress
import json
from pathlib import Path
import re
import socket
import subprocess
import time
import urllib.parse as url
import uuid

from . import local_store

LIMIT = 512 * 1024 * 1024
PLATFORMS = {
    "bilibili": ("bilibili.com", "b23.tv"),
    "douyin": ("douyin.com", "iesdouyin.com"),
    "kuaishou": ("kuaishou.com", "gifshow.com"),
    "xhs": ("xiaohongshu.com", "xhslink.com", "xhslink.cn"),
    "channels": ("weixin.qq.com",),
    "youtube": ("youtube.com", "youtu.be"),
    "tiktok": ("tiktok.com",),
    "x": ("x.com", "twitter.com", "t.co"),
    "vimeo": ("vimeo.com",),
    "youku": ("youku.com",),
    "iqiyi": ("iqiyi.com",),
    "tencent": ("v.qq.com",),
    "mango": ("mgtv.com",),
    "commons": ("commons.wikimedia.org",),
    "nasa": ("images.nasa.gov",),
}
BILI_API = "https://api.tikhub.io/api/v1/bilibili/web/"
BILI_CDN = ("bilivideo.com", "bilivideo.cn", "biliapi.net")


def matches(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def parsed(link):
    if (
        not isinstance(link, str)
        or len(link) > 2048
        or re.search(r"[\\\x00-\x20\x7f]", link)
    ):
        raise ValueError("无效的 HTTPS 分享链接")
    p = url.urlsplit(link)
    if (
        p.scheme != "https"
        or p.port not in (None, 443)
        or not p.hostname
        or p.username is not None
        or p.password is not None
    ):
        raise ValueError("只接受无用户信息的 HTTPS 作品地址")
    return p


def platform(link):
    host = parsed(link).hostname
    for name, domains in PLATFORMS.items():
        if matches(host, domains):
            return name
    raise ValueError("当前独立版未支持该分享域名")


def fetch(
    link,
    dest,
    domains,
    budget,
    limit,
    *,
    credential=None,
    head=False,
    public_headers=None,
    post_data=None,
    stop_at=None,
):
    for _ in range(5):
        host = parsed(link).hostname
        if not matches(host, domains) or (credential and host != "api.tikhub.io"):
            raise ValueError("拒绝跨出平台许可范围的跳转")
        ips = {
            info[4][0]
            for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        }
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise ValueError("拒绝非公网目标")
        if host.endswith(".wikimedia.org") and any(":" in ip for ip in ips):
            ips = {ip for ip in ips if ":" in ip}
        address = ",".join("[" + ip + "]" if ":" in ip else ip for ip in sorted(ips))
        remaining = int(budget["deadline"] - time.monotonic())
        if remaining < 1:
            raise ValueError("本次下载超时")
        cmd = [
            "curl",
            "-q",
            "--silent",
            "--show-error",
            "--noproxy",
            "*",
            "--proto",
            "=https",
            "--resolve",
            f"{host}:443:{address}",
            "--connect-timeout",
            "8",
            "--max-time",
            str(remaining),
            "--max-filesize",
            str(limit),
            "--user-agent",
            "Huangque-Independent/0.16 (public media download)",
            "--output",
            str(dest),
            "--write-out",
            "%{http_code}\n%{redirect_url}",
        ]
        if public_headers:
            for field, value in public_headers.items():
                if not isinstance(value, str) or "\n" in value or "\r" in value:
                    raise ValueError("无效请求头")
                cmd += ["--header", field + ": " + value]
        if post_data is not None:
            cmd += ["--data-binary", "@-"]
        if head:
            cmd.append("--head")
        if credential:
            cmd += ["--header", "@-"]
        budget["requests"] += 1
        r = subprocess.run(
            [*cmd, "--", link],
            capture_output=True,
            timeout=remaining + 2,
            input=("Authorization: Bearer " + credential + "\n").encode()
            if credential
            else post_data,
        )
        if r.returncode:
            raise ValueError(f"{host} 传输失败 curl={r.returncode}")
        code, redirect = r.stdout.decode().split("\n", 1)
        if not credential and "http_receipts" in budget:
            fields = url.parse_qs(parsed(link).query)
            budget["http_receipts"].append({
                "host": host, "http_status": int(code), "method": "HEAD" if head else "GET",
                "share_parameters": [name for name in ("xsec_token", "xsec_source", "source") if name in fields],
            })
        if code in ("301", "302", "303", "307", "308"):
            if credential:
                raise ValueError("供应商 API 意外重定向，已停止")
            next_host = parsed(redirect).hostname
            if not matches(next_host, domains):
                raise ValueError("拒绝跨出平台许可范围的跳转")
            if stop_at and stop_at(redirect):
                return redirect
            if next_host != host:
                post_data, public_headers = None, None
            link = redirect
            continue
        if code != "200":
            raise ValueError(f"{host} HTTP {code}")
        return link
    raise ValueError("重定向次数过多")


def read_json(link, hosts, tmp, budget, credential=None):
    path = tmp / "metadata.json"
    fetch(link, path, hosts, budget, 4 * 1024 * 1024, credential=credential)
    return json.loads(path.read_bytes())


def nasa(link, tmp, budget):
    match = re.fullmatch(r"/details/([\w.-]{1,160})/?", parsed(link).path)
    if not match:
        raise ValueError("需要 NASA Image and Video Library 的具体作品页")
    ident = match[1]
    base = "https://images-api.nasa.gov/"
    meta = read_json(
        base + "search?" + url.urlencode({"nasa_id": ident, "media_type": "video"}),
        ("images-api.nasa.gov",),
        tmp,
        budget,
    )
    rows = [
        d
        for i in meta["collection"]["items"]
        for d in i["data"]
        if d.get("nasa_id") == ident
    ]
    if len(rows) != 1:
        raise ValueError("不能唯一识别 NASA 作品")
    files = read_json(
        base + "asset/" + url.quote(ident), ("images-api.nasa.gov",), tmp, budget
    )
    urls = [
        i["href"]
        for i in files["collection"]["items"]
        if i["href"].lower().endswith("~orig.mp4")
    ]
    if len(urls) != 1:
        raise ValueError("未提供唯一的官方全长 MP4 下载")
    return (
        ident,
        rows[0]["title"],
        [urls[0].replace("http://", "https://", 1)],
        ("images-assets.nasa.gov",),
        {
            "attribution": rows[0].get("center"),
            "quality_source": "NASA asset manifest ~orig.mp4",
        },
    )


def commons(link, tmp, budget):
    path = url.unquote(parsed(link).path)
    if not path.startswith("/wiki/File:"):
        raise ValueError("需要 Wikimedia Commons 文件说明页")
    title = path[6:]
    dest = tmp / "file-page"
    fetch(link, dest, PLATFORMS["commons"], budget, 4 * 1024 * 1024)
    page = html.unescape(dest.read_text())
    original = re.search(
        r'class="fullMedia"[^>]*>.*?<a [^>]*href="([^"]+)"[^>]*>Original file</a>',
        page,
        re.S,
    )
    license_name = re.search(r'class="licensetpl_short"[^>]*>([^<]+)', page)
    ident = re.search(r'"wgArticleId":([1-9][0-9]*)', page)
    if (
        not original
        or not license_name
        or not ident
        or not re.search(r"\.(webm|mp4|ogv)$", title, re.I)
    ):
        raise ValueError("未找到文件页的原始视频链接与开放许可")
    return (
        ident[1],
        title,
        [original[1]],
        ("upload.wikimedia.org",),
        {
            "license": license_name[1],
            "attribution_url": link,
            "quality_source": "Commons official Original file link",
        },
    )


def metadata(path):
    args = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    value = json.loads(subprocess.check_output(args, timeout=40))
    videos = [
        s
        for s in value["streams"]
        if s["codec_type"] == "video"
        and not s.get("disposition", {}).get("attached_pic")
    ]
    if not videos or float(value["format"].get("duration", 0)) <= 0:
        raise ValueError("下载未交付可播放的完整视频")
    v = videos[0]
    return {
        "container": value["format"]["format_name"],
        "duration": float(value["format"]["duration"]),
        "width": v["width"],
        "height": v["height"],
        "video_codec": v["codec_name"],
        "audio_tracks": [
            {"codec": s["codec_name"], "channels": s.get("channels")}
            for s in value["streams"]
            if s["codec_type"] == "audio"
        ],
        "bytes": path.stat().st_size,
    }


def download(db, link, tmp, credential=None, source=None, authorized=False):
    name = platform(link)
    budget = {"requests": 0, "deadline": time.monotonic() + 240}
    try:
        if name == "nasa":
            ident, title, urls, hosts, extra = nasa(link, tmp, budget)
        elif name == "commons":
            ident, title, urls, hosts, extra = commons(link, tmp, budget)
        elif name == "xhs":
            ident, title, urls, hosts, extra = xiaohongshu(
                link, tmp, budget, credential, authorized
            )
        elif name == "douyin":
            ident, title, urls, hosts, extra = douyin(
                link, tmp, budget, credential, source == "tikhub-sample"
            )
        elif name == "bilibili":
            ident, title, urls, hosts, extra = bili(link, tmp, budget, credential)
        else:
            from .public_video import public_source

            ident, title, urls, hosts, extra = public_source(link, tmp, budget)
        parts = []
        total = 0
        for idx, target in enumerate(urls):
            part = tmp / ("part" + str(idx))
            fetch(
                target,
                part,
                hosts,
                budget,
                LIMIT - total,
                public_headers={"Referer": "https://www.bilibili.com/"}
                if name == "bilibili"
                else None,
            )
            total += part.stat().st_size
            parts.append(part)
        if extra.get("source_bytes") and total != extra["source_bytes"]:
            raise ValueError("文件长度与平台记录不符")
        result = parts[0]
        if len(parts) == 2:
            result = tmp / "mux.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-i",
                    str(parts[0]),
                    "-protocol_whitelist",
                    "file,pipe",
                    "-i",
                    str(parts[1]),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c",
                    "copy",
                    str(result),
                ],
                check=True,
                capture_output=True,
                timeout=180,
            )
        info = metadata(result)
        if extra.get("duration"):
            difference = info["duration"] - extra["duration"]
            # Douyin's permitted download includes a branded outro (~3 seconds) beyond the player duration.
            if difference < -2 or difference > (3.5 if name == "douyin" else 2):
                raise ValueError(
                    f"下载时长 {info['duration']} 秒与作品 {extra['duration']} 秒不符"
                )
            extra["source_duration_seconds"] = extra["duration"]
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(result),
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
            timeout=300,
        )
        formats = info.pop("container").split(",")
        suffix = (
            ".webm"
            if "webm" in formats
            else ".ogv"
            if "ogg" in formats
            else ".mp4"
            if "mp4" in formats
            else None
        )
        if suffix is None:
            raise ValueError("暂不支持交付此容器格式")
        output = local_store.root() / (uuid.uuid4().hex + suffix)
        with result.open("rb") as f:
            digest = hashlib.sha256()
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
            digest = digest.hexdigest()
        result.replace(output)
        try:
            asset = local_store.save_asset(
                db, "video", output, "video/" + suffix[1:], digest
            )
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return {
            "platform": name,
            "source_url": url.urlunsplit((*url.urlsplit(link)[:3], "", ""))
            if name == "xhs"
            else link,
            "work_id": ident,
            "title": title,
            "asset": asset,
            "file": str(output),
            "requests": budget["requests"],
            "provider_requests": budget.get("provider_requests", 0),
            **extra,
            **info,
        }
    except (ValueError, OSError, KeyError, IndexError, subprocess.SubprocessError) as e:
        raise ValueError(
            f"{name}: {e}；请求 {budget['requests']} 次，未自动重试"
        ) from e


def bili(link, tmp, budget, key):
    if parsed(link).hostname in ("b23.tv", "www.b23.tv"):
        link = fetch(
            link,
            tmp / "redirect",
            PLATFORMS["bilibili"],
            budget,
            1024 * 1024,
            head=True,
        )
    match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", parsed(link).path)
    if not match or url.parse_qs(parsed(link).query).get("p", ["1"]) != ["1"]:
        raise ValueError("当前路线需要 B 站单集 BV 号或普通短链")
    ident = match[1]

    def call(action, query):
        budget["provider_requests"] = budget.get("provider_requests", 0) + 1
        data = read_json(
            BILI_API + action + "?" + url.urlencode(query),
            ("api.tikhub.io",),
            tmp,
            budget,
            key,
        )
        for _ in range(3):
            if not isinstance(data, dict) or data.get("code", 0) not in (0, 200):
                raise ValueError("TikHub 未返回有效作品")
            if not isinstance(data.get("data"), dict):
                break
            data = data["data"]
        return data

    def official(path, params):
        result = read_json(
            "https://api.bilibili.com" + path + "?" + url.urlencode(params),
            ("api.bilibili.com",),
            tmp,
            budget,
        )
        if result.get("code") != 0 or not isinstance(result.get("data"), dict):
            raise ValueError(
                "B站公开接口拒绝或未返回作品，code=" + str(result.get("code"))
            )
        return result["data"]

    detail = (
        call("fetch_one_video", {"bv_id": ident})
        if key
        else official("/x/web-interface/view", {"bvid": ident})
    )
    if (
        detail.get("bvid") != ident
        or detail.get("videos", 1) != 1
        or not detail.get("duration")
        or not detail.get("title")
    ):
        raise ValueError("作品标识、时长或单集条件未核实")
    if detail.get("rights", {}).get("download") != 1:
        raise ValueError("平台未允许下载该作品")
    if (
        any(
            detail.get("rights", {}).get(k)
            for k in ("ugc_pay", "ugc_pay_preview", "arc_pay", "pay", "is_stein_gate")
        )
        or detail.get("is_upower_exclusive")
        or detail.get("is_stein_gate")
    ):
        raise ValueError("该作品有购买、专属或互动播放限制")
    play = (
        call(
            "fetch_video_play_info", {"url": "https://www.bilibili.com/video/" + ident}
        )
        if key
        else official(
            "/x/player/playurl",
            {"bvid": ident, "cid": detail["cid"], "qn": 127, "fnval": 4048, "fourk": 1},
        )
    )
    if (
        play.get("is_preview")
        or play.get("has_paid")
        or play.get("drm_type")
        or play.get("is_drm")
    ):
        raise ValueError("播放接口返回预览或受保护媒体")
    dash = play.get("dash") or {}

    def track(kind):
        available = [
            s
            for s in dash.get(kind, [])
            if (s.get("baseUrl") or s.get("base_url"))
            and not s.get("drm")
            and not s.get("ContentProtection")
        ]
        if not available:
            raise ValueError("未返回完整的 DASH 音视频轨道")
        s = max(
            available,
            key=lambda s: (
                int(s.get("height", 0)),
                int(s.get("width", 0)),
                int(s.get("bandwidth", 0)),
            ),
        )
        return s.get("baseUrl") or s["base_url"]

    return (
        ident,
        detail["title"],
        [track("video"), track("audio")],
        BILI_CDN,
        {
            "duration": detail["duration"],
            "quality_source": "最高已授权 DASH 画幅与码率，原轨合并",
        },
    )


def douyin(link, tmp, budget, key, sample=False):
    if parsed(link).path.startswith("/user/self/search/"):
        from .live_photos import post_id

        link = "https://www.douyin.com/video/" + post_id("douyin", link)
    if parsed(link).hostname == "v.douyin.com":
        link = fetch(
            link, tmp / "redirect", PLATFORMS["douyin"], budget, 1024 * 1024, head=True
        )
    matched = re.fullmatch(r"/(?:share/)?video/(\d{10,22})/?", parsed(link).path)
    if not matched:
        raise ValueError("未从抖音链接识别出具体作品")
    ident = matched[1]
    endpoint = "https://api.tikhub.io/api/v1/douyin/web/fetch_one_video_by_share_url"
    budget["provider_requests"] = 1
    if not sample and not key:
        from .live_photos import load_note

        budget["provider_requests"] = 0
        _, detail = load_note(link, "douyin", None, tmp, budget)
    else:
        if sample:
            endpoint = "https://api.tikhub.io/api/v1/demo/douyin/app/fetch_one_video"
            if key:
                raise ValueError("免费固定样例禁止携带凭证")
        else:
            endpoint += "?" + url.urlencode({"share_url": link})
        data = read_json(endpoint, ("api.tikhub.io",), tmp, budget, key)
        detail = (data.get("data") or {}).get("aweme_detail") or {}
        if data.get("code") != 200 or str(detail.get("aweme_id")) != ident:
            raise ValueError("作品受限、缺失或不匹配；此请求可能已计费，停止重试")
    if detail.get("images") or detail.get("imageList"):
        raise ValueError("该作品是图集，请使用 media_type=live-photo 检查每张图")
    if (detail.get("video_control") or {}).get("allow_download") is not True or (
        detail.get("status") or {}
    ).get("private_status", 0):
        raise ValueError("抖音未明确允许下载")
    video = detail.get("video") or {}
    candidates = [
        x
        for x in (video.get("download_addr"), video.get("download_suffix_logo_addr"))
        if isinstance(x, dict) and isinstance(x.get("url_list"), list) and x["url_list"]
    ]
    if not candidates or not detail.get("desc") or not video.get("duration"):
        raise ValueError("缺少官方许可的下载文件、标题或完整时长")
    best = max(
        candidates,
        key=lambda x: (
            int(x.get("height") or 0),
            int(x.get("width") or 0),
            int(x.get("data_size") or 0),
        ),
    )
    return (
        ident,
        detail["desc"],
        [best["url_list"][0]],
        ("douyin.com", "douyinvod.com", "douyinpic.com", "zjcdn.com"),
        {
            "duration": int(video["duration"]) / 1000,
            "provider_route": "tikhub_official_fixed_sample"
            if sample
            else "tikhub_paid_share_url"
            if key
            else "public_share_page",
            "author_download_allowed": True,
            "quality_source": "作品返回的最高分辨率许可下载文件，保留原水印",
        },
    )


def xiaohongshu(link, tmp, budget, key, authorized=False):
    if not key:
        from .live_photos import load_note

        ident, n = load_note(link, "xhs", None, tmp, budget)
        if n.get("type") != "video":
            raise ValueError("目标是图文笔记，不能把静图当作视频")
        if not authorized and n.get("allow_download") is not True:
            raise ValueError("作品资料可读，但尚无法核实发布者允许下载")
    else:
        if matches(parsed(link).hostname, ("xhslink.com", "xhslink.cn")):
            link = fetch(
                link, tmp / "redirect", PLATFORMS["xhs"], budget, 1024 * 1024, head=True
            )
        note = re.fullmatch(
            r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?", parsed(link).path
        )
        if not note:
            raise ValueError("未解析出小红书视频笔记 ID；尚未请求收费接口")
        ident = note[1]
        endpoint = (
            "https://api.tikhub.io/api/v1/xiaohongshu/app_v2/get_video_note_detail"
        )
        budget["provider_requests"] = 1
        response = read_json(
            endpoint + "?" + url.urlencode({"note_id": ident}),
            ("api.tikhub.io",),
            tmp,
            budget,
            key,
        )
        payload = response.get("data") or {}
        notes = payload.get("data") if isinstance(payload, dict) else None
        choices = [
            n
            for n in (notes or [])
            if isinstance(n, dict) and n.get("id") == ident and n.get("type") == "video"
        ]
        if response.get("code") != 200 or len(choices) != 1:
            raise ValueError("非视频笔记、空结果或返回不同笔记；接口可能计费，不重试")
        n = choices[0]
    if (
        n.get("disable_save")
        or n.get("forbid_save")
        or n.get("allow_download") is False
    ):
        raise ValueError("发布者关闭保存")
    media = (n.get("video_info_v2") or n.get("video") or {}).get("media") or {}
    stream = media.get("stream") or {}
    tracks = [
        v
        for group in stream.values()
        if isinstance(group, list)
        for v in group
        if isinstance(v, dict)
        and (v.get("master_url") or v.get("masterUrl"))
        and not v.get("drm")
        and v.get("height")
        and v.get("duration")
    ]
    if not tracks:
        raise ValueError(
            "无可验证的完整视频轨。图文封面或 Live 动图不能作为普通视频交付"
        )
    best = max(
        tracks,
        key=lambda x: (
            int(x["height"]),
            int(x.get("width") or 0),
            int(x.get("video_bitrate") or 0),
        ),
    )
    title = n.get("title") or n.get("desc")
    if not title:
        raise ValueError("缺少目标作品标题")
    return (
        ident,
        title,
        [best.get("master_url") or best["masterUrl"]],
        ("xhscdn.com", "xiaohongshu.com"),
        {
            "duration": int(best["duration"]) / 1000,
            "quality_source": "经授权的 video 笔记最高可验证画幅",
            "provider_route": "tikhub_video_note" if key else "public_share_page",
        },
    )
