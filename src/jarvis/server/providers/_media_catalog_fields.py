"""Intersect the discovered model capabilities with the text-only MCP tools."""
import re

from ..values import require
from ._media_catalog_task import contains_secret


_OPTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}")
_RATIO = re.compile(r"[1-9]\d{0,3}:[1-9]\d{0,3}", re.ASCII)
_RESOLUTION = re.compile(r"[1-9]\d{0,4}(?:\.\d{1,2})?[KkPp]?", re.ASCII)
_LABELS = {"aspect_ratio": "宽高比", "resolution": "分辨率", "output_format": "输出格式",
           "quality": "画质", "variant": "模型变体", "transparent_background": "透明背景",
           "video_mode": "视频模式", "duration": "时长（秒）", "generate_audio": "生成音频"}
_COMMON = {"note", "is_new", "hidden", "max_reference_images", "max_reference_media_mb",
           "proxy_channel_models", "aspect_ratios", "resolutions", "output_formats",
           "default_output_format", "model_name", "model_version"}
_IMAGE = {"image_operations", "max_batch_images", "native_batch_images", "supports_denoise",
          "qualities", "variants", "default_quality", "default_variant", "quality_labels",
          "transparent_background", "transparent_native_rgba", "transparent_upstream_model",
          "libtv_thinking_quality"}
_VIDEO = {"modes", "durations", "default_duration", "generate_audio", "send_video_mode",
          "omni", "max_batch_videos", "reference_image_pixels", "omni_reference_task_types",
          "prompt_optimization_skill", "audio_requires_visual_reference", "max_edit_images"}


def _array(cap, name):
    values = cap.get(name)
    require(isinstance(values, list) and 0 < len(values) <= 128)
    return values


def _strings(cap, name):
    values = _array(cap, name)
    require(all(type(v) is str and _OPTION.fullmatch(v) and "::" not in v
                and not contains_secret(v) for v in values))
    require(len(set(values)) == len(values))
    return sorted(values)


def _field(key, values):
    require(values)
    return {"key": key, "label": _LABELS[key], "options": values}


def fields_for(item):
    kind, cap = item["modality"], item.get("capabilities")
    require(isinstance(cap, dict) and cap.get("hidden", False) is False)
    # Unknown generation constraints need an explicit adapter. Never infer
    # a parameter from a provider default or from a free-form description.
    require(item.get("params_schema") in ({}, None))
    require(cap.keys() <= _COMMON | (_IMAGE if kind == "image" else _VIDEO))
    maximum = cap.get("max_batch_images" if kind == "image" else "max_batch_videos", 1)
    require(type(maximum) is int and maximum >= 1)
    ratios = _strings(cap, "aspect_ratios")
    resolutions = _strings(cap, "resolutions")
    fields = [_field("aspect_ratio", [v for v in ratios if _RATIO.fullmatch(v)]),
              _field("resolution", [v for v in resolutions if _RESOLUTION.fullmatch(v)])]
    if "output_formats" in cap:
        allowed = ("png", "jpeg", "jpg", "webp") if kind == "image" else ("mp4", "mov")
        formats = [v for v in _strings(cap, "output_formats") if v.lower() in allowed]
        fields.append(_field("output_format", formats))
    if kind == "image":
        # generate_image explicitly defines absent image_operations as both.
        if "image_operations" in cap:
            require("text_to_image" in _strings(cap, "image_operations"))
        for plural, singular in (("qualities", "quality"), ("variants", "variant")):
            if plural in cap:
                fields.append(_field(singular, _strings(cap, plural)))
        require(type(cap.get("transparent_background", False)) is bool)
        if cap.get("transparent_background"):
            # Some channels offer transparency only with a reference or at
            # specific resolutions. Restrict it to explicit native support.
            native = cap.get("transparent_native_rgba") is True
            compatible = all(v.lower() in ("png", "webp") for v in cap.get("output_formats", []))
            options = [False, True] if native and compatible else [False]
            fields.append(_field("transparent_background", options))
    else:
        # frames without inputs is text-to-video. Only models with an
        # explicit sound switch can take the mandatory false parameter.
        require("frames" in _strings(cap, "modes") and cap.get("send_video_mode") is True
                and cap.get("generate_audio") is True)
        seconds = _array(cap, "durations")
        require(all(type(v) is int and -1 <= v <= 3600 for v in seconds))
        fields.extend([_field("video_mode", ["frames"]),
                       _field("duration", sorted({v for v in seconds if v > 0})),
                       _field("generate_audio", [False])])
    return fields
