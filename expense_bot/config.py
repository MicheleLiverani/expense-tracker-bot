"""Settings from env vars, and content from the config folder.

This is the only module that holds default values.
"""

import os
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, NoReturn, Self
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

Secret = Annotated[SecretStr, Field(min_length=1)]


class Person(BaseModel):
    """One of the two people who share expenses.

    Parameters
    ----------
    id : int
        Telegram user id.
    name : str
        Name stored with expenses and shown on cards.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    name: str


class Settings(BaseModel):
    """Every setting, read from the env var with the same name in capitals."""

    model_config = ConfigDict(frozen=True, alias_generator=str.upper, extra="ignore")

    telegram_bot_token: Secret
    telegram_group_id: int
    person_a_id: int
    person_a_name: str
    person_b_id: int
    person_b_name: str
    model: str
    admin_user: str
    admin_password: Secret
    admin_secret: Secret

    model_base_url: str | None = None
    language: str = "Italiano"
    default_currency: str = Field("EUR", pattern="^[A-Z]{3}$")
    timezone: str = "Europe/Rome"
    decimal_separator: str = ","
    thousands_separator: str = "."
    date_format: str = "%d/%m/%Y"
    history_messages: PositiveInt = 10
    max_model_calls: PositiveInt = 8
    max_message_chars: PositiveInt = 1000
    sql_max_rows: PositiveInt = 100
    sql_timeout_seconds: PositiveInt = 5
    fallback_subcategory: str = "Spese Non Categorizzate"
    income_category: str = "Entrate (Lorde)"
    data_dir: Path = Path("/data")
    config_dir: Path = Path("/config")
    log_level: str = Field("INFO", pattern="^(DEBUG|INFO|WARNING|ERROR)$")

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as error:
            raise ValueError("unknown timezone") from error
        return value

    @model_validator(mode="after")
    def _two_different_people(self) -> Self:
        if self.person_a_id == self.person_b_id or self.person_a_name == self.person_b_name:
            raise ValueError("PERSON_A and PERSON_B must have different ids and names")
        return self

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
        try:
            return cls.model_validate({k: v for k, v in env.items() if v.strip()})
        except ValidationError as error:
            _stop("Invalid configuration", error)

    @classmethod
    def variables(cls) -> set[str]:
        """Return the names of all env vars read here."""
        return {name.upper() for name in cls.model_fields}

    @property
    def person_a(self) -> Person:
        """The reference person: share factors are the part they owe."""
        return Person(id=self.person_a_id, name=self.person_a_name)

    @property
    def person_b(self) -> Person:
        """The other person."""
        return Person(id=self.person_b_id, name=self.person_b_name)

    @property
    def people(self) -> tuple[Person, Person]:
        """Both people, the reference person first."""
        return self.person_a, self.person_b

    @property
    def expenses_db(self) -> Path:
        """File with expenses, paybacks and categories."""
        return self.data_dir / "expenses.db"

    @property
    def conversations_db(self) -> Path:
        """File with recent messages and open cards."""
        return self.data_dir / "conversations.db"

    def today(self) -> date:
        """Return today's date in the configured timezone."""
        return datetime.now(ZoneInfo(self.timezone)).date()


class Texts(BaseModel):
    """Texts shown to people, read from ``texts.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shared: str
    personal: str
    settlement: str
    edit: str
    paid_by: str
    settlement_line: str
    save: str
    cancel: str
    saved: str
    cancelled: str
    not_saved: str
    already_decided: str
    error: str
    too_long: str
    report_name: str
    report_headers: list[str] = Field(min_length=10, max_length=10)
    report_settlement: str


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
        _stop("Invalid texts.yaml", error)


def _stop(title: str, error: ValidationError) -> NoReturn:
    """Exit listing each problem, without the values, which may be secret."""
    problems = [
        f"- {'.'.join(map(str, item['loc']))}: {item['msg']}".replace("- : ", "- ")
        for item in error.errors(include_input=False, include_url=False)
    ]
    raise SystemExit("\n".join([title, *problems])) from None
