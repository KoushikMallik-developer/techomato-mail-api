from fastapi import APIRouter, Response, status

from app.api.cookies import clear_auth_cookies
from app.api.deps import ClientDep, PrincipalDep, UserServiceDep
from app.schemas.user import DeleteAccountIn, UserOut, UserUpdateIn

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserOut)
async def get_me(p: PrincipalDep) -> UserOut:
    return UserOut.model_validate(p.user)


@router.patch("/me", response_model=UserOut)
async def update_me(body: UserUpdateIn, p: PrincipalDep, users: UserServiceDep) -> UserOut:
    return UserOut.model_validate(await users.update_me(p.user, body))


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_me(body: DeleteAccountIn, p: PrincipalDep, users: UserServiceDep, client: ClientDep) -> Response:
    await users.delete_me(p.user, body.password, client)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response
