from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import pytest
import yaml

from expense_bot.config import Settings, load_texts

ROOT = Path(__file__).parent.parent
READ_BY_LIBRARIES = {
    "LANGSMITH_TRACING",
    "LANGSMITH_API_KEY",
    "LANGSMITH_AGENT_ID",
    "LANGSMITH_AGENT_ENVIRONMENT",
    "LANGSMITH_ENDPOINT",
}
READ_BY_COMPOSE = {
    "ADMIN_BIND",
    "ADMIN_PORT",
    "COMPOSE_PROJECT_NAME",
    "ENV_FILE",
    "DATA_PATH",
    "APP_UID",
    "APP_GID",
}


def test_defaults(env):
    s = Settings.from_env({k: v for k, v in env.items() if k not in ("DATA_DIR", "CONFIG_DIR")})
    assert (s.locale.language, s.locale.currency, s.locale.timezone.key) == (
        "Italiano",
        "EUR",
        "Europe/Rome",
    )
    assert (s.locale.decimal_separator, s.locale.thousands_separator) == (",", ".")
    assert s.locale.date_format == "%d/%m/%Y"
    assert s.limits.model_dump() == {
        "max_message_chars": 1000,
        "sql_max_rows": 100,
        "sql_timeout_seconds": 5,
    }
    assert (s.model.timeout_seconds, s.model.max_calls, s.model.history_messages) == (60, 8, 10)
    assert (s.app.data_dir, s.app.config_dir) == (Path("/data"), Path("/config"))
    assert (s.app.log_level, s.model.base_url, s.model.api_key) == ("INFO", None, None)


def test_required_values_and_paths(env, tmp_path):
    s = Settings.from_env(env)
    assert s.telegram.bot_token.get_secret_value() == "123:secret-token"
    assert (s.telegram.group_id, s.model.name, s.admin.user) == (
        -100,
        "openrouter:vendor/model",
        "admin",
    )
    assert (s.people.reference.id, s.people.reference.name) == (1, "Anna")
    assert (s.people.other.id, s.people.other.name) == (2, "Bruno")
    assert s.people.names == ("Anna", "Bruno")
    assert [s.people.get_role(name) for name in s.people.names] == ["reference", "other"]
    assert s.people.reference.emoji == s.people.other.emoji == "👤"
    assert [str(person.color) for person in s.people.both] == ["lightblue", "pink"]
    assert s.app.expenses_db == tmp_path / "expenses.db"
    assert s.app.conversations_db == tmp_path / "conversations.db"


def test_local_day_follows_the_timezone(env):
    moment = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    assert Settings.from_env(env).locale.get_local_day(moment) == date(2027, 1, 1)
    utc = Settings.from_env(env | {"TIMEZONE": "UTC"})
    assert utc.locale.get_local_day(moment) == date(2026, 12, 31)


def test_blank_optional_uses_default(env):
    assert Settings.from_env(env | {"LANGUAGE": ""}).locale.language == "Italiano"


@pytest.mark.parametrize(
    "name",
    [
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_GROUP_ID",
        "REFERENCE_PERSON_ID",
        "OTHER_PERSON_NAME",
        "MODEL",
        "ADMIN_PASSWORD",
        "ADMIN_SECRET",
    ],
)
def test_missing_required_names_the_variable(env, name):
    with pytest.raises(SystemExit, match=name):
        Settings.from_env({k: v for k, v in env.items() if k != name})


@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "ADMIN_PASSWORD", "ADMIN_SECRET"])
@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_secret_is_refused(env, name, blank):
    with pytest.raises(SystemExit, match=name):
        Settings.from_env(env | {name: blank})


@pytest.mark.parametrize(
    "change",
    [
        {"TIMEZONE": "Mars/Base"},
        {"WEEKLY_SUMMARY": "maybe"},
        {"WEEKLY_SUMMARY_TIME": "9"},  # not nine seconds after midnight
        {"MONTHLY_SUMMARY_TIME": "25:00"},
        {"WEEKLY_SUMMARY_TIME": "09:00+05:00"},  # the timezone has its own variable
        {"MODEL": "openrouter:"},
        {"MODEL": "vendor/model:free"},  # a name of OpenRouter, without the provider
        {"HISTORY_MESSAGES": "0"},
        {"MODEL_TEMPERATURE": "-1"},
        {"OTHER_PERSON_ID": "1"},
        {"OTHER_PERSON_NAME": "Anna"},
        {"OTHER_PERSON_COLOR": "#add8e6"},  # the one of the reference person
    ],
)
def test_invalid_values_rejected(env, change):
    with pytest.raises(SystemExit):
        Settings.from_env(env | change)


def test_all_problems_are_listed_at_once(env):
    with pytest.raises(SystemExit) as error:
        Settings.from_env({k: v for k, v in env.items() if k not in ("MODEL", "ADMIN_USER")})
    assert "- MODEL:" in str(error.value)
    assert "- ADMIN_USER:" in str(error.value)


def test_model_without_provider_is_explained(env):
    with pytest.raises(SystemExit, match="MODEL: .*provider:model"):
        Settings.from_env(env | {"MODEL": "openrouter/free"})
    model = "openrouter:openrouter/free"
    assert Settings.from_env(env | {"MODEL": model}).model.name == model


def test_summaries_are_on_unless_switched_off(env):
    summaries = Settings.from_env(env).summaries
    assert (summaries.weekly, summaries.weekly_time) == (True, time(9))
    assert (summaries.monthly, summaries.monthly_time) == (True, time(9, 1))
    switches = {"WEEKLY_SUMMARY": "false", "MONTHLY_SUMMARY": "off"}
    times = {"WEEKLY_SUMMARY_TIME": "7:30", "MONTHLY_SUMMARY_TIME": "21:05"}
    summaries = Settings.from_env(env | switches | times).summaries
    assert (summaries.weekly, summaries.weekly_time) == (False, time(7, 30))
    assert (summaries.monthly, summaries.monthly_time) == (False, time(21, 5))


def test_wrong_time_is_explained(env):
    with pytest.raises(SystemExit, match="WEEKLY_SUMMARY_TIME: .*such as 09:00"):
        Settings.from_env(env | {"WEEKLY_SUMMARY_TIME": "9am"})


@pytest.mark.parametrize("color", ["rosa", "##C6EFCE"])
def test_wrong_color_is_explained(env, color):
    with pytest.raises(SystemExit, match="OTHER_PERSON_COLOR: .*not a valid color"):
        Settings.from_env(env | {"OTHER_PERSON_COLOR": color})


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
    groups: list[Any] = [group.annotation for group in Settings.model_fields.values()]
    read_by_bot = {field.alias for group in groups for field in group.model_fields.values()}
    assert names == read_by_bot | READ_BY_LIBRARIES | READ_BY_COMPOSE


def test_unknown_text_key_rejected(tmp_path):
    data = yaml.safe_load((ROOT / "config" / "texts.yaml").read_text()) | {"typo": "x"}
    (tmp_path / "texts.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(SystemExit, match="typo"):
        load_texts(tmp_path)
