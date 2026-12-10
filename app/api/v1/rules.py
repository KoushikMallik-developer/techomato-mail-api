"""Inbox rules: the user's own list of "when mail like this arrives, do that". Run by the worker."""

import uuid

from fastapi import APIRouter, Response, status
from sqlalchemy import func, select

from app.api.deps import DB, JobsDep, PrincipalDep, RedisDep
from app.api.v1.mail import Mail
from app.core import rate_limit
from app.core.errors import AppError, NotFound
from app.models import MailRule, RuleCursor
from app.schemas.rules import OrderIn, RuleIn, RuleOut
from app.services import rules as rules_service
from app.services.mail import list_folders

router = APIRouter(prefix="/rules", tags=["rules"])
MAX_RULES = 50
RUNS_PER_HOUR = 6


async def _own(db: DB, p: PrincipalDep, rule_id: uuid.UUID) -> MailRule:
    rule = await db.get(MailRule, rule_id)
    if rule is None or rule.user_id != p.user.id:
        raise NotFound("Rule not found.")
    return rule


async def _check_folders(mail: Mail, body: RuleIn) -> None:
    wanted = {a.folder for a in body.actions if a.folder}
    if wanted:
        have = {f["name"] for f in await mail.run(list_folders, False)}
        if missing := sorted(wanted - have):
            raise AppError(f"The folder “{missing[0]}” doesn't exist.", code="folder_not_found")


@router.get("", response_model=list[RuleOut])
async def list_rules(p: PrincipalDep, db: DB) -> list[MailRule]:
    q = select(MailRule).where(MailRule.user_id == p.user.id).order_by(MailRule.position, MailRule.created_at)
    return list((await db.execute(q)).scalars())


@router.post("", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
async def create_rule(body: RuleIn, p: PrincipalDep, db: DB, mail: Mail) -> MailRule:
    count = await db.scalar(select(func.count()).select_from(MailRule).where(MailRule.user_id == p.user.id)) or 0
    if count >= MAX_RULES:
        raise AppError(f"You can have up to {MAX_RULES} rules.", code="too_many_rules")
    await _check_folders(mail, body)
    rule = MailRule(user_id=p.user.id, position=count, **body.model_dump())
    db.add(rule)
    cursor = await db.get(RuleCursor, p.user.id)
    if cursor is None or count == 0:  # a first rule applies to mail that arrives from now on, never to old mail
        validity, next_uid = await mail.run(rules_service.inbox_state)
        if cursor is None:
            db.add(RuleCursor(user_id=p.user.id, uidvalidity=validity, last_uid=next_uid - 1))
        else:
            cursor.uidvalidity, cursor.last_uid = validity, next_uid - 1
    await db.commit()
    return rule


@router.put("/{rule_id}", response_model=RuleOut)
async def update_rule(rule_id: uuid.UUID, body: RuleIn, p: PrincipalDep, db: DB, mail: Mail) -> MailRule:
    rule = await _own(db, p, rule_id)
    await _check_folders(mail, body)
    for key, value in body.model_dump().items():
        setattr(rule, key, value)
    await db.commit()
    return rule


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(rule_id: uuid.UUID, p: PrincipalDep, db: DB) -> Response:
    await db.delete(await _own(db, p, rule_id))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/order", status_code=status.HTTP_204_NO_CONTENT)
async def reorder(body: OrderIn, p: PrincipalDep, db: DB) -> Response:
    await rules_service.reorder(db, p.user.id, body.ids)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
async def run_now(p: PrincipalDep, jobs: JobsDep, mail: Mail, redis: RedisDep) -> dict[str, bool]:
    """Outlook's "Run rules now": every enabled rule over the mail already in the Inbox."""
    del mail  # only to refuse while the mailbox is still being set up
    await rate_limit.hit(redis, f"rules-run:{p.user.id}", RUNS_PER_HOUR, 3600)  # each run scans the whole Inbox
    jobs.run_rules(p.user.id)
    return {"queued": True}


