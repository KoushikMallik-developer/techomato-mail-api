"""Inbox rules: the matching (no server needed), the API, and a real run against Dovecot."""

import imaplib
import time
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.imap.protocol import mailbox_arg
from app.models import MailRule, RuleCursor, User
from app.provisioning.imap import master_login
from app.services import rules as rules_service
from app.services.rules import condition_met, matches
from app.worker.tasks import _apply_rules, _with_db
from tests.conftest import FakeJobs, FakeOutbox
from tests.test_mail import append, make, page

MSG = {"subject": "Invoice #42", "from": [{"name": "Ana Lopez", "email": "ana@acme.com"}], "to": [], "cc": [],
       "size": 3000, "has_attachments": True}


def test_each_kind_of_condition() -> None:
    def hit(field: str, value: str = "", negate: bool = False) -> bool:
        return condition_met({"field": field, "value": value, "negate": negate}, MSG, lambda: "Please pay today")

    assert hit("from", "ACME.com") and hit("from", "lópez".replace("ó", "o")) and not hit("from", "bob")
    assert hit("subject", "invoice") and not hit("subject", "receipt")
    assert hit("body", "pay today") and not hit("body", "refund")
    assert hit("has_attachment") and hit("larger_than", "2") and not hit("larger_than", "3")
    assert hit("smaller_than", "4") and not hit("smaller_than", "2")
    assert hit("from", "bob", negate=True) and not hit("from", "ana", negate=True)


def test_all_or_any_condition() -> None:
    both = [{"field": "from", "value": "ana"}, {"field": "subject", "value": "receipt"}]
    assert not matches(MailRule(conditions=both, match_any=False), MSG, lambda: "")
    assert matches(MailRule(conditions=both, match_any=True), MSG, lambda: "")


def rule(**over: object) -> dict:
    return {"name": "Acme", "conditions": [{"field": "from", "value": "acme.com"}],
            "actions": [{"type": "mark_read"}], **over}


async def test_rule_validation(client: AsyncClient, mailbox: str) -> None:
    bad = [rule(conditions=[]), rule(actions=[]), rule(name=" "),
           rule(conditions=[{"field": "subject", "value": ""}]),
           rule(conditions=[{"field": "larger_than", "value": "abc"}]),
           rule(actions=[{"type": "move"}]), rule(actions=[{"type": "copy", "folder": "INBOX"}])]
    for body in bad:
        assert (await client.post("/api/v1/rules", json=body)).status_code == 422, body
    r = await client.post("/api/v1/rules", json=rule(actions=[{"type": "move", "folder": "Nope"}]))
    assert r.status_code == 400 and r.json()["error"]["code"] == "folder_not_found"


async def test_rule_lifecycle_and_privacy(client: AsyncClient, mailbox: str) -> None:
    await client.post("/api/v1/mail/folders", json={"name": "Clients"})
    move = [{"type": "move", "folder": "Clients"}]
    a = (await client.post("/api/v1/rules", json=rule(name="A", actions=move))).json()
    b = (await client.post("/api/v1/rules", json=rule(name="B"))).json()
    assert [r["name"] for r in (await client.get("/api/v1/rules")).json()] == ["A", "B"]
    assert (await client.post("/api/v1/rules/order", json={"ids": [b["id"], a["id"]]})).status_code == 204
    assert [r["name"] for r in (await client.get("/api/v1/rules")).json()] == ["B", "A"]
    r = await client.put(f"/api/v1/rules/{a['id']}", json=rule(name="A2", enabled=False))
    assert r.status_code == 200 and r.json()["name"] == "A2" and r.json()["enabled"] is False
    assert (await client.delete(f"/api/v1/rules/{b['id']}")).status_code == 204
    assert (await client.delete(f"/api/v1/rules/{uuid.uuid4()}")).status_code == 404


async def test_rules_follow_a_renamed_folder_and_stop_at_a_deleted_one(client: AsyncClient, mailbox: str) -> None:
    await client.post("/api/v1/mail/folders", json={"name": "Clients"})
    made = (await client.post("/api/v1/rules", json=rule(actions=[{"type": "move", "folder": "Clients"}]))).json()
    await client.patch("/api/v1/mail/folders", json={"name": "Clients", "new_name": "Customers"})
    got = (await client.get("/api/v1/rules")).json()[0]
    assert got["actions"][0]["folder"] == "Customers" and got["enabled"]
    await client.delete("/api/v1/mail/folders", params={"name": "Customers"})
    assert (await client.get("/api/v1/rules")).json()[0]["enabled"] is False
    assert made["id"] == got["id"]


async def test_subfolders(client: AsyncClient, mailbox: str) -> None:
    await client.post("/api/v1/mail/folders", json={"name": "Clients"})
    delimiter = next(f["delimiter"] for f in (await client.get("/api/v1/mail/folders")).json()["folders"]
                     if f["delimiter"])
    sub = f"Clients{delimiter}Acme"
    assert (await client.post("/api/v1/mail/folders", json={"name": sub})).status_code == 201
    r = await client.post("/api/v1/mail/folders", json={"name": f"Nowhere{delimiter}Acme"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "folder_not_found"
    r = await client.post("/api/v1/mail/folders", json={"name": f"Sent{delimiter}Acme"})
    assert r.status_code == 400  # system folders hold no subfolders
    r = await client.delete("/api/v1/mail/folders", params={"name": "Clients"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "folder_has_children"
    r = await client.patch("/api/v1/mail/folders", json={"name": "Clients", "new_name": f"{sub}{delimiter}Inner"})
    assert r.status_code == 400  # not into itself
    r = await client.patch("/api/v1/mail/folders", json={"name": "Clients", "new_name": "Customers"})
    assert r.status_code == 204
    names = [f["name"] for f in (await client.get("/api/v1/mail/folders")).json()["folders"]]
    assert f"Customers{delimiter}Acme" in names  # the branch moved together


async def test_run_now_is_queued(client: AsyncClient, mailbox: str, jobs: FakeJobs) -> None:
    assert (await client.post("/api/v1/rules/run")).status_code == 202
    assert jobs.calls[-1][0] == "run_rules"


async def test_run_now_is_limited(client: AsyncClient, mailbox: str) -> None:
    for _ in range(6):
        assert (await client.post("/api/v1/rules/run")).status_code == 202
    assert (await client.post("/api/v1/rules/run")).status_code == 429


async def test_rules_sort_new_mail_but_never_old_mail(client: AsyncClient, mailbox: str, outbox: FakeOutbox) -> None:
    append(mailbox, "INBOX", make(subject="Old invoice", sender="Acme <billing@acme.com>"))
    await client.post("/api/v1/mail/folders", json={"name": "Clients"})
    body = rule(conditions=[{"field": "from", "value": "acme.com"}],
                actions=[{"type": "mark_read"}, {"type": "flag"}, {"type": "move", "folder": "Clients"}])
    assert (await client.post("/api/v1/rules", json=body)).status_code == 201
    append(mailbox, "INBOX", make(subject="New invoice", sender="Acme <billing@acme.com>"))
    append(mailbox, "INBOX", make(subject="Lunch?", sender="Bob <bob@example.org>"))
    async with SessionLocal() as db:
        user_id = (await db.execute(select(User.id).where(User.email == mailbox))).scalar_one()
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 1
    inbox = [m["subject"] for m in (await page(client))["messages"]]
    assert sorted(inbox) == ["Lunch?", "Old invoice"]  # the old one was there before the rule: left alone
    moved = (await page(client, "Clients"))["messages"]
    assert [m["subject"] for m in moved] == ["New invoice"] and moved[0]["seen"] and moved[0]["flagged"]
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 0  # nothing is handled twice
    async with SessionLocal() as db:
        assert (await db.get(RuleCursor, user_id)).last_uid >= 3


async def test_run_now_covers_old_mail_and_a_stop_rule_ends_the_chain(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make(subject="Quarterly invoice", sender="Acme <billing@acme.com>"))
    await client.post("/api/v1/mail/folders", json={"name": "A"})
    await client.post("/api/v1/mail/folders", json={"name": "B"})
    first = rule(name="first", stop=True, conditions=[{"field": "subject", "value": "invoice"}],
                 actions=[{"type": "copy", "folder": "A"}])
    second = rule(name="second", conditions=[{"field": "subject", "value": "invoice"}],
                  actions=[{"type": "move", "folder": "B"}])
    for body in (first, second):
        await client.post("/api/v1/rules", json=body)
    async with SessionLocal() as db:
        user_id = (await db.execute(select(User.id).where(User.email == mailbox))).scalar_one()
    await _with_db(lambda db: _apply_rules(db, user_id, True))
    assert len((await page(client, "A"))["messages"]) == 1  # copied
    assert len((await page(client))["messages"]) == 1  # stopped: the second rule never moved it
    assert (await page(client, "B"))["messages"] == []


async def _user_id(mailbox: str) -> uuid.UUID:
    async with SessionLocal() as db:
        return (await db.execute(select(User.id).where(User.email == mailbox))).scalar_one()


async def _sorting_rule(client: AsyncClient) -> None:
    await client.post("/api/v1/mail/folders", json={"name": "Clients"})
    body = rule(conditions=[{"field": "from", "value": "acme.com"}], actions=[{"type": "move", "folder": "Clients"}])
    assert (await client.post("/api/v1/rules", json=body)).status_code == 201


async def test_one_failing_message_does_not_stop_the_rest(client: AsyncClient, mailbox: str, monkeypatch) -> None:  # noqa: ANN001
    await _sorting_rule(client)
    for subject in ("Bad", "Good"):
        append(mailbox, "INBOX", make(subject=subject, sender="Acme <billing@acme.com>"))
    real = rules_service._apply_to

    def flaky(conn, rules, msg, folders, trash):  # noqa: ANN001, ANN202
        if msg["subject"] == "Bad":
            raise imaplib.IMAP4.error("COPY failed")
        return real(conn, rules, msg, folders, trash)
    monkeypatch.setattr(rules_service, "_apply_to", flaky)
    user_id = await _user_id(mailbox)
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 1
    assert [m["subject"] for m in (await page(client, "Clients"))["messages"]] == ["Good"]
    assert [m["subject"] for m in (await page(client))["messages"]] == ["Bad"]


async def test_a_dropped_connection_fails_the_run_and_the_next_run_sorts_the_mail(
        client: AsyncClient, mailbox: str, monkeypatch) -> None:  # noqa: ANN001
    await _sorting_rule(client)
    for subject in ("One", "Two"):
        append(mailbox, "INBOX", make(subject=subject, sender="Acme <billing@acme.com>"))
    real = rules_service._apply_to

    def dropped(conn, rules, msg, folders, trash):  # noqa: ANN001, ANN202
        raise imaplib.IMAP4.abort("socket error: EOF")
    monkeypatch.setattr(rules_service, "_apply_to", dropped)
    user_id = await _user_id(mailbox)
    with pytest.raises(imaplib.IMAP4.abort):
        await _with_db(lambda db: _apply_rules(db, user_id, False))
    monkeypatch.setattr(rules_service, "_apply_to", real)
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 2


async def test_mail_moved_back_by_hand_is_left_alone_but_run_now_still_sorts_it(client: AsyncClient,
                                                                              mailbox: str) -> None:
    await _sorting_rule(client)
    long_ago = imaplib.Time2Internaldate(time.time() - 5 * 86400)
    conn = master_login(get_settings(), mailbox)
    try:
        assert conn.append(mailbox_arg("INBOX"), None, long_ago,
                           make(subject="Old", sender="Acme <billing@acme.com>"))[0] == "OK"
    finally:
        conn.logout()
    user_id = await _user_id(mailbox)
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 0
    assert [m["subject"] for m in (await page(client))["messages"]] == ["Old"]
    assert await _with_db(lambda db: _apply_rules(db, user_id, True)) == 1


async def test_a_body_rule_reads_the_start_of_each_message(client: AsyncClient, mailbox: str) -> None:
    await client.post("/api/v1/mail/folders", json={"name": "Refunds"})
    body = rule(conditions=[{"field": "body", "value": "refund"}], actions=[{"type": "move", "folder": "Refunds"}])
    assert (await client.post("/api/v1/rules", json=body)).status_code == 201
    append(mailbox, "INBOX", make(subject="Money back", text="Your refund is on its way."))
    append(mailbox, "INBOX", make(subject="Lunch?", text="Noon at the usual place."))
    user_id = await _user_id(mailbox)
    assert await _with_db(lambda db: _apply_rules(db, user_id, False)) == 1
    assert [m["subject"] for m in (await page(client, "Refunds"))["messages"]] == ["Money back"]
    assert [m["subject"] for m in (await page(client))["messages"]] == ["Lunch?"]
