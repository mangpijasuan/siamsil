from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from identity.schemas import OWNER_ROLE, AuthenticatedUser
from identity.security import AuthenticationError, IdentityNotConfiguredError, get_oidc_verifier
from identity.service import IdentityDatabaseUnavailableError, get_identity_service


bearer = HTTPBearer(auto_error=False)


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer),
) -> AuthenticatedUser:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        claims = get_oidc_verifier().verify(credentials.credentials)
        return get_identity_service().synchronize(
            claims,
            request_id=getattr(request.state, "request_id", None),
        )
    except IdentityNotConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity service is not configured.",
        ) from exc
    except IdentityDatabaseUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity database is unavailable.",
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The access token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account access is disabled.") from exc


def require_roles(*required_roles: str) -> Callable[..., AuthenticatedUser]:
    required = frozenset(required_roles)

    def dependency(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if not required.intersection(user.roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action.",
            )
        return user

    return dependency


def require_owner(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    """The one account holding the owner role, pinned by configuration (Owner Review Center, design section 6).

    The token is verified on every request (get_current_user), the role must be held, and the verified subject must be
    the pinned one, so a role row copied onto another account is not enough. Every refusal is the same 403."""
    from rate_limit import limiter  # local import: rate_limit imports settings at module load
    from settings import get_settings

    settings = get_settings()
    refusal = HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to perform this action.")
    if not settings.owner_review_enabled or OWNER_ROLE not in user.roles or user.subject != settings.owner_oidc_subject:
        raise refusal
    retry_after = limiter.hit(f"owner:{user.user_id}", "owner-review", settings.owner_review_rate_limit_per_minute)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please wait and try again.",
            headers={"Retry-After": str(retry_after)},
        )
    return user
