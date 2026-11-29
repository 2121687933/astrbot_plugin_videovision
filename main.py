"""AstrBot 视频识别插件：看一眼视频，讲给你听。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register

from .eyekit import media, vision

PLUGIN_NAME = "astrbot_plugin_videovision"
MAX_NAME_LEN = 60
DEFAULT_FRAME_COUNT = 12
DEFAULT_FPS = 1.0
DEFAULT_MAX_DURATION = 180
DEFAULT_VIDEO_MB = 100.0
TEMP_TTL_SECONDS = 30 * 60


def _data_dir() -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        base = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
    except Exception:
        try:
            from astrbot.api.star import StarTools

            base = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:
            base = Path(__file__).parent / "data"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _reply_chain(text: str):
    try:
        from astrbot.core.message.message_event_result import MessageChain

        return MessageChain(chain=[Plain(text)])
    except Exception:
        try:
            from astrbot.api.event import MessageChain as _MC  # type: ignore

            return _MC(chain=[Plain(text)])
        except Exception:
            return Plain(text)


def _comp_type(component) -> str:
    value = getattr(component, "type", "")
    name = value.value if hasattr(value, "value") else str(value)
    return name.lower()


def _get_bot(event):
    bot = getattr(event, "bot", None)
    if bot is not None:
        return bot
    obj = getattr(event, "message_obj", None)
    return getattr(obj, "bot", None) if obj is not None else None


async def _call_action(event, action: str, **params):
    bot = _get_bot(event)
    if bot is None:
        return None
    api = getattr(bot, "api", None)
    for target in (api, bot):
        if target is None or not hasattr(target, "call_action"):
            continue
        try:
            ret = target.call_action(action, **params)
            if asyncio.iscoroutine(ret):
                ret = await ret
            return ret
        except Exception as exc:  # noqa: BLE001
            logger.debug("call_action %s 失败: %s", action, exc)
    return None


def _pick_ref(component) -> str:
    """从视频组件里挑一个最可能可用的地址。"""

    candidates: list[str] = []
    for attr in ("path", "file", "url"):
        value = getattr(component, attr, None)
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip())
    if not candidates:
        return ""

    for value in candidates:
        try:
            if not value.startswith(("http", "file://", "base64://", "data:")) and Path(value).is_file():
                return value
        except OSError:
            continue
    for value in candidates:
        if value.startswith("http"):
            return value
    for value in candidates:
        if value.startswith(("file://", "base64://", "data:")):
            return value
    return candidates[0]


class VideoMessageFilter(filter.CustomFilter):
    """只让「带视频的消息」通过，别的消息完全不受影响。

    这样自动识别就不会把普通聊天也当成唤醒，机器人不会乱插话。
    """

    def filter(self, event, cfg) -> bool:  # noqa: A002
        chain = getattr(getattr(event, "message_obj", None), "message", None) or []
        for component in chain:
            if _comp_type(component) == "video":
                return True
        return False


@register(
    PLUGIN_NAME,
    "大肥鱼",
    "把视频发过来，机器人抽帧看完再告诉你在讲什么",
    "1.0.0",
)
class VideoVisionPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = _data_dir()
        self.temp_dir = self.data_dir / "temp"
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self._running: set[str] = set()
        self._last_cleanup = 0.0

    # ---------- 配置 ----------
    def _cfg(self, key: str, default=None):
        try:
            value = self.config.get(key, default)
        except Exception:
            value = default
        return default if value is None else value

    def _frame_count(self) -> int:
        try:
            value = int(self._cfg("frame_count", DEFAULT_FRAME_COUNT))
        except (TypeError, ValueError):
            value = DEFAULT_FRAME_COUNT
        return max(1, min(value, 24))

    def _fps(self) -> float:
        """每秒抽几帧。0 表示关掉，退回按 frame_count 均匀抽。"""

        try:
            value = float(self._cfg("frames_per_second", DEFAULT_FPS))
        except (TypeError, ValueError):
            value = DEFAULT_FPS
        return max(0.0, min(value, 5.0))

    def _max_duration(self) -> float:
        try:
            value = float(self._cfg("max_duration_sec", DEFAULT_MAX_DURATION))
        except (TypeError, ValueError):
            value = DEFAULT_MAX_DURATION
        return max(5.0, min(value, 3600.0))

    def _video_mb(self) -> float:
        try:
            value = float(self._cfg("video_max_mb", DEFAULT_VIDEO_MB))
        except (TypeError, ValueError):
            value = DEFAULT_VIDEO_MB
        return max(1.0, min(value, 2048.0))

    # ---------- 权限 ----------
    def _umo(self, event: AstrMessageEvent) -> str:
        return getattr(event, "unified_msg_origin", "") or ""

    def _is_allowed(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:
            pass

        if bool(self._cfg("admin_only", True)):
            return False

        sender = ""
        group = ""
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            pass
        try:
            group = str(event.get_group_id() or "")
        except Exception:
            pass

        users = self._cfg("allowed_users", []) or []
        groups = self._cfg("allowed_groups", []) or []
        if isinstance(users, str):
            users = [u.strip() for u in users.split(",") if u.strip()]
        if isinstance(groups, str):
            groups = [g.strip() for g in groups.split(",") if g.strip()]

        if not users and not groups:
            return True
        if sender and sender in {str(u) for u in users}:
            return True
        if group and group in {str(g) for g in groups}:
            return True
        return False

    def _rate_ok(self, umo: str) -> bool:
        try:
            limit = int(self._cfg("rate_limit_per_min", 3))
        except (TypeError, ValueError):
            limit = 3
        if limit <= 0:
            return True
        now = time.time()
        bucket = self._rate_bucket(umo)
        bucket[:] = [ts for ts in bucket if now - ts < 60.0]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    def _rate_bucket(self, umo: str) -> list:
        if not hasattr(self, "_rate_map"):
            self._rate_map: dict[str, list] = {}
        return self._rate_map.setdefault(umo, [])

    # ---------- 命令 ----------
    @filter.command("看视频", alias={"vv", "videovision", "视频识别"})
    async def cmd_watch(self, event: AstrMessageEvent):
        async for item in self._impl_watch(event):
            yield item

    @filter.command("视频帮助", alias={"vvhelp"})
    async def cmd_help(self, event: AstrMessageEvent):
        async for item in self._impl_help(event):
            yield item

    @filter.command("视频配置", alias={"vvconfig", "vvstatus"})
    async def cmd_status(self, event: AstrMessageEvent):
        async for item in self._impl_status(event):
            yield item

    # ---------- 实现 ----------
    @filter.custom_filter(VideoMessageFilter)
    async def auto_watch(self, event: AstrMessageEvent):
        """收到视频就自动看，不用打指令。"""
        if not bool(self._cfg("enabled", True)) or not bool(self._cfg("auto_watch", True)):
            return

        # 视频消息不管最后处不处理，都别让默认链路再回一遍
        event.should_call_llm(False)

        if not media.ffmpeg_available() or not self._is_allowed(event):
            return

        umo = self._umo(event)
        if umo in self._running or not self._rate_ok(umo):
            return

        ref = await self._find_video_ref(event)
        if not ref:
            return

        self._running.add(umo)
        self._maybe_cleanup()
        prompt = str(self._cfg("vision_prompt", "") or "")
        task = asyncio.create_task(self._analyze(event, umo, ref, prompt))
        self._tasks = getattr(self, "_tasks", set())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

        await self._send(event, umo, "看到视频了，我看两眼再跟你说")

    async def _impl_watch(self, event: AstrMessageEvent):
        if not bool(self._cfg("enabled", True)):
            yield event.plain_result("视频识别关着，先去插件配置里打开")
            return

        if not media.ffmpeg_available():
            yield event.plain_result("这台机器上没有 ffmpeg，看不了视频，先装一下 ffmpeg")
            return

        if not self._is_allowed(event):
            yield event.plain_result("看视频要主人那边点头才行，你还不在这份名单里")
            return

        umo = self._umo(event)
        if not self._rate_ok(umo):
            yield event.plain_result("看太快了，一分钟最多看几次，歇一会儿再来")
            return

        ref = await self._find_video_ref(event)
        if not ref:
            yield event.plain_result(
                "没找到视频。把视频和 /看视频 一起发，或者回复那条视频再发 /看视频"
            )
            return

        if umo in self._running:
            yield event.plain_result("上一条还没看完，等它看完再说")
            return

        self._running.add(umo)
        self._maybe_cleanup()
        prompt = str(self._cfg("vision_prompt", "") or "")
        task = asyncio.create_task(self._analyze(event, umo, ref, prompt))
        self._tasks = getattr(self, "_tasks", set())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

        yield event.plain_result("看到了，我去看两眼，稍等一下")

    async def _analyze(self, event: AstrMessageEvent, umo: str, ref: str, prompt: str):
        workdir = self.temp_dir / hashlib.md5(f"{umo}{time.time()}".encode()).hexdigest()[:10]
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            local = await media.resolve_video(
                ref,
                workdir,
                max_mb=self._video_mb(),
                log=lambda msg: logger.info("[视频识别] %s", msg),
            )
            meta = await media.probe(local)
            duration = meta["duration"]
            limit = self._max_duration()
            analyzed = min(duration, limit) if duration > 0 else limit

            frames = await media.extract_frames(
                local,
                workdir / "frames",
                count=self._frame_count(),
                duration=analyzed,
                width=int(self._cfg("frame_width", 720) or 720),
                fps=self._fps(),
                max_frames=self._frame_count(),
            )

            provider = vision.pick_vision_provider(
                self.context, str(self._cfg("vision_provider_id", "") or "")
            )
            description = await vision.describe_frames(
                provider,
                frames,
                prompt=prompt,
                extra=self._meta_line(meta, analyzed),
                log=lambda msg: logger.info("[视频识别] %s", msg),
            )

            speech = ""
            if bool(self._cfg("enable_audio", True)) and meta.get("has_audio"):
                wav = await media.extract_audio(local, workdir / "audio.wav")
                if wav is not None:
                    stt = vision.pick_stt_provider(
                        self.context,
                        umo,
                        str(self._cfg("stt_provider_id", "") or ""),
                    )
                    speech = await vision.transcribe(
                        stt, wav, log=lambda msg: logger.info("[视频识别] %s", msg)
                    )

            text = self._compose(meta, analyzed, duration, description, speech)
            await self._send(event, umo, text)
        except media.VideoError as exc:
            await self._send(event, umo, f"没看清：{exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[视频识别] 分析失败: %s", exc)
            await self._send(event, umo, f"看视频的时候出错了：{exc}")
        finally:
            self._running.discard(umo)
            media.cleanup([workdir])

    def _meta_line(self, meta: dict, analyzed: float) -> str:
        parts = []
        total = meta.get("duration") or 0
        if total > 0:
            parts.append(f"视频总长 {media.fmt_duration(total)}")
        if analyzed and total and analyzed < total - 1:
            parts.append(f"这次只看前 {media.fmt_duration(analyzed)}")
        if meta.get("width"):
            parts.append(f"{meta['width']}×{meta.get('height', 0)}")
        return "（" + "，".join(parts) + "）" if parts else ""

    def _compose(
        self,
        meta: dict,
        analyzed: float,
        total: float,
        description: str,
        speech: str,
    ) -> str:
        head = f"🎬 {media.fmt_duration(total)}"
        if meta.get("width"):
            head += f" · {meta['width']}×{meta.get('height', 0)}"
        if total and analyzed and analyzed < total - 1:
            head += f"（只看了前 {media.fmt_duration(analyzed)}）"

        lines = [head, f"画面：{description.strip()}"]
        if speech:
            clipped = speech.strip()
            if len(clipped) > 400:
                clipped = clipped[:400] + "…"
            lines.append(f"声音里说：{clipped}")
        return "\n".join(lines)

    async def _send(self, event: AstrMessageEvent, umo: str, text: str):
        chain = _reply_chain(text)
        try:
            if hasattr(event, "send"):
                await event.send(chain)
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug("event.send 失败: %s", exc)
        try:
            await self.context.send_message(umo, chain)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[视频识别] 发送失败: %s", exc)

    async def _find_video_ref(self, event: AstrMessageEvent) -> str:
        chain = getattr(getattr(event, "message_obj", None), "message", None) or []
        if chain:
            logger.info(
                "[视频识别] 消息链: %s",
                [
                    f"{_comp_type(c)}"
                    f"(file={str(getattr(c, 'file', ''))[:60]!r},"
                    f" url={str(getattr(c, 'url', ''))[:60]!r},"
                    f" path={str(getattr(c, 'path', ''))[:60]!r})"
                    for c in chain
                ],
            )
        for component in chain:
            if _comp_type(component) == "video":
                ref = _pick_ref(component)
                if ref:
                    logger.info("[视频识别] 取到视频地址: %s", ref[:120])
                    return ref

        for component in chain:
            if _comp_type(component) != "reply":
                continue
            reply_id = (
                getattr(component, "id", None)
                or getattr(component, "message_id", None)
                or getattr(component, "seq", None)
            )
            if not reply_id:
                continue
            ref = await self._video_from_reply(event, str(reply_id))
            if ref:
                return ref
        return ""

    async def _video_from_reply(self, event: AstrMessageEvent, reply_id: str) -> str:
        ret = await _call_action(event, "get_msg", message_id=reply_id)
        if not isinstance(ret, dict):
            return ""
        data = ret.get("data") if isinstance(ret.get("data"), dict) else ret
        segments = data.get("message") if isinstance(data, dict) else None
        if not isinstance(segments, list):
            return ""
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            if str(segment.get("type", "")).lower() != "video":
                continue
            payload = segment.get("data") or {}
            for key in ("file", "url", "path"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    def _maybe_cleanup(self):
        now = time.time()
        if now - self._last_cleanup < 300:
            return
        self._last_cleanup = now
        try:
            for item in self.temp_dir.iterdir():
                if not item.is_dir():
                    continue
                if now - item.stat().st_mtime > TEMP_TTL_SECONDS:
                    media.cleanup([item])
        except OSError:
            pass

    async def _impl_help(self, event: AstrMessageEvent):
        auto = "开着" if bool(self._cfg("auto_watch", True)) else "关着"
        text = (
            "【视频识别】\n"
            "把视频发过来就行，不用打指令，我抽几帧看看画面，顺便把里面说的话也听一遍。\n\n"
            "也能手动：\n"
            "· 直接发视频 + /看视频\n"
            "· 回复那条视频，再发 /看视频\n\n"
            f"自动识别现在{auto}，只会看前 "
            f"{int(self._max_duration())} 秒，每秒抽 {self._fps():g} 帧、最多 {self._frame_count()} 帧。"
        )
        yield event.plain_result(text)

    async def _impl_status(self, event: AstrMessageEvent):
        if not self._is_allowed(event):
            yield event.plain_result("这个只有主人能看")
            return

        provider = vision.pick_vision_provider(
            self.context, str(self._cfg("vision_provider_id", "") or "")
        )
        stt = vision.pick_stt_provider(
            self.context, self._umo(event), str(self._cfg("stt_provider_id", "") or "")
        )
        vision_name = getattr(provider, "provider_config", {}) or {}
        vision_label = (
            vision_name.get("id") or vision_name.get("model") or type(provider).__name__
            if provider is not None
            else "无"
        )
        stt_label = type(stt).__name__ if stt is not None else "无"

        lines = [
            "【视频识别状态】",
            f"开关：{'开' if bool(self._cfg('enabled', True)) else '关'}",
            f"自动识别：{'开' if bool(self._cfg('auto_watch', True)) else '关'}",
            f"视觉模型：{vision_label}",
            f"语音识别：{stt_label}",
            f"抽帧：每秒 {self._fps():g} 帧，最多 {self._frame_count()} 帧",
            f"最长看：{int(self._max_duration())} 秒",
            f"视频大小上限：{self._video_mb():.0f}MB",
            f"ffmpeg：{'有' if media.ffmpeg_available() else '没有'}",
        ]
        yield event.plain_result("\n".join(lines))

    async def terminate(self):
        for task in list(getattr(self, "_tasks", set()) or []):
            try:
                task.cancel()
            except Exception:
                pass
        media.cleanup([self.temp_dir])
        logger.info("[视频识别] 已卸载，临时文件清掉了")
