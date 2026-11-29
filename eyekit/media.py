"""视频来源解析与媒体处理：落到本地、probe、抽帧、抽音轨。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlparse

VIDEO_EXTS = (
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".flv",
    ".ts",
    ".webm",
    ".3gp",
    ".mpeg",
    ".mpg",
    ".wmv",
)

MIN_FRAME_BYTES = 512
MIN_AUDIO_BYTES = 1024


class VideoError(Exception):
    """可以直接回给用户的错误。"""


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _ext_of(name: str, fallback: str = ".mp4") -> str:
    try:
        suffix = Path(unquote(urlparse(name).path)).suffix.lower()
    except Exception:
        suffix = ""
    return suffix if suffix in VIDEO_EXTS else fallback


def _file_uri_to_path(uri: str) -> str:
    parsed = urlparse(uri)
    path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        path = f"//{parsed.netloc}{path}"
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path


def _decode_base64_payload(raw: str) -> bytes:
    payload = raw.split(",", 1)[1] if raw.startswith("data:") else raw
    if "base64://" in payload:
        payload = payload.split("base64://", 1)[-1]
    payload = "".join(payload.split())
    if not payload:
        raise VideoError("视频数据是空的，可能没下载完整")

    try:
        data = base64.b64decode(payload + "=" * (-len(payload) % 4), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise VideoError("视频数据解不开，可能没下载完整") from exc
    if not data:
        raise VideoError("视频数据解不开，可能没下载完整")
    return data


def looks_like_video_path(value: str) -> bool:
    if not value:
        return False
    return Path(value).suffix.lower() in VIDEO_EXTS


async def resolve_video(
    ref: str,
    workdir: Path,
    *,
    max_mb: float = 100.0,
    timeout: float = 120.0,
    log=None,
) -> Path:
    """把视频引用（本地路径 / file:// / http(s) / base64）落到本地文件。"""

    if not ref:
        raise VideoError("这条消息里没找到视频地址")

    workdir.mkdir(parents=True, exist_ok=True)
    limit = int(max_mb * 1024 * 1024) if max_mb > 0 else 0

    if ref.startswith("file://"):
        candidate = Path(_file_uri_to_path(ref))
        if candidate.is_file():
            return _check_size(candidate, limit)
        raise VideoError(f"视频文件不在这个位置：{candidate}")

    if ref.startswith("base64://") or ref.startswith("data:"):
        data = _decode_base64_payload(ref)
        if limit and len(data) > limit:
            raise VideoError(f"视频太大了（超过 {max_mb:.0f}MB）")
        target = workdir / f"inline{_ext_of('', '.mp4')}"
        target.write_bytes(data)
        return target

    if ref.startswith("http://") or ref.startswith("https://"):
        return await _download(ref, workdir, limit=limit, timeout=timeout, log=log)

    candidate = Path(ref)
    if candidate.is_file():
        return _check_size(candidate, limit)
    raise VideoError("视频拿不到：既不是本地文件，也不是能下载的链接")


def _check_size(path: Path, limit: int) -> Path:
    if limit and path.stat().st_size > limit:
        size_mb = path.stat().st_size / 1024 / 1024
        raise VideoError(f"视频太大了（{size_mb:.0f}MB），上限是 {limit / 1024 / 1024:.0f}MB")
    return path


async def _download(
    url: str,
    workdir: Path,
    *,
    limit: int = 0,
    timeout: float = 120.0,
    log=None,
) -> Path:
    try:
        import aiohttp
    except ImportError as exc:
        raise VideoError("缺少 aiohttp，装一下：pip install aiohttp") from exc

    target = workdir / f"download{_ext_of(url)}"
    headers = {"User-Agent": "Mozilla/5.0 (AstrBot video-vision)"}
    total = 0
    client_timeout = aiohttp.ClientTimeout(total=timeout)

    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    raise VideoError(f"下载视频失败（HTTP {resp.status}）")
                with target.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(1 << 16):
                        total += len(chunk)
                        if limit and total > limit:
                            raise VideoError(f"视频太大了（超过 {limit / 1024 / 1024:.0f}MB）")
                        fh.write(chunk)
    except VideoError:
        target.unlink(missing_ok=True)
        raise
    except asyncio.TimeoutError as exc:
        target.unlink(missing_ok=True)
        raise VideoError("下载视频超时了") from exc
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        raise VideoError(f"下载视频失败：{exc}") from exc

    if total < MIN_FRAME_BYTES:
        target.unlink(missing_ok=True)
        raise VideoError("下载到的视频是空的，可能链接过期了")

    if log:
        log(f"下载完成 {target.name} {total / 1024 / 1024:.1f}MB")
    return target


async def _run(args: list[str], timeout: float = 180.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise VideoError("视频处理超时了，文件可能太大") from exc
    return proc.returncode or 0, out, err


async def probe(path: Path) -> dict:
    """ffprobe 探测时长、分辨率、音轨。"""

    code, out, err = await _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=60.0,
    )
    if code != 0:
        detail = err.decode("utf-8", "replace").strip()[:200]
        raise VideoError(f"这个文件读不出来，可能不是标准视频（{detail or 'ffprobe 失败'}）")

    try:
        data = json.loads(out.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise VideoError("视频信息解析失败") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0 and video:
        try:
            duration = float(video.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0

    width = int(video.get("width") or 0) if video else 0
    height = int(video.get("height") or 0) if video else 0

    if video is None:
        raise VideoError("这里没有画面，只有音频或别的内容")

    return {
        "duration": max(duration, 0.0),
        "width": width,
        "height": height,
        "has_audio": has_audio,
        "size": path.stat().st_size,
    }


async def extract_frames(
    path: Path,
    outdir: Path,
    count: int = 6,
    duration: float = 0.0,
    width: int = 720,
    fps: float = 0.0,
    max_frames: int = 12,
) -> list[tuple[Path, float]]:
    """按时间抽帧，跳过开头结尾一小段。

    fps > 0 时改成按「每秒 fps 帧」算张数（上限 max_frames），否则均匀抽 count 张。
    返回 [(帧文件, 该帧对应的秒数)]，秒数用来给模型标时间轴。
    """

    outdir.mkdir(parents=True, exist_ok=True)
    if duration <= 0:
        duration = 1.0
    if fps and fps > 0:
        count = int(round(duration * float(fps)))
    count = max(1, min(int(count), max(1, min(int(max_frames), 24))))

    start = duration * 0.04
    span = max(duration * 0.92, 0.1)
    frames: list[tuple[Path, float]] = []

    for index in range(count):
        moment = start + span * (index + 0.5) / count
        target = outdir / f"frame_{index:02d}.jpg"
        code, _out, _err = await _run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{moment:.2f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                f"scale={width}:-2",
                "-q:v",
                "4",
                str(target),
            ],
            timeout=90.0,
        )
        if code == 0 and target.is_file() and target.stat().st_size > MIN_FRAME_BYTES:
            frames.append((target, moment))

    if not frames:
        raise VideoError("抽不出画面，这个视频可能全是黑的或者加密了")
    return frames


async def extract_audio(path: Path, outpath: Path, timeout: float = 300.0) -> Path | None:
    """抽音轨转 16k 单声道 wav，没有音轨就返回 None。"""

    outpath.parent.mkdir(parents=True, exist_ok=True)
    code, _out, _err = await _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            str(outpath),
        ],
        timeout=timeout,
    )
    if code == 0 and outpath.is_file() and outpath.stat().st_size > MIN_AUDIO_BYTES:
        return outpath
    return None


def fmt_duration(seconds: float) -> str:
    total = int(round(seconds or 0))
    if total < 60:
        return f"{total} 秒"
    return f"{total // 60} 分 {total % 60} 秒"


def fmt_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}GB"


def cleanup(paths) -> None:
    for item in paths:
        try:
            p = Path(item)
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        except OSError:
            pass
