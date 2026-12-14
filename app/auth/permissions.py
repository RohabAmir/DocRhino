"""
Roles and what they may do. Endpoints ask for a permission, never a role,
so the matrix below is the single place access rules live.
"""

from enum import Enum
from typing import Dict, FrozenSet


class Role(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"


class Perm(str, Enum):
    READ = "workspace:read"            # see documents, stats, members
    ASK = "ask"                        # ask questions
    DOCS_WRITE = "documents:write"     # upload, re-index, delete documents
    MEMBERS_MANAGE = "members:manage"  # invite, change roles, remove people
    KEYS_MANAGE = "api_keys:manage"
    AUDIT_READ = "audit:read"
    SETTINGS = "workspace:update"      # rename the workspace
    DELETE = "workspace:delete"


_VIEWER = frozenset({Perm.READ, Perm.ASK})
_MEMBER = _VIEWER | {Perm.DOCS_WRITE}
_ADMIN = _MEMBER | {Perm.MEMBERS_MANAGE, Perm.KEYS_MANAGE, Perm.AUDIT_READ, Perm.SETTINGS}
_OWNER = _ADMIN | {Perm.DELETE}

ROLE_PERMS: Dict[Role, FrozenSet[Perm]] = {
    Role.VIEWER: _VIEWER, Role.MEMBER: _MEMBER, Role.ADMIN: _ADMIN, Role.OWNER: _OWNER,
}

RANK = {Role.VIEWER: 0, Role.MEMBER: 1, Role.ADMIN: 2, Role.OWNER: 3}


def can(role: str, perm: Perm) -> bool:
    return perm in ROLE_PERMS.get(Role(role), frozenset())


def can_assign(actor_role: str, target_current: str, target_new: str) -> bool:
    """Admins manage members and viewers; only owners touch owners and admins."""
    actor = Role(actor_role)
    if actor == Role.OWNER:
        return True
    if actor == Role.ADMIN:
        return RANK[Role(target_current)] < RANK[Role.ADMIN] and RANK[Role(target_new)] < RANK[Role.ADMIN]
    return False
