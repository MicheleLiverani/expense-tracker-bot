"""Admin page to correct expenses and manage categories."""

from secrets import compare_digest

import uvicorn
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy import Engine
from starlette.applications import Starlette
from starlette.requests import Request
from wtforms import SelectField
from wtforms.validators import NumberRange, Optional, Regexp

from expense_bot.config import Settings
from expense_bot.db import (
    CENT,
    PERSONAL,
    SHARED,
    Category,
    Expense,
    Person,
    Settlement,
    Subcategory,
    make_engine,
)


class Login(AuthenticationBackend):
    """One username and password, taken from the settings.

    Parameters
    ----------
    settings : Settings
        Gives the credentials and the key that signs the session.
    """

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings.admin.secret.get_secret_value(), same_site="strict")
        self._user = settings.admin.user
        self._password = settings.admin.password.get_secret_value()

    async def login(self, request: Request) -> bool:
        """Check the submitted form."""
        form = await request.form()
        valid = [
            compare_digest(str(form.get(field, "")).encode(), expected.encode())
            for field, expected in (("username", self._user), ("password", self._password))
        ]
        request.session["logged_in"] = all(valid)
        return all(valid)

    async def logout(self, request: Request) -> bool:
        """Forget the session."""
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        """Tell whether this request comes from a logged-in person."""
        return request.session.get("logged_in", False)


def create_app(settings: Settings, engine: Engine) -> Starlette:
    """Build the admin web app.

    Parameters
    ----------
    settings : Settings
        Gives credentials, people and the default currency.
    engine : Engine
        The expenses database.

    Returns
    -------
    Starlette
        App with the pages under ``/admin``.
    """
    people = settings.people.names
    money = {
        "amount": {"validators": [NumberRange(min=CENT)]},
        "currency": {
            "default": settings.locale.currency,
            "validators": [Regexp("^[A-Z]{3}$")],
        },
    }

    class ExpenseAdmin(ModelView, model=Expense):
        name_plural = "Expenses"
        column_list = [
            Expense.occurred_on,
            Expense.kind,
            Expense.description,
            Expense.amount,
            Expense.currency,
            Expense.person,
            Expense.subcategory,
            Expense.share_a,
            Expense.share_b,
        ]
        column_labels = {
            Expense.occurred_on: "Date",
            Expense.kind: "Kind",
            Expense.description: "Description",
            Expense.amount: "Amount",
            Expense.currency: "Currency",
            Expense.person: "Paid by",
            Expense.subcategory: "Subcategory",
            Expense.share_a: f"Share {people[0]}",
            Expense.share_b: f"Share {people[1]}",
        }
        column_searchable_list = [Expense.description, Expense.kind]
        column_sortable_list = [Expense.occurred_on, Expense.amount]
        column_default_sort = [(Expense.occurred_on, True), (Expense.id, True)]
        form_columns = [
            Expense.kind,
            Expense.occurred_on,
            Expense.description,
            Expense.amount,
            Expense.currency,
            Expense.person,
            Expense.subcategory,
        ]
        form_overrides = {"kind": SelectField}
        form_args = money | {
            "kind": {"choices": [SHARED, PERSONAL]},
            "description": {"validators": [Optional()]},
        }

    class SettlementAdmin(ModelView, model=Settlement):
        name_plural = "Settlements"
        column_list = [
            Settlement.occurred_on,
            Settlement.amount,
            Settlement.currency,
            Settlement.person,
        ]
        column_labels = {
            Settlement.occurred_on: "Date",
            Settlement.amount: "Amount",
            Settlement.currency: "Currency",
            Settlement.person: "Paid by",
        }
        column_default_sort = [(Settlement.occurred_on, True), (Settlement.id, True)]
        form_columns = column_list
        form_args = money

    class CategoryAdmin(ModelView, model=Category):
        name_plural = "Categories"
        column_list = [Category.emoji, Category.name, Category.share_factor]
        column_labels = {
            Category.emoji: "Emoji",
            Category.name: "Name",
            Category.share_factor: f"Part {people[0]} owes (0 to 1)",
        }
        form_columns = [Category.name, Category.emoji, Category.share_factor]
        form_args = {
            "emoji": {"validators": [Optional()]},
            "share_factor": {"validators": [NumberRange(min=0, max=1)]},
        }

    class SubcategoryAdmin(ModelView, model=Subcategory):
        name_plural = "Subcategories"
        column_list = [Subcategory.emoji, Subcategory.name, Subcategory.category]
        column_labels = {
            Subcategory.emoji: "Emoji",
            Subcategory.name: "Name",
            Subcategory.category: "Category",
        }
        column_searchable_list = [Subcategory.name]
        form_columns = [Subcategory.name, Subcategory.emoji, Subcategory.category]
        form_args = {"emoji": {"validators": [Optional()]}}

    class PersonAdmin(ModelView, model=Person):
        """Read-only, because people are set in the env file."""

        name_plural = "People"
        column_list = [Person.emoji, Person.name, Person.telegram_id]
        column_labels = {
            Person.emoji: "Emoji",
            Person.name: "Name",
            Person.telegram_id: "Telegram id",
        }
        can_create = can_edit = can_delete = False

    app = Starlette()
    admin = Admin(app, engine, title="Expenses", authentication_backend=Login(settings))
    for view in (ExpenseAdmin, SettlementAdmin, CategoryAdmin, SubcategoryAdmin, PersonAdmin):
        admin.add_view(view)
    return app


def main() -> None:
    """Serve the admin page inside the container."""
    settings = Settings.from_env()
    app = create_app(settings, make_engine(settings))
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level=settings.app.log_level.lower())


if __name__ == "__main__":
    main()
