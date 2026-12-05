from __future__ import annotations

from functools import lru_cache
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from identity.repository import IdentityRepository
from identity.schemas import AuthenticatedUser, OIDCClaims, RoleName
from database import get_session_factory
from settings import Settings, get_settings


class IdentityDatabaseUnavailableError(Exception):
    pass


class OwnerRoleIntegrityError(RuntimeError):
    pass


class IdentityService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def synchronize(self, claims: OIDCClaims, *, request_id: str | None) -> AuthenticatedUser:
        factory = get_session_factory()
        if factory is None:
            raise IdentityDatabaseUnavailableError("application database is not configured")
        try:
            with factory.begin() as session:
                return IdentityRepository(session).synchronize_identity(
                    claims,
                    request_id=request_id,
                    bootstrap_admin_subjects=set(self.settings.bootstrap_admin_subjects),
                    owner_subject=(self.settings.owner_oidc_subject if self.settings.owner_review_enabled else None),
                )
        except SQLAlchemyError as exc:
            raise IdentityDatabaseUnavailableError("identity database operation failed") from exc

    def verify_owner_holders(self) -> None:
        """Startup check: at most one owner, and only the pinned subject. Zero is fine until the first sign-in."""
        factory = get_session_factory()
        if factory is None:
            raise IdentityDatabaseUnavailableError("application database is not configured")
        with factory() as session:
            holders = IdentityRepository(session).owner_holders()
        pinned = self.settings.owner_oidc_subject
        if len(holders) > 1 or any(subject != pinned for _, _, subject in holders):
            raise OwnerRoleIntegrityError("the owner role is held by an account other than the pinned owner")

    def grant_role(
        self,
        *,
        actor: AuthenticatedUser,
        target_user_id: UUID,
        role: RoleName,
        request_id: str | None,
    ) -> frozenset[str]:
        factory = get_session_factory()
        if factory is None:
            raise IdentityDatabaseUnavailableError("application database is not configured")
        try:
            with factory.begin() as session:
                return IdentityRepository(session).grant_role(
                    actor=actor,
                    target_user_id=target_user_id,
                    role=role,
                    request_id=request_id,
                )
        except SQLAlchemyError as exc:
            raise IdentityDatabaseUnavailableError("identity database operation failed") from exc


@lru_cache(maxsize=1)
def get_identity_service() -> IdentityService:
    return IdentityService(get_settings())
