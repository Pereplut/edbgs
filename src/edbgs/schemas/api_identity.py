"""`GET /api/v1/me` — identity, memberships, roles and bound CMDRs.

Implements the `/me` row of 05-API.md's read table, and with it the part of
FR-API-03 a client can actually *see*: a token "inherits the owner's
squadron memberships and role", so the only way a client can know which
squadron slugs to pass to every other endpoint is to be told them here.

What is deliberately absent: the token's own secret (it exists only once, at
creation — `FR-AUTH-08`), the owner's password state, and any other user's
identity. `/me` describes the caller to themselves and nobody else.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from edbgs.auth.bearer import BearerIdentity
from edbgs.auth.principal import Principal, SquadronMembership
from edbgs.models.identity import Cmdr, UserCmdr


class MembershipOut(BaseModel):
    """One squadron the caller can act in, and the rank they hold in it."""

    model_config = ConfigDict(frozen=True)

    slug: str
    name: str
    role: str = Field(
        description=(
            "pilot, officer or admiral — or `admin`, for a global "
            "administrator's view of a squadron they are not a member of."
        )
    )
    is_default: bool = Field(
        description="True for the squadron used when a request omits `?squadron=`."
    )

    @classmethod
    def from_entry(cls, entry: SquadronMembership, *, is_default: bool) -> MembershipOut:
        return cls(
            slug=entry.squadron.slug,
            name=entry.squadron.name,
            role=entry.role_label,
            is_default=is_default,
        )


class BoundCmdrOut(BaseModel):
    """A commander bound to the caller (`FR-AUTH-05`).

    `fid` is the identity and `name` is display only — the same rule the
    whole application follows (domain rule 1, `FR-AUTH-05`), stated in the
    schema so a client does not key its own storage on the name.
    """

    model_config = ConfigDict(frozen=True)

    fid: str
    name: str | None
    bound_at: datetime
    last_seen_at: datetime | None
    is_quarantined: bool = Field(
        description=(
            "True when an officer has quarantined this commander's "
            "submissions from attribution (`FR-ATR-10`). Ingestion still "
            "accepts them."
        )
    )

    @classmethod
    def from_row(cls, binding: UserCmdr, cmdr: Cmdr) -> BoundCmdrOut:
        return cls(
            fid=cmdr.fid,
            name=cmdr.name,
            bound_at=binding.bound_at,
            last_seen_at=cmdr.last_seen_at,
            is_quarantined=cmdr.quarantined_at is not None,
        )


class TokenOut(BaseModel):
    """The token this request authenticated with.

    Echoed back so a client with several configured tokens can confirm
    *which* one it is using and what it may do with it, which is the
    difference between a plugin that reports "wrong token" and one that
    reports "403".
    """

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    scopes: list[str]

    @classmethod
    def from_identity(cls, identity: BearerIdentity) -> TokenOut:
        return cls(
            id=identity.token_id,
            name=identity.token_name,
            scopes=sorted(scope.value for scope in identity.scopes),
        )


class MeOut(BaseModel):
    """The caller, as `/me` reports them."""

    model_config = ConfigDict(frozen=True)

    display_name: str
    email: str
    is_global_admin: bool
    privacy_notice_acknowledged: bool = Field(
        description=(
            "False means ingestion is refused until the notice is "
            "acknowledged on the site (`NFR-PRIV-04`)."
        )
    )
    token: TokenOut
    memberships: list[MembershipOut]
    cmdrs: list[BoundCmdrOut]

    @classmethod
    def build(
        cls,
        identity: BearerIdentity,
        *,
        default_slug: str | None,
        cmdrs: list[BoundCmdrOut],
    ) -> MeOut:
        principal: Principal = identity.principal
        return cls(
            display_name=principal.user.display_name,
            email=principal.user.email,
            is_global_admin=principal.is_global_admin,
            privacy_notice_acknowledged=principal.has_acknowledged_privacy_notice,
            token=TokenOut.from_identity(identity),
            memberships=[
                MembershipOut.from_entry(
                    entry, is_default=entry.squadron.slug == default_slug
                )
                for entry in principal.memberships
            ],
            cmdrs=cmdrs,
        )


__all__ = ["BoundCmdrOut", "MeOut", "MembershipOut", "TokenOut"]
