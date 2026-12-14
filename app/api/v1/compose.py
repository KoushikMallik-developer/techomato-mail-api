import asyncio
import contextlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import delete, select

from app.api.deps import DB, JobsDep, PrincipalDep, RedisDep, SettingsDep
from app.api.v1.mail import Mail
from app.core.errors import AppError, NotFound
from app.models import Contact
from app.provisioning.directory import MailboxDirectory, get_mailbox_directory
from app.schemas.compose import ComposeIn, ContactIn, ContactOut, DraftOut, OutgoingOut, UploadOut
from app.schemas.mail import FolderName, MessageSummary
from app.services import rules
from app.services.compose import ComposeService, suggest_contacts
from app.services.mail import folder_delimiter, list_folders

router = APIRouter(tags=["compose"])
# Per API process. Without it, a dozen parallel 25 MB uploads exceed the container's memory and it gets killed.
UPLOAD_SLOTS = asyncio.Semaphore(2)
# A send holds the message several times over (file, MIME, bytes, database copy): two at a time keep 512 MB safe.
MESSAGE_SLOTS = asyncio.Semaphore(2)


def _gate(body: ComposeIn) -> contextlib.AbstractAsyncContextManager:
    """Only messages with files or pasted images are big; text-only drafts and sends must not queue behind them."""
    big = body.uploads or body.forward_attachments or len(body.html) > 500_000
    return MESSAGE_SLOTS if big else contextlib.nullcontext()


def get_compose(p: PrincipalDep, mail: Mail, db: DB, redis: RedisDep, settings: SettingsDep,
                jobs: JobsDep,
                directory: Annotated[MailboxDirectory | None, Depends(get_mailbox_directory)]) -> ComposeService:
    return ComposeService(db, redis, settings, jobs, mail, p.user, directory)


Compose = Annotated[ComposeService, Depends(get_compose)]


@router.post("/mail/attachments", response_model=UploadOut, status_code=status.HTTP_201_CREATED)
async def upload(request: Request, compose: Compose, settings: SettingsDep,
                 filename: Annotated[str, Query(min_length=1, max_length=255)]) -> UploadOut:
    """Raw file bytes in the body (no multipart): Content-Type is the file's type."""
    limit = settings.max_message_size_mb * 1024 * 1024
    if int(request.headers.get("content-length") or 0) > limit:
        raise AppError(f"Attachments can be up to {settings.max_message_size_mb} MB.", code="too_large",
                       status_code=413)
    async with UPLOAD_SLOTS:  # each upload sits in memory (~2x its size); waiting ones aren't read yet
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise AppError(f"Attachments can be up to {settings.max_message_size_mb} MB.", code="too_large",
                               status_code=413)
        row = await compose.upload(filename, request.headers.get("content-type", ""), bytes(data))
    return UploadOut.model_validate(row)


@router.post("/mail/drafts", response_model=DraftOut)
async def save_draft(body: ComposeIn, compose: Compose) -> DraftOut:
    async with _gate(body):
        return await compose.save_draft(body)


@router.delete("/mail/drafts/{uid}", status_code=status.HTTP_204_NO_CONTENT)
async def discard_draft(uid: Annotated[int, Path(ge=1)], folder: Annotated[FolderName, Query()],
                        compose: Compose) -> Response:
    await compose.discard_draft(folder, uid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/mail/send", response_model=OutgoingOut, status_code=status.HTTP_202_ACCEPTED)
async def send(body: ComposeIn, compose: Compose) -> OutgoingOut:
    async with _gate(body):
        return OutgoingOut.model_validate(await compose.send(body))


@router.get("/mail/outbox", response_model=list[OutgoingOut])
async def outbox(compose: Compose, limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[OutgoingOut]:
    return [OutgoingOut.model_validate(r) for r in await compose.recent(limit)]


@router.get("/mail/outbox/{message_id}", response_model=OutgoingOut)
async def outgoing(message_id: uuid.UUID, compose: Compose) -> OutgoingOut:
    return OutgoingOut.model_validate(await compose.get(message_id))


@router.post("/mail/outbox/{message_id}/cancel", response_model=OutgoingOut)
async def cancel(message_id: uuid.UUID, compose: Compose) -> OutgoingOut:
    return OutgoingOut.model_validate(await compose.cancel(message_id))


class Limits(BaseModel):
    sent_today: int
    daily_limit: int
    undo_seconds: int
    max_message_size_mb: int
    max_recipients: int


@router.get("/mail/limits", response_model=Limits)
async def limits(compose: Compose, p: PrincipalDep, settings: SettingsDep) -> Limits:
    return Limits(sent_today=await compose.sent_today(),
                  daily_limit=settings.daily_send_limit if p.user.daily_send_limit is None else p.user.daily_send_limit,
                  undo_seconds=settings.undo_send_seconds, max_message_size_mb=settings.max_message_size_mb,
                  max_recipients=settings.max_recipients)


# ---------- search ----------

class SearchHit(MessageSummary):
    folder: str


class SearchOut(BaseModel):
    messages: list[SearchHit]
    total: int


@router.get("/mail/search", response_model=SearchOut)
async def search(mail: Mail, q: Annotated[str, Query(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")],
                 limit: Annotated[int, Query(ge=1, le=100)] = 50) -> dict:
    return await mail.search(q, limit)


# ---------- labels (custom folders) ----------

class FolderIn(BaseModel):
    name: FolderName


class RenameIn(FolderIn):
    new_name: FolderName


@router.post("/mail/folders", status_code=status.HTTP_201_CREATED)
async def create_folder(body: FolderIn, mail: Mail) -> dict:
    await mail.create_folder(body.name.strip())
    return {"name": body.name.strip()}


async def _delimiter(mail: Mail) -> str | None:
    return folder_delimiter(await mail.run(list_folders, False))


@router.patch("/mail/folders", status_code=status.HTTP_204_NO_CONTENT)
async def rename_folder(body: RenameIn, mail: Mail, p: PrincipalDep, db: DB) -> Response:
    delimiter = await _delimiter(mail)
    await mail.rename_folder(body.name, body.new_name.strip())
    await rules.retarget(db, p.user.id, body.name, body.new_name.strip(), delimiter)  # rules follow the folder
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/mail/folders", status_code=status.HTTP_204_NO_CONTENT)
async def delete_folder(name: Annotated[FolderName, Query()], mail: Mail, p: PrincipalDep, db: DB) -> Response:
    await mail.delete_folder(name)
    await rules.retarget(db, p.user.id, name, None, None)  # rules sending mail there are switched off
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/mail/folders/empty")
async def empty_folder(body: FolderIn, mail: Mail) -> dict:
    return {"deleted": await mail.empty_folder(body.name)}


# ---------- contacts ----------

@router.get("/contacts", response_model=list[ContactOut])
async def contacts(p: PrincipalDep, db: DB, q: Annotated[str, Query(max_length=100)] = "",
                   limit: Annotated[int, Query(ge=1, le=500)] = 8) -> list[ContactOut]:
    return [ContactOut.model_validate(c) for c in await suggest_contacts(db, p.user.id, q, limit)]


@router.post("/contacts", response_model=ContactOut, status_code=status.HTTP_201_CREATED)
async def add_contact(body: ContactIn, p: PrincipalDep, db: DB) -> ContactOut:
    email = body.email.lower()
    contact = (await db.execute(select(Contact).where(Contact.user_id == p.user.id,
                                                      Contact.email == email))).scalar_one_or_none()
    if contact:
        contact.name = body.name or contact.name
    else:
        contact = Contact(user_id=p.user.id, email=email, name=body.name, times_used=0)
        db.add(contact)
    await db.commit()
    return ContactOut.model_validate(contact)


@router.delete("/contacts/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_contact(contact_id: uuid.UUID, p: PrincipalDep, db: DB) -> Response:
    result = await db.execute(delete(Contact).where(Contact.id == contact_id, Contact.user_id == p.user.id))
    await db.commit()
    if not result.rowcount:
        raise NotFound("Contact not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
