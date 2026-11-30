"""Admin console API. Every route requires admin or super_admin. Role changes, and any change to another
admin, require super_admin. Nobody can change their own status or role. Every change is audited."""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.api.deps import DB, ClientDep, JobsDep, Principal, SettingsDep, require_role
from app.core.errors import Conflict, Forbidden, NotFound
from app.db.base import utcnow
from app.models import AuditLog, Invite, MailboxStatus, OutgoingMessage, Role, SendStatus, User, UserSession, UserStatus
from app.repositories import site_settings
from app.repositories.audit import AuditRepository
from app.repositories.invites import InviteRepository, invite_state
from app.repositories.sessions import SessionRepository
from app.repositories.users import UserRepository
from app.schemas.user import UserListOut, UserOut

AdminDep = Annotated[Principal, Depends(require_role(Role.ADMIN, Role.SUPER_ADMIN))]
SuperAdminDep = Annotated[Principal, Depends(require_role(Role.SUPER_ADMIN))]
router = APIRouter(prefix="/admin", tags=["admin"],
                   dependencies=[Depends(require_role(Role.ADMIN, Role.SUPER_ADMIN))])


async def _counts(db: DB, column: Any, *where: Any) -> dict[str, int]:
    rows = await db.execute(select(column, func.count()).where(*where).group_by(column))
    return {str(k): v for k, v in rows.all()}


def _recipient_total() -> Any:
    return func.coalesce(func.sum(func.jsonb_array_length(OutgoingMessage.recipients)), 0)


class StatsOut(BaseModel):
    users_by_status: dict[str, int]
    mailboxes_by_status: dict[str, int]
    sends_24h: dict[str, int]
    recipients_24h: int
    signups_7d: int
    active_sessions: int


@router.get("/stats", response_model=StatsOut)
async def stats(db: DB) -> StatsOut:
    now = utcnow()
    day = now - timedelta(days=1)
    return StatsOut(
        users_by_status=await _counts(db, User.status),
        mailboxes_by_status=await _counts(db, User.mailbox_status, User.status != UserStatus.DELETED),
        sends_24h=await _counts(db, OutgoingMessage.status, OutgoingMessage.created_at >= day),
        recipients_24h=await db.scalar(select(_recipient_total()).where(
            OutgoingMessage.created_at >= day, OutgoingMessage.status == SendStatus.ACCEPTED)) or 0,
        signups_7d=await db.scalar(select(func.count()).select_from(User)
                                   .where(User.created_at >= now - timedelta(days=7))) or 0,
        active_sessions=await db.scalar(select(func.count()).select_from(UserSession).where(
            UserSession.revoked_at.is_(None), UserSession.expires_at > now)) or 0)


@router.get("/users", response_model=UserListOut)
async def list_users(db: DB, q: Annotated[str | None, Query(max_length=100)] = None,
                     limit: Annotated[int, Query(ge=1, le=100)] = 25,
                     offset: Annotated[int, Query(ge=0)] = 0) -> UserListOut:
    users, total = await UserRepository(db).search(q, limit, offset)
    return UserListOut(items=[UserOut.model_validate(u) for u in users], total=total)


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    ip: str | None
    user_agent: str | None
    created_at: datetime
    last_seen_at: datetime


class AdminUserOut(UserOut):
    mailbox_error: str | None
    last_login_at: datetime | None
    sessions: list[SessionOut]
    sent_today: int


async def _user(db: DB, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if not user:
        raise NotFound("User not found.")
    return user


@router.get("/users/{user_id}", response_model=AdminUserOut)
async def get_user(user_id: uuid.UUID, db: DB) -> AdminUserOut:
    user = await _user(db, user_id)
    sessions = await SessionRepository(db).list_active(user.id)
    sent = await db.scalar(select(_recipient_total()).where(
        OutgoingMessage.user_id == user.id, OutgoingMessage.created_at >= utcnow() - timedelta(days=1),
        OutgoingMessage.status.in_([SendStatus.QUEUED, SendStatus.ACCEPTED])))
    return AdminUserOut.model_validate({**UserOut.model_validate(user).model_dump(),
                                        "mailbox_error": user.mailbox_error, "last_login_at": user.last_login_at,
                                        "sessions": [SessionOut.model_validate(s) for s in sessions],
                                        "sent_today": sent or 0})


class AdminUserUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["active", "suspended"] | None = None
    role: Literal["user", "admin", "super_admin"] | None = None
    # shortcut: a soft quota shown in the UI. Dovecot enforces nothing until its quota plugin is configured.
    mailbox_quota_mb: int | None = Field(None, ge=0, le=1_000_000)
    daily_send_limit: int | None = Field(None, ge=0, le=100_000)
    sending_disabled: bool | None = None
    reason: str = Field("", max_length=255)


@router.patch("/users/{user_id}", response_model=AdminUserOut)
async def update_user(user_id: uuid.UUID, body: AdminUserUpdateIn, admin: AdminDep, db: DB, jobs: JobsDep,
                      client: ClientDep) -> AdminUserOut:
    user = await _user(db, user_id)
    changes = body.model_dump(exclude_unset=True, exclude={"reason"})
    acting_super = admin.user.role == Role.SUPER_ADMIN
    if user.id == admin.user.id and ({"status", "role"} & changes.keys()):
        raise Forbidden("You can't change your own status or role.", code="self_change")
    if user.role != Role.USER and user.id != admin.user.id and not acting_super:
        raise Forbidden("Only a super admin can change another admin.", code="super_admin_required")
    if "role" in changes and not acting_super:
        raise Forbidden("Only a super admin can change roles.", code="super_admin_required")
    if user.status == UserStatus.DELETED:
        raise Conflict("This account was deleted.", code="account_deleted")
    if changes.get("status") and user.status == UserStatus.PENDING_VERIFICATION:
        raise Conflict("This account hasn't verified its email yet.", code="not_verified")
    if changes.get("role") is None:
        changes.pop("role", None)  # role is never null
    if changes.get("sending_disabled") is None:
        changes.pop("sending_disabled", None)

    audit = AuditRepository(db)
    meta = {"actor": admin.user.id, "ip": client.ip, "user_agent": client.user_agent, "target_type": "user",
            "target_id": str(user.id), "reason": body.reason}
    new_status = changes.pop("status", None)
    if new_status == UserStatus.SUSPENDED and user.status == UserStatus.ACTIVE:
        user.status = UserStatus.SUSPENDED
        await SessionRepository(db).revoke_all(user.id, "suspended")
        audit.record("admin.user_suspended", **meta)
    elif new_status == UserStatus.ACTIVE and user.status == UserStatus.SUSPENDED:
        user.status = UserStatus.ACTIVE
        audit.record("admin.user_unsuspended", **meta)
    else:
        new_status = None  # no change
    for field, value in changes.items():
        if getattr(user, field) != value:
            audit.record(f"admin.user_{field}_changed", old=getattr(user, field), new=value, **meta)
            setattr(user, field, value)
    # suspended before the mailbox existed: there's no hash to restore, so provision it now
    reprovision = (new_status == UserStatus.ACTIVE and user.mailbox_status == MailboxStatus.DISABLED
                   and user.mailbox_external_id is None)
    if reprovision:
        user.mailbox_status = MailboxStatus.NOT_PROVISIONED
    await db.commit()
    # Mailbox changes run in the worker after the commit: they write to MariaDB and are retried there.
    if new_status == UserStatus.SUSPENDED:
        jobs.disable_mailbox(user.id)
    elif reprovision:
        jobs.provision_mailbox(user.id)
    elif new_status == UserStatus.ACTIVE:
        jobs.enable_mailbox(user.id)
    return await get_user(user.id, db)


@router.post("/users/{user_id}/retry-provisioning", status_code=status.HTTP_202_ACCEPTED)
async def retry_provisioning(user_id: uuid.UUID, admin: AdminDep, db: DB, jobs: JobsDep, client: ClientDep) -> dict:
    user = await _user(db, user_id)
    if user.status != UserStatus.ACTIVE or user.mailbox_status not in (MailboxStatus.FAILED,
                                                                       MailboxStatus.NOT_PROVISIONED):
        raise Conflict("Only an active account whose mailbox failed can be retried.", code="not_retryable")
    user.mailbox_status, user.mailbox_error = MailboxStatus.PENDING, None
    AuditRepository(db).record("admin.provisioning_retried", actor=admin.user.id, ip=client.ip,
                               user_agent=client.user_agent, target_type="user", target_id=str(user.id))
    await db.commit()
    jobs.provision_mailbox(user.id)
    return {"mailbox_status": user.mailbox_status}


@router.post("/users/{user_id}/revoke-sessions", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_sessions(user_id: uuid.UUID, admin: AdminDep, db: DB, client: ClientDep) -> Response:
    user = await _user(db, user_id)
    if user.role != Role.USER and admin.user.role != Role.SUPER_ADMIN and user.id != admin.user.id:
        raise Forbidden("Only a super admin can change another admin.", code="super_admin_required")
    await SessionRepository(db).revoke_all(user.id, "admin_revoked")
    AuditRepository(db).record("admin.sessions_revoked", actor=admin.user.id, ip=client.ip,
                               user_agent=client.user_agent, target_type="user", target_id=str(user.id))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    action: str
    actor_user_id: uuid.UUID | None
    actor_email: str | None = None
    target_type: str | None
    target_id: str | None
    ip: str | None
    user_agent: str | None
    meta: dict[str, Any]
    created_at: datetime


class AuditPage(BaseModel):
    items: list[AuditOut]
    total: int


@router.get("/audit", response_model=AuditPage)
async def audit_log(db: DB, user_id: uuid.UUID | None = None,
                    action: Annotated[str | None, Query(max_length=64)] = None,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50,
                    offset: Annotated[int, Query(ge=0)] = 0) -> AuditPage:
    stmt = select(AuditLog, User.email).outerjoin(User, User.id == AuditLog.actor_user_id)
    if user_id:
        stmt = stmt.where((AuditLog.actor_user_id == user_id) | (AuditLog.target_id == str(user_id)))
    if action:
        stmt = stmt.where(AuditLog.action.startswith(action))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await db.execute(stmt.order_by(AuditLog.id.desc()).limit(limit).offset(offset))
    items = [AuditOut.model_validate(log).model_copy(update={"actor_email": email}) for log, email in rows.all()]
    return AuditPage(items=items, total=total)


class SenderOut(BaseModel):
    user_id: uuid.UUID
    email: str
    sending_disabled: bool
    messages: int
    recipients: int
    failed: int


class AbuseOut(BaseModel):
    top_senders: list[SenderOut]
    failed_logins_24h: int
    recent_failures: list[dict[str, Any]]


@router.get("/abuse", response_model=AbuseOut)
async def abuse(db: DB, hours: Annotated[int, Query(ge=1, le=168)] = 24) -> AbuseOut:
    """Who is sending the most, and what is failing: the first place to look after a Brevo complaint."""
    since = utcnow() - timedelta(hours=hours)
    recipients = _recipient_total()
    failed = func.count().filter(OutgoingMessage.status == SendStatus.FAILED)
    rows = await db.execute(
        select(User.id, User.email, User.sending_disabled, func.count(), recipients, failed)
        .join(User, User.id == OutgoingMessage.user_id)
        .where(OutgoingMessage.created_at >= since, OutgoingMessage.status != SendStatus.CANCELLED)
        .group_by(User.id).order_by(recipients.desc()).limit(20))
    failures = await db.execute(
        select(OutgoingMessage.created_at, User.email, OutgoingMessage.error, OutgoingMessage.recipients)
        .join(User, User.id == OutgoingMessage.user_id)
        .where(OutgoingMessage.created_at >= since, OutgoingMessage.status == SendStatus.FAILED)
        .order_by(OutgoingMessage.created_at.desc()).limit(20))
    return AbuseOut(
        top_senders=[SenderOut(user_id=r[0], email=r[1], sending_disabled=r[2], messages=r[3], recipients=r[4],
                               failed=r[5]) for r in rows.all()],
        failed_logins_24h=await db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.action == "login.failed", AuditLog.created_at >= utcnow() - timedelta(days=1))) or 0,
        recent_failures=[{"at": r[0], "sender": r[1], "error": r[2], "recipients": len(r[3])}
                         for r in failures.all()])


# ---------- invites (REGISTRATION_MODE=invite) ----------

class InviteIn(BaseModel):
    note: str = Field("", max_length=120)  # who it's for; shown only to admins
    expires_days: int | None = Field(None, ge=1, le=30)


class InviteOut(BaseModel):
    id: uuid.UUID
    note: str
    state: Literal["active", "used", "expired", "revoked"]
    created_at: datetime
    expires_at: datetime
    created_by_email: str | None
    used_by_email: str | None
    used_at: datetime | None


class InviteCreatedOut(InviteOut):
    link: str  # the only time the token is shown; it isn't stored


class InviteListOut(BaseModel):
    mode: str
    items: list[InviteOut]


async def _invite_outs(db: DB, invites: Sequence[Invite]) -> list[InviteOut]:
    ids = {i for inv in invites for i in (inv.created_by, inv.used_by) if i}  # one lookup for the whole page
    emails = dict((await db.execute(select(User.id, User.email).where(User.id.in_(ids)))).all()) if ids else {}
    return [InviteOut(id=inv.id, note=inv.note, state=invite_state(inv), created_at=inv.created_at,
                      expires_at=inv.expires_at, created_by_email=emails.get(inv.created_by),
                      used_by_email=emails.get(inv.used_by), used_at=inv.used_at) for inv in invites]


@router.get("/invites", response_model=InviteListOut)
async def list_invites(db: DB, settings: SettingsDep) -> InviteListOut:
    invites = (await db.execute(select(Invite).order_by(Invite.created_at.desc()).limit(200))).scalars().all()
    mode = "closed" if settings.registration_mode == "closed" else await site_settings.get(
        db, site_settings.REGISTRATION_MODE, settings.registration_mode)
    return InviteListOut(mode=mode, items=await _invite_outs(db, invites))


class RegistrationIn(BaseModel):
    mode: Literal["open", "invite"]


@router.put("/registration")
async def set_registration_mode(body: RegistrationIn, admin: SuperAdminDep, db: DB, settings: SettingsDep,
                                client: ClientDep) -> dict[str, str]:
    """Switches sign-up between open and invite-only. Overrides REGISTRATION_MODE until changed again."""
    old = await site_settings.get(db, site_settings.REGISTRATION_MODE, settings.registration_mode)
    await site_settings.put(db, site_settings.REGISTRATION_MODE, body.mode)
    AuditRepository(db).record("admin.registration_mode_changed", actor=admin.user.id, ip=client.ip,
                               user_agent=client.user_agent, old=old, new=body.mode)
    await db.commit()
    return {"mode": body.mode}


@router.post("/invites", response_model=InviteCreatedOut, status_code=status.HTTP_201_CREATED)
async def create_invite(body: InviteIn, admin: AdminDep, db: DB, settings: SettingsDep,
                        client: ClientDep) -> InviteCreatedOut:
    days = body.expires_days or settings.invite_ttl_days
    invite, raw = InviteRepository(db).create(admin.user.id, body.note.strip(), timedelta(days=days))
    await db.flush()
    AuditRepository(db).record("admin.invite_created", actor=admin.user.id, ip=client.ip,
                               user_agent=client.user_agent, target_type="invite", target_id=str(invite.id),
                               note=invite.note, expires_days=days)
    await db.commit()
    await db.refresh(invite)
    [out] = await _invite_outs(db, [invite])
    return InviteCreatedOut(**out.model_dump(), link=f"{settings.frontend_url}/signup?invite={raw}")


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(invite_id: uuid.UUID, admin: AdminDep, db: DB, client: ClientDep) -> Response:
    invite = await db.get(Invite, invite_id, with_for_update=True)
    if invite is None:
        raise NotFound("Invite not found.", code="invite_not_found")
    if invite.used_at:
        raise Conflict("This invite was already used.", code="invite_used")
    if invite.revoked_at is None:
        invite.revoked_at = utcnow()
        AuditRepository(db).record("admin.invite_revoked", actor=admin.user.id, ip=client.ip,
                                   user_agent=client.user_agent, target_type="invite", target_id=str(invite.id))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
