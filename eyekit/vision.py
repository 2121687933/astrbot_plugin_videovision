"""调视觉模型描述画面、调 STT 转写声音。"""

from __future__ import annotations

import base64
from pathlib import Path

from .media import VideoError

MAX_IMAGE_BYTES = 6 * 1024 * 1024

SYSTEM_PROMPT = (
    "你是一个帮人看视频的助手。用户会给你同一个视频里按时间顺序抽取的若干张画面，并标出每张是第几秒。"
    "请用简体中文回答，不要逐张念，把画面连起来讲清楚：发生了什么、有哪些人/物/场景、"
    "前后有没有变化（谁动了、镜头切了没、字幕写了什么）。如果画面之间跳得厉害，说明可能剪接过。"
    "控制在 120 字以内，像朋友转述视频内容那样自然。"
)

DEFAULT_PROMPT = "这些画面来自同一个视频，请告诉我这个视频大概在讲什么。"


def _data_uri(path: Path) -> str:
    raw = path.read_bytes()
    if len(raw) > MAX_IMAGE_BYTES:
        raise VideoError("画面太大，没法送去看")
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def pick_vision_provider(context, preferred_id: str = ""):
    """按偏好挑一个支持图片输入的 provider。"""

    if preferred_id:
        try:
            provider = context.get_provider_by_id(preferred_id)
            if provider is not None and hasattr(provider, "text_chat"):
                return provider
        except Exception:
            pass

    try:
        from astrbot.core.config import astrbot_config  # type: ignore

        caption_id = (
            astrbot_config.get("provider_settings", {}).get(
                "default_image_caption_provider_id", ""
            )
            or ""
        )
        if caption_id:
            provider = context.get_provider_by_id(caption_id)
            if provider is not None and hasattr(provider, "text_chat"):
                return provider
    except Exception:
        pass

    try:
        return context.get_using_provider()
    except Exception:
        return None


async def describe_frames(
    provider,
    frames,
    *,
    prompt: str = "",
    extra: str = "",
    timeline: bool = True,
    log=None,
) -> str:
    """把帧交给视觉模型，返回一段描述。

    frames 可以是 [路径]，也可以是 extract_frames 返回的 [(路径, 秒数)]。
    带秒数时会在提示里标出时间轴：DeepSeek 这类模型没有原生视频输入，
    靠「多张图 + 时间顺序」来理解前后变化。
    """

    if provider is None:
        raise VideoError("没有可用的视觉模型，去 AstrBot 里配一个支持图片输入的模型")

    pairs: list[tuple[Path, float | None]] = []
    for item in frames or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            pairs.append((Path(item[0]), float(item[1])))
        else:
            pairs.append((Path(item), None))
    if not pairs:
        raise VideoError("没抽到画面")

    image_urls = [_data_uri(frame) for frame, _ in pairs]
    user_prompt = (prompt or DEFAULT_PROMPT).strip()
    marks = [moment for _, moment in pairs if moment is not None]
    if timeline and marks and len(marks) == len(pairs):
        stamp = "、".join(f"第{i + 1}张≈{t:.1f}秒" for i, t in enumerate(marks))
        user_prompt = (
            f"下面 {len(marks)} 张图来自同一个视频，按时间先后排列：{stamp}。\n\n"
            f"{user_prompt}"
        )
    if extra:
        user_prompt = f"{extra}\n\n{user_prompt}"

    try:
        response = await provider.text_chat(
            prompt=user_prompt,
            image_urls=image_urls,
            system_prompt=SYSTEM_PROMPT,
        )
    except TypeError:
        # 老版本 text_chat 可能不认 system_prompt
        response = await provider.text_chat(prompt=user_prompt, image_urls=image_urls)
    except Exception as exc:  # noqa: BLE001
        raise VideoError(f"看画面对时候出错了：{exc}") from exc

    text = _extract_text(response)
    if not text:
        raise VideoError("模型没说出画面内容")
    if log:
        log(f"画面描述 {len(text)} 字")
    return text


def _extract_text(response) -> str:
    if response is None:
        return ""
    for attr in ("completion_text", "text", "content"):
        value = getattr(response, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if isinstance(response, dict):
        for key in ("completion_text", "text", "content"):
            value = response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def pick_stt_provider(context, umo: str = "", preferred_id: str = ""):
    if preferred_id:
        try:
            provider = context.get_provider_by_id(preferred_id)
            if provider is not None and hasattr(provider, "get_text"):
                return provider
        except Exception:
            pass
    try:
        provider = context.get_using_stt_provider(umo or None)
        if provider is not None:
            return provider
    except Exception:
        pass
    try:
        providers = context.get_all_stt_providers() or []
        return providers[0] if providers else None
    except Exception:
        return None


async def transcribe(
    provider,
    audio_path: Path,
    *,
    log=None,
) -> str:
    """把音轨转成文字，没配置或失败都返回空串。"""

    if provider is None:
        return ""
    try:
        text = await provider.get_text(str(audio_path))
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"语音转写失败：{exc}")
        return ""
    text = (text or "").strip()
    if log and text:
        log(f"转写 {len(text)} 字")
    return text
