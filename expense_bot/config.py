"""Settings from env vars, and content from the config folder.

This is the only module that holds default values.
"""

import os
from collections.abc import Mapping
from datetime import date, datetime, time
from pathlib import Path
from typing import Literal, NoReturn, Self
from zoneinfo import ZoneInfo

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_extra_types.color import Color

# The database stores who paid as a role, so names and ids live only in the settings.
Role = Literal["reference", "other"]
REFERENCE: Role = "reference"
OTHER: Role = "other"


class _Group(BaseModel):
    """A group of settings. Each field names the env var it is read from."""

    model_config = ConfigDict(frozen=True)


class TelegramSettings(_Group):
    """The bot and the shared group."""

    bot_token: SecretStr = Field(alias="TELEGRAM_BOT_TOKEN")
    group_id: int = Field(alias="TELEGRAM_GROUP_ID")


class PersonSettings(_Group):
    """One of the two people who share expenses."""

    id: int
    name: str
    emoji: str
    color: Color


class PeopleSettings(_Group):
    """The two people. Share factors are the part the reference person owes."""

    reference_id: int = Field(alias="REFERENCE_PERSON_ID")
    reference_name: str = Field(alias="REFERENCE_PERSON_NAME")
    reference_emoji: str = Field("👤", alias="REFERENCE_PERSON_EMOJI")
    reference_color: Color = Field(Color("lightblue"), alias="REFERENCE_PERSON_COLOR")
    other_id: int = Field(alias="OTHER_PERSON_ID")
    other_name: str = Field(alias="OTHER_PERSON_NAME")
    other_emoji: str = Field("👤", alias="OTHER_PERSON_EMOJI")
    other_color: Color = Field(Color("pink"), alias="OTHER_PERSON_COLOR")

    @model_validator(mode="after")
    def _check_people_differ(self) -> Self:
        if self.reference_id == self.other_id or self.reference_name == self.other_name:
            raise ValueError("REFERENCE_PERSON and OTHER_PERSON must have different ids and names")
        if self.reference_color == self.other_color:
            raise ValueError("REFERENCE_PERSON_COLOR and OTHER_PERSON_COLOR must be different")
        return self

    @property
    def reference(self) -> PersonSettings:
        """The person whose part the share factors give."""
        return PersonSettings(
            id=self.reference_id,
            name=self.reference_name,
            emoji=self.reference_emoji,
            color=self.reference_color,
        )

    @property
    def other(self) -> PersonSettings:
        """The person who owes the rest."""
        return PersonSettings(
            id=self.other_id,
            name=self.other_name,
            emoji=self.other_emoji,
            color=self.other_color,
        )

    @property
    def both(self) -> tuple[PersonSettings, PersonSettings]:
        """The two people, the reference person first."""
        return self.reference, self.other

    @property
    def names(self) -> tuple[str, str]:
        """Both names, the reference person first."""
        return self.reference_name, self.other_name

    def get_role(self, name: str) -> Role:
        """Return the role of the person with exactly this name, who must exist."""
        roles: dict[str, Role] = {self.reference_name: REFERENCE, self.other_name: OTHER}
        return roles[name]


class ModelSettings(_Group):
    """The language model and its limits.

    Without an API key, the package of the provider reads its own variable, if it has one.
    """

    name: str = Field(alias="MODEL")
    api_key: SecretStr | None = Field(None, alias="MODEL_API_KEY")
    base_url: str | None = Field(None, alias="MODEL_BASE_URL")
    temperature: float = Field(0, alias="MODEL_TEMPERATURE", ge=0, le=2)
    timeout_seconds: PositiveInt = Field(60, alias="MODEL_TIMEOUT_SECONDS")
    max_calls: PositiveInt = Field(8, alias="MAX_MODEL_CALLS")
    history_messages: PositiveInt = Field(10, alias="HISTORY_MESSAGES")

    @field_validator("name")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        provider, _, model = value.partition(":")
        if not model or "/" in provider:
            raise ValueError("write it as provider:model, such as openrouter:vendor/model")
        return value


class AdminSettings(_Group):
    """Access to the admin page."""

    user: str = Field(alias="ADMIN_USER")
    password: SecretStr = Field(alias="ADMIN_PASSWORD")
    secret: SecretStr = Field(alias="ADMIN_SECRET")


class LocaleSettings(_Group):
    """Language, currency, and how dates and amounts are written."""

    language: str = Field("Italiano", alias="LANGUAGE")
    currency: str = Field("EUR", alias="DEFAULT_CURRENCY", pattern="^[A-Z]{3}$")
    timezone: ZoneInfo = Field(ZoneInfo("Europe/Rome"), alias="TIMEZONE")
    decimal_separator: str = Field(",", alias="DECIMAL_SEPARATOR")
    thousands_separator: str = Field(".", alias="THOUSANDS_SEPARATOR")
    date_format: str = Field("%d/%m/%Y", alias="DATE_FORMAT")

    def get_local_day(self, moment: datetime) -> date:
        """Return the day of a moment in the configured timezone."""
        return moment.astimezone(self.timezone).date()


class SummarySettings(_Group):
    """The messages with the last week and the last month."""

    weekly: bool = Field(True, alias="WEEKLY_SUMMARY")
    weekly_time: time = Field(time(9), alias="WEEKLY_SUMMARY_TIME")
    monthly: bool = Field(True, alias="MONTHLY_SUMMARY")
    # The 1st can be a Monday: one after the other.
    monthly_time: time = Field(time(9, 1), alias="MONTHLY_SUMMARY_TIME")

    @field_validator("weekly_time", "monthly_time", mode="before")
    @classmethod
    def _read_time(cls, value: str) -> time:
        try:
            return datetime.strptime(value, "%H:%M").time()
        except ValueError:
            raise ValueError("write it as hours and minutes, such as 09:00") from None


class LimitSettings(_Group):
    """Limits on incoming messages and on queries."""

    max_message_chars: PositiveInt = Field(1000, alias="MAX_MESSAGE_CHARS")
    sql_max_rows: PositiveInt = Field(100, alias="SQL_MAX_ROWS")
    sql_timeout_seconds: PositiveInt = Field(5, alias="SQL_TIMEOUT_SECONDS")


class AppSettings(_Group):
    """Folders and logging."""

    data_dir: Path = Field(Path("/data"), alias="DATA_DIR")
    config_dir: Path = Field(Path("/config"), alias="CONFIG_DIR")
    log_level: str = Field("INFO", alias="LOG_LEVEL", pattern="^(DEBUG|INFO|WARNING|ERROR)$")

    @property
    def expenses_db(self) -> Path:
        """File with expenses, paybacks and categories."""
        return self.data_dir / "expenses.db"

    @property
    def conversations_db(self) -> Path:
        """File with recent messages and open cards."""
        return self.data_dir / "conversations.db"


class Settings(_Group):
    """Every setting, in groups."""

    telegram: TelegramSettings
    people: PeopleSettings
    model: ModelSettings
    admin: AdminSettings
    locale: LocaleSettings
    summaries: SummarySettings
    limits: LimitSettings
    app: AppSettings

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        """Read the settings, or stop with a message naming the bad variables.

        Parameters
        ----------
        env : Mapping[str, str]
            Environment variables. Blank ones count as missing.

        Returns
        -------
        Settings
            The validated settings.
        """
        given = {name: value for name, value in env.items() if value.strip()}
        try:
            return cls.model_validate(dict.fromkeys(cls.model_fields, given))
        except ValidationError as error:
            _exit_with_problems("Invalid configuration", error)


class Texts(BaseModel):
    """Texts shown to people, read from ``texts.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shared: str
    personal: str
    settlement: str
    paid_by: str
    settlement_line: str
    save: str
    cancel: str
    saved: str
    cancelled: str
    not_saved: str
    already_decided: str
    unknown_outcome: str
    partial: str
    missing_cards: str
    error: str
    not_sent: str
    model_slow: str
    model_busy: str
    model_limit: str
    model_credit: str
    model_refused: str
    model_setup: str
    model_too_long: str
    model_empty: str
    too_long: str
    shared_report_name: str
    shared_report_headers: list[str] = Field(min_length=12, max_length=12)
    report_settlement: str
    report_expenses_total: str
    report_settlements_total: str
    report_opening: str
    report_closing: str
    report_debt: str
    report_even: str
    shared_report_notes: list[str]
    personal_report_name: str
    personal_report_headers: list[str] = Field(min_length=9, max_length=9)
    report_personal_total: str
    report_shared_total: str
    personal_report_notes: list[str]
    table_shared: str
    table_personal: str
    table_category: str
    table_total: str
    table_subcategories: str
    table_count: str
    table_difference: str
    table_change_week: str
    table_change_month: str
    table_in_progress: str
    table_average: str
    table_highest: str
    table_day: str
    table_expense: str
    table_payer: str
    table_more: str
    table_newest: str
    months: list[str] = Field(min_length=12, max_length=12)


def load_texts(config_dir: Path) -> Texts:
    """Read ``texts.yaml``, or stop with a message naming the bad keys.

    Parameters
    ----------
    config_dir : Path
        Folder that contains the file.

    Returns
    -------
    Texts
        The validated texts.
    """
    data = yaml.safe_load((config_dir / "texts.yaml").read_text(encoding="utf-8"))
    try:
        return Texts.model_validate(data)
    except ValidationError as error:
        _exit_with_problems("Invalid texts.yaml", error)


def _exit_with_problems(title: str, error: ValidationError) -> NoReturn:
    """Exit listing each problem, without the values, which may be secret."""
    problems = [
        f"- {item['loc'][-1] if item['loc'] else title}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    ]
    raise SystemExit("\n".join([title, *problems])) from None
