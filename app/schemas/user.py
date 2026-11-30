import uuid
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator


class ProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    display_name: str | None
    timezone: str
    language: str
    theme: str
    density: str
    signature_html: str | None
    page_size: int


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    username: str
    email: str
    full_name: str
    recovery_email: str
    phone: str | None
    role: str
    status: str
    mailbox_status: str
    mailbox_quota_mb: int | None = None
    daily_send_limit: int | None = None
    sending_disabled: bool = False
    created_at: datetime
    profile: ProfileOut


class UserUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    full_name: Annotated[str, StringConstraints(min_length=1, max_length=120)] | None = None
    phone: Annotated[str, StringConstraints(pattern=r"^\+?[0-9 ()-]{7,20}$")] | None = None
    display_name: Annotated[str, StringConstraints(max_length=120)] | None = None
    timezone: str | None = None
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")] | None = None
    theme: Literal["system", "light", "dark"] | None = None
    density: Literal["default", "comfortable", "compact"] | None = None
    signature_html: Annotated[str, StringConstraints(max_length=20_000)] | None = None
    page_size: Literal[25, 50, 100] | None = None

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        if v is not None and v not in available_timezones():
            raise ValueError("Unknown time zone.")
        return v


class DeleteAccountIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class UserListOut(BaseModel):
    items: list[UserOut]
    total: int
