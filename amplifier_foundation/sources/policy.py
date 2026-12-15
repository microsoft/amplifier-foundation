"""Context-local admission of already prepared sources.

Hosts own source selection and content verification. This mechanism never fetches,
installs, creates cache bindings, or decides which source roots are trusted.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from amplifier_foundation.exceptions import BundleNotFoundError
from amplifier_foundation.paths.resolution import ResolvedSource

SOURCE_RESOLUTION_POLICY_VERSION = 2
SourcePurpose = Literal["source", "package"]


class SourceResolutionDenied(BundleNotFoundError):
    """The active host policy refused a source before handler resolution."""


SourceAdmission = Callable[..., ResolvedSource | None]
_admission: ContextVar[tuple[SourceAdmission, bool] | None] = ContextVar(
    "foundation_source_admission", default=None
)


@contextmanager
def source_resolution_policy(
    admit: SourceAdmission, *, allow_source_fallthrough: bool = False
) -> Iterator[None]:
    """Require admission before every SimpleSourceResolver handler.

    admit(uri, *, base_path, purpose) must synchronously verify its host-owned binding
    and return an existing absolute ResolvedSource, or raise
    SourceResolutionDenied. By default, returning None never enables fallback.
    When allow_source_fallthrough=True, returning literal None for purpose="source"
    allows SimpleSourceResolver to fall through to its ordinary handlers (e.g.
    local files or Git/SharedSourceStore), while purpose="package" ALWAYS requires
    a verified ResolvedSource and never falls through.

    The host is responsible for closure membership, file digests and requested/effective
    provenance; Foundation checks existence and canonical path containment.
    "source" admits content/metadata reads; "package" additionally admits an
    executable module or needed bundle-root package. Package admission is required
    even when activation reuses an installed package or skips dependency installs.

    Context follows asyncio child tasks, including internally created registry
    and activator resolvers. New processes/threads require their own scope.
    An active policy cannot be replaced or disabled by a nested scope.
    """
    if not callable(admit):
        raise TypeError("Source admission must be callable")
    if not isinstance(allow_source_fallthrough, bool):
        raise TypeError("allow_source_fallthrough must be a boolean")
    current = _admission.get()
    if current is not None and (
        current[0] is not admit or current[1] != allow_source_fallthrough
    ):
        raise SourceResolutionDenied(
            "An active source admission policy cannot be replaced"
        )
    token = _admission.set((admit, allow_source_fallthrough))
    try:
        yield
    finally:
        _admission.reset(token)


def admitted_source(
    uri: str, *, base_path: Path, purpose: SourcePurpose = "source"
) -> ResolvedSource | None:
    """Return None when no host policy is installed, or on opted-in source fallthrough."""
    if purpose not in {"source", "package"}:
        raise ValueError("Unknown source admission purpose")
    policy = _admission.get()
    if policy is None:
        return None
    admit, allow_source_fallthrough = policy
    result = admit(uri, base_path=base_path, purpose=purpose)
    if result is None and purpose == "source" and allow_source_fallthrough:
        return None
    if not isinstance(result, ResolvedSource):
        raise SourceResolutionDenied(
            "Source admission did not return a prepared source"
        )
    try:
        active, root = Path(result.active_path), Path(result.source_root)
        if not active.is_absolute() or not root.is_absolute():
            raise ValueError("Absolute paths required")
        active, root = active.resolve(strict=True), root.resolve(strict=True)
        if not root.is_dir() or not active.is_relative_to(root):
            raise ValueError("Source escaped its admitted root")
    except (OSError, RuntimeError, TypeError, ValueError):
        raise SourceResolutionDenied(
            "Admitted source paths are unavailable or outside their root"
        ) from None
    return ResolvedSource(active_path=active, source_root=root)


def check_prepared_source(
    path: Path, *, source_hint: str | None = None, purpose: SourcePurpose = "source"
) -> None:
    """Admit cached paths without activating or resolving through handlers."""
    result = admitted_source(
        source_hint if source_hint is not None else str(path),
        base_path=path.parent,
        purpose=purpose,
    )
    if result is not None and result.active_path != path.resolve(strict=True):
        raise SourceResolutionDenied(
            "Prepared source disagrees with its admitted binding"
        )


def source_resolution_restricted() -> bool:
    """Whether this context requires admission (not a dependency policy)."""
    return _admission.get() is not None
