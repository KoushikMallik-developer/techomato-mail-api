from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Path, Query, Response, status

from app.api.deps import PrincipalDep
from app.imap.pool import ImapPool, get_imap_pool
from app.schemas.mail import (
    DeleteOut,
    FlagsIn,
    FolderName,
    FoldersOut,
    MessageDetail,
    MessagePage,
    MoveIn,
    MoveOut,
    SelectionIn,
)
from app.services.mail import MailService

router = APIRouter(prefix="/mail", tags=["mail"])


def get_mail_service(p: PrincipalDep, pool: Annotated[ImapPool, Depends(get_imap_pool)]) -> MailService:
    return MailService(pool, p.user)


Mail = Annotated[MailService, Depends(get_mail_service)]
Folder = Annotated[FolderName, Query()]
Uid = Annotated[int, Path(ge=1)]


@router.get("/folders", response_model=FoldersOut)
async def folders(mail: Mail) -> dict:
    return {"folders": await mail.folders()}


@router.get("/messages", response_model=MessagePage)
async def messages(mail: Mail, folder: Folder, before: Annotated[int | None, Query(ge=1)] = None,
                   limit: Annotated[int, Query(ge=1, le=100)] = 50, flagged: bool = False) -> dict:
    return await mail.messages(folder, before, limit, flagged)


@router.get("/messages/{uid}", response_model=MessageDetail)
async def message(mail: Mail, folder: Folder, uid: Uid) -> dict:
    return await mail.message(folder, uid)


@router.get("/messages/{uid}/attachments/{index}")
async def attachment(mail: Mail, folder: Folder, uid: Uid, index: Annotated[int, Path(ge=0)]) -> Response:
    filename, data = await mail.attachment(folder, uid, index)
    # Always a download, never rendered: attachments are untrusted content.
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@router.get("/messages/{uid}/source")
async def source(mail: Mail, folder: Folder, uid: Uid) -> Response:
    # Shown as plain text, never rendered: the source is untrusted content.
    return Response(await mail.source(folder, uid), media_type="text/plain; charset=utf-8",
                    headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})


@router.post("/messages/flags", status_code=status.HTTP_204_NO_CONTENT)
async def set_flags(body: FlagsIn, mail: Mail) -> Response:
    await mail.set_flags(body.folder, body.uids, body.seen, body.flagged)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/messages/move", response_model=MoveOut)
async def move(body: MoveIn, mail: Mail) -> dict:
    return {"uids": await mail.move(body.folder, body.uids, body.to)}


@router.post("/messages/delete", response_model=DeleteOut)
async def delete(body: SelectionIn, mail: Mail) -> dict:
    return await mail.delete(body.folder, body.uids)
