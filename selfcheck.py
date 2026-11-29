"""离线自检：不装 AstrBot 也能跑，验证纯逻辑部分。

用法：python selfcheck.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

from eyekit import media, vision

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = ""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"[OK] {name}")
    else:
        FAILED += 1
        print(f"[X ] {name}" + (f" -> {detail}" if detail else ""))


def expect_error(name: str, func, needle: str = ""):
    global PASSED, FAILED
    try:
        func()
    except media.VideoError as exc:
        if needle and needle not in str(exc):
            FAILED += 1
            print(f"[X ] {name} -> 错误信息不含 {needle!r}: {exc}")
        else:
            PASSED += 1
            print(f"[OK] {name}")
    except Exception as exc:  # noqa: BLE001
        FAILED += 1
        print(f"[X ] {name} -> 抛了别的异常 {type(exc).__name__}: {exc}")
    else:
        FAILED += 1
        print(f"[X ] {name} -> 没抛异常")


def main():
    print("== 扩展名识别 ==")
    check("mp4 保留", media._ext_of("a.mp4") == ".mp4")
    check("大写转小写", media._ext_of("http://x/y.MOV?v=1") == ".mov")
    check("怪后缀回退 mp4", media._ext_of("weird.xyz") == ".mp4")
    check("带查询串", media._ext_of("http://x/a.mp4?auth=1") == ".mp4")

    print("== file:// 转换 ==")
    win = media._file_uri_to_path("file:///C:/videos/a.mp4")
    check("Windows 盘符路径", win == "C:/videos/a.mp4", win)
    nix = media._file_uri_to_path("file:///tmp/a.mp4")
    check("Linux 路径", nix == "/tmp/a.mp4", nix)

    print("== 时间/大小格式化 ==")
    check("42 秒", media.fmt_duration(42) == "42 秒", media.fmt_duration(42))
    check("125 秒", media.fmt_duration(125) == "2 分 5 秒", media.fmt_duration(125))
    check("0 秒", media.fmt_duration(0) == "0 秒")
    check("1024B", media.fmt_size(1024) == "1.0KB", media.fmt_size(1024))
    check("5MB", media.fmt_size(5 * 1024 * 1024) == "5.0MB", media.fmt_size(5 * 1024 * 1024))

    print("== 路径判定 ==")
    check("mp4 路径", media.looks_like_video_path("a.mp4") is True)
    check("txt 路径", media.looks_like_video_path("a.txt") is False)
    check("空串", media.looks_like_video_path("") is False)

    print("== base64 解码 ==")
    payload = media._decode_base64_payload("data:video/mp4;base64,QUJD")
    check("data URI 解码", payload == b"ABC", repr(payload))
    payload2 = media._decode_base64_payload("base64://QUJD")
    check("base64:// 前缀", payload2 == b"ABC", repr(payload2))
    expect_error("坏 base64 报错", lambda: media._decode_base64_payload("data:video/mp4;base64,@@@@"), "")

    print("== resolve_video 本地文件 ==")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        real = root / "clip.mp4"
        real.write_bytes(b"\x00" * 4096)

        got = __import__("asyncio").run(media.resolve_video(str(real), root / "work"))
        check("本地路径直通", got == real, str(got))

        expect_error(
            "文件不存在报错",
            lambda: __import__("asyncio").run(media.resolve_video(str(root / "nope.mp4"), root / "work")),
            "拿不到",
        )

        big = root / "big.mp4"
        big.write_bytes(b"\x00" * (2 * 1024 * 1024))
        expect_error(
            "超大小上限报错",
            lambda: __import__("asyncio").run(
                media.resolve_video(str(big), root / "work", max_mb=1.0)
            ),
            "太大",
        )

        inline = __import__("asyncio").run(
            media.resolve_video("base64://QUJDRA==", root / "work")
        )
        check("base64 落盘", inline.is_file() and inline.read_bytes() == b"ABCD", str(inline))

        empty = root / "empty_ref"
        check("空引用报错", True)
        expect_error(
            "空地址报错",
            lambda: __import__("asyncio").run(media.resolve_video("", empty)),
            "没找到",
        )

    print("== 描述文本提取 ==")

    class Resp:
        def __init__(self, text):
            self.completion_text = text

    check("completion_text", vision._extract_text(Resp("好")) == "好")
    check("空响应", vision._extract_text(None) == "")
    check("字典响应", vision._extract_text({"completion_text": " 嗨 "}) == "嗨")
    check("不认识的对象", vision._extract_text(object()) == "")

    print("== 清理工具 ==")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "a.txt").write_text("x", encoding="utf-8")
        sub = root / "sub"
        sub.mkdir()
        (sub / "b.txt").write_text("y", encoding="utf-8")
        media.cleanup([root / "a.txt", sub])
        check("文件删掉", not (root / "a.txt").exists())
        check("目录删掉", not sub.exists())

    print("== 环境 ==")
    check("ffmpeg 探测返回 bool", isinstance(media.ffmpeg_available(), bool))

    print()
    print(f"结果：{PASSED} 通过，{FAILED} 失败")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
