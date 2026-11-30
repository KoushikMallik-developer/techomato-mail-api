import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator, model_validator

from app.schemas.user import UserOut

# Gmail-style local part: letters, digits and single dots; no leading/trailing dot.
USERNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9]|\.(?!\.)){1,28}[a-z0-9]$")
BUILTIN_RESERVED = {
    "admin", "administrator", "root", "postmaster", "hostmaster", "webmaster", "abuse", "security",
    "noreply", "no-reply", "mailer-daemon", "support", "help", "info", "billing", "tmail", "techomato",
    "system", "staff", "official", "contact", "dmarc", "vmail", "dovecot", "postfix", "spam", "ham",
}
COMMON_PASSWORDS = {
    "password", "password1", "password123", "123456789", "1234567890", "qwerty123", "qwertyuiop",
    "iloveyou1", "letmein123", "welcome123", "admin12345", "techomato1", "tmail12345", "passw0rd123",
}

Password = Annotated[str, StringConstraints(min_length=10, max_length=128)]


def normalize_username(value: str) -> str:
    return value.strip().lower()


def password_problems(password: str, username: str | None = None) -> list[str]:
    problems = []
    if len(password) < 10:
        problems.append("Use at least 10 characters.")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        problems.append("Use a mix of letters and numbers.")
    if password.lower() in COMMON_PASSWORDS:
        problems.append("This password is too common.")
    if username and len(username) >= 3 and username.replace(".", "") in password.lower().replace(".", ""):
        problems.append("Don't include your username in your password.")
    return problems


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RegisterIn(_Strict):
    full_name: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    username: Annotated[str, StringConstraints(min_length=3, max_length=30)]
    password: Annotated[str, StringConstraints(max_length=128)]  # policy checked in model validator
    confirm_password: str
    recovery_email: EmailStr
    phone: Annotated[str, StringConstraints(pattern=r"^\+?[0-9 ()-]{7,20}$")] | None = None
    accept_terms: bool
    invite_token: Annotated[str, StringConstraints(max_length=128)] | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = normalize_username(v)
        if not USERNAME_RE.fullmatch(v):
            raise ValueError("Use 3–30 letters, numbers and periods. Can't start or end with a period.")
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> "RegisterIn":
        if not self.accept_terms:
            raise ValueError("You must accept the terms to create an account.")
        if self.password != self.confirm_password:
            raise ValueError("Those passwords didn't match.")
        if problems := password_problems(self.password, self.username):
            raise ValueError(" ".join(problems))
        self.recovery_email = self.recovery_email.lower()
        return self


class RegistrationOut(BaseModel):
    mode: Literal["open", "invite", "closed"]
    invite_valid: bool | None = None  # only when an invite token was given


class AvailabilityOut(BaseModel):
    username: str
    address: str
    available: bool
    reason: str | None = None


class LoginIn(_Strict):
    identifier: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]

    @field_validator("identifier")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.lower()


class SessionOut(BaseModel):
    """Returned by login/refresh/session — the CSRF token must be sent back as X-CSRF-Token."""
    user: UserOut
    csrf_token: str


class TokenIn(_Strict):
    token: Annotated[str, StringConstraints(min_length=10, max_length=128)]


class IdentifierIn(_Strict):
    identifier: Annotated[str, StringConstraints(min_length=1, max_length=255)]

    @field_validator("identifier")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.lower()


class ResetPasswordIn(_Strict):
    token: Annotated[str, StringConstraints(min_length=10, max_length=128)]
    password: Annotated[str, StringConstraints(max_length=128)]
    confirm_password: str

    @model_validator(mode="after")
    def _check(self) -> "ResetPasswordIn":
        if self.password != self.confirm_password:
            raise ValueError("Those passwords didn't match.")
        if problems := password_problems(self.password):
            raise ValueError(" ".join(problems))
        return self


class ChangePasswordIn(_Strict):
    current_password: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    new_password: Annotated[str, StringConstraints(max_length=128)]
    sign_out_other_sessions: bool = True


class DeviceSessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    ip: str | None
    user_agent: str | None
    created_at: datetime
    last_seen_at: datetime
    current: bool = False


class LoginEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    action: str
    ip: str | None
    user_agent: str | None
    created_at: datetime
    meta: dict[str, Any] = Field(default_factory=dict)


class MessageOut(BaseModel):
    message: str
