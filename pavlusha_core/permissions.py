"""Tool authorization policies. Policies receive a detached, validated action."""
from typing import Protocol


class PermissionPolicy(Protocol):
    def __call__(self, action: dict, /) -> bool:
        """Return exactly True to authorize this call."""
        ...


def deny_all(action: dict) -> bool:
    return False


def allow_all(action: dict) -> bool:
    return True


class AllowTools:
    """Authorize a fixed set of tool names, regardless of arguments."""

    def __init__(self, *names: str):
        if any(not isinstance(name, str) or not name.isidentifier() for name in names):
            raise ValueError("Expected individual tool names")
        self.names = frozenset(names)

    def __call__(self, action: dict) -> bool:
        return action["action"] in self.names


def resolve_policy(policy: PermissionPolicy | None, allow: PermissionPolicy | None) -> PermissionPolicy:
    if policy is not None and allow is not None:
        raise TypeError("Pass either policy or allow, not both")
    selected = policy if policy is not None else allow
    if selected is None:
        return deny_all
    if not callable(selected):
        raise TypeError("Expected a callable permission policy")
    return selected
