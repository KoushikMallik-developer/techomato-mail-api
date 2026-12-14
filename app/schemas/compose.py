import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints

from app.schemas.mail import FolderName

OneLine = Annotated[str, StringConstraints(max_length=998, pattern=r"^[^\r\n]*$")]


class Recipient(BaseModel):
    name: Annotated[str, StringConstraints(max_length=120, pattern=r"^[^\r\n<>]*$")] = ""
    email: EmailStr


class MessageRef(BaseModel):
    folder: FolderName
    uid: int = Field(ge=1)


class AttachmentRef(MessageRef):
    """An attachment of an existing message (forwarding, or re-saving a draft)."""
    index: int = Field(ge=0)


class ComposeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: list[Recipient] = Field(default=[], max_length=500)
    cc: list[Recipient] = Field(default=[], max_length=500)
    bcc: list[Recipient] = Field(default=[], max_length=500)
    subject: Annotated[str, StringConstraints(max_length=255, pattern=r"^[^\r\n]*$")] = ""
    html: str = Field("", max_length=9_000_000)  # holds _INLINE_BUDGET of pictures as base64, plus the text
    uploads: list[uuid.UUID] = Field(default=[], max_length=25)
    forward_attachments: list[AttachmentRef] = Field(default=[], max_length=25)
    in_reply_to: OneLine | None = None
    references: OneLine | None = None
    reply_ref: MessageRef | None = Field(None, description="Message being answered: gets \\Answered once sent")
    draft_ref: MessageRef | None = Field(None, description="Draft this replaces; deleted after save/send")


class DraftOut(BaseModel):
    folder: str
    uid: int | None


class UploadOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    filename: str
    content_type: str
    size: int


class OutgoingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    status: str
    subject: str
    recipients: list[str]
    error: str | None
    send_after: datetime
    sent_at: datetime | None
    created_at: datetime


class ContactIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: EmailStr
    name: Annotated[str, StringConstraints(max_length=255)] = ""


class ContactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: str
    name: str
    times_used: int
