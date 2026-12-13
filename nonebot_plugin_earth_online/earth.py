"""两种框架打包时各自带一份。只接受适配器核实过的单人会话。"""
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass

HELP = """地球Online · 好友私聊
地球 状态
地球 送 买牛奶 明天 18:00 10 生活
地球 日程 明天  /  地球 预约
地球 挪 阅读 20:00  /  地球 挪动结果
地球 没空 今天 14:00 16:00 开会
地球 没空结果  /  地球 重排 编号
地球 长期  /  地球 固定 倒垃圾 06:00
地球 长期结果  /  地球 契约  /  地球 每日令
地球 布置 读书 15 普通 学习
地球 删令 读书  /  地球 入池 散步 15 体能
修改前先核对预览。发「地球 取消」可放弃。"""
PERMS = {"send": "送任务", "contract": "看契约进度", "assign": "代我布置任务", "schedule": "代我调整日程"}
SCHEDULE = "日程 预约 长期 挪 挪动结果 固定 长期结果 没空 没空结果 重排".split()
RIGHT = {**dict.fromkeys(SCHEDULE, "schedule"), **dict.fromkeys("每日令 布置 删令 入池".split(), "assign"),
         "契约": "contract", "送": "send"}
READS = "日程 预约 长期 挪动结果 长期结果 没空结果 契约 每日令".split()
RESULT = {"waitingConfirm": "等 App 允许，未生效", "waitingPhone": "等手机打开 App，未生效",
          "done": "已执行", "rejected": "未执行", "removed": "已删除"}
STATUS = {"done": "已完成", "todo": "待做", "doing": "进行中", "open": "未交", "reviewing": "待验收",
          "missed": "错过", "redo": "重做", "waiting": "等待中", "postponed": "延期",
          "pending": "待处理", "approved": "已同意", "rejected": "已拒绝", "progress": "进行中", "skipped": "已跳过"}
ERRORS = {
    "bad_key": "授权已失效，本机记录已清除。请重新连接。",
    "code_invalid": "连接码无效、已使用或已过期，请在 App 重新生成。",
    "bot_paused": "机器人已停用，请在 App 中恢复。",
    "bot_pending": "等你在 App 点允许，尚未生效。",
    "no_permission": "权限或契约身份不符，请检查 App 开关。",
    "no_schedule": "还没收到日程，请打开 App 同步。",
    "not_movable": "这件任务不能挪。", "app_too_old": "请更新手机上的 App 后同步。",
    "same_time": "已经是这个时间了。", "rate_limited": "操作太频繁，稍后再试。",
    "limit_reached": "已达到次数上限，稍后再试。", "limit_bots": "连接数已满，请在 App 中断开不用的机器人。",
    "bad_task": "请检查字数，去掉网址、邮箱、长串数字和给 AI 的指令。",
    "bad_request": "请检查日期、时间和内容。", "already_asked": "这段已申请过重排。",
    "inbox_full": "信箱已满，请打开 App 领取任务。", "over_minutes": "超过契约每天可用时长，请在 App 里调整。",
    "time_past": "这段时间已经过去了。",
    "not_found": "找不到这条记录，请刷新。", "no_contract": "没有生效中的契约。"
}
UNSURE = "没有收到有效回执，请先去 App 核实，别重复提交。"
PAIR = re.compile(r"地球Online 连接码 ([0-9]{6})")
SECRET = re.compile(r"连接\s*码|eob_", re.I)
KEY = re.compile(r"eob_[A-Za-z0-9_-]{43}")
CLOCK = re.compile(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]")
DAYS = {"今天": 0, "明天": 1, "后天": 2}
DOMAINS = "学习 体能 生活 心境 游戏".split()
HINT = "发「地球 帮助」查看用法。"
DENIED = "只接受指定账号的 QQ 好友私聊，请检查插件的本人设置。"


class Problem(Exception):
    pass


class Revoked(Problem):
    pass


def request(method, path, body=None, key=None):
    """固定 HTTPS 主机。单次请求，不跟跳转、不重试、不转发错误正文。"""
    tls = ssl.create_default_context()
    if os.path.isfile("/etc/ssl/cert.pem"):
        tls.load_verify_locations("/etc/ssl/cert.pem")
    conn = http.client.HTTPSConnection("mnb.games", timeout=12, context=tls)
    try:
        conn.set_debuglevel(0)
        headers = {"Content-Type": "application/json", "User-Agent": "EarthQQ/1.0"}
        if key:
            headers["Authorization"] = "Bot " + key
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        conn.request(method, "/earth-api/v1/bot/" + path, data, headers)
        response = conn.getresponse()
        if 300 <= response.status < 400:
            raise Problem("服务器要求跳转，已停止。")
        result = json.loads(response.read(1024 * 1024))
        if not isinstance(result, dict):
            raise Problem(UNSURE)
        if response.status != 200:
            code = result.get("code")
            if response.status == 401 and code == "bad_key" and key:
                raise Revoked()
            raise Problem(ERRORS.get(code, UNSURE))
        return result
    finally:
        conn.close()


def personal_id(configured, admins, platform):
    """已有唯一管理员时免填。多管理员必须明确指定一人。"""
    if configured:
        return str(configured).strip()
    candidates = set()
    for item in admins:
        prefix, sep, value = str(item).partition(":")
        if not sep or prefix.lower() == platform:
            candidates.add(value if sep else prefix)
    return candidates.pop() if len(candidates) == 1 else ""


def clean(text):
    text = re.sub(r"eob_[A-Za-z0-9_-]+|连接\s*码\s*\d+", "（已隐藏）", text, flags=re.I)
    return "".join(c for c in text if c == "\n" or unicodedata.category(c)[0] != "C").replace("[", "［").replace("]", "］")


def direct(message):
    text = message.strip()
    if SECRET.search(text):
        return text if PAIR.fullmatch(text) else "连接码格式不对"
    m = re.fullmatch(r"/?地球(?:Online)?(?:\s+(.+))?", text, re.I | re.S)
    return (m[1] or "帮助").strip() if m else None


def require(condition, hint=HINT):
    if not condition:
        raise Problem(hint)


def clock(value):
    require(CLOCK.fullmatch(value), "请用 24 小时制，例如 18:30。")
    return value.zfill(5)


def date_for(word, today, limit):
    if word in DAYS:
        day = today + dt.timedelta(days=DAYS[word])
    else:
        try:
            day = dt.date.fromisoformat(word)
        except ValueError:
            raise Problem("日期请填今天、明天、后天或年-月-日。") from None
    require(0 <= (day - today).days <= limit, f"可选今天至 {limit} 天后。")
    return day.isoformat()


def choose(items, title):
    found = [i for i in items if i["title"] == title]
    require(found, "没找到这个名字，请先查清单并用全名。")
    require(len(found) == 1, "有同名项目，请在 App 中区分后再改。")
    return found[0]


def moment(snapshot):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=snapshot["utcOffset"])).date()


def agenda(snapshot, word):
    day = date_for(word, moment(snapshot), 7)
    rows = [snapshot] + snapshot.get("days", [])
    data = next((i for i in rows if i["day"] == day), None)
    require(data, f"{day} 没有同步记录，请打开新版 App。")
    age = max(0, int((time.time() - snapshot["updatedAt"]) // 60))
    label = "预计" if data is not snapshot else "日程"
    lines = [f"{day} {label} · {age} 分钟前同步"]
    entries = []
    for i in data["items"]:
        flag = STATUS.get(i.get("status"), "")
        if i.get("movable"):
            flag += " 可挪"
        entries.append(f"{i.get('start') or '待定'} {i['title']} {i['minutes']}分 {flag}".strip())
    entries.extend(f"{i['start']}–{i['end']} {i['title']}" for i in data["busy"])
    return lines + (sorted(entries) or ["没有安排"])


def busy_lines(rows):
    lines = []
    for r in rows:
        state = "已记下，到当天再调整" if r.get("saved") and r["status"] == "done" else RESULT[r["status"]]
        lines.append(f"#{r['id']} {r['day']} {r['start']}–{r['end']} {r['reason']} · {state} {r.get('why','')}")
        for field, prefix in [("moved", "挪到"), ("kept", "没动"), ("overflow", "放不下，暂排")]:
            for i in r.get(field, []):
                lines.append(f"{i['title']} {prefix} {i.get('to') or i.get('why','')}")
        if r.get("replan"):
            lines.append("重排 · " + RESULT[r["replan"]] + " " + r.get("replanWhy", ""))
            lines.extend(f"{i['title']} 改到 {i['to']}" for i in r.get("replanMoved", []))
        elif r.get("canReplan"):
            lines.append(f"要用手机 AI 次数重排放不下的任务吗？发「地球 重排 {r['id']}」。")
    return lines or ["没有没空记录。"]


def contract_lines(data):
    lines = [f"{data['partner']} · 好感度 {data['affection']} · {data['affectionTitle']}",
             f"待验收 {data['waiting']['reviews']} · 待批延期 {data['waiting']['postpones']}"]
    for day in data["days"]:
        lines.append(day["day"])
        for i in day["items"]:
            used = f" {i['minutes']}分" if i.get("minutes") else ""
            lines.append(f"{i['title']} · {STATUS.get(i['status'], '待核实')}{used}")
    for i in data["pool"]:
        lines.append(f"任务池 {i['title']} {i['progress']}/{i['total']} {STATUS.get(i['status'],'')}")
    for i in data["postpones"]:
        lines.append(f"延期 {i['day']} {i['title']} {i['reason']} {STATUS.get(i['status'],'')}")
    return lines


@dataclass(frozen=True)
class Preview:
    action: str
    summary: str
    path: str
    body: dict | None
    method: str = "POST"


class Earth:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.file = self.folder / "binding.json"
        self.lock = threading.Lock()
        self.pending = None

    def load(self, identity):
        if self.folder.is_symlink() or self.file.is_symlink():
            raise Problem("绑定目录不安全，已停止。")
        try:
            raw = self.file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
            require(data["identity"] == identity, DENIED)
            if KEY.fullmatch(data["key"]):
                return data["key"]
        except (ValueError, TypeError, KeyError):
            pass
        raise Problem("绑定文件损坏。请先在 App 断开，按说明清理本地记录。")

    def save(self, identity, key):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.folder.chmod(0o700)
        try:
            with (self.folder / ".gitignore").open("x", encoding="ascii") as ignore:
                ignore.write("*\n")
        except FileExistsError:
            pass
        with tempfile.NamedTemporaryFile(dir=self.folder, mode="w", delete=False) as f:
            tmp = Path(f.name)
            try:
                json.dump(dict(identity=identity, key=key), f)
                f.flush()
                os.fsync(f.fileno())
                f.close()
                # 原子地创建新记录，已有连接绝不覆盖。
                os.link(tmp, self.file)
            finally:
                tmp.unlink(missing_ok=True)

    def handle(self, identity, text, *, model=False, translate=None):
        if not identity:
            return DENIED
        with self.lock:
            try:
                return clean(self.run(identity, text, model, translate))
            except Revoked:
                self.pending = None
                try:
                    self.file.unlink(missing_ok=True)
                except OSError:
                    return "连接已失效，请检查绑定目录权限。"
                return ERRORS["bad_key"]
            except Problem as e:
                return str(e)
            except Exception:
                # 不向框架、日志、模型返回原始异常或网络内容。
                return UNSURE

    def run(self, identity, text, model, translate):
        require(isinstance(text, str) and 0 < len(text) <= 300 and text.isprintable(), "请一次只发一行纯文字。")
        if text == "帮助":
            return HELP
        key = self.load(identity)
        if SECRET.search(text):
            match = PAIR.fullmatch(text)
            require(not model and not translate and match, "仅接受从 App 复制的完整连接句，请单独发送。")
            if key:
                request("GET", "me", key=key)
                return "已有连接，请查「地球 状态」。换绑前先在 App 断开，再查状态。"
            name = "小球" + secrets.token_hex(3).upper()
            reply = request("POST", "connect", {"code": match[1], "name": name})
            require(reply.get("status") == "pending" and KEY.fullmatch(reply.get("key", "")), UNSURE)
            try:
                self.save(identity, reply["key"])
            except OSError:
                return "保存失败，请在 App 拒绝这次连接，检查数据目录权限。"
            return f"等你在 App 允许。只接受名字完全相同的「{name}」，不一致请拒绝。再发「地球 状态」。"
        require(key, "尚未连接。请从 App 设置 → 连接的机器人 → 连接，复制整句单独私聊发来。")
        if translate:
            text = translate(text)
            model = True
            require(isinstance(text, str) and not SECRET.search(text) and text.isprintable() and len(text) <= 160)
        args = text.split()
        require(args)
        op, args = args[0], args[1:]
        if op == "取消" and not model and not args:
            self.pending = None
            return "已清除本地预览，已提交的申请不受影响。"
        require(op in RIGHT or (op == "状态" and not args) or (not model and op == "确认"))
        me = request("GET", "me", key=key)
        if me["status"] == "paused":
            self.pending = None
            return ERRORS["bot_paused"]
        if me["status"] != "active":
            return f"「{me['name']}」等你在 App 点允许，尚未生效。请核对申请名字。"
        if op == "状态":
            enabled = "、".join(label for code, label in PERMS.items() if me[code]) or "无"
            role = {"master": "主人", "slave": "奴隶"}.get(me["role"], "无")
            check = "开" if me["confirm"] else "关"
            return (f"已连接 · {me['name']}\n已开 · {enabled}\n每次确认 · {check}　契约身份 · {role}\n"
                    f"剩余 · 送任务 {me['remainingToday']}　挪动 {me['movesLeftToday']}　长期 {me.get('routineChangesLeftToday','—')}")
        if op == "确认":
            require(self.pending and len(args) == 1, "没有可确认的预览。")
            who, until, nonce, proposal = self.pending
            require(identity == who and args[0] == nonce and time.monotonic() < until, "确认号不对或已过期，请重新发起。")
            self.pending = None
            self.permission(me, proposal.action)
            result = request(proposal.method, proposal.path, proposal.body, key)
            require(result.get("ok") is True, UNSURE)
            follow = {"挪": "挪动结果", "固定": "长期结果", "没空": "没空结果", "重排": "没空结果"}.get(proposal.action)
            tip = f"稍后发「地球 {follow}」查看。" if follow else ""
            if result.get("waitingConfirm"):
                return "已提交，等你在 App「连接的机器人」点允许，尚未生效。" + tip
            if result.get("waitingRaise"):
                return "等对方同意增加每天时长，尚未生效。"
            if proposal.action == "送":
                return "之前已送过，未重复。" if result.get("duplicate") else "已送到信箱，打开 App 领取。"
            if proposal.action in SCHEDULE:
                return "已提交，等手机打开 App 执行，尚未生效。" + tip
            return "已执行，请在 App 核对契约。"
        self.permission(me, op)

        def get(path):
            return request("GET", path, key=key)

        if op in READS:
            page = 1
            if args and re.fullmatch(r"第[1-9][0-9]*页", args[-1]):
                page = int(args.pop()[1:-1])
            require(not args or (op == "日程" and len(args) == 1))
            lines = self.read(get, op, args)
            parts = []
            for line in lines:
                if not parts or len(parts[-1]) + len(line) > 650:
                    parts.append(line)
                else:
                    parts[-1] += "\n" + line
            require(page <= len(parts), "没有这一页。")
            more = f"\n下一页请发「地球 {' '.join([op]+args)} 第{page+1}页」" if page < len(parts) else ""
            return parts[page-1] + more
        proposal = self.prepare(get, me, op, args)
        nonce = secrets.token_hex(3)
        self.pending = (identity, time.monotonic() + 120, nonce, proposal)
        return f"待确认，尚未提交\n{proposal.summary}\n2 分钟内发「地球 确认 {nonce}」或「地球 取消」。"

    @staticmethod
    def permission(me, op):
        code = RIGHT[op]
        require(me[code] is True, f"请在 App 为我打开「{PERMS[code]}」。")
        if code == "assign":
            require(me["role"] == "master", "只有契约主人可代布置。")

    @staticmethod
    def read(get, op, args):
        if op == "契约":
            return contract_lines(get("contract"))
        if op == "每日令":
            d = get("contract/orders")
            return [f"每日已用 {d['usedMinutes']}/{d['dailyMinutes']} 分钟"] + [
                f"{i['title']} · {i['minutes']}分 {i['difficulty']} {i['domain']}" for i in d["orders"]]
        if op in ("挪动结果", "长期结果"):
            path, field = ("moves", "moves") if op == "挪动结果" else ("routines", "changes")
            return [f"{i['title']} {i.get('from') or '待定'} → {i.get('time') or i['to']} · {RESULT[i['status']]} "
                    + (i.get("reason") or i.get("today") or "") for i in get("schedule/" + path)[field]] or ["暂无结果。"]
        if op == "没空结果":
            lines = busy_lines(get("schedule/busy")["busy"])
            try:
                return lines + agenda(get("schedule"), "今天")
            except Revoked:
                raise
            except Problem:
                return lines + ["今日计划暂不可用，稍后发「地球 日程」。"]
        s = get("schedule")
        if op == "日程":
            return agenda(s, args[0] if args else "今天")
        if op == "预约":
            require("appointments" in s, "请先打开新版 App 同步预约。")
            return sorted(f"{i['day']} {i['start'] or '待定'} {i['title']} {i['minutes']}分"
                          for i in s["appointments"]) or ["没有同步到预约。"]
        require("routines" in s, "请先打开新版 App 同步长期任务。")
        return [f"{i['time'] or '待定'} {i['title']} {i['repeat']}" + (" 已锁定" if i["locked"] else "")
                + (" 暂停" if i["paused"] else "") for i in s["routines"]] or ["没有长期任务。"]

    @staticmethod
    def prepare(get, me, op, args):
        require(args)
        if op in ("挪", "固定"):
            require(len(args) >= 2)
            name, target = " ".join(args[:-1]), clock(args[-1])
            s = get("schedule")
            if op == "挪":
                require(s["day"] == moment(s).isoformat(), "今天的日程还没同步，请打开 App。")
                item = choose(s["items"], name)
                require(item["movable"] is True, ERRORS["not_movable"])
                path = "moves"
                label = f"仅今天「{name}」{item['start']} → {target}，往后挪算推迟，后续任务可能顺延。"
            else:
                require("routines" in s, ERRORS["app_too_old"])
                item = choose(s["routines"], name)
                path = "routines"
                label = f"以后「{name}」固定并锁定在 {target}，AI 不再挪。今天未开始且没过时间也会挪。"
            return Preview(op, label, "schedule/" + path, dict(id=item["id"], time=target))
        if op == "没空":
            require(3 <= len(args) <= 4)
            s = get("schedule")
            day = date_for(args[0], moment(s), 7)
            start, end = clock(args[1]), clock(args[2])
            span = (int(end[:2]) - int(start[:2])) * 60 + int(end[-2:]) - int(start[-2:])
            reason = args[3] if len(args) == 4 else "有事"
            require(15 <= span <= 720 and len(reason) <= 8, "同一天内 15 分钟至 12 小时，原因最多 8 字。")
            return Preview(op, f"{day} {start}–{end}「{reason}」，只调整有冲突的任务。", "schedule/busy",
                           dict(day=day, start=start, end=end, reason=reason))
        if op == "重排":
            require(len(args) == 1 and args[0].lstrip("#").isdigit(), "先发「地球 没空结果」查看编号。")
            index = int(args[0].lstrip("#"))
            row = next((i for i in get("schedule/busy")["busy"] if i["id"] == index), None)
            require(row and row.get("canReplan") is True and row.get("overflow"), "这段目前不能重排，请查没空结果。")
            names = "、".join(i["title"] for i in row["overflow"])
            summary = f"#{index} {row['day']} {row['start']}–{row['end']} 用手机 AI 重排「{names}」，消耗次数，每段仅一次。"
            require(len(summary) < 650, "项目过多，请直接在 App 里核对。")
            return Preview(op, summary, f"schedule/busy/{index}/replan", {})
        name, *options = args
        if op == "删令":
            name = " ".join(args)
            row = choose(get("contract/orders")["orders"], name)
            order = str(uuid.UUID(row["id"])).upper()
            return Preview(op, f"删除契约每日令「{name}」{row['minutes']} 分钟。", "contract/orders/" + order, None, "DELETE")
        require(len(name) <= 30 and not re.search(r"@|://|www\.|[0-9]{9}|[「」]", name), "请用 1–30 字的简短名字，不含网址、邮箱或长串数字。")
        if op == "送":
            day = "今天"
            target = None
            minutes = 30
            domain = "生活"
            seen = set()
            for word in options:
                if word in DOMAINS:
                    kind, domain = "领域", word
                elif ":" in word:
                    kind, target = "时间", clock(word)
                elif word.isascii() and word.isdigit():
                    kind, minutes = "时长", int(word)
                else:
                    kind, day = "日期", word
                require(kind not in seen, "请每项只填一次，任务名中不要加空格。")
                seen.add(kind)
            require(5 <= minutes <= 120, "时长应在 5–120 分钟。")
            body = dict(title=name, minutes=minutes, domain=domain, ref=uuid.uuid4().hex)
            if day != "今天":
                today = dt.date.today()
                if me["schedule"] and day in DAYS:
                    today = moment(get("schedule"))
                body["day"] = day = date_for(day, today, 60)
            if target:
                body["time"] = target
            return Preview(op, f"给自己送「{name}」{day} {target or '自动安排'} · {minutes} 分钟 · {domain}", "tasks", body)
        require(options and options[0].isascii() and options[0].isdigit())
        minutes = int(options[0])
        require(5 <= minutes <= 120 and minutes % 5 == 0, "时长请填 5–120 分钟，按 5 分钟递增。")
        domain = options[-1] if options[-1] in DOMAINS else "生活"
        if options[-1] in DOMAINS:
            options.pop()
        if op == "布置":
            diff = options[1] if len(options) == 2 else "普通"
            require(len(options) <= 2 and diff in ("简单", "普通", "困难", "史诗"))
            return Preview(op, f"给契约对方布置每日令「{name}」每天 {minutes} 分钟 · {diff} · {domain}",
                           "contract/orders", dict(title=name, minutes=minutes, difficulty=diff, domain=domain,
                                                   rule={"type": "daily"}, needsReview=False, needsPhoto=False))
        require(op == "入池" and len(options) == 1)
        return Preview(op, f"给契约对方的任务池加「{name}」一次 {minutes} 分钟 · {domain}",
                       "contract/pool", dict(title=name, size="once", category="其他", domain=domain,
                                             unitMinutes=minutes, needsReview=False, needsPhoto=False))
