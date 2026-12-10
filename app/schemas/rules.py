import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.mail import FolderName

SIZE_FIELDS = ("larger_than", "smaller_than")


class Condition(BaseModel):
    field: Literal["from", "to", "cc", "subject", "body", "has_attachment", "larger_than", "smaller_than"]
    value: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    negate: bool = False  # Outlook's "except if"

    @model_validator(mode="after")
    def _value(self) -> "Condition":
        if self.field == "has_attachment":
            self.value = ""
        elif self.field in SIZE_FIELDS:
            if not (self.value.isascii() and self.value.isdigit() and 0 < int(self.value) <= 10_000_000):
                raise ValueError("Enter a size in KB, for example 500.")
        elif not self.value:
            raise ValueError("Enter the text to look for.")
        return self


class Action(BaseModel):
    type: Literal["move", "copy", "mark_read", "flag", "delete"]
    folder: FolderName | None = None

    @model_validator(mode="after")
    def _folder(self) -> "Action":
        if self.type in ("move", "copy"):
            if not self.folder:
                raise ValueError("Choose a folder.")
            if self.folder.upper() == "INBOX":  # a copy back into the Inbox would be processed again, forever
                raise ValueError("Choose a folder other than the Inbox.")
        else:
            self.folder = None
        return self


class RuleIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    enabled: bool = True
    match_any: bool = False
    stop: bool = False
    conditions: Annotated[list[Condition], Field(min_length=1, max_length=10)]
    actions: Annotated[list[Action], Field(min_length=1, max_length=10)]


class RuleOut(RuleIn):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    position: int


class OrderIn(BaseModel):
    ids: Annotated[list[uuid.UUID], Field(max_length=50)]
