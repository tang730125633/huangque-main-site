"""Render reviewed local projects with the original Huangque talking-head template."""
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from . import video_compose_media as media, video_compose_render as renderer

TEMPLATES = Path(__file__).parent / "render_templates"
renderer.TEMPLATE_ROOT = TEMPLATES

def _join_words(parts):
    text = ""
    for value in parts:
        value = str(value or "").strip()
        if not value:
            continue
        if text and re.search(r"[A-Za-z0-9]$", text) and re.match(r"^[A-Za-z0-9]", value):
            text += " "
        text += value
    return text


def _caption_cues(words, edl):
    remapped = []
    for word in words or []:
        start_ms = media.source_to_output_ms(word.get("start_ms"), edl)
        end_ms = media.source_to_output_ms(word.get("end_ms"), edl)
        text = str(word.get("text") or "").strip()
        if start_ms is not None and end_ms is not None and end_ms > start_ms and text:
            remapped.append({"text": text, "start_ms": start_ms, "end_ms": end_ms})
    cues = []
    group = []
    for item in remapped:
        gap = item["start_ms"] - (group[-1]["end_ms"] if group else item["start_ms"])
        current_text = _join_words([part["text"] for part in group])
        if group and (gap > 360 or len(current_text) >= 12 or re.search(r"[。！？!?]$", current_text)):
            cues.append({"text": current_text, "start_ms": group[0]["start_ms"],
                         "end_ms": group[-1]["end_ms"], "keywords": []})
            group = []
        group.append(item)
    if group:
        cues.append({"text": _join_words([part["text"] for part in group]),
                     "start_ms": group[0]["start_ms"], "end_ms": group[-1]["end_ms"],
                     "keywords": []})
    if not cues:
        raise ValueError("粗剪后没有可用字幕")
    return cues


def render(project, source, output, template):
    bundled = Path(sys.prefix).parent / "renderer/node_modules/.bin/hyperframes"
    binary = str(bundled) if bundled.is_file() else shutil.which("hyperframes")
    chrome = (shutil.which("chromium") or shutil.which("google-chrome") or
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not binary or not Path(chrome).is_file():
        raise ValueError("本地模板需要已安装的 HyperFrames 0.7.90 和 Chrome")
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "SystemRoot") if k in os.environ}
    env.update(HYPERFRAMES_BROWSER_PATH=chrome, HYPERFRAMES_SKIP_SKILLS="1", HYPERFRAMES_NO_TELEMETRY="1",
               PRODUCER_LOW_MEMORY_MODE="1")
    version = subprocess.run([binary, "--version"], check=True, capture_output=True, text=True, timeout=15, env=env)
    if not re.search(r"\b0\.7\.90\b", version.stdout):
        raise ValueError("本地模板要求 HyperFrames 0.7.90")
    with tempfile.TemporaryDirectory(prefix="hq-render-") as tmp:
        workspace = Path(tmp) / "project"
        master = Path(tmp) / "master.mp4"
        media.build_clean_master(source, project["edl"], master)
        cues = _caption_cues(project["words"], project["edl"])
        cursor, cuts = 0, []
        for part in project["edl"]["keep_ranges"][:-1]:
            cursor += part["source_end_ms"] - part["source_start_ms"]
            cuts.append(cursor)
        for cue in cues:
            cue["keywords"] = [k for k in ("AI", "人工智能", "自己", "全款", "成交", "增长", "品牌", "流量") if k in cue["text"]][:2]
        payload = {"template_id": template, "duration_ms": project["edl"]["output_duration_ms"], "cues": cues,
                   "cut_points_ms": cuts}
        renderer.prepare_workspace(master, payload, workspace)
        markup = workspace / "index.html"
        markup.write_text(markup.read_text().replace("https://cdn.jsdelivr.net/npm/gsap@3.14.2/dist/gsap.min.js", "gsap.min.js"))
        shutil.copy2(TEMPLATES / "gsap.min.js", workspace / "gsap.min.js")
        command = [binary, "render", str(workspace), "--output", str(output), "--fps", "30",
                   "--quality", "high", "--workers", "1", "--low-memory-mode", "--strict", "--quiet"]
        proc = subprocess.Popen(command, env=env, cwd=workspace, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            log, _ = proc.communicate(timeout=max(180, project["edl"]["output_duration_ms"] / 50))
        except BaseException:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise
        if proc.returncode:
            raise ValueError("本机模板渲染失败：" + log.decode("utf8", "replace")[-700:])
    report = media.probe_media(output)
    if (report["video_codec"] != "h264" or report["audio_codec"] != "aac" or
            (report["width"], report["height"]) != (1080, 1920) or
            abs(report["duration_ms"] - project["edl"]["output_duration_ms"]) > 150):
        raise ValueError("模板成片的音视频轨道、画幅或时长未通过核验")
    return report
