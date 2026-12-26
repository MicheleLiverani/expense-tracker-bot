from datetime import date
from pathlib import Path

import pytest
import yaml

from expense_bot.config import Settings, load_texts

ROOT = Path(__file__).parent.parent
READ_BY_LIBRARIES = {
    "OPENROUTER_API_KEY",
    "LANGSMITH_TRACING",
    "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT",
    "LANGSMITH_ENDPOINT",
}
READ_BY_COMPOSE = {"ADMIN_BIND", "ADMIN_PORT"}


def test_defaults(env):
    s = Settings.from_env(env)
    assert (s.language, s.default_currency, s.timezone) == ("Italiano", "EUR", "Europe/Rome")
    assert (s.history_messages, s.max_model_calls, s.max_message_chars) == (10, 8, 1000)
    assert (s.sql_max_rows, s.sql_timeout_seconds) == (100, 5)
    assert (s.decimal_separator, s.thousands_separator, s.date_format) == (",", ".", "%d/%m/%Y")
    assert s.fallback_subcategory == "Spese Non Categorizzate"
    assert s.income_category == "Entrate (Lorde)"


def test_people_and_paths(env, tmp_path):
    s = Settings.from_env(env)
    assert [(p.id, p.name) for p in s.people] == [(1, "Anna"), (2, "Bruno")]
    assert s.expenses_db == tmp_path / "expenses.db"
    assert s.conversations_db == tmp_path / "conversations.db"
    assert isinstance(s.today(), date)


def test_blank_optional_uses_default(env):
    assert Settings.from_env(env | {"LANGUAGE": ""}).language == "Italiano"


@pytest.mark.parametrize(
    "name",
    [
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_GROUP_ID",
        "PERSON_A_ID",
        "PERSON_B_NAME",
        "MODEL",
        "ADMIN_PASSWORD",
        "ADMIN_SECRET",
    ],
)
def test_missing_required_names_the_variable(env, name):
    with pytest.raises(SystemExit, match=name):
        Settings.from_env({k: v for k, v in env.items() if k != name})


@pytest.mark.parametrize(
    "change",
    [
        {"TIMEZONE": "Mars/Base"},
        {"HISTORY_MESSAGES": "0"},
        {"PERSON_B_ID": "1"},
        {"PERSON_B_NAME": "Anna"},
    ],
)
def test_invalid_values_rejected(env, change):
    with pytest.raises(SystemExit):
        Settings.from_env(env | change)


def test_error_does_not_show_values(env):
    with pytest.raises(SystemExit) as error:
        Settings.from_env(env | {"TELEGRAM_GROUP_ID": "secret-value"})
    assert "secret-value" not in str(error.value)


def test_secrets_not_in_repr(env):
    text = repr(Settings.from_env(env))
    assert not any(env[k] in text for k in ("TELEGRAM_BOT_TOKEN", "ADMIN_PASSWORD", "ADMIN_SECRET"))


def test_env_example_lists_every_variable():
    lines = (ROOT / ".env.example").read_text().splitlines()
    names = {line.lstrip("# ").split("=")[0] for line in lines if "=" in line}
    assert names == Settings.variables() | READ_BY_LIBRARIES | READ_BY_COMPOSE


def test_unknown_text_key_rejected(tmp_path):
    data = yaml.safe_load((ROOT / "config" / "texts.yaml").read_text()) | {"typo": "x"}
    (tmp_path / "texts.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(SystemExit, match="typo"):
        load_texts(tmp_path)
