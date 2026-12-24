"""意图 + IR 抽取。

优先调用 LLM（OpenAI 兼容接口，12s 超时）做意图 / IR 抽取；
未配置、超时、报错、返回非法 JSON 等任何异常 → 无感降级到规则兜底。
LLM 只负责"理解"：时间解析、联系人解析、状态流转全部由确定性代码（finalize / actions）完成。
"""
import json
import logging
import os
import re
from datetime import date, datetime, timedelta

from .db import TZ, now_dt

log = logging.getLogger("memory_assistant.intent")

INTENTS = ("create_todo", "draft_email", "remember_preference", "delete_source", "unknown")

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "")
LLM_TIMEOUT = 12.0
PROMPT_VERSION = "intent_v1"
RULE_MODEL = "rule-fallback"
RULE_PROMPT_VERSION = "rule-v1"


# ====================== LLM 接入（可选） ======================
def llm_available() -> bool:
    return bool(LLM_BASE_URL and LLM_API_KEY and LLM_MODEL)


def llm_chat(messages, timeout=LLM_TIMEOUT) -> str:
    """调用 OpenAI 兼容的 chat/completions，返回助手文本。任何异常直接抛给调用方。"""
    import httpx  # 延迟导入：即使没装 httpx，规则路径也照常可用

    response = httpx.post(
        f"{LLM_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {LLM_API_KEY}"},
        json={"model": LLM_MODEL, "messages": messages, "temperature": 0},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]


SYSTEM_PROMPT = """你是「记忆小助手」的意图解析模块，只负责把用户的一句话解析成任务 IR。
只输出一个 JSON 对象，不要输出任何其他文字、注释或代码块标记。

intent 可选：
- create_todo：创建待办 / 日程。字段：title, time:{raw}, participants:[姓名...], location, auth_scope:"calendar:write"
- draft_email：起草邮件（不会真的发送）。字段：to（收件人姓名）, instruction（要说明的内容）, time:{raw}（若提到新时间）
- remember_preference：记住用户的偏好 / 习惯 / 事实。字段：content（把"我"改写成"用户"的陈述句）, topic（饮食偏好 / 出行偏好 / 工作偏好 / 沟通偏好 / 其他）
- delete_source：撤销某个来源下的记忆。字段：query（用于定位相关记忆的关键词，去掉时间词，如"复盘会"）
- unknown：无法归入以上四类

示例：
输入：明天下午三点和张伟开项目会，在上地联想大厦
输出：{"intent":"create_todo","title":"项目会","time":{"raw":"明天下午三点"},"participants":["张伟"],"location":"上地联想大厦","auth_scope":"calendar:write"}
输入：以后我不吃辣
输出：{"intent":"remember_preference","content":"用户不吃辣","topic":"饮食偏好"}
输入：给张伟发邮件，说明天会议改到 4 点
输出：{"intent":"draft_email","to":"张伟","instruction":"明天会议改到 4 点","time":{"raw":"4 点"}}
输入：删掉上周三复盘会的来源
输出：{"intent":"delete_source","query":"复盘会"}
输入：今天天气怎么样
输出：{"intent":"unknown"}

当前时间（Asia/Shanghai）：{now}"""

EMAIL_SYSTEM_PROMPT = """你是「记忆小助手」的邮件起草模块。根据给定的会议变更信息写一封简短、礼貌的中文邮件。
只输出一个 JSON 对象：{"subject": "主题", "body": "正文"}，不要输出其他文字。
正文必须包含：原会议时间、地点（若有）、改到的新时间（若有）。

会议信息：
{info}"""


def loads_lenient(text: str) -> dict:
    """尽量从模型输出里取出 JSON 对象（容忍 ```json 包裹、前后多余文字）。"""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("模型输出中没有 JSON 对象")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("模型输出不是 JSON 对象")
    return data


def extract(message: str, context: dict) -> tuple[dict, dict]:
    """返回 (ir, meta)，meta = {"model", "prompt_version"}。LLM 任何异常 → 规则兜底。"""
    if llm_available():
        try:
            raw = llm_chat([
                # prompt 里有示例 JSON 的花括号，不能用 .format（会被当成占位符），只替换 {now}
                {"role": "system", "content": SYSTEM_PROMPT.replace(
                    "{now}", now_dt().strftime("%Y-%m-%d %H:%M"))},
                {"role": "user", "content": message},
            ])
            ir = finalize(loads_lenient(raw), context)
            if ir["intent"] in INTENTS:
                return ir, {"model": LLM_MODEL, "prompt_version": PROMPT_VERSION}
            log.warning("LLM 返回未知 intent=%s，降级规则兜底", ir["intent"])
        except Exception as exc:  # 超时 / 网络 / 鉴权 / JSON 非法，全部降级
            log.warning("LLM 抽取失败，降级规则兜底：%s", exc)
    return rule_extract(message, context), {"model": RULE_MODEL, "prompt_version": RULE_PROMPT_VERSION}


def generate_email(contact_name: str, info: dict) -> tuple[str, str, str]:
    """生成邮件草稿，返回 (subject, body, model)。LLM 不可用或失败 → 规则模板。"""
    if llm_available():
        try:
            raw = llm_chat([
                {"role": "system", "content": EMAIL_SYSTEM_PROMPT.replace(
                    "{info}", json.dumps(info, ensure_ascii=False))},
                {"role": "user", "content": f"收件人：{contact_name}"},
            ])
            data = loads_lenient(raw)
            subject, body = str(data.get("subject", "")).strip(), str(data.get("body", "")).strip()
            if subject and body:
                return subject, body, LLM_MODEL
        except Exception as exc:
            log.warning("LLM 生成邮件失败，降级模板：%s", exc)
    subject, body = render_email_template(contact_name, info)
    return subject, body, RULE_MODEL


# ====================== 确定性后处理（LLM 与规则共用） ======================
def finalize(ir: dict, context: dict) -> dict:
    """补默认值、解析时间、规整字段。LLM 与规则两条路径都经过这里。"""
    raw_intent = ir.get("intent") if isinstance(ir, dict) else None
    intent = raw_intent if raw_intent in INTENTS else "unknown"
    out = {"intent": intent}

    if intent == "create_todo":
        time_raw = str(_get(ir, "time", "raw") or "").strip()
        participants = ir.get("participants") or []
        if isinstance(participants, str):
            participants = re.split(r"[、，,和及/]", participants)
        out["title"] = str(ir.get("title") or "").strip() or "日程"
        out["time"] = {"raw": time_raw, "resolved": resolve_time(time_raw)}
        out["participants"] = list(dict.fromkeys(str(p).strip() for p in participants if str(p).strip()))
        out["location"] = str(ir.get("location") or "").strip() or None
        out["auth_scope"] = ir.get("auth_scope") or "calendar:write"

    elif intent == "draft_email":
        time_raw = str(_get(ir, "time", "raw") or "").strip()
        last_task = context.get("last_task") or {}
        last_due = _parse_iso(last_task.get("due_at")) if last_task else None
        out["to"] = str(ir.get("to") or "").strip() or None
        out["instruction"] = str(ir.get("instruction") or "").strip()
        # 没写日期 / 上午下午时，沿用原会议的日期与时段（原会议明天 15:00 → "改到 4 点" = 明天 16:00）
        out["time"] = {"raw": time_raw, "resolved": resolve_time(
            time_raw, pm_hint=bool(last_due and last_due.hour >= 12),
            default_day=last_due.date() if last_due else None)}

    elif intent == "remember_preference":
        content = str(ir.get("content") or "").strip()
        if content and not content.startswith("用户"):
            content = normalize_preference(content)
        out["content"] = content
        out["topic"] = str(ir.get("topic") or "").strip() or infer_topic(content)

    elif intent == "delete_source":
        out["query"] = strip_time_prefix(str(ir.get("query") or "").strip())

    return out


def _get(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _parse_iso(value):
    return datetime.fromisoformat(value) if value else None


# ====================== 中文时间解析 ======================
CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
WEEKDAYS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}
PM_PERIODS = ("下午", "晚上", "傍晚", "午后", "夜里")

TIME_RE = re.compile(
    r"(?:"
    r"(?P<date>大后天|后天|明天|今天|(?:下|本|这)?(?:周|星期)[一二三四五六日天]|\d{1,2}月\d{1,2}[日号])?"
    r"\s*(?P<period>上午|早上|早晨|中午|下午|晚上|傍晚|午后|夜里|凌晨)?"
    r"\s*(?P<hour>\d{1,2}|[零一二两三四五六七八九十]+)\s*点"
    r"\s*(?P<half>半|(?P<minute>\d{1,2}|[零一二两三四五六七八九十]+)\s*分?)?"
    r"|(?P<clock>\d{1,2}:\d{2})"
    r")"
)


def cn_to_int(text: str | None) -> int | None:
    """中文数字 / 阿拉伯数字 → 整数：三→3，十五→15，二十三→23，12→12；空值返回 None。"""
    if not text:
        return None
    text = text.strip()
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = CN_DIGITS.get(left, 1) if left else 1
        ones = CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if text and all(ch in CN_DIGITS for ch in text):
        return int("".join(str(CN_DIGITS[ch]) for ch in text))
    return None


def parse_date(text: str | None, base: datetime) -> date:
    """"明天" / "周三" / "下周三" / "12月24日" → 具体日期；为空则取今天。"""
    today = base.date()
    if not text:
        return today
    offsets = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}
    if text in offsets:
        return today + timedelta(days=offsets[text])
    week = re.fullmatch(r"(下|本|这)?(?:周|星期)([一二三四五六日天])", text)
    if week:
        delta = (WEEKDAYS[week.group(2)] - 1 - today.weekday()) % 7
        if week.group(1) == "下":
            delta += 7
        return today + timedelta(days=delta)
    month_day = re.fullmatch(r"(\d{1,2})月(\d{1,2})[日号]", text)
    if month_day:
        result = date(today.year, int(month_day.group(1)), int(month_day.group(2)))
        if result < today:
            result = result.replace(year=today.year + 1)
        return result
    return today


def resolve_time(raw: str, *, pm_hint: bool = False, base: datetime | None = None,
                 default_day: date | None = None) -> str | None:
    """中文时间表达式 → ISO 8601（Asia/Shanghai）；无法解析返回 None。

    pm_hint=True：未写上午 / 下午时按下午理解（"会议改到 4 点" → 16:00）。
    default_day：未写日期时默认落在哪一天（沿用原会议日期）；不传则取今天。
    """
    match = TIME_RE.search(raw or "")
    if not match:
        return None
    base = base or now_dt()
    day = parse_date(match["date"], base) if match["date"] else (default_day or base.date())

    if match["clock"]:  # 15:00 这类写法
        hour, minute = int(match["clock"].split(":")[0]), int(match["clock"].split(":")[1])
    else:
        hour = cn_to_int(match["hour"])
        if hour is None:
            return None
        minute = 30 if match["half"] else (cn_to_int(match["minute"]) or 0)

    period = match["period"]
    is_pm = period in PM_PERIODS or (period == "中午" and hour < 7) or (not period and pm_hint)
    if is_pm and hour < 12:
        hour += 12
    if hour > 23:
        return None

    moment = base.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=minute, second=0, microsecond=0)
    return moment.isoformat(timespec="seconds")


# ====================== 规则兜底 ======================
# 判定顺序：邮件 → 撤销来源 → 强偏好语句 → 待办（时间 + 事件）→ 弱偏好语句 → unknown
EMAIL_RE = re.compile(r"(?:发|写|起草|回复|转发)(?:一封|个|封)?邮件|发给|邮件草稿|e-?mail", re.I)
DELETE_SOURCE_RE = re.compile(r"(?:删掉|删除|撤销|作废|清除|去掉|移除)[^，,。！!？?；;]{0,12}?(?:的)?(?:来源|记忆|记录)")
DELETE_QUERY_RE = re.compile(r"(?:删掉|删除|撤销|作废|清除|去掉|移除)(?:关于|一下|的)?\s*([^，,。！!？?；;]{1,20}?)(?:的)?(?:来源|记忆|记录)")
TIME_PREFIX_RE = re.compile(r"^(?:大前天|前天|昨天|今天|明天|后天|上周[一二三四五六日天]?|本周[一二三四五六日天]?|这周[一二三四五六日天]?|上个月|去年|\d{4}年|\d{1,2}月\d{1,2}[日号])\s*")
PREF_STRONG_RE = re.compile(r"以后|从今|从现在起|记住我|我喜欢|我不|我讨厌|我偏好|我习惯|我总是|我从")
PREF_LOOSE_RE = re.compile(r"记住|记得|喜欢|偏好|习惯|别再")
EVENT_RE = re.compile(r"开(?:个|一个|场)?[^\s，,。！!？?]{0,8}会|开会|会议|日程|待办|提醒我|安排|面谈|讨论|评审|面试|汇报|碰头|约见|见面|聚餐|吃饭|参加")
EMAIL_TIME_RE = re.compile(r"(?:改到|改为|改成|改在|调整到|调整为|调到|调为|挪到|推迟到|提前到|定在)\s*([^\s，,。！!？?；;][^，,。！!？?；;]*)")
EMAIL_INSTRUCTION_RE = re.compile(r"(?:说|告诉|通知|说明|内容(?:是|为|[:：])?)(.+)$", re.S)
NAME = r"[一-龥A-Za-z·]{1,12}?"
TOPIC_KEYWORDS = (
    ("饮食偏好", ("辣", "吃", "口味", "食物", "饮食", "菜", "饭", "咖啡", "茶", "甜", "酸", "喝", "火锅")),
    ("出行偏好", ("高铁", "飞机", "火车", "出行", "出差", "酒店", "交通", "打车", "地铁", "靠窗", "航班", "住宿")),
    ("沟通偏好", ("微信", "电话", "邮件", "消息", "联系", "沟通", "通知", "短信")),
    ("工作偏好", ("会议", "开会", "工作", "汇报", "文档", "加班", "日程", "提醒", "周报")),
)


def rule_extract(message: str, context: dict) -> dict:
    text = message.strip()
    names = context.get("contact_names") or []

    if EMAIL_RE.search(text):
        instruction = EMAIL_INSTRUCTION_RE.search(text)
        new_time = EMAIL_TIME_RE.search(text)
        return finalize({
            "intent": "draft_email",
            "to": extract_recipient(text, names),
            "instruction": instruction.group(1).strip() if instruction else "",
            "time": {"raw": new_time.group(1).strip() if new_time else ""},
        }, context)

    if DELETE_SOURCE_RE.search(text):
        query = DELETE_QUERY_RE.search(text)
        return finalize({"intent": "delete_source", "query": query.group(1).strip() if query else ""}, context)

    if PREF_STRONG_RE.search(text):
        return finalize({"intent": "remember_preference", "content": normalize_preference(text)}, context)

    time_match = TIME_RE.search(text)
    if time_match and EVENT_RE.search(text):
        return finalize({
            "intent": "create_todo",
            "title": extract_title(text, names),
            "time": {"raw": time_match.group(0).strip()},
            "participants": extract_participants(text, names),
            "location": extract_location(text),
        }, context)

    if PREF_LOOSE_RE.search(text):
        return finalize({"intent": "remember_preference", "content": normalize_preference(text)}, context)

    return {"intent": "unknown"}


def extract_title(text: str, contact_names) -> str:
    """"开项目会" → "项目会"；否则去掉时间 / 参与人 / 地点后取剩余部分。"""
    match = re.search(r"开(?:个|一个|一场|场)?\s*([^\s，,。！!？?；;]+)", text)
    if match:
        return match.group(1).strip()
    rest = TIME_RE.sub("", text)
    for name in contact_names:
        rest = re.sub(rf"(?:和|跟|与|约|叫上|邀请)?\s*{re.escape(name)}", "", rest)
    rest = re.sub(r"(?<![现存所正自在])(?:在|位于)[^\s，,。！!？?；;]{1,20}", "", rest)
    rest = re.sub(r"^(?:帮我|请|记得|提醒我|安排|添加|新建|创建)", "", rest)
    rest = re.sub(r"[\s，,。！!？?；;]", "", rest)
    return rest.strip() or "日程"


def extract_participants(text: str, contact_names) -> list[str]:
    """"和张伟开…" → 张伟；再用通讯录姓名兜底。"""
    found: list[str] = []
    match = re.search(rf"(?:和|跟|与|约|叫上|邀请)\s*({NAME})(?=\s*(?:一起|开|讨论|吃|喝|见|面|聊|谈|会|，|,|。|！|!|？|\?|$))", text)
    if match:
        found = [p for p in re.split(r"[、，,和及与/]", match.group(1)) if p]
    for name in contact_names:
        if name in text and name not in found:
            found.append(name)
    return found


def extract_location(text: str) -> str | None:
    match = re.search(
        rf"(?<![现存所正自在])(?:在|位于|地点(?:在|是|为)?[:：]?)\s*([^\s，,。！!？?；;]{{1,30}}?)(?=\s*(?:开|举行|进行|见|，|,|。|！|!|？|\?|$))",
        text,
    )
    return match.group(1).strip() if match else None


def extract_recipient(text: str, contact_names) -> str | None:
    """"给张伟发邮件" / "发邮件给张伟" → 张伟；再用通讯录姓名兜底。"""
    match = re.search(rf"(?:给|向|跟)\s*({NAME})(?=\s*(?:发|写|寄|转|的|，|,|。|$))", text)
    if not match:
        match = re.search(rf"(?:邮件|发给|发送给|写给)\s*(?:给)?\s*({NAME})(?=[，,。！!？?]|$)", text)
    if match:
        return match.group(1).strip()
    for name in contact_names:
        if name in text:
            return name
    return None


def normalize_preference(text: str) -> str:
    """"以后我不吃辣" → "用户不吃辣"。"""
    result = re.sub(r"^(?:请|帮我|麻烦)?\s*(?:记住|记得|记一下|记录一下)\s*[：:]?\s*", "", text.strip())
    result = re.sub(r"^(?:从今以后|从现在起|以后|今后|往后)[，,]?\s*(?:请)?\s*", "", result)
    result = re.sub(r"^我(?:的)?", "", result)
    result = result.strip("，,。！!？?；; ")
    return ("用户" + result) if result else ""


def infer_topic(text: str) -> str:
    for topic, keywords in TOPIC_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return topic
    return "其他"


def strip_time_prefix(text: str) -> str:
    """"上周三复盘会" → "复盘会"：定位记忆用的关键词去掉开头的时间词。"""
    previous = None
    while previous != text:
        previous = text
        text = TIME_PREFIX_RE.sub("", text)
    return text.strip()


def render_email_template(contact_name: str, info: dict) -> tuple[str, str]:
    """无 LLM 时的邮件模板。info: title / location / original_time / new_time / instruction。"""
    title = info.get("title") or "会议"
    new_time = info.get("new_time")
    subject = f"{title}时间变更通知" if new_time else f"关于{title}的说明"
    lines = [f"{contact_name}您好：", ""]
    if info.get("original_time"):
        where = f"在{info['location']}" if info.get("location") else ""
        change = f"会议改到 {new_time}，地点不变。" if new_time else "时间另行通知。"
        lines.append(f"原定{info['original_time']}{where}举行的「{title}」，{change}")
    else:
        content = info.get("instruction") or f"关于{title}"
        change = f"，改到 {new_time}。" if new_time else "。"
        lines.append(content.rstrip("。") + change)
    lines += ["", "请知悉，谢谢！", "", "—— 记忆小助手（草稿由 AI 生成，已由用户确认）"]
    return subject, "\n".join(lines)
