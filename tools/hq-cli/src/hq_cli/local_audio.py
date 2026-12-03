"""Explicit local or independently billed synthesis, with single-use quotes."""
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
import wave

from . import cosyvoice, local_store as store


def local_voice():
    if not Path("/usr/bin/say").is_file():
        return False
    result = subprocess.run(["/usr/bin/say", "-v", "?"], capture_output=True, text=True, timeout=15, check=True)
    return any(line.split(" ", 1)[0] == "Tingting" for line in result.stdout.splitlines())


def provider_settings():
    key = os.environ.get("HQ_CLI_DASHSCOPE_API_KEY", "").strip()
    rate = os.environ.get("HQ_CLI_COSYVOICE_V1_CNY_PER_10K", "").strip()
    if key and (not key.isascii() or not key.isprintable() or any(c.isspace() for c in key)):
        raise ValueError("独立百炼授权格式无效")
    if rate:
        try:
            value = Decimal(rate)
            if not value.is_finite() or not 0 < value <= 1000 or value.as_tuple().exponent < -8:
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("需要已核实的 cosyvoice-v1 每万字符人民币合同单价")
    return key, rate


def channels():
    key, rate = provider_settings()
    return [{"engine": "cosyvoice-v1", "authorization_configured": bool(key), "contract_rate_configured": bool(rate),
             "verified_online": False, "endpoint": cosyvoice.DASHSCOPE_WS_HOST},
            {"engine": "macos-say", "installed": local_voice(), "voice": "macos:Tingting", "currency": "CNY", "cost": 0}]


def voices():
    key, rate = provider_settings()
    items = [{"voice": name, "voice_key": name, "configured": bool(key and rate), "provider_voice": preset, "engine": "cosyvoice-v1", "scope": "public"}
             for name, preset in cosyvoice.PUBLIC_VOICE_PRESETS.items()]
    if local_voice():
        items.append({"voice": "macos:Tingting", "voice_key": "macos:Tingting", "configured": True, "engine": "macos-say", "scope": "device"})
    return items


def generate(db, payload, confirm, token):
    voice = payload.get("voice", "S_d21F8OR62")
    text = payload["text"].strip()
    if not text:
        raise ValueError("配音文案不能为空")
    native = voice == "macos:Tingting"
    key, rate = "", ""
    if native:
        if not local_voice():
            raise ValueError("本机未安装 macOS Tingting")
        if "[[" in text or payload.get("pitch", 0) or payload.get("volume", 0):
            raise ValueError("本机路线只接受纯文字、语速和默认音调音量")
        engine = "macos-say"
        estimate = {"currency": "CNY", "maximum_estimate": "0", "source": "device"}
    else:
        if voice not in cosyvoice.PUBLIC_VOICE_PRESETS:
            raise ValueError("需要核验私有音色归属；仅开放原有四个公共音色和显式 macos:Tingting")
        key, rate = provider_settings()
        if not key or not rate:
            raise ValueError("正式语音需要独立百炼授权和已核实的 cosyvoice-v1 单价；请在本机配置 HQ_CLI_DASHSCOPE_API_KEY 和 HQ_CLI_COSYVOICE_V1_CNY_PER_10K")
        if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
            raise ValueError("正式语音在提交前需要 ffprobe 和 ffmpeg，以核验交付文件")
        engine = "cosyvoice-v1"
        maximum = Decimal(rate) * (2 * len(text)) / 10000
        estimate = {"currency": "CNY", "maximum_estimate": format(maximum, "f"), "source": "operator_contract_rate",
                    "cny_per_10000_characters": rate, "max_billable_characters": 2 * len(text)}
    binding = hashlib.sha256(json.dumps([payload, engine, rate, hashlib.sha256(key.encode()).hexdigest()],
                                        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    now = int(time.time())
    if not confirm:
        if token:
            raise ValueError("确认报价时才可传入 quote_token")
        db.execute("DELETE FROM jobs WHERE status='quoted' AND created<=?", (now - 600,))
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO jobs(id,token,binding,engine,status,created) VALUES(?,?,?,?,?,?)",
                   (store.new_id(), token, binding, engine, "quoted", now))
        return {"engine": engine, "quote_token": token, "estimate": estimate, "expires_at": now + 600, "submitted": False}
    row = db.execute("SELECT * FROM jobs WHERE token=? AND binding=?", (token, binding)).fetchone()
    if row is None:
        raise ValueError("需要相同输入、相同路线的原报价")
    if row["status"] == "completed":
        return store.job(db, row)
    if row["status"] != "quoted":
        raise ValueError("原任务 %s 状态为 %s；请查 task，不会重复提交" % (row["id"], row["status"]))
    if now >= row["created"] + 600:
        raise ValueError("报价过期，请重新报价")
    db.execute("UPDATE jobs SET status='running' WHERE id=?", (row["id"],))
    db.commit()
    path = store.root() / (str(row["id"]) + (".wav" if native else ".mp3"))
    try:
        if native:
            subprocess.run(["/usr/bin/say", "-v", "Tingting", "-r", str(round(175 * payload.get("speed", 1))),
                            "--file-format", "WAVE", "--data-format", "LEI16@22050", "-o", str(path), "-f", "-"],
                           input=text, text=True, capture_output=True, timeout=120, check=True)
            with wave.open(str(path), "rb") as wav:
                if wav.getnframes() < 1:
                    raise ValueError("本机未生成有效语音")
        else:
            data = cosyvoice.synth(cosyvoice.PUBLIC_VOICE_PRESETS[voice], text, key, payload.get("speed", 1),
                                   1 + payload.get("pitch", 0)/24, 50 + payload.get("volume", 0)//2)
            path.write_bytes(data)
            probe = subprocess.run(["ffprobe", "-v", "error", "-f", "mp3", "-show_entries",
                                    "stream=codec_name:format=duration", "-of", "json", str(path)],
                                   check=True, capture_output=True, timeout=30)
            info = json.loads(probe.stdout)
            if len(info["streams"]) != 1 or info["streams"][0]["codec_name"] != "mp3" or float(info["format"]["duration"]) <= 0:
                raise ValueError("供应商语音缺少有效音轨")
            subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "mp3", "-i", str(path), "-f", "null", "-"],
                           check=True, capture_output=True, timeout=60)
        with db:
            asset = store.save_asset(db, "audio", path, "audio/wav" if native else "audio/mpeg",
                                     hashlib.sha256(path.read_bytes()).hexdigest())
            db.execute("UPDATE jobs SET status='completed',asset_id=? WHERE id=?", (asset["id"], row["id"]))
    except Exception:
        path.unlink(missing_ok=True)
        with db:
            db.execute("UPDATE jobs SET status=? WHERE id=?", ("failed" if native else "provider_result_unknown", row["id"]))
        raise ValueError("语音未交付，任务号 %s；请查 task，供应商请求不会自动重试" % row["id"]) from None
    return store.job(db, db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())
