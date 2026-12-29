"""Admin page to correct expenses and manage categories."""

from collections.abc import Sequence
from secrets import compare_digest
from typing import Any

import uvicorn
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.applications import Starlette
from starlette.requests import Request
from wtforms import BooleanField, Form, SelectField
from wtforms.validators import DataRequired, NumberRange, Optional

from expense_bot.config import OTHER, REFERENCE, Settings
from expense_bot.db import (
    CENT,
    PERSONAL_FACTOR,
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
            "is_personal": "Personal",
            "category": "Category",
            "emoji": "Emoji",
            "name": "Name",
        }
        form_args = {
            "person": {"choices": [REFERENCE, OTHER]},
            "description": {"validators": [Optional()]},
            "amount": {"validators": [NumberRange(min=CENT)]},
            # Starts empty, so nobody saves the first one of the list by mistake.
            "subcategory": {"allow_blank": True, "validators": [DataRequired()]},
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
        ]
        form_overrides = {"person": SelectField}
        column_list = [
            Expense.occurred_on,
            Expense.description,
            Expense.amount,
            Expense.person,
            Expense.subcategory,
            "is_personal",
            Expense.share_factor,
            Expense.share_reference,
            Expense.share_other,
        ]
        column_searchable_list = [Expense.description]
        column_sortable_list = [Expense.occurred_on, Expense.amount]
        column_default_sort = [(Expense.occurred_on, True), (Expense.id, True)]

        async def scaffold_form(self, rules: Sequence[Any] | None = None) -> type[Form]:
            """Add a box that is not a column: it sets the share factor."""
            form = await super().scaffold_form(rules)
            box = BooleanField("Personal", description="The person who paid bears all of it.")
            return type("ExpenseForm", (form,), {"is_personal": box})

        async def get_form_data_for_edit(self, obj: Any) -> dict[str, Any]:
            """Tick the box of a personal expense."""
            return await super().get_form_data_for_edit(obj) | {"is_personal": obj.is_personal}

        async def on_model_change(
            self,
            data: dict[str, Any],
            model: Any,
            is_created: bool,
            request: Request,
            session: Session | AsyncSession | None = None,
        ) -> None:
            """Turn the box into a share factor. None takes the one of the category."""
            if data.pop("is_personal"):
                data["share_factor"] = PERSONAL_FACTOR[data["person"]]
            elif is_created or model.is_personal:
                data["share_factor"] = None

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
