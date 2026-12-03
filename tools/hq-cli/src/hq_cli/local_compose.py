"""Single-user video project analysis with installed Whisper model weights."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

from . import local_render, local_store, video_compose_analysis as analysis, video_compose_media as media


def transcribe(source, duration, language="zh"):
    weights = Path.home() / ".cache/whisper/small.pt"
    if not weights.is_file():
        raise ValueError("本地分析需要已安装的 Whisper small.pt")
    if not 0 < duration <= 180000:
        raise ValueError("本地分析支持 180 秒以内的源视频")
    with tempfile.TemporaryDirectory(prefix="hq-asr-") as work:
        audio = Path(work) / "source.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
                        "-format_whitelist", "mov,matroska,webm,ogg", "-i", str(source), "-map", "0:a:0",
                        "-ac", "1", "-ar", "16000", str(audio)], check=True, capture_output=True, timeout=180)
        subprocess.run(["whisper", str(audio), "--model", str(weights), "--device", "cpu", "--threads", "4",
                        "--fp16", "False", *(["--language", language] if language else []), "--word_timestamps", "True", "--verbose", "False",
                        "--output_format", "json", "--output_dir", work], check=True, capture_output=True, timeout=900,
                       env={**os.environ, "HF_HUB_OFFLINE": "1"})
        transcript = json.loads((Path(work) / "source.json").read_text())
    words = []
    for segment in transcript["segments"]:
        for item in segment.get("words", []):
            start = max(0, round(item["start"] * 1000))
            end = min(duration, round(item["end"] * 1000))
            if end > start and item["word"].strip():
                words.append({"text": item["word"].strip(), "start_ms": start, "end_ms": end,
                              "confidence": item.get("probability"), "timing_source": "provider_word"})
    if not words:
        raise ValueError("本地转写没有识别出带时间的语音")
    return words


def run(db, name, p):
    db.execute("""CREATE TABLE IF NOT EXISTS compose_projects(
        id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL)""")
    if name == "video-compose-projects":
        return {"projects": [json.loads(r[0]) for r in db.execute("SELECT data FROM compose_projects ORDER BY rowid DESC")]}
    if name == "video-compose-create":
        record = db.execute("SELECT * FROM assets WHERE id=? AND kind='video'", (p["source_asset_id"],)).fetchone()
        if record is None:
            raise ValueError("需要先导入本地视频素材")
        source = local_store.asset(record)
        meta = media.probe_media(source["file"])
        project = {"id": "compose_" + uuid.uuid4().hex, "source_asset_id": record["id"], "source_revision": record["sha256"],
                   "duration_ms": meta["duration_ms"], "status": "created", "revision": 1}
        db.execute("INSERT INTO compose_projects VALUES(?,1,?)", (project["id"], json.dumps(project)))
        return {"project": project}
    row = db.execute("SELECT data FROM compose_projects WHERE id=?", (p["project_id"],)).fetchone()
    if row is None:
        raise ValueError("本地成片项目不存在")
    project = json.loads(row[0])
    if name == "video-compose-project":
        return {"project": project}
    revision = p["expected_revision"]
    if project["revision"] != revision:
        raise ValueError("成片项目版本已改变，请重新读取")
    if name == "video-compose-delete":
        db.execute("DELETE FROM compose_projects WHERE id=?", (project["id"],))
        return {"deleted": project["id"]}
    if name == "video-compose-render":
        if p.get("template_id") == "ip-editorial-serif-v1":
            raise ValueError("网感双语模板需单独的 0.8.33 渲染运行时和经校验的字体资源，尚未迁移")
        if project["status"] != "review_confirmed":
            raise ValueError("渲染前需要审核剪辑决定")
        record = db.execute("SELECT * FROM assets WHERE id=?", (project["source_asset_id"],)).fetchone()
        if record is None:
            raise ValueError("源视频已删除")
        source = local_store.asset(record)["file"]
        template = p.get("template_id") or "viral-talking-head-v1"
        output = local_store.root() / (uuid.uuid4().hex + ".mp4")
        db.commit()
        try:
            report = local_render.render(project, source, output, template)
            with output.open("rb") as stream:
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            item = local_store.save_asset(db, "video", output, "video/mp4", digest.hexdigest())
            project.update(status="completed", revision=revision+1, template_id=template, output_asset=item, media=report)
            if db.execute("UPDATE compose_projects SET revision=?,data=? WHERE id=? AND revision=?",
                          (revision+1, json.dumps(project), project["id"], revision)).rowcount != 1:
                raise ValueError("渲染期间项目已改变，未登记成片")
            db.commit()
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return {"project": project}
    if name == "video-compose-analyze":
        record = db.execute("SELECT * FROM assets WHERE id=?", (project["source_asset_id"],)).fetchone()
        if record is None:
            raise ValueError("本地源视频已删除")
        source = local_store.asset(record)["file"]
        db.commit()  # Do not block local task reads or writers during transcription.
        words = transcribe(source, project["duration_ms"])
        detected = analysis.detect_candidates(project["duration_ms"], words)
        detected["candidates"] = analysis.enrich_candidates(project["duration_ms"], words, detected["candidates"],
                                                            media.detect_silence_ranges(source))
        project.update(detected, status="review_required", asr_engine="local-whisper-small")
        project.pop("edl", None)
        project.pop("decisions", None)
    else:
        if project["status"] not in {"review_required", "review_confirmed"}:
            raise ValueError("确认前需要先分析此项目")
        decisions = analysis.normalize_decisions(project["candidates"], p["decisions"])
        project.update(decisions=decisions, edl=analysis.build_edl(project["duration_ms"], project["candidates"], decisions),
                       status="review_confirmed")
    project["revision"] += 1
    if db.execute("UPDATE compose_projects SET revision=?,data=? WHERE id=? AND revision=?",
                  (project["revision"], json.dumps(project), project["id"], revision)).rowcount != 1:
        raise ValueError("成片项目版本已改变，请重新读取")
    return {"project": project}
