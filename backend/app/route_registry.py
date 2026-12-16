"""Registry of API routes that are intentionally deployed.

The retention/security guard pins the exact deployed route table so an
unapproved surface cannot ship silently. Feature routes are declared in their
own dedicated feature modules through explicit, self-verifying registration:

* A feature module imports ``register_routes`` and calls it for every route it
  intentionally deploys, attaching a justification for each.
* ``register_routes`` validates the declaration shape at call time: routes must
  be ``RegisteredRoute`` values with an ``/api/`` path and a non-empty
  justification.

No central module lists features. Adding a feature never edits this file.

Approval is still exact, not automatic: ``registered_route_paths()`` is the set
of explicitly declared feature routes, and the guard asserts the deployed table
equals the approved literal plus this set. A feature that deploys a route
without declaring it fails the guard; a module that imports this one but
declares nothing contributes nothing. Nothing here scans or discovers routes.

This module holds no route logic, reads no request, and imports no router.
"""

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class RegisteredRoute:
    """One intentionally deployed API route and the reason it is deployed."""

    path: str
    justification: str


_DECLARATIONS: dict[str, Callable[[], tuple[RegisteredRoute, ...]]] = {}


def register_routes(
    module_name: str,
    routes: tuple[RegisteredRoute, ...] | Callable[[], tuple[RegisteredRoute, ...]],
) -> None:
    """Record a feature module's intentional route declarations.

    ``routes`` is either the declared tuple or a zero-argument callable
    returning it (deferred declaration). The shape is validated immediately so a
    malformed declaration fails at import, not silently later.
    """

    if not isinstance(module_name, str) or not module_name:
        raise ValueError("Route registration requires a module name")
    resolved = routes() if callable(routes) else routes
    _validate_declarations(module_name, resolved)
    if module_name in _DECLARATIONS:
        raise ValueError(f"Duplicate route registration for {module_name}")
    # Stored uniformly as a callable so both tuple and deferred forms behave
    # identically when the registry is read.
    _DECLARATIONS[module_name] = routes if callable(routes) else (lambda declared=resolved: declared)


def _validate_declarations(module_name: str, routes: object) -> None:
    if not isinstance(routes, tuple):
        raise RuntimeError(f"Invalid route registration in {module_name}")
    for route in routes:
        if not isinstance(route, RegisteredRoute):
            raise RuntimeError(f"Invalid route registration in {module_name}")
        if not route.path.startswith("/api/") or not route.justification.strip():
            raise RuntimeError(f"Invalid route registration in {module_name}")


def registered_routes() -> tuple[RegisteredRoute, ...]:
    """Return every explicitly declared feature route, in registration order."""

    routes: list[RegisteredRoute] = []
    for declarations in _DECLARATIONS.values():
        routes.extend(declarations())
    return tuple(routes)


def registered_route_paths() -> frozenset[str]:
    """Return the set of explicitly declared feature route paths."""

    return frozenset(route.path for route in registered_routes())


def registered_feature_modules() -> frozenset[str]:
    """Return the names of modules that have declared routes."""

    return frozenset(_DECLARATIONS)