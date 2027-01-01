import re
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from expense_bot.admin import create_app
from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import (
    Category,
    Expense,
    Settlement,
    Subcategory,
    compute_balance,
    find_by_name,
)


@pytest.fixture
def client(settings, engine):
    return TestClient(create_app(settings, engine), raise_server_exceptions=False)


def login(client, password="admin-password", username="admin"):
    return client.post(
        "/admin/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )


@pytest.fixture
def logged_in(client):
    login(client)
    return client


@pytest.fixture
def form(engine):
    with Session(engine) as session:
        sub = find_by_name(session, Subcategory, "Supermercato")
        return {
            "occurred_on": "2026-12-26",
            "description": "Eurospin",
            "amount": "20.00",
            "person": REFERENCE,
            "subcategory": str(sub.id),
            "save": "Save",
        }


def expenses(engine):
    with Session(engine) as session:
        return [
            (str(e.amount), str(e.share_reference), e.description)
            for e in session.scalars(select(Expense))
        ]


def balance(engine):
    with Session(engine) as session:
        return compute_balance(session)


@pytest.mark.parametrize("page", ["/admin/", "/admin/expense/list", "/admin/expense/create"])
def test_requires_login(client, page):
    response = client.get(page, follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    assert response.headers["location"].endswith("/admin/login")


@pytest.mark.parametrize("wrong", [{"password": "wrong"}, {"username": "wrong"}])
def test_wrong_credentials_refused(client, wrong):
    assert login(client, **wrong).status_code == 400
    assert client.get("/admin/expense/list", follow_redirects=False).is_redirect


def test_logout_ends_the_session(logged_in):
    assert logged_in.get("/admin/expense/list", follow_redirects=False).is_success
    logged_in.get("/admin/logout")
    assert logged_in.get("/admin/expense/list", follow_redirects=False).is_redirect


def test_session_cookie_is_protected(client):
    cookie = login(client).headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie


def test_create_expense_computes_shares(logged_in, engine, form):
    page = logged_in.get("/admin/expense/create").text
    assert re.search(r"<option[^>]*>Supermercato</option>", page)
    assert re.search(r"<option[^>]*>other</option>", page)
    assert 'name="share_reference"' not in page
    response = logged_in.post("/admin/expense/create", data=form, follow_redirects=False)
    assert response.is_redirect, response.text
    assert expenses(engine) == [("20.00", "12.80", "Eurospin")]


def test_edit_expense_recomputes(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add()}"
    assert "Eurospin" in logged_in.get(url).text
    logged_in.post(url, data=form | {"amount": "30.00", "description": "Coop"})
    assert expenses(engine) == [("30.00", "19.19", "Coop")]


PERSONAL = {"is_personal": "y"}


@pytest.mark.parametrize(("person", "share"), [(REFERENCE, "20.00"), (OTHER, "0.00")])
def test_ticked_box_creates_a_personal_expense(logged_in, engine, form, person, share):
    logged_in.post("/admin/expense/create", data=form | PERSONAL | {"person": person})
    assert expenses(engine) == [("20.00", share, "Eurospin")]
    assert balance(engine) == 0


@pytest.mark.parametrize("personal", [True, False])
def test_box_shows_whether_the_expense_is_personal(logged_in, add, personal):
    page = logged_in.get(f"/admin/expense/edit/{add(share_factor=Decimal(int(personal)))}").text
    box = re.search(r'<input[^>]*name="is_personal"[^>]*>', page)
    assert box
    assert ("checked" in box[0]) is personal
    assert 'name="share_factor"' not in page


def test_box_changes_an_expense_both_ways(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add()}"
    logged_in.post(url, data=form | PERSONAL)
    assert expenses(engine) == [("20.00", "20.00", "Eurospin")]
    logged_in.post(url, data=form)
    assert expenses(engine) == [("20.00", "12.80", "Eurospin")]


def test_changing_the_payer_keeps_personal(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add(share_factor=Decimal(1))}"
    logged_in.post(url, data=form | PERSONAL | {"person": OTHER})
    assert expenses(engine) == [("20.00", "0.00", "Eurospin")]
    assert balance(engine) == 0


def test_editing_a_shared_expense_keeps_its_factor(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add(share_factor=Decimal('0.25'))}"
    logged_in.post(url, data=form | {"description": "Coop"})
    assert expenses(engine) == [("20.00", "5.00", "Coop")]


def test_subcategory_must_be_chosen(logged_in, engine, form):
    page = logged_in.get("/admin/expense/create").text
    assert re.search(r'<option selected value="__None">', page)
    response = logged_in.post("/admin/expense/create", data=form | {"subcategory": "__None"})
    assert response.status_code == 400
    assert expenses(engine) == []


def test_category_factor_is_mandatory(logged_in, engine):
    data = {"name": "Animali", "emoji": "", "share_factor": ""}
    assert logged_in.post("/admin/category/create", data=data).status_code == 400
    with Session(engine) as session:
        assert not session.scalars(select(Category).filter_by(name="Animali")).all()


@pytest.mark.parametrize(
    "bad", [{"amount": "0"}, {"person": "Anna"}, {"description": ""}, {"description": " "}]
)
def test_invalid_expense_refused(logged_in, engine, form, bad):
    logged_in.post("/admin/expense/create", data=form | bad)
    assert expenses(engine) == []


def test_editing_an_old_expense_requires_a_description(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add(description='')}"
    response = logged_in.post(url, data=form | {"amount": "30.00", "description": ""})
    assert response.status_code == 400
    assert expenses(engine) == [("20.00", "12.80", "")]
    logged_in.post(url, data=form | {"amount": "30.00"})
    assert expenses(engine) == [("30.00", "19.19", "Eurospin")]


def test_can_delete_expense(logged_in, engine, add):
    logged_in.delete(f"/admin/expense/delete?pks={add()}")
    assert expenses(engine) == []


def test_lists_and_details_open(logged_in, add):
    pages = [f"/admin/{t}/list" for t in ("expense", "settlement", "category", "subcategory")]
    for page in [*pages, f"/admin/expense/details/{add()}"]:
        assert logged_in.get(page).status_code == 200, page
    assert "Eurospin" in logged_in.get("/admin/expense/list?search=eurosp").text
    assert "Eurospin" not in logged_in.get("/admin/expense/list?search=xyz").text


def test_other_tables_can_be_edited(logged_in, engine):
    logged_in.post(
        "/admin/settlement/create",
        data={
            "occurred_on": "2026-12-26",
            "amount": "5.00",
            "person": OTHER,
        },
    )
    logged_in.post(
        "/admin/category/create", data={"name": "Animali", "emoji": "🐈", "share_factor": "0.5"}
    )
    with Session(engine) as session:
        category = find_by_name(session, Category, "Animali")
        assert session.scalars(select(Settlement)).one().person == OTHER
    logged_in.post(
        "/admin/subcategory/create",
        data={"name": "Veterinario", "emoji": "", "category": str(category.id)},
    )
    with Session(engine) as session:
        assert find_by_name(session, Subcategory, "Veterinario")
