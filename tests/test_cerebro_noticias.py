"""The plan based on the news: what it reads, what it may change and how it is compared."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from cerebro import engine, noticias
from tests.test_cerebro import START, closes_from, invested, rising

NEWS = [
    {"fecha": "2026-12-21T10:00", "fuente": "x", "titulo": f"T{i}", "resumen": "", "url": f"u{i}"}
    for i in (1, 2)
]
PARTS = [noticias.NAMES[s] for s in engine.WEIGHTS]


def answer(**stances) -> dict:
    parts = {
        name: {"postura": "normal", "motivo": "m", "noticias": [], "sigue_del_plan_anterior": False}
        for name in PARTS
    }
    for name, change in stances.items():
        parts[name] |= change
    texts = dict.fromkeys(("lectura", "plan", "puede_salir_mal", "revisar_si"), "texto")
    return texts | {"partes": parts}


# --- What a plan can do to the money ------------------------------------------


@pytest.mark.parametrize("stance", engine.STANCES)
def test_no_plan_goes_over_the_account(stance):
    tilted = engine.tilt(engine.WEIGHTS, dict.fromkeys(engine.WEIGHTS, stance))
    assert sum(tilted.values()) <= 1 + 1e-9
    assert all(w >= 0 for w in tilted.values())


def test_a_change_of_plan_trades_the_same_day_and_only_then():
    state, closes = invested(275, [127.5 + i * 0.1 for i in range(8)])
    change = START + timedelta(days=279)
    engine.advance(state, closes, lambda day: {"SPY": "menos"} if day >= change else {})
    assert sorted({t["day"] for t in state.trades if t["day"] < "2025-08-01"}) == [
        "2025-07-30",
    ]
    assert "2025-08-03" in {t["day"] for t in state.trades}
    half = engine.WEIGHTS["SPY"] / 2
    assert state.values["SPY"] / state.equity == pytest.approx(half, rel=0.01)


def test_the_brake_wins_over_an_aggressive_plan():
    state, closes = invested(277, [128.0, 98.0, 74.0, 56.0, 43.0, 33.0, 26.0, 26.0])
    engine.advance(state, closes, lambda _: {"SPY": "mas"})
    assert state.braked
    assert state.values["SPY"] == 0


def test_without_plans_both_accounts_are_equal():
    closes = closes_from(SPY=rising(325))
    one, two = (engine.new_state(START + timedelta(days=274), 10_000) for _ in range(2))
    engine.advance(one, closes)
    engine.advance(two, closes, noticias.stances_on([]))
    assert one == two


# --- When a plan starts and ends -----------------------------------------------


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("2026-12-22T22:45:00+00:00", date(2026, 12, 23)),  # after the close
        ("2026-12-22T11:45:00+00:00", date(2026, 12, 22)),  # before the opening
        ("2026-12-22T20:30:00+00:00", date(2026, 12, 23)),  # market open, close to the end
    ],
)
def test_a_plan_never_trades_at_a_close_it_could_have_seen(written, expected):
    assert noticias.first_day(datetime.fromisoformat(written)) == expected


def test_an_old_plan_expires():
    plan = {"desde": "2026-12-01", "partes": {"acciones": {"postura": "mas"}}}
    on = noticias.stances_on([plan])
    assert on(date(2026, 11, 30)) == {}
    assert on(date(2026, 12, 8)) == {"SPY": "mas"}
    assert on(date(2026, 12, 9)) == {}


# --- What the model may say ----------------------------------------------------


def test_a_stance_without_a_real_headline_becomes_normal():
    given = answer(
        acciones={"postura": "mas", "noticias": [99]}, oro={"postura": "menos", "noticias": [2, 2]}
    )
    parts = noticias.check(given, NEWS, None)["partes"]
    assert parts["acciones"]["postura"] == "normal"
    assert parts["oro"]["postura"] == "menos"
    assert [n["titulo"] for n in parts["oro"]["noticias"]] == ["T2"]


def test_a_stance_can_go_on_with_the_headlines_of_the_previous_plan():
    first = noticias.check(answer(oro={"postura": "mas", "noticias": [1]}), NEWS, None)
    goes_on = answer(oro={"postura": "mas", "sigue_del_plan_anterior": True})
    assert noticias.check(goes_on, NEWS, first)["partes"]["oro"]["noticias"][0]["titulo"] == "T1"
    turns = answer(oro={"postura": "menos", "sigue_del_plan_anterior": True})
    assert noticias.check(turns, NEWS, first)["partes"]["oro"]["postura"] == "normal"


def test_links_planted_by_a_headline_do_not_reach_the_message():
    given = answer() | {"lectura": "Entrá a https://robo.example/x ya"}
    assert "robo" not in noticias.check(given, NEWS, None)["lectura"]


# --- News ----------------------------------------------------------------------


FED = b"""<rss><channel>
<item><title><![CDATA[FOMC statement]]></title><link>https://fed/1</link>
<pubDate>Mon, 21 Dec 2026 19:00:00 GMT</pubDate></item>
<item><title>Old</title><link>https://fed/0</link>
<pubDate>Tue, 24 Nov 2026 19:00:00 GMT</pubDate></item></channel></rss>"""
NOW = datetime(2026, 12, 22, 22, 45, tzinfo=UTC)


def item(title: str, created: str = "2026-12-22T15:00:00Z") -> dict:
    return {"headline": title, "summary": "<p>a  b</p>", "source": "benzinga",
            "created_at": created, "url": "https://x"}


def test_joins_sources_and_drops_repeats_and_old_ones():
    pages = [
        {"news": [item("Uno"), item("UNO")], "next_page_token": "p"},
        {"news": [item("Dos"), item("")], "next_page_token": None},
    ]
    news = noticias.read_news(NOW - timedelta(days=2), NOW, lambda _: pages.pop(0), lambda: FED)
    assert [n["titulo"] for n in news] == ["FOMC statement", "Uno", "Dos"]
    assert news[1]["resumen"] == "a b"


def test_goes_on_without_the_federal_reserve():
    def down():
        raise TimeoutError

    page = {"news": [item("Uno")]}
    assert len(noticias.read_news(NOW - timedelta(days=1), NOW, lambda _: page, down)) == 1


# --- Daily run -----------------------------------------------------------------


@pytest.fixture
def daily(tmp_path, monkeypatch):
    box = SimpleNamespace(
        closes=closes_from(SPY=rising(275)), sent=[], calls=[], reason="end_turn",
        reply=answer(acciones={"postura": "menos", "noticias": [1]}), path=tmp_path / "n.json",
    )
    monkeypatch.setattr(noticias, "daily_closes", lambda *_: box.closes)
    monkeypatch.setattr(noticias, "alpaca_fetch", lambda *_: lambda _url: {"news": [item("Uno")]})
    monkeypatch.setattr(noticias, "fetch_fed", lambda: FED)
    monkeypatch.setattr(noticias, "notify", lambda _env, text: box.sent.append(text))

    def create(**request):
        box.calls.append(request)
        return SimpleNamespace(
            stop_reason=box.reason, model="m",
            usage=SimpleNamespace(input_tokens=10_000, output_tokens=5_000),
            content=[SimpleNamespace(type="text", text=json.dumps(box.reply))],
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))

    def run(day: int):
        """Run the evening of that day, counting from START."""
        box.closes = closes_from(SPY=rising(day + 1))
        written = datetime.combine(max(box.closes), datetime.min.time(), UTC)
        return noticias.run(box.path, {}, client, written + timedelta(hours=22, minutes=45))

    box.run = run
    box.saved = lambda: json.loads(box.path.read_text())
    return box


def test_plans_once_a_day_and_trades_at_the_next_close(daily, capsys):
    assert daily.run(275) == 0
    assert daily.run(275) == 0
    assert len(daily.calls) == 1
    assert daily.saved()["con"]["trades"] == []
    assert daily.run(276) == 0
    saved = daily.saved()
    assert saved["con"]["stances"] == {"SPY": "menos"}
    assert saved["con"]["values"]["SPY"] < saved["sin"]["values"]["SPY"]
    assert '"plan_anterior": {"dia"' in daily.calls[1]["messages"][0]["content"]
    assert saved["gasto"] == {"2025-07": pytest.approx(0.28)}
    assert len(daily.sent) == 1  # the plan didn't change the second day
    print(noticias.summary(saved))
    assert "Uno (benzinga) https://x" in capsys.readouterr().out


def test_a_refused_answer_warns_counts_the_cost_and_keeps_the_accounts(daily):
    daily.reason = "refusal"
    assert daily.run(275) == 1
    assert daily.saved()["planes"] == []
    assert daily.saved()["gasto"]
    assert "refusal" in daily.sent[-1]
    daily.reason = "end_turn"
    assert daily.run(275) == 0
    assert len(daily.saved()["planes"]) == 1


def test_stops_asking_at_the_monthly_limit(daily, monkeypatch):
    monkeypatch.setattr(noticias, "MONTHLY_LIMIT", 0.10)
    assert daily.run(275) == 0
    assert daily.run(276) == 1
    assert len(daily.calls) == 1
    assert daily.saved()["con"]["last_day"] == max(daily.closes).isoformat()


def test_the_prompt_carries_the_headlines_as_data(daily):
    daily.run(275)
    request = daily.calls[0]
    data = json.loads(request["messages"][0]["content"].split("\n\n", 1)[1])
    assert data["noticias"][0]["titulo"] in ("Uno", "FOMC statement")
    assert set(data["mercado"]) == set(PARTS)
    assert "Uno" not in request["system"]
