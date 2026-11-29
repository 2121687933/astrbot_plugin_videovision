"""冒烟测试：造一个假的 astrbot 包，import 插件并跑主要逻辑。

用法：python smoke_test.py
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import sys
import tempfile
import types
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGIN_NAME = PLUGIN_DIR.name

PASSED = 0
FAILED = 0
COMMANDS: set[str] = set()
HANDLERS: list[tuple[str, object]] = []
REGISTERED: list[tuple] = []
AUTO_FILTERS: list[object] = []


def check(name: str, condition: bool, detail: str = ""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"[OK] {name}")
    else:
        FAILED += 1
        print(f"[X ] {name}" + (f" -> {detail}" if detail else ""))


def build_stubs(tmp_root: Path):
    pkg = types.ModuleType("astrbot")
    pkg.__path__ = []
    api = types.ModuleType("astrbot.api")
    api.__path__ = []

    logger_mod = types.ModuleType("astrbot.api.logger")
    logger_mod.info = lambda *a, **k: None
    logger_mod.warning = lambda *a, **k: None
    logger_mod.error = lambda *a, **k: None
    logger_mod.debug = lambda *a, **k: None
    logger_mod.logger = logger_mod

    # ---- message components ----
    comp_mod = types.ModuleType("astrbot.api.message_components")

    class Plain:
        type = "plain"

        def __init__(self, text=""):
            self.text = text

    class Video:
        type = "video"

        def __init__(self, file="", url="", path=""):
            self.file = file
            self.url = url
            self.path = path

    class Reply:
        type = "reply"

        def __init__(self, id=""):
            self.id = id

    class Record:
        type = "record"

        def __init__(self, file=""):
            self.file = file

    comp_mod.Plain = Plain
    comp_mod.Video = Video
    comp_mod.Reply = Reply
    comp_mod.Record = Record

    # ---- event ----
    event_mod = types.ModuleType("astrbot.api.event")

    class MessageChain:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

    class Result:
        def __init__(self, chain):
            self.chain = list(chain or [])

    class AstrMessageEvent:
        def __init__(
            self,
            message_str="",
            umo="aiocqhttp:private:1000",
            components=None,
            admin=True,
            group="",
            sender="1000",
            bot=None,
        ):
            self.message_str = message_str
            self.unified_msg_origin = umo
            self._admin = admin
            self._group = group
            self._sender = sender
            self.message_obj = types.SimpleNamespace(message=list(components or []), bot=bot)
            self.bot = bot
            self.sent_chains = []
            self.llm_allowed = None

        def is_admin(self):
            return self._admin

        def get_group_id(self):
            return self._group

        def get_sender_id(self):
            return self._sender

        def plain_result(self, text):
            return Result([Plain(text)])

        async def send(self, chain):
            self.sent_chains.append(chain)

        def should_call_llm(self, call_llm):
            self.llm_allowed = bool(call_llm)

    class _CustomFilter:
        def __init__(self, raise_error=True, **kwargs):
            self.raise_error = raise_error

    class _Filter:
        CustomFilter = _CustomFilter

        def custom_filter(self, custom_type_filter, *args, **kwargs):
            def deco(func):
                AUTO_FILTERS.append((custom_type_filter, func))
                HANDLERS.append((f"auto:{getattr(func, '__name__', 'auto')}", func))
                return func

            return deco

        def command(self, name, *args, alias=None, **kwargs):
            def deco(func):
                COMMANDS.add(name)
                for item in alias or []:
                    COMMANDS.add(item)
                HANDLERS.append((name, func))
                return func

            return deco

        def on_decorating_result(self):
            def deco(func):
                return func

            return deco

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter()

    result_mod = types.ModuleType("astrbot.core.message.message_event_result")
    result_mod.MessageChain = MessageChain

    # ---- star ----
    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context=None):
            self.context = context

    class Context:
        def __init__(self):
            self.sent = []

        async def send_message(self, umo, chain):
            self.sent.append((umo, chain))

    class StarTools:
        @staticmethod
        def get_data_dir(name):
            path = tmp_root / name
            path.mkdir(parents=True, exist_ok=True)
            return str(path)

    def register(name, author, desc, version):
        def deco(cls):
            REGISTERED.append((name, author, desc, version))
            return cls

        return deco

    star_mod.Star = Star
    star_mod.Context = Context
    star_mod.StarTools = StarTools
    star_mod.register = register

    api.logger = logger_mod
    api.event = event_mod
    api.message_components = comp_mod
    api.star = star_mod

    core = types.ModuleType("astrbot.core")
    core.__path__ = []
    utils = types.ModuleType("astrbot.core.utils")
    utils.__path__ = []
    path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")
    path_mod.get_astrbot_data_path = lambda: str(tmp_root)
    message_pkg = types.ModuleType("astrbot.core.message")
    message_pkg.__path__ = []

    modules = {
        "astrbot": pkg,
        "astrbot.api": api,
        "astrbot.api.logger": logger_mod,
        "astrbot.api.event": event_mod,
        "astrbot.api.message_components": comp_mod,
        "astrbot.api.star": star_mod,
        "astrbot.core": core,
        "astrbot.core.utils": utils,
        "astrbot.core.utils.astrbot_path": path_mod,
        "astrbot.core.message": message_pkg,
        "astrbot.core.message.message_event_result": result_mod,
    }
    sys.modules.update(modules)
    return modules


async def collect(gen):
    return [item async for item in gen]


def texts(result):
    out = []
    for item in result or []:
        chain = getattr(item, "chain", None) or []
        for comp in chain:
            value = getattr(comp, "text", None)
            if value:
                out.append(value)
    return out


async def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        mods = build_stubs(tmp_root)
        sys.path.insert(0, str(PLUGIN_DIR.parent))

        module = importlib.import_module(f"{PLUGIN_NAME}.main")
        check("插件模块导入成功", module is not None)

        check("register 参数正确", len(REGISTERED) == 1, str(REGISTERED))
        name, author, _desc, version = REGISTERED[0]
        check("插件名", name == "astrbot_plugin_videovision", name)
        check("作者", author == "大肥鱼", author)
        check("版本", version == "1.0.0", version)

        for cmd in ("看视频", "vv", "videovision", "视频识别", "视频帮助", "vvhelp", "视频配置", "vvconfig"):
            check(f"命令 {cmd} 已注册", cmd in COMMANDS, str(sorted(COMMANDS)))

        for _cmd, func in HANDLERS:
            check(f"handler {func.__name__} 是异步", inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func))

        ctx = mods["astrbot.api.star"].Context()
        plugin = module.VideoVisionPlugin(ctx, {})
        check("实例化成功", plugin is not None)
        check("数据目录建立", Path(plugin.data_dir).is_dir())

        # ---------- 配置夹紧 ----------
        strict = module.VideoVisionPlugin(
            ctx,
            {"frame_count": 99, "max_duration_sec": -5, "video_max_mb": 0, "frames_per_second": -3},
        )
        check("frame_count 夹到上限", strict._frame_count() == 24, str(strict._frame_count()))
        check("max_duration 保底", strict._max_duration() == 5.0, str(strict._max_duration()))
        check("video_max_mb 保底", strict._video_mb() == 1.0, str(strict._video_mb()))
        check("fps 负数归零", strict._fps() == 0.0, str(strict._fps()))
        check("fps 默认每秒一帧", plugin._fps() == 1.0, str(plugin._fps()))
        check("fps 夹到上限", module.VideoVisionPlugin(ctx, {"frames_per_second": 99})._fps() == 5.0)

        # ---------- 权限 ----------
        ev_admin = mods["astrbot.api.event"].AstrMessageEvent(admin=True)
        check("管理员放行", plugin._is_allowed(ev_admin) is True)

        ev_user = mods["astrbot.api.event"].AstrMessageEvent(admin=False, sender="2222")
        check("非管理员默认拒绝", plugin._is_allowed(ev_user) is False)

        open_plugin = module.VideoVisionPlugin(
            ctx, {"admin_only": False, "allowed_users": ["2222"], "allowed_groups": ["777"]}
        )
        check("白名单用户放行", open_plugin._is_allowed(ev_user) is True)
        ev_group = mods["astrbot.api.event"].AstrMessageEvent(admin=False, sender="3333", group="777")
        check("白名单群放行", open_plugin._is_allowed(ev_group) is True)
        ev_other = mods["astrbot.api.event"].AstrMessageEvent(admin=False, sender="4444")
        check("名单外拒绝", open_plugin._is_allowed(ev_other) is False)

        open_all = module.VideoVisionPlugin(ctx, {"admin_only": False})
        check("关掉 admin_only 全放开", open_all._is_allowed(ev_other) is True)

        # ---------- 自动识别（无指令） ----------
        comps = mods["astrbot.api.message_components"]
        check("自动识别 handler 已注册", len(AUTO_FILTERS) == 1, str(AUTO_FILTERS))
        if AUTO_FILTERS:
            filter_cls, auto_func = AUTO_FILTERS[0]
            fobj = filter_cls(True)
            video_ev = mods["astrbot.api.event"].AstrMessageEvent(
                components=[comps.Video(file="", url="http://example.com/a.mp4")]
            )
            plain_ev = mods["astrbot.api.event"].AstrMessageEvent(components=[comps.Plain("你好")])
            check("带视频的消息通过过滤", fobj.filter(video_ev, {}) is True)
            check("普通消息不通过过滤", fobj.filter(plain_ev, {}) is False)

            orig_ff = module.media.ffmpeg_available
            module.media.ffmpeg_available = lambda: True
            try:
                started = []

                async def fake_analyze(event, umo, ref, prompt):
                    started.append((umo, ref))

                auto_plugin = module.VideoVisionPlugin(ctx, {})
                auto_plugin._analyze = fake_analyze
                auto_ev = mods["astrbot.api.event"].AstrMessageEvent(
                    umo="aiocqhttp:private:1000",
                    components=[comps.Video(file="", url="http://example.com/a.mp4")],
                    admin=True,
                )
                await auto_plugin.auto_watch(auto_ev)
                await asyncio.sleep(0.1)
                check("自动识别启动了分析", len(started) == 1, str(started))
                check("自动识别压掉默认 LLM", auto_ev.llm_allowed is False)
                check("自动识别回了提示", len(auto_ev.sent_chains) >= 1, str(auto_ev.sent_chains))
                auto_plugin._running.clear()

                off_plugin = module.VideoVisionPlugin(ctx, {"auto_watch": False})
                off_ev = mods["astrbot.api.event"].AstrMessageEvent(
                    components=[comps.Video(file="", url="http://example.com/a.mp4")]
                )
                await off_plugin.auto_watch(off_ev)
                check("关掉自动识别就不动", off_ev.llm_allowed is None and not off_ev.sent_chains)

                no_perm = module.VideoVisionPlugin(ctx, {"admin_only": True})
                no_perm._analyze = fake_analyze
                before = len(started)
                np_ev = mods["astrbot.api.event"].AstrMessageEvent(
                    components=[comps.Video(file="", url="http://example.com/a.mp4")],
                    admin=False,
                    sender="9999",
                )
                await no_perm.auto_watch(np_ev)
                check("非管理员不自动处理", len(started) == before)
                check("非管理员也压掉 LLM", np_ev.llm_allowed is False)
                check("非管理员不插话", not np_ev.sent_chains)
            finally:
                module.media.ffmpeg_available = orig_ff

        # ---------- 限流 ----------
        limiter = module.VideoVisionPlugin(ctx, {"rate_limit_per_min": 2})
        results = [limiter._rate_ok("u1") for _ in range(3)]
        check("前两次放行", results[:2] == [True, True], str(results))
        check("第三次被拦", results[2] is False, str(results))
        check("别的会话不受影响", limiter._rate_ok("u2") is True)

        unlimited = module.VideoVisionPlugin(ctx, {"rate_limit_per_min": 0})
        check("0 表示不限", all(unlimited._rate_ok("u3") for _ in range(20)))

        # ---------- 视频地址提取 ----------
        Video = mods["astrbot.api.message_components"].Video
        Reply = mods["astrbot.api.message_components"].Reply

        local = tmp_root / "v.mp4"
        local.write_bytes(b"\x00" * 4096)
        ev = mods["astrbot.api.event"].AstrMessageEvent(components=[Video(file=str(local))])
        ref = await plugin._find_video_ref(ev)
        check("直接带视频取出路径", ref == str(local), ref)

        ev_url = mods["astrbot.api.event"].AstrMessageEvent(
            components=[Video(file="", url="https://example.com/a.mp4")]
        )
        ref_url = await plugin._find_video_ref(ev_url)
        check("从 url 取地址", ref_url == "https://example.com/a.mp4", ref_url)

        ev_none = mods["astrbot.api.event"].AstrMessageEvent(components=[])
        check("没视频返回空", await plugin._find_video_ref(ev_none) == "")

        # ---------- 引用消息 ----------
        class FakeBot:
            def __init__(self, payload):
                self.payload = payload
                self.calls = []

            async def call_action(self, action, **params):
                self.calls.append((action, params))
                return self.payload

        bot = FakeBot(
            {
                "data": {
                    "message": [
                        {"type": "text", "data": {"text": "看这个"}},
                        {"type": "video", "data": {"file": "abc.mp4", "url": "https://cdn/x.mp4"}},
                    ]
                }
            }
        )
        ev_reply = mods["astrbot.api.event"].AstrMessageEvent(components=[Reply(id="12345")], bot=bot)
        ref_reply = await plugin._find_video_ref(ev_reply)
        check("从引用消息取视频", ref_reply == "abc.mp4", ref_reply)
        check("调用了 get_msg", bot.calls and bot.calls[0][0] == "get_msg", str(bot.calls))

        bot_empty = FakeBot({"data": {"message": [{"type": "text", "data": {"text": "hi"}}]}})
        ev_reply2 = mods["astrbot.api.event"].AstrMessageEvent(components=[Reply(id="9")], bot=bot_empty)
        check("引用里没视频", await plugin._find_video_ref(ev_reply2) == "")

        # ---------- 文案 ----------
        text = plugin._compose(
            {"duration": 42.0, "width": 1280, "height": 720},
            42.0,
            42.0,
            "一个人在做饭",
            "今天教大家做蛋炒饭",
        )
        check("文案含时长", "42 秒" in text, text)
        check("文案含分辨率", "1280×720" in text, text)
        check("文案含画面", "一个人在做饭" in text, text)
        check("文案含台词", "今天教大家做蛋炒饭" in text, text)

        cut = plugin._compose(
            {"duration": 600.0, "width": 640, "height": 360}, 180.0, 600.0, "风景", ""
        )
        check("截断提示", "只看了前" in cut, cut)
        check("没有台词就不加那行", "声音里说" not in cut, cut)

        long_speech = "啊" * 500
        long_text = plugin._compose({"duration": 10.0}, 10.0, 10.0, "画面", long_speech)
        check("台词过长被截断", "…" in long_text and len(long_text) < 600, str(len(long_text)))

        # ---------- 无视频时的提示 ----------
        out = await collect(plugin.cmd_watch(ev_none))
        said = " ".join(texts(out))
        check("没视频时给提示", "没找到视频" in said, said)

        # ---------- 关掉开关 ----------
        off = module.VideoVisionPlugin(ctx, {"enabled": False})
        out_off = await collect(off.cmd_watch(ev_none))
        check("关掉后拒绝", any("关着" in t for t in texts(out_off)), str(texts(out_off)))

        # ---------- 权限不足 ----------
        denied = module.VideoVisionPlugin(ctx, {"admin_only": True})
        ev_denied = mods["astrbot.api.event"].AstrMessageEvent(admin=False, components=[Video(file=str(local))])
        out_denied = await collect(denied.cmd_watch(ev_denied))
        check("非管理员被拦", any("主人" in t for t in texts(out_denied)), str(texts(out_denied)))

        # ---------- 帮助与状态 ----------
        out_help = await collect(plugin.cmd_help(ev_admin))
        help_text = " ".join(texts(out_help))
        check("帮助含用法", "/看视频" in help_text and "回复" in help_text, help_text[:80])

        out_status = await collect(plugin.cmd_status(ev_admin))
        status_text = " ".join(texts(out_status))
        check("状态含模型行", "视觉模型" in status_text, status_text[:80])

        out_status_denied = await collect(plugin.cmd_status(ev_denied))
        check("状态也管权限", any("主人" in t for t in texts(out_status_denied)))

        # ---------- 分析主流程（打桩 media / vision） ----------
        calls: list[str] = []
        fake_frames_dir = tmp_root / "frames"
        fake_frames_dir.mkdir(exist_ok=True)
        frame = fake_frames_dir / "f0.jpg"
        frame.write_bytes(b"\xff\xd8\xff" + b"\x00" * 800)

        async def fake_resolve(ref, workdir, **kwargs):
            calls.append("resolve")
            return local

        async def fake_probe(path):
            calls.append("probe")
            return {"duration": 30.0, "width": 1280, "height": 720, "has_audio": True, "size": 4096}

        async def fake_frames(path, outdir, **kwargs):
            calls.append("frames")
            outdir.mkdir(parents=True, exist_ok=True)
            return [frame]

        async def fake_audio(path, outpath, **kwargs):
            calls.append("audio")
            outpath.write_bytes(b"RIFF" + b"\x00" * 2048)
            return outpath

        async def fake_describe(provider, frames, **kwargs):
            calls.append("describe")
            return "画面里有只鲸鱼在唱歌"

        async def fake_transcribe(provider, audio_path, **kwargs):
            calls.append("transcribe")
            return "咕噜咕噜"

        original = {
            "resolve": module.media.resolve_video,
            "probe": module.media.probe,
            "frames": module.media.extract_frames,
            "audio": module.media.extract_audio,
            "describe": module.vision.describe_frames,
            "transcribe": module.vision.transcribe,
        }
        module.media.resolve_video = fake_resolve
        module.media.probe = fake_probe
        module.media.extract_frames = fake_frames
        module.media.extract_audio = fake_audio
        module.vision.describe_frames = fake_describe
        module.vision.transcribe = fake_transcribe

        try:
            ev_ok = mods["astrbot.api.event"].AstrMessageEvent(
                umo="aiocqhttp:private:8888", components=[Video(file=str(local))]
            )
            out_ok = await collect(plugin.cmd_watch(ev_ok))
            check("接单先回一句", any("去看两眼" in t for t in texts(out_ok)), str(texts(out_ok)))

            await asyncio.sleep(0.4)
            check("给了提示后开始分析", "resolve" in calls, str(calls))
            check("调用链顺序", calls[:5] == ["resolve", "probe", "frames", "describe", "audio"], str(calls))
            check("转写也调了", "transcribe" in calls, str(calls))

            sent_text = ""
            for chain in ev_ok.sent_chains:
                for comp in getattr(chain, "chain", []):
                    sent_text += getattr(comp, "text", "") or ""
            check("结果发出来了", "鲸鱼在唱歌" in sent_text, sent_text)
            check("结果含台词", "咕噜咕噜" in sent_text, sent_text)
            check("跑完释放占位", "aiocqhttp:private:8888" not in plugin._running)
        finally:
            module.media.resolve_video = original["resolve"]
            module.media.probe = original["probe"]
            module.media.extract_frames = original["frames"]
            module.media.extract_audio = original["audio"]
            module.vision.describe_frames = original["describe"]
            module.vision.transcribe = original["transcribe"]

        # ---------- 错误路径 ----------
        async def boom_resolve(ref, workdir, **kwargs):
            raise module.media.VideoError("链接过期了")

        module.media.resolve_video = boom_resolve
        try:
            ev_err = mods["astrbot.api.event"].AstrMessageEvent(
                umo="aiocqhttp:private:9999", components=[Video(file=str(local))]
            )
            await collect(plugin.cmd_watch(ev_err))
            await asyncio.sleep(0.3)
            err_text = ""
            for chain in ev_err.sent_chains:
                for comp in getattr(chain, "chain", []):
                    err_text += getattr(comp, "text", "") or ""
            check("错误原样告诉用户", "链接过期了" in err_text, err_text)
        finally:
            module.media.resolve_video = original["resolve"]

        # ---------- 重复请求 ----------
        plugin._running.add("aiocqhttp:private:7777")
        ev_busy = mods["astrbot.api.event"].AstrMessageEvent(
            umo="aiocqhttp:private:7777", components=[Video(file=str(local))]
        )
        out_busy = await collect(plugin.cmd_watch(ev_busy))
        check("并发拦下", any("还没看完" in t for t in texts(out_busy)), str(texts(out_busy)))
        plugin._running.discard("aiocqhttp:private:7777")

        await plugin.terminate()
        check("卸载不炸", True)

    print()
    print(f"结果：{PASSED} 通过，{FAILED} 失败")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
