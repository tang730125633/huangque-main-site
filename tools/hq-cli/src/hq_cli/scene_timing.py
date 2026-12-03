"""Pure scene timing and selection from the released Pixelle workflow."""

import math
import re
from decimal import Decimal, ROUND_HALF_UP

_BASE_NARRATION_CHARS_PER_SECOND = 4.0
_TARGET_SCENE_SECONDS = 6.0
_MIN_SCENE_SECONDS = 3.0
_MAX_SCENE_SECONDS = 9.0


def _narration_units(text):
    return len(re.findall(r"[\u3400-\u9fffA-Za-z0-9]", str(text or "")))


def _split_after_boundaries(text, boundaries):
    parts = []
    start = 0
    for index, char in enumerate(text):
        if char in boundaries:
            parts.append(text[start : index + 1])
            start = index + 1
    if start < len(text):
        parts.append(text[start:])
    return [part for part in parts if part]


def _hard_split_scene(text, target_units):
    parts = []
    current = []
    units = 0
    for char in text:
        char_units = 1 if re.match(r"[\u3400-\u9fffA-Za-z0-9]", char) else 0
        if current and char_units and units >= target_units:
            parts.append("".join(current))
            current = []
            units = 0
        current.append(char)
        units += char_units
    if current:
        parts.append("".join(current))
    return parts


def _paragraph_scene_fragments(text, target_units, max_units):
    sentence_boundaries = frozenset("。！？!?；;：:\n")
    clause_boundaries = frozenset("，,、")
    fragments = []
    for sentence in _split_after_boundaries(text, sentence_boundaries):
        if _narration_units(sentence) <= max_units:
            fragments.append(sentence)
            continue
        for clause in _split_after_boundaries(sentence, clause_boundaries):
            if _narration_units(clause) <= max_units:
                fragments.append(clause)
            else:
                fragments.extend(_hard_split_scene(clause, target_units))
    return fragments


def _pack_scene_fragments(fragments, target_units, min_units, max_units):
    packed = []
    current = ""
    for fragment in fragments:
        if not current:
            current = fragment
            continue
        current_units = _narration_units(current)
        combined = current + fragment
        combined_units = _narration_units(combined)
        if combined_units > max_units or (
            current_units >= min_units
            and abs(current_units - target_units) <= abs(combined_units - target_units)
        ):
            packed.append(current)
            current = fragment
        else:
            current = combined
    if current:
        if (
            packed
            and _narration_units(current) < min_units
            and _narration_units(packed[-1] + current) <= max_units
        ):
            packed[-1] += current
        else:
            packed.append(current)
    return packed


def _rebalance_short_segments(segments, min_units, max_units):
    balanced = list(segments)
    index = 0
    while len(balanced) > 1 and index < len(balanced):
        if _narration_units(balanced[index]) >= min_units:
            index += 1
            continue
        if index == 0:
            neighbor = 1
        elif index == len(balanced) - 1:
            neighbor = index - 1
        else:
            left_units = _narration_units(balanced[index - 1])
            right_units = _narration_units(balanced[index + 1])
            neighbor = index - 1 if left_units <= right_units else index + 1
        start = min(index, neighbor)
        combined = balanced[start] + balanced[start + 1]
        combined_units = _narration_units(combined)
        if combined_units <= max_units:
            balanced[start : start + 2] = [combined]
        else:
            target = max(min_units, math.ceil(combined_units / 2))
            balanced[start : start + 2] = _hard_split_scene(combined, target)
        index = max(0, start - 1)
    return balanced


def _allocate_paragraph_scene_slots(paragraph_segments, maximum):
    slots = [1] * len(paragraph_segments)
    while sum(slots) < maximum:
        candidates = [
            index
            for index, segments in enumerate(paragraph_segments)
            if slots[index] < len(segments)
        ]
        if not candidates:
            break
        selected = max(
            candidates,
            key=lambda index: (
                _narration_units("".join(paragraph_segments[index])) / slots[index],
                -index,
            ),
        )
        slots[selected] += 1
    return slots


def _limit_auto_scene_count(paragraph_segments, maximum=20):
    if sum(len(segments) for segments in paragraph_segments) <= maximum:
        return [segment for segments in paragraph_segments for segment in segments]
    slots = _allocate_paragraph_scene_slots(paragraph_segments, maximum)
    limited = []
    for segments, count in zip(paragraph_segments, slots):
        text = "".join(segments)
        units = _narration_units(text)
        if len(segments) <= count or units <= 0:
            limited.extend(segments)
            continue
        limited.extend(_hard_split_scene(text, math.ceil(units / count)))
    return limited


def _fixed_segments(text, speech_rate=1.0):
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    target_units = max(
        1, round(_BASE_NARRATION_CHARS_PER_SECOND * speech_rate * _TARGET_SCENE_SECONDS)
    )
    min_units = max(
        1, round(_BASE_NARRATION_CHARS_PER_SECOND * speech_rate * _MIN_SCENE_SECONDS)
    )
    max_units = max(
        target_units,
        round(_BASE_NARRATION_CHARS_PER_SECOND * speech_rate * _MAX_SCENE_SECONDS),
    )
    paragraph_segments = []
    for paragraph in re.split(r"\n\s*\n", normalized):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        fragments = _paragraph_scene_fragments(paragraph, target_units, max_units)
        packed = _pack_scene_fragments(fragments, target_units, min_units, max_units)
        paragraph_segments.append(
            _rebalance_short_segments(packed, min_units, max_units)
        )
    return _limit_auto_scene_count(paragraph_segments)


def _recommended_scene_ids(scenes, ratio):
    """Mirror Pixelle's deterministic edge/center/non-adjacent selector."""
    if not scenes:
        return []
    target = max(1, round(len(scenes) * float(ratio)))
    target = min(target, len(scenes))
    center = (len(scenes) - 1) / 2.0
    selected = [0]
    if len(scenes) > 1:
        selected.append(len(scenes) - 1)

    def adjacent_to_selected_interior(index):
        return any(
            abs(index - selected_index) == 1
            for selected_index in selected
            if 0 < selected_index < len(scenes) - 1
        )

    interior = sorted(
        range(1, len(scenes) - 1),
        key=lambda index: (abs(index - center), index),
    )
    for index in interior:
        if len(selected) >= target:
            break
        if adjacent_to_selected_interior(index):
            continue
        selected.append(index)
    if len(selected) < target:
        for index in interior:
            if len(selected) >= target:
                break
            if index not in selected:
                selected.append(index)
    return [scenes[index]["scene_id"] for index in selected[:target]]


def _estimated_scene_duration(text, speech_rate):
    units = _narration_units(text)
    seconds = max(0.5, units / (_BASE_NARRATION_CHARS_PER_SECOND * speech_rate))
    return float(Decimal(str(seconds)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
