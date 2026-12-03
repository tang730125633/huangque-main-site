"""Original short-drama planning calculations, using a local unbilled project."""

import math
import hashlib
import json
from . import short_drama_duration, short_drama_storyboard


def _hash(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


class PreflightError(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = int(status)


def _dialogue_by_id(script):
    return {
        str(item.get("id") or ""): item
        for item in script.get("dialogue_lines", [])
        if isinstance(item, dict)
    }


def _duration_plan(script, target_band):
    shots = [item for item in script.get("shots", []) if isinstance(item, dict)]
    dialogue = _dialogue_by_id(script)
    if not shots:
        raise PreflightError("script_shots_missing", "锁定剧本没有可制作镜头", 422)
    weights = []
    speech_total_ms = 0
    for shot in shots:
        lines = [
            dialogue.get(str(line_id), {})
            for line_id in shot.get("dialogue_line_ids", [])
        ]
        speech_seconds = short_drama_storyboard._dialogue_timeline_seconds(lines)
        speech_ms = int(math.ceil(speech_seconds * 1000)) if speech_seconds else 0
        speech_total_ms += speech_ms
        visual_ms = max(1800, int(float(shot.get("duration_seconds") or 3) * 1000))
        weights.append(max(visual_ms, speech_ms + (500 if speech_ms else 0)))
    authored_seconds = sum(
        max(0, int(float(item.get("duration_seconds") or 0))) for item in shots
    )
    target_seconds = short_drama_duration.choose(
        target_band, len(shots), authored_seconds, math.ceil(speech_total_ms / 1000)
    )
    target_ms = int(target_seconds) * 1000
    total_weight = max(1, sum(weights))
    allocations = [
        max(1000, int(target_ms * weight / total_weight)) for weight in weights
    ]
    difference = target_ms - sum(allocations)
    allocations[-1] += difference
    if allocations[-1] < 1000:
        shortage = 1000 - allocations[-1]
        allocations[-1] = 1000
        for index in range(len(allocations) - 2, -1, -1):
            available = max(0, allocations[index] - 1000)
            moved = min(available, shortage)
            allocations[index] -= moved
            shortage -= moved
            if not shortage:
                break
        if shortage:
            raise PreflightError(
                "target_duration_too_short", "目标总时长不足以容纳全部镜头", 422
            )
    cursor = 0
    result = []
    for index, shot in enumerate(shots):
        duration_ms = allocations[index]
        result.append(
            {
                "shot_key": str(shot.get("shot_key") or "shot_%02d" % (index + 1)),
                "sort_order": int(shot.get("sort_order") or index + 1),
                "start_ms": cursor,
                "end_ms": cursor + duration_ms,
                "duration_ms": duration_ms,
                "source_duration_ms": int(
                    float(shot.get("duration_seconds") or 0) * 1000
                ),
                "reason": (
                    "对白驱动"
                    if any(shot.get("dialogue_line_ids") or [])
                    else "动作与节奏驱动"
                ),
            }
        )
        cursor += duration_ms
    return result, speech_total_ms


def _asset_plan(script):
    characters = []
    for item in script.get("characters", []):
        if not isinstance(item, dict):
            continue
        characters.append(
            {
                "scope": "character",
                "key": str(item.get("character_key") or ""),
                "label": str(item.get("name") or "未命名角色"),
                "status": "recommended",
                "source": "system_recommendation",
                "required": True,
                "note": "尚未绑定人物参考，将采用系统推荐形象进入快速草稿。",
            }
        )
    scenes = []
    for index, item in enumerate(script.get("scenes", [])):
        if not isinstance(item, dict):
            continue
        scenes.append(
            {
                "scope": "scene",
                "key": "scene_%02d" % (index + 1),
                "label": str(item.get("location") or "未命名场景"),
                "status": "recommended",
                "source": "system_recommendation",
                "required": True,
                "note": "尚未绑定场景参考，将根据锁定剧本自动生成。",
            }
        )
    return characters + scenes


def _material_plan(script, duration):
    """Preserve the locked script as executable, shot-level production inputs."""
    dialogue = _dialogue_by_id(script)
    characters = {
        str(item.get("character_key") or ""): str(item.get("name") or "")
        for item in script.get("characters", [])
        if isinstance(item, dict)
    }
    timing = {
        str(item.get("shot_key") or ""): item
        for item in duration
        if isinstance(item, dict)
    }
    result = []
    for index, shot in enumerate(
        item for item in script.get("shots", []) if isinstance(item, dict)
    ):
        shot_key = str(shot.get("shot_key") or "shot_%02d" % (index + 1))
        slot = timing.get(shot_key) or {}
        dialogue_items = []
        for line_id in shot.get("dialogue_line_ids", []):
            line = dialogue.get(str(line_id))
            if not line:
                continue
            character_key = str(line.get("character_key") or "")
            dialogue_items.append(
                {
                    "line_id": str(line.get("id") or line_id),
                    "character_key": character_key,
                    "speaker": str(
                        line.get("speaker")
                        or characters.get(character_key)
                        or character_key
                    ),
                    "text": str(line.get("text") or "").strip(),
                    "speech_rate": float(line.get("speech_rate") or 1.0),
                    "timing_mode": str(line.get("timing_mode") or "sequential"),
                }
            )
        character_keys = [
            str(value) for value in shot.get("character_keys", []) if str(value)
        ]
        item = {
            "shot_key": shot_key,
            "sort_order": int(shot.get("sort_order") or index + 1),
            "start_ms": int(slot.get("start_ms") or 0),
            "end_ms": int(slot.get("end_ms") or 0),
            "duration_ms": int(slot.get("duration_ms") or 0),
            "scene": str(shot.get("scene") or "").strip(),
            "beat": str(shot.get("beat") or "").strip(),
            "visual_prompt": str(shot.get("visual") or "").strip(),
            "provider_prompt": str(
                shot.get("provider_prompt") or shot.get("visual") or ""
            ).strip(),
            "negative_prompt": str(shot.get("negative_prompt") or "").strip(),
            "camera": str(shot.get("camera") or "").strip(),
            "sound_design": str(shot.get("sound_design") or "").strip(),
            "character_keys": character_keys,
            "character_names": [characters.get(key) or key for key in character_keys],
            "dialogue": dialogue_items,
            "dialogue_text": "\n".join(
                ("%s：%s" % (line["speaker"], line["text"])).strip("：")
                for line in dialogue_items
                if line["text"]
            ),
        }
        item["input_hash"] = _hash(item)
        result.append(item)
    return result


def _route_options(shot_count):
    shot_count = int(shot_count)
    return [
        {
            "key": "quick_draft",
            "name": "快速草稿",
            "resolution": "720p",
            "estimated_points": shot_count * 8 + 7,
            "estimated_minutes": max(3, shot_count * 2),
            "description": "优先尽快得到完整可播放草稿，允许系统推荐素材和安全降级。",
        },
        {
            "key": "formal",
            "name": "正式制作",
            "resolution": "1080p",
            "estimated_points": shot_count * 24 + 18,
            "estimated_minutes": max(12, shot_count * 6),
            "description": "优先一致性和交付质量，后续执行完整素材与质量门禁。",
        },
    ]


def _build_plan(project, script_snapshot, quality_route):
    script = script_snapshot["script"]
    duration, speech_total_ms = _duration_plan(script, int(project["target_duration"]))
    assets = _asset_plan(script)
    material_plan = _material_plan(script, duration)
    routes = _route_options(len(duration))
    selected = next(item for item in routes if item["key"] == quality_route)
    required_acceptance = []
    checks = []
    target_ms = sum(int(item.get("duration_ms") or 0) for item in duration)
    if speech_total_ms > target_ms:
        required_acceptance.append("duration_compression")
        checks.append(
            {
                "key": "duration",
                "label": "时长",
                "status": "warning",
                "summary": "对白自然语速预计超过目标时长，需要在配音阶段压缩停顿或精简个别台词。",
                "suggestion": "接受系统的对白节奏调整；若试听仍拥挤，再返回剧本修改台词。",
            }
        )
    else:
        checks.append(
            {
                "key": "duration",
                "label": "时长",
                "status": "pass",
                "summary": "对白与镜头节奏可放入目标总时长。",
                "suggestion": "",
            }
        )
    if assets:
        required_acceptance.append("recommended_assets")
        checks.append(
            {
                "key": "assets",
                "label": "参考素材",
                "status": "warning",
                "summary": "有 %d 项人物或场景素材将采用系统推荐方案。" % len(assets),
                "suggestion": "可以先生成快速草稿，之后只替换真正影响效果的参考素材。",
            }
        )
    characters = [
        item for item in script.get("characters", []) if isinstance(item, dict)
    ]
    scenes = [item for item in script.get("scenes", []) if isinstance(item, dict)]
    complexity_status = "warning" if len(characters) > 4 or len(scenes) > 5 else "pass"
    checks.append(
        {
            "key": "complexity",
            "label": "制作复杂度",
            "status": complexity_status,
            "summary": "%d 个角色、%d 个场景、%d 个镜头。"
            % (len(characters), len(scenes), len(duration)),
            "suggestion": "角色或场景过多时建议优先走快速草稿。"
            if complexity_status == "warning"
            else "",
        }
    )
    known_characters = {str(item.get("character_key") or "") for item in characters}
    unknown = sorted(
        {
            str(key)
            for shot in script.get("shots", [])
            if isinstance(shot, dict)
            for key in shot.get("character_keys", [])
            if str(key) not in known_characters
        }
    )
    if unknown:
        checks.append(
            {
                "key": "consistency",
                "label": "一致性",
                "status": "blocker",
                "summary": "镜头引用了不存在的角色：" + "、".join(unknown[:5]),
                "suggestion": "返回剧本阶段修正角色引用后重新锁定。",
            }
        )
    else:
        checks.append(
            {
                "key": "consistency",
                "label": "一致性",
                "status": "pass",
                "summary": "人物引用、场景顺序和镜头编号一致。",
                "suggestion": "",
            }
        )
    budget = int(project["point_budget"] or 0)
    spent = int(project["spent_points"] or 0)
    available = None if budget == 0 else max(0, budget - spent)
    over_budget = available is not None and selected["estimated_points"] > available
    checks.append(
        {
            "key": "budget",
            "label": "预算",
            "status": "blocker" if over_budget else "pass",
            "summary": (
                "预计 %d 点，超过项目剩余预算 %d 点。"
                % (selected["estimated_points"], available)
                if over_budget
                else "预计 %d 点；当前仅为计划估算，本阶段不扣点。"
                % selected["estimated_points"]
            ),
            "suggestion": "提高项目预算或切换快速草稿路线。" if over_budget else "",
        }
    )
    blockers = [item["key"] for item in checks if item["status"] == "blocker"]
    return {
        "contract_version": "standalone-preflight-v2",
        "source_script": {
            "id": script_snapshot["id"],
            "version": script_snapshot["version"],
            "input_hash": script_snapshot["input_hash"],
        },
        "quality_route": quality_route,
        "route_options": routes,
        "estimate": {
            "points": selected["estimated_points"],
            "minutes": selected["estimated_minutes"],
            "resolution": selected["resolution"],
            "billing": "estimate_only",
        },
        "duration": {
            "target_ms": target_ms,
            "range_seconds": list(
                short_drama_duration.bounds(project["target_duration"])
            ),
            "actual_seconds": int(target_ms / 1000),
            "speech_estimate_ms": speech_total_ms,
            "shots": duration,
        },
        "material_plan": material_plan,
        "assets": assets,
        "checks": checks,
        "blockers": blockers,
        "required_acceptance": sorted(set(required_acceptance)),
        "ready": not blockers,
        "next_phase": "automatic_draft",
    }
