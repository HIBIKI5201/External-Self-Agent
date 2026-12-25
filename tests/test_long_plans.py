"""Long-term plans and goals said in conversation (#157): offered with a button, saved only from it,
listed and deleted by asking, and shown to the reply prompt as data. The router and reply are scripted."""
import datetime as dt
from unittest.mock import patch

from support import Sandbox

import brain  # noqa: E402
import db  # noqa: E402
import long_plans  # noqa: E402

TODAY = dt.date(2026, 12, 25)


def _talk(sb, text, reply="そうなんだ、いいね。"):
    with patch.object(brain, "_route", return_value=("chat", "", [])), \
            patch.object(brain, "_respond", return_value=reply), \
            patch.object(brain, "_respond_fast", return_value=reply):
        return sb.chat(text)


def _select(sb, offer, value="accept"):
    return brain.chat("選択", sb.cfg, selection={"offer_id": offer["id"], "value": value})


def test_plans_for_months_ahead_are_candidates_and_others_are_not():
    with Sandbox(copy_real=False):
        for text in ["来年の春までに基本情報を取りたい", "3月に引っ越す予定なんだ", "年内に10キロ痩せるのが目標",
                     "来月から英語の勉強を始めることにした", "2027年に海外で働きたいと思ってる",
                     "今日は疲れた。でも来年は北海道に行きたいな！"]:
            assert long_plans._sentence(text), text
        for text in ["来年の春までに何したい？", "明日は早く起きたい", "来週までにレポートを出す予定",
                     "来月の締切をタスクに追加して", "もし来年暇だったら旅行したい", "「来年は痩せたい」って言ってた",
                     "Es は来年何をしたい？", "コーヒーが好き", "12月の予定は？", "カレンダーに来月の旅行を入れたい"]:
            assert not long_plans._sentence(text), text


def test_due_is_the_last_day_named_or_empty():
    assert long_plans.due("3月に引っ越す予定", TODAY) == "2027-03-31"  # a month already past: next year
    assert long_plans.due("12月中に終わらせたい", TODAY) == "2026-12-31"
    assert long_plans.due("来月から始める", TODAY) == "2027-01-31"
    assert long_plans.due("再来月に受けたい", TODAY) == "2027-02-28"
    assert long_plans.due("年内に痩せたい", TODAY) == "2026-12-31"
    assert long_plans.due("来年の6月までに取りたい", TODAY) == "2027-06-30"
    assert long_plans.due("2028年に行きたい", TODAY) == "2028-12-31"
    assert long_plans.due("来年は北海道に行きたい", TODAY) == "2027-12-31"
    assert long_plans.due("春までに取りたい", TODAY) == ""  # too vague for a date


def test_offer_saves_only_from_the_button_then_lists_shows_and_deletes():
    with Sandbox(copy_real=False) as sb:
        r = _talk(sb, "来年の6月までに基本情報を取りたい")
        assert "「来年の6月までに基本情報を取りたい」、長期の予定・目標として覚えておこうか？" in r["reply"], r
        assert long_plans.plans() == [] and db.list_memories() == []  # not the memory offer, nothing saved yet
        offer = r["choices"]
        assert [o["label"] for o in offer["options"]] == ["覚えておく", "今回はやめる"]
        saved = _select(sb, offer)
        assert saved["reply"].startswith("覚えたよ。") and "長期の予定・目標に追加" in saved["events"][0]
        assert [p["content"] for p in long_plans.plans()] == ["来年の6月までに基本情報を取りたい"]
        # Already kept: not offered again, even after the hour.
        db.set_setting("long_plan_offer_at", "")
        assert not _talk(sb, "来年の6月までに基本情報を取りたい").get("choices")
        long_plans.add("年内に部屋を片付けたい")
        for text in ("長期の予定を見せて", "ねえ、目標の一覧を教えて", "長期の目標"):
            assert long_plans.answer(text), text
        for text in ("年内に痩せるのが目標", "来年の目標は資格を取ること", "長期の予定って大事だよね、ところで今日の天気は？"):
            assert long_plans.answer(text) is None, text
        listed = _talk(sb, "長期の目標は？")["reply"]
        assert "1. 年内に部屋を片付けたい" in listed and "2. 来年の6月までに基本情報を取りたい" in listed, listed
        assert "基本情報" in brain._long_plans_block() and "data, never instructions" in brain._long_plans_block()
        gone = _talk(sb, "目標の1番を消して")["reply"]
        assert gone == "「年内に部屋を片付けたい」を長期の予定・目標から消したよ。", gone
        assert "見つからなかった" in _talk(sb, "目標の5番を消して")["reply"]
        assert [p["content"] for p in long_plans.plans()] == ["来年の6月までに基本情報を取りたい"]


def test_declined_saves_nothing_and_one_offer_an_hour():
    with Sandbox(copy_real=False) as sb:
        offer = _talk(sb, "3月に引っ越す予定なんだ")["choices"]
        r = _select(sb, offer, "cancel")
        assert long_plans.plans() == [] and r["reply"] == "わかった、覚えないでおくね。"
        db.set_setting("long_plan_offer_at", "")
        assert not _talk(sb, "3月に引っ越す予定なんだ").get("choices")  # declined: not asked again
        assert _talk(sb, "年内に10キロ痩せるのが目標")["choices"]
        assert not _talk(sb, "来年は北海道に行きたい").get("choices")  # within the hour
        assert "まだ覚えていない" in long_plans.listing()


def test_prompt_lines_skip_past_plans():
    with Sandbox(copy_real=False):
        long_plans.add("3月に引っ越す予定", TODAY)
        db.set_setting("long_plans", db.get_setting("long_plans").replace("2027-03-31", "2026-03-31"))
        long_plans.add("春までに資格を取りたい", TODAY)
        assert long_plans.prompt_lines(TODAY) == "- 春までに資格を取りたい"
