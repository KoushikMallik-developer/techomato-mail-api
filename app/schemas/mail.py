from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

FolderName = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")]
Uids = Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1, max_length=1000)]
Role = Literal["inbox", "sent", "drafts", "junk", "trash", "archive"]


class FolderOut(BaseModel):
    name: str
    role: Role | None
    delimiter: str | None
    total: int
    unread: int
    size: int = Field(0, description="Bytes; 0 when the server lacks STATUS=SIZE")


class FoldersOut(BaseModel):
    folders: list[FolderOut]


class Address(BaseModel):
    name: str
    email: str


class MessageSummary(BaseModel):
    uid: int
    subject: str
    from_: list[Address] = Field(validation_alias="from", serialization_alias="from")
    to: list[Address]
    cc: list[Address]
    date: str | None
    size: int
    snippet: str
    seen: bool
    flagged: bool
    answered: bool
    has_attachments: bool


class MessagePage(BaseModel):
    messages: list[MessageSummary]
    total: int
    offset: int = Field(description="How many newer messages precede this page")
    next_cursor: int | None = Field(description="Pass as `before` to get the next (older) page")


class AttachmentOut(BaseModel):
    index: int
    filename: str
    content_type: str
    size: int


class MessageDetail(MessageSummary):
    folder: str
    bcc: list[Address] = Field(description="Only present on your own drafts and sent copies")
    reply_to: list[Address]
    message_id: str
    references: str
    html: str = Field(description="Sanitised HTML; render only inside a sandboxed iframe")
    has_remote_content: bool
    attachments: list[AttachmentOut]


class SelectionIn(BaseModel):
    folder: FolderName
    uids: Uids


class FlagsIn(SelectionIn):
    seen: bool | None = None
    flagged: bool | None = None


class MoveIn(SelectionIn):
    to: FolderName


class MoveOut(BaseModel):
    uids: list[int]  # the messages' new UIDs in the target folder, for Undo; empty if the server didn't report them


class DeleteOut(BaseModel):
    result: Literal["trashed", "deleted"]
    folder: str | None  # Trash, when trashed: where Undo moves the messages back from
    uids: list[int]
