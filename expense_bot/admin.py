"""Admin page to correct expenses and manage categories."""

from secrets import compare_digest

import uvicorn
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy import Engine
from starlette.applications import Starlette
from starlette.requests import Request
from wtforms import SelectField
from wtforms.validators import NumberRange, Optional

from expense_bot.config import OTHER, REFERENCE, Settings
from expense_bot.db import (
    CENT,
    Category,
    Expense,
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
        Gives the credentials.
    engine : Engine
        The expenses database.

    Returns
    -------
    Starlette
        App with the pages under ``/admin``.
    """

    class TableAdmin(ModelView):
        """Labels and checks by column name, the same in every table."""

        column_labels = {
            "occurred_on": "Date",
            "description": "Description",
            "amount": "Amount",
            "person": "Paid by",
            "subcategory": "Subcategory",
            "share_reference": "Reference person's share",
            "share_other": "Other person's share",
            "share_factor": "Part the reference person owes (0 to 1)",
            "category": "Category",
            "emoji": "Emoji",
            "name": "Name",
        }
        form_args = {
            "person": {"choices": [REFERENCE, OTHER]},
            "description": {"validators": [Optional()]},
            "amount": {"validators": [NumberRange(min=CENT)]},
            "share_factor": {"validators": [NumberRange(min=0, max=1)]},
            "emoji": {"validators": [Optional()]},
        }

    class ExpenseAdmin(TableAdmin, model=Expense):
        form_columns = [
            Expense.occurred_on,
            Expense.description,
            Expense.amount,
            Expense.person,
            Expense.subcategory,
            Expense.share_factor,
        ]
        form_overrides = {"person": SelectField}
        form_args = TableAdmin.form_args | {
            "share_factor": {
                "validators": [Optional(), NumberRange(min=0, max=1)],
                "description": "Leave it empty to use the one of the category. For a personal "
                "expense, write 1 if the reference person paid and 0 if the other did. If a "
                "group expense has 0 or 1 here, empty it after changing its subcategory or who "
                "paid, to calculate it again.",
            },
        }
        # The column is mandatory, but an empty field is filled in when the expense is saved.
        form_widget_args = {"share_factor": {"required": False}}
        column_list = [
            Expense.occurred_on,
            Expense.description,
            Expense.amount,
            Expense.person,
            Expense.subcategory,
            Expense.share_factor,
            Expense.share_reference,
            Expense.share_other,
        ]
        column_searchable_list = [Expense.description]
        column_sortable_list = [Expense.occurred_on, Expense.amount]
        column_default_sort = [(Expense.occurred_on, True), (Expense.id, True)]

    class SettlementAdmin(TableAdmin, model=Settlement):
        column_list = form_columns = [
            Settlement.occurred_on,
            Settlement.amount,
            Settlement.person,
        ]
        form_overrides = {"person": SelectField}
        column_default_sort = [(Settlement.occurred_on, True), (Settlement.id, True)]

    class CategoryAdmin(TableAdmin, model=Category):
        name_plural = "Categories"
        column_list = [Category.emoji, Category.name, Category.share_factor]
        form_columns = [Category.name, Category.emoji, Category.share_factor]

    class SubcategoryAdmin(TableAdmin, model=Subcategory):
        name_plural = "Subcategories"
        column_list = [Subcategory.emoji, Subcategory.name, Subcategory.category]
        column_searchable_list = [Subcategory.name]
        form_columns = [Subcategory.name, Subcategory.emoji, Subcategory.category]

    app = Starlette()
    admin = Admin(app, engine, title="Expenses", authentication_backend=Login(settings))
    for view in (ExpenseAdmin, SettlementAdmin, CategoryAdmin, SubcategoryAdmin):
        admin.add_view(view)
    return app


def main() -> None:
    """Serve the admin page inside the container."""
    settings = Settings.from_env()
    app = create_app(settings, make_engine(settings))
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level=settings.app.log_level.lower())


if __name__ == "__main__":
    main()
