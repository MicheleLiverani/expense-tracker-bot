import re

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from expense_bot.admin import create_app
from expense_bot.db import PERSON_A, PERSON_B, Category, Expense, Settlement, Subcategory


@pytest.fixture
def client(settings, engine):
    return TestClient(create_app(settings, engine), raise_server_exceptions=False)


def login(client, password="admin-password"):
    return client.post(
        "/admin/login",
        data={"username": "admin", "password": password},
        follow_redirects=False,
    )


@pytest.fixture
def logged_in(client):
    login(client)
    return client


@pytest.fixture
def form(engine):
    with Session(engine) as session:
        sub = session.scalars(select(Subcategory).filter_by(name="Supermercato")).one()
        return {
            "kind": "shared",
            "occurred_on": "2026-12-26",
            "description": "",
            "amount": "20.00",
            "currency": "EUR",
            "person": str(PERSON_A),
            "subcategory": str(sub.id),
            "save": "Save",
        }


def expenses(engine):
    with Session(engine) as session:
        return [
            (str(e.amount), str(e.share_a), e.description) for e in session.scalars(select(Expense))
        ]


@pytest.mark.parametrize("page", ["/admin/", "/admin/expense/list", "/admin/expense/create"])
def test_requires_login(client, page):
    response = client.get(page, follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    assert response.headers["location"].endswith("/admin/login")


def test_wrong_password_refused(client):
    assert login(client, "wrong").status_code == 400
    assert client.get("/admin/expense/list", follow_redirects=False).is_redirect


def test_session_cookie_is_protected(client):
    cookie = login(client).headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie


def test_create_expense_computes_shares(logged_in, engine, form):
    page = logged_in.get("/admin/expense/create").text
    assert re.search(r"<option[^>]*>Supermercato</option>", page)
    assert re.search(r"<option[^>]*>Bruno</option>", page)
    assert 'name="share_a"' not in page
    response = logged_in.post("/admin/expense/create", data=form, follow_redirects=False)
    assert response.is_redirect, response.text
    assert expenses(engine) == [("20.00", "12.80", "")]


def test_edit_expense_recomputes(logged_in, engine, form, add):
    url = f"/admin/expense/edit/{add()}"
    assert "Eurospin" in logged_in.get(url).text
    logged_in.post(url, data=form | {"amount": "30.00", "description": "Coop"})
    assert expenses(engine) == [("30.00", "19.19", "Coop")]


@pytest.mark.parametrize(
    "bad", [{"amount": "0"}, {"kind": "other"}, {"person": "9"}, {"currency": "euro"}]
)
def test_invalid_expense_refused(logged_in, engine, form, bad):
    logged_in.post("/admin/expense/create", data=form | bad)
    assert expenses(engine) == []


def test_can_delete_expense(logged_in, engine, add):
    logged_in.delete(f"/admin/expense/delete?pks={add()}")
    assert expenses(engine) == []


def test_lists_and_details_open(logged_in, add):
    pages = [
        f"/admin/{t}/list" for t in ("expense", "settlement", "category", "subcategory", "person")
    ]
    for page in [*pages, f"/admin/expense/details/{add()}"]:
        assert logged_in.get(page).status_code == 200, page
    assert "Eurospin" in logged_in.get("/admin/expense/list?search=eurosp").text
    assert "Eurospin" not in logged_in.get("/admin/expense/list?search=xyz").text


def test_people_are_read_only(logged_in, engine):
    assert "Bruno" in logged_in.get("/admin/person/list").text
    for method, page in (("GET", "create"), ("POST", "create"), ("POST", "edit/1")):
        assert logged_in.request(method, f"/admin/person/{page}").status_code == 403
    assert logged_in.delete("/admin/person/delete?pks=1").status_code == 403


def test_other_tables_can_be_edited(logged_in, engine):
    logged_in.post(
        "/admin/settlement/create",
        data={
            "occurred_on": "2026-12-26",
            "amount": "5.00",
            "currency": "EUR",
            "person": str(PERSON_B),
        },
    )
    logged_in.post(
        "/admin/category/create", data={"name": "Animali", "emoji": "🐈", "share_factor": "0.5"}
    )
    with Session(engine) as session:
        category = session.scalars(select(Category).filter_by(name="Animali")).one()
        assert session.scalars(select(Settlement)).one().person_id == PERSON_B
    logged_in.post(
        "/admin/subcategory/create",
        data={"name": "Veterinario", "emoji": "", "category": str(category.id)},
    )
    with Session(engine) as session:
        assert session.scalars(select(Subcategory).filter_by(name="Veterinario")).one()
