"""地球Online 的 NoneBot2 原生消息插件。"""
import asyncio
import http.client
import json
from nonebot import require
require("nonebot_plugin_localstore")
import nonebot_plugin_localstore as store
import re

from nonebot import get_driver, on_message
from nonebot.adapters import Bot, Event
from nonebot.plugin import PluginMetadata
import nonebot.message as dispatch

from .earth import HELP, SECRET, Earth, Problem, direct, personal_id

__plugin_meta__ = PluginMetadata(
    name="地球Online", description="个人 QQ 私聊查日程、送任务、管理契约", usage="地球 帮助",
    type="application", homepage="https://github.com/c1483604474-cloud/nonebot-plugin-earth-online",
    supported_adapters={"~onebot.v11", "~qq"},
)

config = get_driver().config
earth = Earth(store.get_plugin_data_dir() / "personal")


# NoneBot 在 matcher 和 preprocessor 之前记录原文。仅给事件分发器的日志副本加脱敏，
# 不改全局日志级别、输出位置或其它插件的 logger。
def redact(record):
    if SECRET.search(record["message"]):
        record["message"] = "地球Online 私密消息（已隐藏）"


dispatch.logger = dispatch.logger.patch(redact)


def identity(bot, event):
    name = bot.adapter.get_name()
    if name == "OneBot V11":
        from nonebot.adapters.onebot.v11 import PrivateMessageEvent
        if (not isinstance(event, PrivateMessageEvent) or event.sub_type != "friend"
                or str(event.self_id) != bot.self_id or str(event.sender.user_id) != event.get_user_id()
                or getattr(event, "group_id", None) or event.reply or event.raw_message.strip() != event.get_plaintext().strip()):
            return None
        platform = "onebot"
    elif name == "QQ":
        from nonebot.adapters.qq.event import C2CMessageCreateEvent
        if (not isinstance(event, C2CMessageCreateEvent) or event.reply or event.attachments
                or event.content.strip() != event.get_plaintext().strip()):
            return None
        platform = "qq"
    else:
        return None
    uid = event.get_user_id()
    expected = personal_id(getattr(config, "earth_owner", ""), config.superusers, platform)
    if not uid or uid != expected or not bot.self_id or uid == bot.self_id:
        return None
    return [platform, bot.self_id, uid]


def interpret(text):
    """可选，只把本轮用户原话交给本机 Ollama，不带日程、历史或授权。"""
    model = getattr(config, "earth_local_model", "")
    if not model:
        raise Problem("没开启本机模型，请发「地球 帮助」用直接命令。")
    prompt = ("把用户明确请求改成以下示例的一条命令，去掉地球前缀，只返回一行。"
              "时间按24小时制，不能猜任务或编号，不明确就返回帮助。不可确认、取消或连接。\n" + HELP)
    data = {"model": model, "stream": False, "messages": [
        {"role": "system", "content": prompt}, {"role": "user", "content": text}]}
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=25)
    try:
        conn.set_debuglevel(0)
        conn.request("POST", "/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status == 200:
            return json.loads(response.read(65536))["message"]["content"].strip().removeprefix("地球 ").strip()
    except Exception:
        pass
    finally:
        conn.close()
    raise Problem("本机模型暂时不可用，请发「地球 帮助」用直接命令。")


def simplify(text):
    phrase = text.rstrip("？?。")
    match = re.fullmatch(r"(?:帮我)?(?:看看|查看|查一下)?(今天|明天|后天)(?:的)?(?:日程|有什么安排|有什么任务)", phrase)
    if match:
        return "日程 " + match[1]
    match = re.fullmatch(r"(?:帮我)?把(.+?)(以后都|今天)?(?:挪到|改到|定到)([0-9]{1,2}:[0-9]{2})", phrase)
    if match:
        return ("固定" if match[2] == "以后都" else "挪") + f" {match[1]} {match[3]}"
    match = re.fullmatch(r"(今天|明天|后天)([0-9]{1,2}:[0-9]{2})(?:到|-)([0-9]{1,2}:[0-9]{2})(没空|有事|开会)", phrase)
    if match:
        return "没空 " + " ".join(match.groups())
    return text


async def relevant(bot: Bot, event: Event):
    if bot.adapter.get_name() not in ("OneBot V11", "QQ"):
        return False
    return direct(event.get_plaintext()) is not None


matcher = on_message(rule=relevant, priority=-100, block=True)


@matcher.handle()
async def receive(bot: Bot, event: Event):
    if (direct(event.get_plaintext()) == "身份"
            and event.__class__.__name__ in ("PrivateMessageEvent", "C2CMessageCreateEvent")):
        await matcher.finish("你的私聊用户 ID · " + event.get_user_id())
    who = identity(bot, event)
    if not who:
        if event.__class__.__name__ in ("PrivateMessageEvent", "C2CMessageCreateEvent"):
            await matcher.finish("只接受指定账号的 QQ 好友纯文字私聊，请检查本人设置。")
        return
    cmd = direct(event.get_plaintext())
    if cmd is None:
        return
    use_model = cmd.startswith("问 ")
    if use_model:
        cmd = cmd[2:].strip()
    else:
        cmd = simplify(cmd)
    reply = await asyncio.to_thread(earth.handle, who, cmd, translate=interpret if use_model else None)
    await matcher.finish(reply)
