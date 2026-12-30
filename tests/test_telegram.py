from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from telegram import Chat, Message, Update, User
from telegram.error import BadRequest, TimedOut

from expense_bot.config import Settings
from expense_bot.db import Expense
from expense_bot.telegram import Bot, create_chat_context, message_filter
from tests.fakes import ScriptedModel, calls, query, shared

GROUP, ANNA, BRUNO, STRANGER = -100, 1, 2, 3


class FakeChat:
    """Stands in for a Telegram chat and records what people would see."""

    def __init__(self, chat_id):
        self.id = chat_id
        self.sent = []
        self.files = []
        self.widgets = []
        self.widget_error = None

    async def send_message(self, text, **options):
        message = SimpleNamespace(text=text, date=NOW, buttons=options.pop("reply_markup", None))
        message.options = options

        async def edit_text(text, reply_markup=None):
            message.text, message.buttons = text, reply_markup

        async def edit_reply_markup(reply_markup=None):
            message.buttons = reply_markup

        message.edit_text = edit_text
        message.edit_reply_markup = edit_reply_markup
        self.sent.append(message)
        return message

    def get_bot(self):
        return SimpleNamespace(do_api_request=self._do_api_request)

    async def _do_api_request(self, endpoint, api_kwargs):
        assert (endpoint, api_kwargs["chat_id"]) == ("sendWidget", self.id)
        if self.widget_error:
            raise self.widget_error
        assert api_kwargs["html"].startswith("<style>")
        self.widgets.append(api_kwargs["caption"])

    async def send_document(self, document, filename):
        self.files.append((filename, document.read(2)))

    @property
    def texts(self):
        return [message.text for message in self.sent]


NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)


def written(chat, user, text, date=NOW):
    return SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=user),
        effective_message=SimpleNamespace(text=text, date=date),
        callback_query=None,
    )


def tapped(chat, user, message, button):
    data = message.buttons.inline_keyboard[0][button].callback_data
    query = SimpleNamespace(data=data, message=message, answer=AsyncMock())
    query.edit_message_text = message.edit_text
    query.edit_message_reply_markup = message.edit_reply_markup
    return SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=user),
        effective_message=message,
        callback_query=query,
    )


@pytest.fixture
def play(talk, engine, settings, texts):
    """Run an async scenario against a Bot."""

    def _play(model, scenario, settings=settings):
        async def with_bot(chat):
            return await scenario(Bot(engine, settings, texts, chat))

        return talk(model, with_bot, settings)

    return _play


@pytest.fixture
def saved(engine):
    def _saved():
        with Session(engine) as session:
            return session.scalar(select(func.count()).select_from(Expense))

    return _saved


@pytest.mark.parametrize(
    ("chat", "user", "kind", "person"),
    [
        (GROUP, ANNA, "shared", "Anna"),
        (GROUP, BRUNO, "shared", "Bruno"),
        (ANNA, ANNA, "personal", "Anna"),
        (BRUNO, BRUNO, "personal", "Bruno"),
        (GROUP, STRANGER, None, None),
        (STRANGER, STRANGER, None, None),
        (-200, ANNA, None, None),
        (BRUNO, ANNA, None, None),
    ],
)
def test_access(settings, chat, user, kind, person):
    ctx = create_chat_context(settings, chat, user, NOW.date())
    assert (ctx and ctx.kind, ctx and ctx.person) == (kind, person)


def test_stranger_gets_no_reply_and_no_model_call(play, saved):
    model = ScriptedModel(calls(shared()))
    group = FakeChat(GROUP)

    async def scenario(bot):
        for chat, user in ((FakeChat(STRANGER), STRANGER), (FakeChat(-200), ANNA)):
            await bot.on_message(written(chat, user, "ciao"), None)
            assert chat.sent == []
        await bot.on_message(written(group, STRANGER, "ciao"), None)
        assert model.seen == []
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        tap = tapped(group, STRANGER, group.sent[0], 0)
        await bot.on_tap(tap, None)
        tap.callback_query.answer.assert_not_awaited()

    play(model, scenario)
    assert saved() == 0
    assert group.sent[0].buttons


def test_refusal_is_logged_with_ids(play, caplog):
    async def scenario(bot):
        await bot.on_message(written(FakeChat(-200), ANNA, "ciao"), None)
        await bot.on_message(written(FakeChat(GROUP), ANNA, "ciao"), None)

    with caplog.at_level("INFO", logger="expense_bot.telegram"):
        play(ScriptedModel("eccomi"), scenario)
    assert caplog.messages == ["Refused user 1 in chat -200"]


def test_card_sent_with_buttons(play):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)

    play(ScriptedModel(calls(shared())), scenario)
    (card,) = group.sent
    assert card.text.startswith("👥 CONDIVISA\n🛒 Supermercato · Eurospin")
    (buttons,) = card.buttons.inline_keyboard
    assert [b.text for b in buttons] == ["✅ Salva", "❌ Annulla"]
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


@pytest.mark.parametrize(
    ("user", "button", "mark", "count"),
    [
        (ANNA, 0, "✅ Salvata", 1),
        (BRUNO, 0, "✅ Salvata", 1),
        (ANNA, 1, "❌ Annullata", 0),
    ],
)
def test_tap_updates_card(play, saved, user, button, mark, count):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(group, user, group.sent[0], button), None)

    play(ScriptedModel(calls(shared())), scenario)
    (card,) = group.sent
    assert card.text.startswith("👥 CONDIVISA")
    assert card.text.endswith(mark)
    assert card.buttons is None
    assert saved() == count


def test_failed_save_updates_card(play, refuse_inserts):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared()), "Riprova più tardi."), scenario)
    assert group.texts[0].endswith("⚠️ Non salvata")
    assert group.texts[1] == "Riprova più tardi."


def test_saved_card_is_marked_when_the_model_fails_afterwards(play, saved, texts):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "20, e quanto dobbiamo?"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared(), query()), ConnectionError("down")), scenario)
    assert group.texts[0].endswith("✅ Salvata")
    assert group.texts[1] == texts.error
    assert saved() == 1


@pytest.mark.parametrize("broken", ["answer", "edit_message_text"])
def test_telegram_failure_still_tells_the_result(play, saved, broken):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        tap = tapped(group, ANNA, group.sent[0], 0)
        setattr(tap.callback_query, broken, AsyncMock(side_effect=TimedOut()))
        await bot.on_tap(tap, None)

    play(ScriptedModel(calls(shared())), scenario)
    assert group.texts[-1].endswith("✅ Salvata")
    assert saved() == 1


def test_double_tap_saves_once(play, saved):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, user, group.sent[0], 0) for user in (ANNA, BRUNO))
        await bot.on_tap(first, None)
        await bot.on_tap(second, None)
        second.callback_query.answer.assert_awaited_once_with("Già gestita")

    play(ScriptedModel(calls(shared())), scenario)
    assert saved() == 1
    assert group.texts[0].count("✅ Salvata") == 1


def test_tap_from_another_chat_refused(play, saved):
    group, private = FakeChat(GROUP), FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(private, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared())), scenario)
    assert saved() == 0


def test_new_message_cancels_open_cards(play, saved):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_message(written(group, BRUNO, "no, erano 25"), None)

    play(ScriptedModel(calls(shared()), calls(shared(25))), scenario)
    old, new = group.sent
    assert old.text.endswith("❌ Annullata")
    assert old.buttons is None
    assert "25,00 EUR" in new.text
    assert new.buttons
    assert saved() == 0


def test_superseded_card_after_restart_loses_buttons_when_tapped(play, saved):
    group = FakeChat(GROUP)

    async def before(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)

    async def after(bot):
        await bot.on_message(written(group, ANNA, "ciao"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared())), before)
    play(ScriptedModel("ciao"), after)
    assert group.sent[0].buttons is None
    assert saved() == 0


def test_too_long_message(play):
    model = ScriptedModel("ok")
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "x" * 1001), None)
        assert model.seen == []
        await bot.on_message(written(chat, ANNA, "x" * 1000), None)

    play(model, scenario)
    assert chat.texts == ["Messaggio troppo lungo (massimo 1000 caratteri).", "ok"]


def test_model_error_replies(play, texts):
    chat, stranger = FakeChat(ANNA), FakeChat(STRANGER)

    async def scenario(bot):
        update = written(chat, ANNA, "ciao")
        with pytest.raises(ConnectionError) as caught:
            await bot.on_message(update, None)
        context = SimpleNamespace(error=caught.value)
        await bot.on_error(update, context)
        await bot.on_error(written(stranger, STRANGER, "ciao"), context)
        await bot.on_error(None, context)
        await bot.on_message(written(chat, ANNA, "ci sei?"), None)

    play(ScriptedModel(ConnectionError("down"), "eccomi"), scenario)
    assert chat.texts == [texts.error, "eccomi"]
    assert stranger.sent == []


def test_long_reply_split_without_parse_mode(play):
    reply = "".join(str(i % 10) for i in range(5000))
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "racconta"), None)

    play(ScriptedModel(reply), scenario)
    assert [len(text) for text in chat.texts] == [4096, 904]
    assert "".join(chat.texts) == reply
    assert all("parse_mode" not in message.options for message in chat.sent)


def test_report_sent_and_file_removed(play, add, tmp_path, monkeypatch):
    add()
    folder = tmp_path / "report"
    folder.mkdir()
    monkeypatch.setattr("expense_bot.report.mkdtemp", lambda: str(folder))
    chat = FakeChat(ANNA)
    period = {"since": "2026-12-01", "until": "2026-12-31"}

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel"), None)

    play(ScriptedModel(calls(("export_personal_report", period)), "Ecco."), scenario)
    assert chat.files == [("mie_spese_2026-12-01_2026-12-31.xlsx", b"PK")]
    assert chat.texts == ["Ecco."]
    assert not folder.exists()


def test_every_report_is_sent_and_removed(play, add, tmp_path, monkeypatch):
    add(occurred_on=date(2026, 11, 5))
    add()
    folders = [tmp_path / "first", tmp_path / "second"]
    for folder in folders:
        folder.mkdir()
    unused = iter(folders)
    monkeypatch.setattr("expense_bot.report.mkdtemp", lambda: str(next(unused)))
    chat = FakeChat(ANNA)
    november = ("export_personal_report", {"since": "2026-11-01", "until": "2026-11-30"})
    december = ("export_personal_report", {"since": "2026-12-01", "until": "2026-12-31"})

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel di novembre e dicembre"), None)

    # One after the other, so that both are in different steps of the same turn.
    play(ScriptedModel(calls(november), calls(december), "Ecco."), scenario)
    assert [name for name, _ in chat.files] == [
        "mie_spese_2026-11-01_2026-11-30.xlsx",
        "mie_spese_2026-12-01_2026-12-31.xlsx",
    ]
    assert not any(folder.exists() for folder in folders)


BALANCE = ("show_balance", {})
DECEMBER = ("show_expenses", {"scope": "shared"})


DUE = "Bruno deve a Anna: 7,20 EUR"
SPENT = "Spese condivise · 01/12/2026 - 26/12/2026: 20,00 EUR"


@pytest.fixture
def ask(play, add):
    """Ask for widgets, and return the captions Telegram showed and the plain messages."""

    def _ask(reply, *asked, error=None):
        add()
        chat = FakeChat(ANNA)
        chat.widget_error = error

        async def scenario(bot):
            await bot.on_message(written(chat, ANNA, "come siamo messi?"), None)

        play(ScriptedModel(calls(*asked), reply), scenario)
        return chat.widgets, chat.texts

    return _ask


@pytest.mark.parametrize(
    ("asked", "reply", "widgets", "messages"),
    [
        ([BALANCE], "Bruno deve 7,20.", ["Bruno deve 7,20."], []),
        ([BALANCE], "", [DUE], []),
        ([BALANCE], "x" * 1025, [DUE], ["x" * 1025]),
        ([BALANCE, DECEMBER], "Ecco.", ["Ecco.", SPENT], []),
    ],
)
def test_answer_goes_under_the_first_widget(ask, asked, reply, widgets, messages):
    assert ask(reply, *asked) == (widgets, messages)


@pytest.mark.parametrize("error", [BadRequest("INPUT_MEDIA_WIDGET_TOO_LARGE"), TimedOut()])
@pytest.mark.parametrize(
    ("reply", "messages"),
    [
        ("Ecco.", [f"{DUE}\nEcco.", SPENT]),
        ("", [DUE, SPENT]),
        ("x" * 1025, [DUE, SPENT, "x" * 1025]),
    ],
)
def test_refused_widget_never_loses_the_numbers(ask, reply, messages, error):
    assert ask(reply, BALANCE, DECEMBER, error=error) == ([], messages)


def test_card_is_sent_after_a_refused_widget(play, add):
    add()
    chat = FakeChat(ANNA)
    chat.widget_error = BadRequest("INPUT_MEDIA_WIDGET_TOO_LARGE")
    hobby = {"amount": 5, "subcategory": "Hobby", "occurred_on": "2026-12-26"}

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "Hobby 5, e il saldo?"), None)

    play(ScriptedModel(calls(BALANCE, ("add_personal_expense", hobby))), scenario)
    assert chat.texts[0] == "Bruno deve a Anna: 7,20 EUR"
    assert chat.sent[1].buttons


def test_dates_follow_when_the_message_was_sent(play, add):
    """A message can wait while the bot is off. 23:30 UTC is already the next day in Rome."""
    add(occurred_on=date(2025, 3, 10))
    chat = FakeChat(ANNA)
    model = ScriptedModel(calls(("export_personal_report", {})), "Ecco.")
    sent = datetime(2025, 3, 14, 23, 30, tzinfo=UTC)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel", date=sent), None)

    play(model, scenario)
    prompt = model.seen[0][0].content
    assert "Today is 2025-03-15." in prompt
    assert 'occurred_on="2025-03-14"' in prompt  # yesterday, in the examples
    assert [name for name, _ in chat.files] == ["mie_spese_2025-03-01_2025-03-15.xlsx"]


def test_only_new_text_messages_are_handled():
    def message(**content):
        return Message(1, datetime.now(UTC), Chat(1, "private"), User(1, "Anna", False), **content)

    assert message_filter.check_update(Update(1, message=message(text="ciao")))
    assert not message_filter.check_update(Update(1, edited_message=message(text="ciao")))
    assert not message_filter.check_update(Update(1, message=message(caption="foto")))


def test_message_limit_is_configurable(play, env):
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "x" * 6), None)

    play(ScriptedModel(), scenario, Settings.from_env(env | {"MAX_MESSAGE_CHARS": "5"}))
    assert chat.texts == ["Messaggio troppo lungo (massimo 5 caratteri)."]
