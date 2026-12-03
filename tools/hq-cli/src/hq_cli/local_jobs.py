"""Independent zero-cost jobs and explicitly confirmed TikHub quotes."""

import hashlib
import json
import os
import secrets
import tempfile
import time
from decimal import Decimal, InvalidOperation

from . import collect_content, local_store as store, share_video

QUOTED = {
    "collect-content",
    "collect-video",
    "collect-transcript",
    "canvas-agent-plan",
    "text-video-generate",
}


def content_requests(p):
    if p.get("source") == "tikhub-web-v3":
        return 1
    return int(p.get("source") != "public") + (0 if p.get("reuse_comments") else collect_content.MAX_PAGES)


def quote_route(name, p):
    key = ""
    price = Decimal(0)
    if name.startswith("collect-"):
        source = share_video.platform(p["url"])
        route = p.get(
            "source",
            "tikhub"
            if source in ("bilibili", "douyin", "xhs")
            and os.environ.get("HQ_CLI_TIKHUB_API_KEY")
            else "public",
        )
        content = name == "collect-content"
        if content:
            if route == "tikhub-web-v3":
                collect_content.web_detail_params(p["url"])
                if p.get("reuse_comments"):
                    raise ValueError("Web V3 仅取正文")
            collect_content.target(p["url"])
            route = "tikhub"
        if p.get("media_type") == "live-photo":
            if (
                name != "collect-video"
                or source not in ("douyin", "xhs")
                or route == "tikhub-sample"
            ):
                raise ValueError("实况图集只支持抖音或小红书的真实作品详情")
        if (route == "page-export") != ("page_note" in p):
            raise ValueError("本地导出路线需要与本帖对应的 page_note")
        if route in ("page-export", "browser") and (
            p.get("media_type") != "live-photo" or not p.get("download_authorized")
        ):
            raise ValueError("这条路线用于拥有保存授权的实况图集")
        if route == "tikhub" and source not in ("bilibili", "douyin", "xhs"):
            raise ValueError("当前 TikHub 已适配 B 站、抖音和小红书视频笔记")
        if route == "tikhub-sample":
            if source != "douyin":
                raise ValueError("该官方免费样例仅提供一个指定抖音作品")
        elif route == "tikhub":
            key = collect_content.credential() if content else os.environ.get("HQ_CLI_TIKHUB_API_KEY", "")
            rate = os.environ.get("HQ_CLI_TIKHUB_USD_PER_CALL", "0.01" if content else "")
            try:
                unit = Decimal(rate)
                if (
                    not unit.is_finite()
                    or not 0 < unit <= 10
                    or unit.as_tuple().exponent < -8
                ):
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise ValueError(
                    "TikHub 需要独立授权及已核实的美元每次合同上限；B站最多两次，抖音一次，不自动重试"
                )
            if (
                not key
                or not key.isascii()
                or not key.isprintable()
                or any(ch.isspace() for ch in key)
            ):
                raise ValueError("缺独立 TikHub 授权")
            if not content and not p.get("download_authorized"):
                raise ValueError(
                    "请先确认该作品允许下载，再传 download_authorized=true"
                )
            if p.get("source") == "tikhub-web-v3":
                unit = max(unit, Decimal("0.01"))
            price = unit * (content_requests(p) if content else 2 if source == "bilibili" else 1)
        elif source not in ("commons", "nasa", "bilibili", "douyin", "xhs"):
            from .public_video import HOSTS

            if source not in HOSTS:
                raise ValueError(source + " 尚无已验证的平台许可文件下载路径")
            if not p.get("download_authorized") and p.get("media_type") != "live-photo":
                raise ValueError(
                    "该平台需要确认作品和平台均允许下载，传 download_authorized=true"
                )
    return key, format(price, "f")


def binding_for(name, p, key, price):
    return hashlib.sha256(
        json.dumps(
            [name, p, price, hashlib.sha256(key.encode()).hexdigest()], sort_keys=True
        ).encode()
    ).hexdigest()


def live_photo(db, link):
    from pathlib import Path

    p = {
        "url": link,
        "media_type": "live-photo",
        "source": "browser",
        "download_authorized": True,
    }
    key, price = quote_route("collect-video", p)
    if key or Decimal(price) != 0:
        raise ValueError("实况快捷入口只允许免费浏览器路线")
    prior = db.execute(
        """SELECT * FROM jobs WHERE binding=? AND created>=? AND status IN ('running','completed')
                        ORDER BY created DESC,rowid DESC LIMIT 1""",
        (binding_for("collect-video", p, key, price), int(time.time()) - 600),
    ).fetchone()
    if prior:
        record = store.job(db, prior)
        if record["status"] == "running" or all(
            Path(item["file"]).is_file()
            for entry in record["result"]["items"]
            for item in entry.values()
            if isinstance(item, dict) and item.get("status") == "saved"
        ):
            return record
    q = generate(db, "collect-video", p, False, None)
    return generate(db, "collect-video", p, True, q["quote_token"])


def capped_content(db, link, maximum, reuse_comments=None):
    p = {"url": link}
    if reuse_comments:
        p["reuse_comments"] = reuse_comments
    key, price = quote_route("collect-content", p)
    if maximum is None:
        return generate(db, "collect-content", p, False, None)
    try:
        cap = Decimal(maximum)
    except InvalidOperation:
        raise ValueError("费用上限需要有效的美元金额") from None
    if not cap.is_finite() or cap < Decimal(price):
        raise ValueError(f"本次最多 {price} 美元，超过指定上限")
    binding = binding_for("collect-content", p, key, price)
    prior = db.execute(
        "SELECT * FROM jobs WHERE binding=? AND status!='quoted' AND created>=? ORDER BY created DESC,rowid DESC LIMIT 1",
        (binding, int(time.time()) - 600),
    ).fetchone()
    if prior:
        if prior["status"] in ("failed", "provider_result_unknown"):
            raise ValueError(f"此前任务 {prior['id']} 未交付，已阻止重复提交；请查 task")
        return store.job(db, prior)
    quote = generate(db, "collect-content", p, False, None)
    return generate(db, "collect-content", p, True, quote["quote_token"])


def generate(db, name, p, confirm, token):
    key, price = quote_route(name, p)
    binding = binding_for(name, p, key, price)
    now = int(time.time())
    if not confirm:
        if token:
            raise ValueError("确认时才可提交报价令牌")
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO jobs(id,token,binding,engine,status,created) VALUES(?,?,?,?,?,?)",
            (store.new_id(), token, binding, name, "quoted", now),
        )
        return {
            "quote_token": token,
            "currency": "USD",
            "maximum_estimate": price,
            "expires_at": now + 600,
            "provider_requests_maximum": (
                content_requests(p) if name == "collect-content" else 2 if share_video.platform(p["url"]) == "bilibili" else 1
            )
            if key
            else int(p.get("source") == "tikhub-sample"),
            "submitted": False,
        }
    row = db.execute(
        "SELECT * FROM jobs WHERE token=? AND binding=?", (token, binding)
    ).fetchone()
    if not row:
        raise ValueError("需要当前工作区相同输入和相同费率的报价")
    if row["status"] in ("failed", "provider_result_unknown"):
        raise ValueError(
            f"任务 {row['id']} 未交付，状态 {row['status']}；请查 task，未重新提交"
        )
    if row["status"] != "quoted":
        return store.job(db, row)
    if now >= row["created"] + 600:
        raise ValueError("报价过期")
    db.execute("UPDATE jobs SET status='running' WHERE id=?", (row["id"],))
    db.commit()
    result = {}
    try:
        with tempfile.TemporaryDirectory(dir=store.root()) as directory:
            from pathlib import Path

            tmp = Path(directory)
            if name == "collect-content" and p.get("source") == "tikhub-web-v3":
                result = collect_content.web_detail(p["url"], key, tmp)
            elif name == "collect-content":
                previous = None
                if p.get("reuse_comments"):
                    prior = db.execute("SELECT * FROM jobs WHERE id=? AND engine='collect-content' AND status IN ('completed','partial')",
                                       (p["reuse_comments"],)).fetchone()
                    previous = store.job(db, prior)["result"]
                result = collect_content.collect(p["url"], key, tmp, p.get("source", "tikhub"), previous)

            elif p.get("media_type") == "live-photo" and name == "collect-video":
                from . import live_photos

                result = live_photos.download(
                    p["url"],
                    key,
                    tmp,
                    p.get("download_authorized", False),
                    p.get("page_note"),
                    p.get("source"),
                )
            elif name.startswith("collect-"):
                result = share_video.download(
                    db,
                    p["url"],
                    tmp,
                    key,
                    p.get("source"),
                    p.get("download_authorized", False),
                )
                if name == "collect-transcript":
                    from .local_compose import transcribe

                    words = transcribe(
                        result["file"], round(result["duration"] * 1000), language=None
                    )
                    from .local_render import _join_words

                    result.update(
                        words=words, text=_join_words([w["text"] for w in words])
                    )
            else:
                from . import local_creation

                result = local_creation.execute_job(db, name, p, tmp)
        asset = result.get("asset", {})
        db.execute(
            "INSERT INTO job_results VALUES(?,?)",
            (row["id"], json.dumps(result, ensure_ascii=False)),
        )
        db.execute(
            "UPDATE jobs SET status=?,asset_id=? WHERE id=?",
            (
                "partial" if result.get("delivery") in ("partial", "unavailable") else "completed",
                asset.get("id"),
                row["id"],
            ),
        )
        db.commit()
    except Exception as e:
        db.rollback()
        if result.get("directory"):
            import shutil

            shutil.rmtree(result["directory"])
        if result.get("asset"):
            from pathlib import Path

            Path(result["asset"]["file"]).unlink(missing_ok=True)
        with db:
            db.execute(
                "UPDATE jobs SET status=? WHERE id=?",
                ("provider_result_unknown" if key else "failed", row["id"]),
            )
            db.execute(
                "INSERT INTO job_results VALUES(?,?)",
                (row["id"], json.dumps({"error": str(e)[:650]})),
            )
        raise ValueError(f"任务 {row['id']} 未交付：{e}") from e
    return store.job(
        db, db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
    )
