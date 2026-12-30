import asyncio
import re
import shutil
import sqlite3
from contextlib import closing

import httpx
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.agent import Conversation, build_model
from expense_bot.config import Settings
from expense_bot.db import Expense, Settlement, Subcategory, find_by_name
from expense_bot.middleware import ModelFailure, build_prompt, check_prompts
from expense_bot.tools import WRITE_TOOLS_BY_KIND, is_allowed
from tests.fakes import ANNA, GROUP, ScriptedModel, answered, calls, query, refused, shared

PERSONAL_ARGS = {"amount": 20, "subcategory": "Hobby", "occurred_on": "2026-12-26"}


@pytest.fixture
def amounts(engine):
    def _amounts():
        with Session(engine) as session:
            return [int(a) for a in session.scalars(select(Expense.amount).order_by(Expense.id))]

    return _amounts


def test_card_then_save(talk, amounts):
    model = ScriptedModel(calls(shared()))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "Eurospin 20")
        (card,) = turn.cards
        assert (card.tool, card.args["amount"]) == ("add_shared_expense", 20)
        assert (turn.reply, turn.reports, amounts()) == (None, [], [])
        outcome, after = await chat.decide_card(GROUP, card.id, approve=True)
        assert (outcome, after.reply, after.cards) == ("saved", None, [])
        assert await chat.get_open_cards(GROUP) == []

    talk(model, scenario)
    assert amounts() == [20]
    assert len(model.seen) == 1


@pytest.mark.parametrize(
    ("ctx", "call", "table"),
    [
        (GROUP, shared(), Expense),
        (
            GROUP,
            ("add_settlement", {"payer": "Anna", "amount": 20, "occurred_on": "2026-12-26"}),
            Settlement,
        ),
        (ANNA, ("add_personal_expense", PERSONAL_ARGS), Expense),
    ],
)
def test_every_write_tool_saves_after_approval(talk, engine, ctx, call, table):
    async def scenario(chat):
        (card,) = (await chat.answer_message(ctx, "prova")).cards
        assert card.tool == call[0]
        outcome, _ = await chat.decide_card(ctx, card.id, approve=True)
        assert outcome == "saved"

    talk(ScriptedModel(calls(call)), scenario)
    with Session(engine) as session:
        assert [int(row.amount) for row in session.scalars(select(table))] == [20]


def test_cancel_is_silent(talk, amounts):
    model = ScriptedModel(calls(shared()), calls(shared(25)))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "Eurospin 20")
        outcome, after = await chat.decide_card(GROUP, turn.cards[0].id, approve=False)
        assert (outcome, after.reply, after.cards) == ("cancelled", None, [])
        assert len(model.seen) == 1
        turn = await chat.answer_message(GROUP, "no, erano 25")
        assert turn.cards[0].args["amount"] == 25

    talk(model, scenario)
    assert amounts() == []
    assert any("Cancelled by the user" in str(m.content) for m in model.seen[1])


def test_cancel_open_cancels_every_card(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2), shared(3, subcategory="Pizza")), "ciao")

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "tre spese")
        assert await chat.cancel_open_cards(GROUP) == turn.cards
        assert await chat.cancel_open_cards(GROUP) == []
        assert (await chat.answer_message(GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)
    assert amounts() == []
    assert len(model.seen) == 2


def test_invalid_subcategory_never_shows_card(talk):
    model = ScriptedModel(calls(shared(subcategory="Pizza")), calls(shared()))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "Pizza 20")
        assert [card.args["subcategory"] for card in turn.cards] == ["Supermercato"]

    talk(model, scenario)
    assert "Unknown subcategory" in model.seen[1][-1].content


def test_two_expenses_two_cards(talk, amounts):
    model = ScriptedModel(calls(shared(50), shared(32)))

    async def scenario(chat):
        first, second = (await chat.answer_message(GROUP, "benzina e pizza")).cards
        outcome, turn = await chat.decide_card(GROUP, second.id, approve=True)
        assert (outcome, turn.cards) == ("saved", [])
        assert await chat.get_open_cards(GROUP) == [first]
        assert amounts() == [32]
        outcome, _ = await chat.decide_card(GROUP, first.id, approve=False)
        assert outcome == "cancelled"

    talk(model, scenario)
    assert amounts() == [32]


def test_save_plus_invalid_continues(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2, payer="Carla")), calls(shared(2)))

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "due spese")).cards
        outcome, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert outcome == "saved"
        assert [c.args["amount"] for c in turn.cards] == [2]

    talk(model, scenario)
    assert amounts() == [1]


def test_failed_save(talk, amounts, refuse_inserts, caplog):
    model = ScriptedModel(calls(shared()), "Non sono riuscito a salvarla.")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        outcome, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("failed", "Non sono riuscito a salvarla.")

    talk(model, scenario)
    assert amounts() == []
    assert "refused by test" in caplog.text
    assert "Eurospin" not in caplog.text


def test_crash_while_saving_is_a_failed_card(talk, amounts, monkeypatch):
    model = ScriptedModel(calls(shared()), "Non l'ho salvata.", "ciao")

    def crash(*_):
        raise RuntimeError("crash")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        monkeypatch.setattr("expense_bot.tools.find_by_name", crash)
        outcome, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("failed", "Non l'ho salvata.")
        assert (await chat.answer_message(GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)
    assert amounts() == []


@pytest.mark.parametrize(
    ("ctx", "call"),
    [
        (GROUP, ("get_balance", {})),
        (GROUP, ("query_expenses", {"sql": "SELECT '\ud800'"})),
        (GROUP, shared(1e30)),
        (ANNA, ("add_settlement", {"payer": "Anna", "amount": 5, "occurred_on": "2026-12-26"})),
        (ANNA, ("no_such_tool", {})),
    ],
)
def test_tool_failure_goes_back_to_the_model(talk, monkeypatch, ctx, call):
    model = ScriptedModel(calls(call), "Non riesco.", "ciao")

    def crash(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("expense_bot.tools.compute_balance", crash)

    async def scenario(chat):
        turn = await chat.answer_message(ctx, "prova")
        assert (turn.reply, turn.cards) == ("Non riesco.", [])
        assert (await chat.answer_message(ctx, "ciao")).reply == "ciao"

    talk(model, scenario)
    result = model.seen[1][-1]
    assert result.status == "error"
    assert "secret detail" not in result.content


@pytest.mark.parametrize(
    ("ctx", "tools"),
    [
        (GROUP, {"export_shared_report", "add_shared_expense", "add_settlement"}),
        (ANNA, {"export_personal_report", "add_personal_expense"}),
    ],
)
def test_model_is_offered_the_tools_of_the_chat(talk, ctx, tools):
    model = ScriptedModel("ciao")

    async def scenario(chat):
        await chat.answer_message(ctx, "ciao")

    talk(model, scenario)
    assert model.offered == [{"get_balance", "query_expenses"} | tools]


@pytest.mark.parametrize(
    ("ctx", "call"),
    [
        (GROUP, ("add_personal_expense", PERSONAL_ARGS)),
        (ANNA, shared()),
        (ANNA, ("add_settlement", {"payer": "Anna", "amount": 5, "occurred_on": "2026-12-26"})),
    ],
)
def test_tool_of_another_chat_never_shows_a_card(talk, ctx, call):
    """A model can call a tool it was not offered."""
    model = ScriptedModel(calls(call), "Non riesco.")

    async def scenario(chat):
        assert (await chat.answer_message(ctx, "prova")).cards == []

    talk(model, scenario)
    assert "does not exist in this chat" in model.seen[1][-1].content


def test_interrupted_tool_call_is_repaired(talk):
    model = ScriptedModel("uno", "due")

    async def scenario(chat):
        await chat.answer_message(GROUP, "a")
        config = {"configurable": {"thread_id": str(GROUP.chat_id)}}
        lost = {"messages": [calls(query(), query())]}
        await chat._agent.aupdate_state(config, lost, as_node="model")
        assert (await chat.answer_message(GROUP, "b")).reply == "due"

    talk(model, scenario)
    assert [m.type for m in model.seen[1][1:]] == ["human", "ai", "ai", "tool", "tool", "human"]


def test_slow_model_times_out(talk, env):
    async def slow():
        await asyncio.sleep(30)

    model = ScriptedModel(slow, "eccomi")

    async def scenario(chat):
        with pytest.raises(ModelFailure, match="slow: no answer in 1 s"):
            await chat.answer_message(GROUP, "ciao")
        assert (await chat.answer_message(GROUP, "ci sei?")).reply == "eccomi"

    talk(model, scenario, Settings.from_env(env | {"MODEL_TIMEOUT_SECONDS": "1"}))


def test_time_limit_covers_every_call_of_a_message(talk, env):
    async def look():
        await asyncio.sleep(0.6)
        return calls(query())

    async def scenario(chat):
        with pytest.raises(ModelFailure, match="slow"):
            await chat.answer_message(GROUP, "quanto?")

    model = ScriptedModel(look, look, "fatto")
    talk(model, scenario, Settings.from_env(env | {"MODEL_TIMEOUT_SECONDS": "1"}))
    assert len(model.seen) == 2


def test_a_tap_has_its_own_time_limit(talk, env):
    async def answer():
        await asyncio.sleep(0.6)
        return "fatto"

    async def propose():
        await asyncio.sleep(0.6)
        return calls(shared(), query())

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "20, e quanto dobbiamo?")).cards
        _, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert (turn.reply, turn.failure) == ("fatto", None)

    settings = Settings.from_env(env | {"MODEL_TIMEOUT_SECONDS": "1"})
    talk(ScriptedModel(propose, answer), scenario, settings)


BUSY = [
    refused(429),
    refused(408),
    refused(502, status=200),
    refused(402, {"limit_source": "openrouter_in_flight_budget"}),
    httpx.Response(200, json={"strange": True}),
    httpx.RemoteProtocolError("dropped"),
]


@pytest.mark.parametrize("failure", BUSY)
def test_busy_model_is_tried_again(talk, provider, failure):
    model, waiting = provider(failure, failure, answered("eccomi"))

    async def scenario(chat):
        assert (await chat.answer_message(GROUP, "ciao")).reply == "eccomi"

    talk(model, scenario)
    assert waiting == []


def test_busy_model_is_tried_three_times(talk, provider):
    model, waiting = provider(*[refused(429)] * 4)

    async def scenario(chat):
        with pytest.raises(ModelFailure, match="busy: 429"):
            await chat.answer_message(GROUP, "ciao")

    talk(model, scenario)
    assert len(waiting) == 1


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (refused(402), "credit"),
        (refused(402, {"limit_source": "openrouter_credits"}), "credit"),
        (refused(402, status=200), "credit"),
        (refused(403, {"limit_source": "openrouter_key_limit"}), "credit"),
        (refused(403, {"reasons": ["violence"], "flagged_input": "x"}), "refused"),
        (refused(403), "refused"),
        (refused(401), "setup"),
        (refused(404), "setup"),
        (refused(429, headers={"X-RateLimit-Reset": "1798704000000"}), "limit"),
    ],
)
def test_failure_that_lasts_is_not_tried_again(talk, provider, response, reason):
    model, waiting = provider(response, answered("mai"))

    async def scenario(chat):
        with pytest.raises(ModelFailure) as caught:
            await chat.answer_message(GROUP, "ciao")
        assert caught.value.reason == reason
        assert "secret detail" not in str(caught.value)

    talk(model, scenario)
    assert len(waiting) == 1


def test_unknown_failure_is_not_renamed(talk, provider):
    model, waiting = provider(refused(400), answered("mai"))

    async def scenario(chat):
        with pytest.raises(Exception, match="secret detail") as caught:
            await chat.answer_message(GROUP, "ciao")
        assert not isinstance(caught.value, ModelFailure)

    talk(model, scenario)
    assert len(waiting) == 1


def test_saved_card_is_closed_before_the_model_answers(talk, amounts, engine, settings, texts):
    """A restart while the model answers must not offer the saved card again."""
    seen_by_restarted_bot = []

    async def answer():
        path = str(settings.app.conversations_db)
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            other = Conversation(engine, settings, texts, ScriptedModel(), saver)
            seen_by_restarted_bot.append(await other.get_open_cards(GROUP))
        return "fatto"

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "20, e quanto dobbiamo?")).cards
        outcome, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("saved", "fatto")

    talk(ScriptedModel(calls(shared(), query()), answer), scenario)
    assert seen_by_restarted_bot == [[]]
    assert amounts() == [20]


def test_saved_even_if_the_model_fails_afterwards(talk, amounts):
    model = ScriptedModel(calls(shared(), query()), ConnectionError("down"))

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "20, e quanto dobbiamo?")).cards
        outcome, turn = await chat.decide_card(GROUP, card.id, approve=True)
        assert (outcome, turn.reply, turn.cards) == ("saved", None, [])
        assert isinstance(turn.failure, ConnectionError)

    talk(model, scenario)
    assert amounts() == [20]


def test_model_is_not_told_that_a_lost_save_was_cancelled(talk, amounts, lose_results):
    model = ScriptedModel(calls(query(), shared()), "Controllo.")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        with lose_results(chat), pytest.raises(OSError, match="disk full"):
            await chat.decide_card(GROUP, card.id, approve=True)
        assert await chat.cancel_open_cards(GROUP) == [card]
        assert len(model.seen) == 1  # closing the card needs no answer
        await chat.answer_message(GROUP, "l'hai salvata?")

    talk(model, scenario)
    assert amounts() == [20]
    _, result = [m.content for m in model.seen[1] if m.type == "tool"]
    assert "Check with query_expenses" in result
    assert "Nothing was saved" not in result


@pytest.mark.parametrize("one_by_one", [True, False])
def test_cancel_works_after_the_category_changed(talk, engine, one_by_one):
    model = ScriptedModel(calls(shared()), "ciao")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        with Session(engine) as session, session.begin():
            find_by_name(session, Subcategory, "Supermercato").name = "Spesa"
        if one_by_one:
            outcome, _ = await chat.decide_card(GROUP, card.id, approve=False)
            assert outcome == "cancelled"
        else:
            assert await chat.cancel_open_cards(GROUP) == [card]
        assert await chat.get_open_cards(GROUP) == []
        assert len(model.seen) == 1
        assert (await chat.answer_message(GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)


def test_decide_unknown_or_decided_card(talk, amounts):
    model = ScriptedModel(calls(shared()))

    async def scenario(chat):
        assert await chat.decide_card(GROUP, "nope", approve=True) is None
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        assert await chat.decide_card(ANNA, card.id, approve=True) is None
        await chat.decide_card(GROUP, card.id, approve=True)
        assert await chat.decide_card(GROUP, card.id, approve=True) is None

    talk(model, scenario)
    assert amounts() == [20]


def test_card_survives_restart(talk, amounts):
    async def ask(chat):
        return (await chat.answer_message(GROUP, "Eurospin 20")).cards

    (card,) = talk(ScriptedModel(calls(shared())), ask)

    async def approve(chat):
        await chat.compact_storage()
        return await chat.decide_card(GROUP, card.id, approve=True)

    outcome, _ = talk(ScriptedModel(), approve)
    assert outcome == "saved"
    assert amounts() == [20]


def test_history_trimmed(talk):
    model = ScriptedModel(*[f"risposta {i}" for i in range(12)])

    async def scenario(chat):
        for i in range(12):
            await chat.answer_message(GROUP, f"messaggio {i}")

    talk(model, scenario)
    system, first, *rest = model.seen[-1]
    assert (system.type, first.type) == ("system", "human")
    assert len(rest) + 1 <= 10
    assert rest[-1].content == "Anna: messaggio 11"


def test_long_turn_not_cut(talk, env):
    model = ScriptedModel(calls(query()), calls(query()), calls(query()), "fatto")

    async def scenario(chat):
        assert (await chat.answer_message(GROUP, "quanto?")).reply == "fatto"

    talk(model, scenario, Settings.from_env(env | {"HISTORY_MESSAGES": "2"}))
    messages = model.seen[-1]
    asked = [call["id"] for m in messages if m.type == "ai" for call in m.tool_calls]
    assert asked == [m.tool_call_id for m in messages if m.type == "tool"]
    assert len(asked) == 3


def test_model_error_then_recovery(talk):
    model = ScriptedModel(ConnectionError("down"), "eccomi")

    async def scenario(chat):
        with pytest.raises(ConnectionError):
            await chat.answer_message(GROUP, "ciao")
        assert (await chat.answer_message(GROUP, "ci sei?")).reply == "eccomi"

    talk(model, scenario)


def test_model_reads_what_the_person_was_told(talk):
    model = ScriptedModel(ConnectionError("down"), "eccomi")

    async def scenario(chat):
        with pytest.raises(ConnectionError):
            await chat.answer_message(GROUP, "Eurospin 20")
        chat.record_reply(GROUP, "Il modello è occupato.")
        await chat.answer_message(GROUP, "perché?")

    talk(model, scenario)
    assert [(m.type, m.content) for m in model.seen[1][1:]] == [
        ("human", "Anna: Eurospin 20"),
        ("ai", "Il modello è occupato."),
        ("human", "Anna: perché?"),
    ]


def test_a_failure_is_told_once_and_only_in_its_chat(talk):
    model = ScriptedModel("zero", "uno", "due", "tre")

    async def scenario(chat):
        await chat.answer_message(GROUP, "ciao")
        chat.record_reply(GROUP, "Il modello è occupato.")
        for ctx in (ANNA, GROUP, GROUP):
            await chat.answer_message(ctx, "ciao")

    talk(model, scenario)
    told = [[m.content for m in seen].count("Il modello è occupato.") for seen in model.seen]
    assert told == [0, 0, 1, 1]


BROKEN = {"name": "add_shared_expense", "args": '{"amount": 2', "id": "x", "error": None}


@pytest.mark.parametrize("answer", [AIMessage(""), AIMessage("", invalid_tool_calls=[BROKEN])])
def test_an_empty_answer_is_never_silent(talk, texts, answer):
    model = ScriptedModel(answer, "eccomi")

    async def scenario(chat):
        assert (await chat.answer_message(GROUP, "Eurospin 20")).reply == texts.error
        await chat.answer_message(GROUP, "perché?")

    talk(model, scenario)
    assert model.seen[1][-2].content == texts.error


def test_a_file_without_a_reply_is_not_an_error(talk, add):
    add()
    period = {"since": "2026-12-01", "until": "2026-12-31"}

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "excel di dicembre")
        assert (turn.reply, len(turn.reports)) == (None, 1)

    talk(ScriptedModel(calls(("export_shared_report", period)), ""), scenario)


def test_call_limit(talk, env):
    model = ScriptedModel(*[calls(query()) for _ in range(5)], "ok")

    async def scenario(chat):
        with pytest.raises(ModelFailure, match="too_long: more than 2 calls"):
            await chat.answer_message(GROUP, "quanto?")
        model.script[:] = ["ok"]
        assert (await chat.answer_message(GROUP, "ciao")).reply == "ok"

    talk(model, scenario, Settings.from_env(env | {"MAX_MODEL_CALLS": "2"}))
    assert len(model.seen) == 3


def test_threads_are_separate_and_group_names_sender(talk):
    model = ScriptedModel("a", "b")

    async def scenario(chat):
        await chat.answer_message(ANNA, "segreto")
        await chat.answer_message(GROUP, "ciao")

    talk(model, scenario)
    assert [m.content for m in model.seen[0][1:]] == ["segreto"]
    assert [m.content for m in model.seen[1][1:]] == ["Anna: ciao"]


@pytest.mark.parametrize(
    ("ctx", "name"), [(GROUP, "export_personal_report"), (ANNA, "export_shared_report")]
)
def test_report_of_another_chat_is_refused(talk, add, ctx, name):
    add()
    model = ScriptedModel(calls((name, {})), "Chiedilo nell'altra chat.")

    async def scenario(chat):
        turn = await chat.answer_message(ctx, "excel")
        assert (turn.reply, turn.reports) == ("Chiedilo nell'altra chat.", [])

    talk(model, scenario)
    assert "does not exist in this chat" in model.seen[-1][-1].content


def test_report_is_returned_once(talk, add):
    add()
    period = {"since": "2026-12-01", "until": "2026-12-31"}
    model = ScriptedModel(calls(("export_shared_report", period)), "Ecco il file.", "prego")

    async def scenario(chat):
        turn = await chat.answer_message(GROUP, "excel di dicembre")
        assert turn.reply == "Ecco il file."
        (report,) = turn.reports
        assert report.exists()
        assert (await chat.answer_message(GROUP, "grazie")).reports == []

    talk(model, scenario)


def test_compact(talk, settings):
    model = ScriptedModel("uno", "due", calls(shared()), "tre")

    async def scenario(chat):
        await chat.answer_message(ANNA, "a")
        await chat.answer_message(ANNA, "b")
        (card,) = (await chat.answer_message(GROUP, "Eurospin 20")).cards
        await chat.compact_storage()
        assert await chat.get_open_cards(GROUP) == [card]
        await chat.answer_message(ANNA, "c")

    async def compact(chat):
        await chat.compact_storage()

    talk(model, scenario)
    assert [m.content for m in model.seen[-1][1:]] == ["a", "uno", "b", "due", "c"]
    talk(model, compact)
    with closing(sqlite3.connect(settings.app.conversations_db)) as connection:
        rows = connection.execute("SELECT count(*) FROM checkpoints WHERE thread_id = '1'")
        assert rows.fetchone() == (1,)


@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_prompt_filled(engine, settings, ctx):
    prompt = build_prompt(engine, settings, ctx)
    with Session(engine) as session:
        names = session.scalars(select(Subcategory.name)).all()
    for text in (*names, "Anna", "Bruno", "Italiano", "EUR", "2026-12-26", "CREATE TABLE expenses"):
        assert text in prompt
    assert "{" not in prompt
    other = "add_personal_expense" if ctx is GROUP else "add_shared_expense"
    assert other not in prompt
    assert "share_reference is the part of Anna" in prompt


@pytest.mark.parametrize("name", ["prompt.md", "chat_shared.md", "chat_personal.md"])
@pytest.mark.parametrize("broken", [None, "{", "{typo}", "{}"])
def test_broken_prompt_file_is_named_at_startup(engine, settings, env, tmp_path, name, broken):
    check_prompts(engine, settings)
    folder = tmp_path / "config"
    shutil.copytree(settings.app.config_dir, folder)
    (folder / name).unlink()
    if broken:
        (folder / name).write_text(broken)
    with pytest.raises(SystemExit, match=name):
        check_prompts(engine, Settings.from_env(env | {"CONFIG_DIR": str(folder)}))


@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_prompt_names_only_tools_of_the_chat(engine, settings, ctx):
    prompt = build_prompt(engine, settings, ctx)
    named = set(re.findall(r"\b(?:add|export|get|query)_\w+", prompt))
    assert named & WRITE_TOOLS_BY_KIND[ctx.kind]
    assert [name for name in named if not is_allowed(name, ctx.kind)] == []


def test_prompt_uses_current_categories(talk, engine):
    model = ScriptedModel("ok")
    with Session(engine) as session, session.begin():
        find_by_name(session, Subcategory, "Hobby").name = "Passatempi"

    async def scenario(chat):
        await chat.answer_message(ANNA, "ciao")

    talk(model, scenario)
    assert "Passatempi" in model.seen[0][0].content


def test_build_model(env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    model = build_model(Settings.from_env(env))
    assert type(model).__name__ == "ChatOpenRouter"
    assert vars(model)["request_timeout"] == 60_000  # milliseconds
    assert vars(model)["temperature"] == 0
    warmer = build_model(Settings.from_env(env | {"MODEL_TEMPERATURE": "0.5"}))
    assert vars(warmer)["temperature"] == 0.5
