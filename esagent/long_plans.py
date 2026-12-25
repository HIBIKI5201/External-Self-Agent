"""Long-term plans and goals the user talks about (#157): 「来年の春までに基本情報を取りたい」.

Like #47's memory offer, code finds the sentence and the model never writes it: Es asks once with a
button, and nothing is saved until the user presses it. Kept plans can be listed (「長期の目標は？」) and
deleted (「目標の2番を消して」), and the reply prompt sees them as data. A plan that is only for today or
this week is a task, not a long-term plan, and a request to Es (タスク・予定に追加 …) is never offered.
"""
import calendar
import datetime as dt
import hashlib
import json
import re
import unicodedata

import db

GAP_MINUTES = 60  # at most one offer an hour, like the memory offer
MAX_PLANS = 30
MAX_DECLINED = 200
PROMPT_LIMIT = 5

_KANJI = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
          "十一": 11, "十二": 12}
_MONTH = r"(?:1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])月"
_WHEN = re.compile(r"再?来年|再?来月|今年中|年内|年末|年度末|\d{4}年|" + _MONTH + r"|[春夏秋冬](?:休み)?(?:まで|に|から|ごろ|頃|中)|"
                   r"(?:\d+|[一二三半])\s*(?:か|ヶ|カ|ケ)?月後|半年後|\d+年後|将来|いつか")
_SHORT = re.compile(r"今日|明日|明後日|あさって|今夜|今晩|今週|来週|再来週|週末|さっき")
_GOAL = re.compile(r"(?:たい|"
                   r"しよう(?:と思って(?:る|いる|います))?|する(?:予定|つもり)|(?:行く|受ける|取る|始める|引っ越す)(?:予定|つもり)|"
                   r"を?目指(?:す|して(?:る|いる|います))|が目標|を目標に(?:して(?:る|いる|います))?|"
                   r"ことにした|ことに決めた|予定(?:が(?:ある|あります))?)"
                   r"(?:な?んだ(?:よね|よ|ね)?|なの|です|だよね|だよ|だね|だ|よね|よ|ね|な|なあ|と思う|と思ってる)?[。！!…〜ー]*$")
_NOT = re.compile(r"[?？]|かな[。！!…]*$|って(?:何|なに|どう)|もし|たら[、,]|なら[、,]|って言|と言って|「|『|"
                  r"覚えて|忘れて|記憶|タスク|追加|登録|リマインド|カレンダー|締め?切|してほしい|して欲しい|してね|"
                  r"してくれ|Es(?:は|が|に)|エス(?:は|が|に)|キミ|きみ|あなた|君(?:は|が)")


def _norm(text):
    return re.sub(r"[\s　、。,.!！?？…]+", "", unicodedata.normalize("NFKC", text or "")).lower()


def _digest(text):
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def _sentence(text):
    """The one sentence to offer, or "" (several sentences: the last one that is a plan)."""
    parts = [p.strip() for p in re.split(r"(?<=[。！!])\s*|\n+", text or "") if p.strip()]
    for part in reversed(parts):
        if 4 <= len(part) <= 60 and _WHEN.search(part) and _GOAL.search(part) \
                and not _SHORT.search(part) and not _NOT.search(part):
            return part
    return ""


def _month_end(year, month):
    return dt.date(year, month, calendar.monthrange(year, month)[1])


def due(text, today=None):
    """The last day the sentence names, as ISO, or "" when it names no month or year (春 is too vague)."""
    today = today or dt.date.today()
    s = unicodedata.normalize("NFKC", text)
    m = re.search(r"(\d{4})年\s*(?:(1[0-2]|0?[1-9])月)?", s)
    if m:
        return _month_end(int(m[1]), int(m[2] or 12)).isoformat()
    m = re.search(r"(再?来年)?(?:の)?\s*(1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])月", s)
    if m:
        month = int(m[2]) if m[2].isdigit() else _KANJI[m[2]]
        year = today.year + {"来年": 1, "再来年": 2}.get(m[1] or "", 0)
        if not m[1] and month < today.month:
            year += 1
        return _month_end(year, month).isoformat()
    if "再来月" in s or "来月" in s:
        n = 2 if "再来月" in s else 1
        y, mo = divmod(today.month - 1 + n, 12)
        return _month_end(today.year + y, mo + 1).isoformat()
    if re.search(r"今年中|年内|年末", s):
        return dt.date(today.year, 12, 31).isoformat()
    if re.search(r"再?来年", s):
        return dt.date(today.year + (2 if "再来年" in s else 1), 12, 31).isoformat()
    return ""


def plans():
    try:
        values = json.loads(db.get_setting("long_plans") or "[]")
    except (ValueError, TypeError):
        return []
    return [p for p in values if isinstance(p, dict) and isinstance(p.get("content"), str)]


def _save(values):
    db.set_setting("long_plans", json.dumps(values[-MAX_PLANS:], ensure_ascii=False))


def add(content, today=None):
    """Keep the user's own sentence, as offered. Returns the stored plan."""
    values = plans()
    plan = {"id": max((p.get("id", 0) for p in values), default=0) + 1, "content": content.strip(),
            "due": due(content, today), "created_at": db.now()}
    _save([p for p in values if _norm(p["content"]) != _norm(content)] + [plan])
    return plan


def delete(number):
    """Delete the plan shown as `number` in the list (1-based, by due date). Returns it, or None."""
    shown = ordered()
    if not 1 <= number <= len(shown):
        return None
    gone = shown[number - 1]
    _save([p for p in plans() if p.get("id") != gone.get("id")])
    return gone


def ordered():
    return sorted(plans(), key=lambda p: (p.get("due") or "9999", p.get("id", 0)))


def _declined():
    try:
        return [v for v in json.loads(db.get_setting("long_plans_declined") or "[]") if isinstance(v, str)]
    except (ValueError, TypeError):
        return []


def decline(content):
    """「今回はやめる」: the same sentence is not offered again."""
    values = [v for v in _declined() if v != _digest(content)] + [_digest(content)]
    db.set_setting("long_plans_declined", json.dumps(values[-MAX_DECLINED:]))


def candidate(text, now=None):
    """The sentence of `text` to offer to keep as a long-term plan, or None."""
    sentence = _sentence(text)
    if not sentence:
        return None
    key = _norm(sentence)
    if any(key == _norm(p["content"]) for p in plans()) or _digest(sentence) in _declined():
        return None
    now = now or dt.datetime.now()
    last = db.get_setting("long_plan_offer_at") or ""
    try:
        if last and now - dt.datetime.fromisoformat(last) < dt.timedelta(minutes=GAP_MINUTES):
            return None
    except ValueError:
        pass
    return sentence


def offered(now=None):
    db.set_setting("long_plan_offer_at", (now or dt.datetime.now()).isoformat(timespec="seconds"))


def line(sentence):
    return f"「{sentence}」、長期の予定・目標として覚えておこうか？"


def _when(plan):
    if not plan.get("due"):
        return ""
    d = dt.date.fromisoformat(plan["due"])
    return f"（{d.year}年{d.month}月まで）"


def listing():
    shown = ordered()
    if not shown:
        return ("長期の予定・目標はまだ覚えていないよ。「来年の春までに〇〇したい」みたいに話してくれたら、"
                "覚えておくか聞くね。")
    lines = [f"{i}. {p['content']}{_when(p)}" for i, p in enumerate(shown, 1)]
    return ("覚えている長期の予定・目標だよ。\n" + "\n".join(lines) +
            "\n消すときは「目標の 1 番を消して」のように言ってね。")


_LIST_RE = re.compile(r"^(?:ねえ|ねぇ|エス|Es)?[、,\s]*(?:今の|いまの|覚えてる)?(?:長期の(?:予定|目標)|(?:将来の)?目標)(?:・目標)?(?:の)?(?:一覧|リスト)?\s*(?:を|は|って)?\s*"
                      r"(?:見せて|教えて|何|なに|ある|覚えてる|どうなって|[？?]|$)")
_DELETE_RE = re.compile(r"(?:長期の(?:予定|目標)|目標)\s*(?:の)?\s*(?:(\d+)|([一二三四五六七八九十]+))\s*番?(?:目)?\s*(?:を)?\s*"
                        r"(?:消して|削除して|消去して|外して|忘れて)")


def answer(text):
    """A fixed reply for listing or deleting the kept plans, or None when the message is not one."""
    s = unicodedata.normalize("NFKC", text or "")
    m = _DELETE_RE.search(s)
    if m:
        number = int(m[1]) if m[1] else _KANJI.get(m[2], 0)
        gone = delete(number)
        if not gone:
            return f"{number} 番の長期の予定・目標は見つからなかったよ。何も消していないよ。\n" + listing()
        return f"「{gone['content']}」を長期の予定・目標から消したよ。"
    if _LIST_RE.search(s) and len(s) <= 40:
        return listing()
    return None


def prompt_lines(today=None):
    """The kept plans for the reply prompt (data, nearest first), or ""."""
    today = (today or dt.date.today()).isoformat()
    shown = [p for p in ordered() if not p.get("due") or p["due"] >= today][:PROMPT_LIMIT]
    return "\n".join(f"- {p['content']}{_when(p)}" for p in shown)
