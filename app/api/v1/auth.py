import uuid

from fastapi import APIRouter, Request, Response, status

from app.api.cookies import clear_auth_cookies, set_auth_cookies
from app.api.deps import REFRESH_COOKIE, AuthServiceDep, ClientDep, PrincipalDep, UserServiceDep
from app.core.security import csrf_token_for
from app.schemas.auth import (
    ChangePasswordIn,
    DeviceSessionOut,
    IdentifierIn,
    LoginEventOut,
    LoginIn,
    MessageOut,
    ResetPasswordIn,
    SessionOut,
)
from app.schemas.user import UserOut
from app.services.auth import IssuedSession

router = APIRouter(prefix="/auth", tags=["auth"])


def _session_out(issued: IssuedSession) -> SessionOut:
    return SessionOut(user=UserOut.model_validate(issued.user), csrf_token=csrf_token_for(issued.session.id))


@router.post("/activate", response_model=MessageOut)
async def activate(body: ResetPasswordIn, svc: AuthServiceDep, client: ClientDep) -> MessageOut:
    """The emailed setup link of an account an admin created: verify, choose a password, done."""
    await svc.activate(body.token, body.password, client)
    return MessageOut(message="Your account is ready. Sign in with your new password.")


@router.post("/login", response_model=SessionOut)
async def login(body: LoginIn, response: Response, svc: AuthServiceDep, client: ClientDep) -> SessionOut:
    issued = await svc.login(body.identifier, body.password, client)
    set_auth_cookies(response, issued)
    return _session_out(issued)


@router.post("/refresh", response_model=SessionOut)
async def refresh(request: Request, response: Response, svc: AuthServiceDep, client: ClientDep) -> SessionOut:
    issued = await svc.refresh(request.cookies.get(REFRESH_COOKIE), client)
    set_auth_cookies(response, issued)
    return _session_out(issued)


@router.get("/session", response_model=SessionOut)
async def current_session(p: PrincipalDep) -> SessionOut:
    """Lets the SPA restore its state (and CSRF token) after a page reload."""
    return SessionOut(user=UserOut.model_validate(p.user), csrf_token=csrf_token_for(p.session_id))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(p: PrincipalDep, svc: AuthServiceDep, client: ClientDep) -> Response:
    await svc.logout(p.session_id, p.user.id, client)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response


@router.post("/forgot-password", response_model=MessageOut, status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(body: IdentifierIn, svc: AuthServiceDep, client: ClientDep) -> MessageOut:
    await svc.forgot_password(body.identifier, client)
    return MessageOut(message="If that account exists, we sent a reset link to its recovery email.")


@router.post("/reset-password", response_model=MessageOut)
async def reset_password(body: ResetPasswordIn, svc: AuthServiceDep, client: ClientDep) -> MessageOut:
    await svc.reset_password(body.token, body.password, client)
    return MessageOut(message="Password updated. Sign in with your new password.")


@router.post("/change-password", response_model=MessageOut)
async def change_password(body: ChangePasswordIn, p: PrincipalDep, svc: AuthServiceDep,
                          client: ClientDep) -> MessageOut:
    await svc.change_password(p.user, p.session_id, body.current_password, body.new_password,
                              body.sign_out_other_sessions, client)
    return MessageOut(message="Password changed.")


@router.get("/sessions", response_model=list[DeviceSessionOut])
async def list_sessions(p: PrincipalDep, users: UserServiceDep) -> list[DeviceSessionOut]:
    return [DeviceSessionOut.model_validate(s).model_copy(update={"current": s.id == p.session_id})
            for s in await users.list_sessions(p.user.id)]


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(session_id: uuid.UUID, p: PrincipalDep, users: UserServiceDep,
                         client: ClientDep) -> None:
    await users.revoke_session(p.user.id, session_id, client)


@router.post("/sessions/revoke-others", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_other_sessions(p: PrincipalDep, users: UserServiceDep) -> None:
    await users.revoke_other_sessions(p.user.id, p.session_id)


@router.get("/login-history", response_model=list[LoginEventOut])
async def login_history(p: PrincipalDep, users: UserServiceDep) -> list[LoginEventOut]:
    return [LoginEventOut.model_validate(e) for e in await users.login_history(p.user.id)]
