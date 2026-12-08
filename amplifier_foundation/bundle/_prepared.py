"""PreparedBundle and module resolver classes."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from amplifier_foundation.modules.activator import ModuleActivator

from amplifier_core.module_sources import ModuleNotFoundError as CoreModuleNotFoundError

from amplifier_foundation.sources.policy import check_prepared_source

from amplifier_foundation.spawn_utils import ProviderPreference
from amplifier_foundation.spawn_utils import apply_provider_preferences_with_resolution

from amplifier_foundation.bundle._dataclass import Bundle
from amplifier_foundation.bundle._provider_preparation import ProviderPreparationFailure

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# mentions:resolved event helpers
# ─────────────────────────────────────────────────────────────────────────────

#: Event name registered via the observability.events contribution channel.
_MENTIONS_RESOLVED_EVENT = "mentions:resolved"


def _determine_source_type(mention: str | None) -> str:
    """Classify the syntactic form of a mention; return only the source_type label.

    This function does *not* parse paths and does *not* use any
    cache-directory heuristic.  Bundle attribution belongs on ``context:include``.

    Returns one of:
        - "bundle_namespace"       — e.g. ``@foundation:context/foo.md``
        - "user_shortcut"          — e.g. ``@user:settings.md``
        - "project_shortcut"       — e.g. ``@project:custom.md``
        - "home_shortcut"          — e.g. ``@~/notes.md``
        - "relative_path"          — e.g. ``@AGENTS.md`` or ``@./sub/file.md``
        - "bundle_context_decl"    — ``mention is None`` (entry came from the
                                     ``context:`` YAML section, not an @mention)
    """
    if mention is None:
        return "bundle_context_decl"
    stripped = mention.lstrip("@")
    if ":" in stripped:
        namespace = stripped.split(":")[0]
        if namespace == "user":
            return "user_shortcut"
        if namespace == "project":
            return "project_shortcut"
        return "bundle_namespace"
    if stripped.startswith("~/") or stripped.startswith("~\\") or stripped == "~":
        return "home_shortcut"
    return "relative_path"


def _build_resolutions(
    context_files: list,  # list[ContextFile]
    mention_to_path: dict[str, Path],
    seen_hashes: set[str] | None = None,
) -> list[dict]:
    """Build the ``resolutions`` list for the ``mentions:resolved`` event payload.

    Args:
        context_files:   ContextFile objects to include in the payload.
        mention_to_path: Maps @mention strings (or context-name keys) to their
                         resolved paths.  Used for reverse look-up (path → mention).
        seen_hashes:     Set of content hashes already emitted in earlier turns.
                         When provided, ``is_new`` is ``False`` for matching entries.

    Returns:
        List of resolution dicts matching the ``mentions:resolved`` schema.
    """
    # Build reverse map: resolved path string → mention string(s)
    path_to_mentions: dict[str, list[str | None]] = {}
    for mention, p in mention_to_path.items():
        key = str(p.resolve())
        path_to_mentions.setdefault(key, []).append(mention)

    results: list[dict] = []
    for cf in context_files:
        is_new = seen_hashes is None or cf.content_hash not in seen_hashes
        for p in cf.paths:
            path_key = str(p.resolve())
            mentions_for_path: list[str | None] = path_to_mentions.get(path_key, [None])
            for mention in mentions_for_path:
                results.append(
                    {
                        "mention": mention,
                        "resolved_path": str(p.resolve()),
                        "source_type": _determine_source_type(mention),
                        "content_hash": cf.content_hash,
                        "is_new": is_new,
                    }
                )
    return results


# ─────────────────────────────────────────────────────────────────────────────


def _cost_decimal(value: Any) -> Decimal | None:
    """Accept exact, finite, nonnegative money; never coerce a float."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        return None
    try:
        cost = Decimal(value)
        return cost if cost.is_finite() and cost >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def _summarize_cost_usd(contributions: list) -> dict | None:
    """Preserve unknown spend and any separately labelled known subtotal."""
    subtotal: Decimal | None = None
    complete = True
    present = False
    for c in contributions:
        if c is None:  # Contributor has not observed any activity yet.
            continue
        present = True
        cost = _cost_decimal(c.get("cost_usd")) if isinstance(c, dict) else None
        if cost is None or c.get("complete") is False:
            complete = False
            # An incomplete contribution's subtotal is not an exact cost.
            if cost is None and isinstance(c, dict):
                cost = _cost_decimal(c.get("known_subtotal_usd"))
        if cost is not None:
            subtotal = (subtotal if subtotal is not None else Decimal("0")) + cost
    if not present:
        return None
    if complete:
        return {"cost_usd": subtotal}
    return {
        "cost_usd": None,
        "known_subtotal_usd": str(subtotal) if subtotal is not None else None,
        "complete": False,
    }


def sum_cost_usd(contributions: list) -> Decimal | None:
    """Return an exact total only when every present contribution is known.

    None means absent or incomplete cost data; Decimal("0") means known-free.
    Decimal, str and integer values are accepted. Null, malformed, nonfinite,
    negative or explicitly incomplete contributions make the total unknown.
    A contributor returning None means no activity, not unknown spend.
    """
    summary = _summarize_cost_usd(contributions)
    return summary["cost_usd"] if summary is not None else None


async def bridge_child_cost(
    child_coordinator,
    parent_coordinator,
    child_session_id: str,
) -> None:
    """Propagate child session cost to parent's session.cost channel. Never raises.

    Cost accounting must not surface as a spawn failure. Any exception is logged as
    a warning and swallowed so the caller always sees a clean return.
    """
    try:
        child_contributions = await child_coordinator.collect_contributions(
            "session.cost"
        )
        summary = _summarize_cost_usd(child_contributions)
    except Exception:
        logger.warning(
            "Failed to collect child session cost for %s; cost unknown",
            child_session_id,
            exc_info=True,
        )
        summary = {"cost_usd": None, "known_subtotal_usd": None, "complete": False}
    try:
        if summary is not None:
            # Contribution payloads can cross JSON/event boundaries. Keep exact
            # arithmetic internal and serialize money without float conversion.
            if summary["cost_usd"] is not None:
                summary["cost_usd"] = str(summary["cost_usd"])
            # Freeze value in default arg — child coordinator will be torn down after this
            parent_coordinator.register_contributor(
                "session.cost",
                f"delegate:{child_session_id}",
                lambda cost=summary: dict(cost),
            )
    except Exception:
        logger.warning(
            "Failed to register child session cost for %s",
            child_session_id,
            exc_info=True,
        )


class BundleModuleSource:
    """Simple module source that returns a pre-resolved path."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def resolve(self) -> Path:
        """Return the pre-resolved module path."""
        check_prepared_source(self._path, purpose="package")
        return self._path


class BundleModuleResolver:
    """Module resolver for prepared bundles with lazy activation support.

    Maps module IDs to their activated paths. Implements the kernel's
    ModuleSourceResolver protocol.

    Supports on-demand module activation for agent-specific modules that
    weren't in the parent bundle's initial activation set.
    """

    def __init__(
        self,
        module_paths: dict[str, Path],
        activator: "ModuleActivator | None" = None,
        *,
        source_paths: dict[tuple[str, str], Path] | None = None,
        source_failures: dict[tuple[str, str], Exception] | None = None,
    ) -> None:
        """Initialize with activated module paths and optional activator.

        Args:
            module_paths: Dict mapping module ID to local path.
            activator: Optional ModuleActivator for lazy activation of missing modules.
                      If provided, modules not in module_paths will be activated on-demand.
        """
        self._paths = module_paths
        self._activator = activator
        self._source_paths = dict(source_paths or {})
        self._source_failures = dict(source_failures or {})
        self._prepared_provider_ids = {
            key[0] for key in (*self._source_paths, *self._source_failures)
        }
        self._activation_lock = asyncio.Lock()

    def _source_path(self, module_id: str, hint: Any) -> Path | None:
        if module_id not in self._prepared_provider_ids:
            return None
        if not isinstance(hint, str):
            raise CoreModuleNotFoundError(
                f"An explicit prepared source is required for provider '{module_id}'"
            )
        key = (module_id, hint)
        if key in self._source_failures:
            # Do not retry an accepted failed source or reuse another account's
            # source under the same module ID during this prepared generation.
            raise CoreModuleNotFoundError(
                f"Provider source preparation failed for '{module_id}'"
            ) from self._source_failures[key]
        if key in self._source_paths:
            path = self._source_paths[key]
            if not path.exists():
                raise CoreModuleNotFoundError(
                    f"Prepared provider source is no longer available for '{module_id}'"
                )
            return path
        raise CoreModuleNotFoundError(
            f"Provider source was not prepared for '{module_id}'; prepare the updated bundle first"
        )

    def resolve(
        self, module_id: str, source_hint: Any = None, profile_hint: Any = None
    ) -> BundleModuleSource:
        """Resolve module ID to source.

        Args:
            module_id: Module identifier (e.g., "tool-bash").
            source_hint: Optional source URI hint for lazy activation.
            profile_hint: DEPRECATED - use source_hint instead.

        Returns:
            BundleModuleSource with the module path.

        Raises:
            ModuleNotFoundError: If module not in activated paths and lazy activation fails.

        FIXME: Remove profile_hint parameter after all callers migrate to source_hint (target: v2.0).
        """
        hint = profile_hint if profile_hint is not None else source_hint
        path = self._source_path(module_id, hint) or self._paths.get(module_id)
        if path is None or not path.exists():
            raise CoreModuleNotFoundError(
                f"Module '{module_id}' has no available path in prepared bundle. "
                f"Available modules: {list(self._paths.keys())}. "
                f"Use async_resolve() for lazy activation support."
            )
        check_prepared_source(
            path, source_hint=hint if isinstance(hint, str) else None, purpose="package"
        )
        return BundleModuleSource(path)

    async def async_resolve(
        self, module_id: str, source_hint: Any = None, profile_hint: Any = None
    ) -> BundleModuleSource:
        """Async resolve with lazy activation support.

        Args:
            module_id: Module identifier (e.g., "tool-bash").
            source_hint: Optional source URI for lazy activation.
            profile_hint: DEPRECATED - use source_hint instead.

        Returns:
            BundleModuleSource with the module path.

        Raises:
            ModuleNotFoundError: If module not found and activation fails.

        FIXME: Remove profile_hint parameter after all callers migrate to source_hint (target: v2.0).
        """
        hint = profile_hint if profile_hint is not None else source_hint
        source_path = self._source_path(module_id, hint)
        if source_path is not None:
            check_prepared_source(source_path, source_hint=hint, purpose="package")
            return BundleModuleSource(source_path)
        # Prepared bundles can outlive a cache checkout (for example when a
        # child is spawned after cache eviction). Reuse only a present path;
        # let the activator recover a missing checkout from the declared source.
        path = self._paths.get(module_id)
        if path is not None and path.exists():
            check_prepared_source(
                path, source_hint=hint if isinstance(hint, str) else None, purpose="package"
            )
            return BundleModuleSource(path)

        # Lazy activation path
        if not self._activator:
            raise CoreModuleNotFoundError(
                f"Module '{module_id}' not found in prepared bundle and no activator available. "
                f"Available modules: {list(self._paths.keys())}"
            )

        if not hint:
            raise CoreModuleNotFoundError(
                f"Module '{module_id}' not found and no source hint provided for activation. "
                f"Available modules: {list(self._paths.keys())}"
            )

        # Thread-safe activation
        async with self._activation_lock:
            # Double-check after acquiring lock (another task may have activated)
            path = self._paths.get(module_id)
            if path is not None and path.exists():
                check_prepared_source(
                    path, source_hint=hint if isinstance(hint, str) else None, purpose="package"
                )
                return BundleModuleSource(path)

            logger.info(f"Lazy activating module '{module_id}' from '{hint}'")
            try:
                module_path = await self._activator.activate(module_id, hint)
                self._paths[module_id] = module_path
                logger.info(f"Successfully activated '{module_id}' at {module_path}")
                return BundleModuleSource(module_path)
            except Exception as e:
                logger.error(f"Failed to lazy-activate '{module_id}': {e}")
                raise CoreModuleNotFoundError(
                    f"Module '{module_id}' not found and activation failed: {e}"
                ) from e

    def get_module_source(self, module_id: str) -> str | None:
        """Get module source path as string.

        This method provides compatibility with StandardModuleSourceResolver's
        get_module_source() interface used by some app layers.

        Args:
            module_id: Module identifier.

        Returns:
            String path to module, or None if not found.
        """
        path = self._paths.get(module_id)
        if path is not None:
            check_prepared_source(path, purpose="package")
        return str(path) if path else None

    def prepared_sources(self) -> tuple[tuple[str, str | None, Path], ...]:
        """Snapshot prepared paths, including source-qualified provider variants.

        This does not activate, fetch or attest imported code. A source hint of
        None denotes the module-ID path; explicit provider variants retain the
        exact effective preparation hint. Nested/lazy modules appear after they
        are prepared, not before.
        """
        return tuple((module, None, path) for module, path in self._paths.items()) + tuple(
            (module, hint, path) for (module, hint), path in self._source_paths.items()
        )


@dataclass
class PreparedBundle:
    """A bundle that has been prepared for execution.

    Contains the mount plan, module resolver, and original bundle for
    spawning support.

    Attributes:
        mount_plan: Configuration for mounting modules.
        resolver: Resolver for finding module paths.
        bundle: The original Bundle that was prepared.
        bundle_package_paths: Paths to bundle src/ directories added to sys.path.
            These need to be shared with child sessions during spawning to ensure
            bundle packages (like amplifier_bundle_python_dev) remain importable.
        module_exports: Maps module_id to the list of tool/hook names that module
            registers in the coordinator.  Used by BundleInspector for deterministic
            provenance lookup (tool name → module_id → origins).  Built from the
            static KNOWN_MODULE_EXPORTS map as a v1 stopgap; activator introspection
            is the correct long-term source.
    """

    mount_plan: dict[str, Any]
    resolver: BundleModuleResolver
    bundle: Bundle
    bundle_package_paths: list[str] = field(default_factory=list)
    mode_warnings: list[str] = field(default_factory=list)
    module_exports: dict[str, list[str]] = field(default_factory=dict)
    provider_preparation_failures: tuple[ProviderPreparationFailure, ...] = ()
    dependency_batch: Any = field(default=None, repr=False, compare=False)

    def _build_bundles_for_resolver(self, bundle: "Bundle") -> dict[str, "Bundle"]:
        """Build bundle registry for mention resolution.

        Maps each namespace to a bundle with the correct base_path for that namespace.
        This allows @foundation:context/... to resolve relative to foundation's base_path.
        """
        from dataclasses import replace as dataclass_replace

        bundles_for_resolver: dict[str, Bundle] = {}
        namespaces = (
            list(bundle.source_base_paths.keys()) if bundle.source_base_paths else []
        )
        if bundle.name and bundle.name not in namespaces:
            namespaces.append(bundle.name)

        for ns in namespaces:
            if not ns:
                continue
            ns_base_path = bundle.source_base_paths.get(ns, bundle.base_path)
            if ns_base_path:
                bundles_for_resolver[ns] = dataclass_replace(
                    bundle, base_path=ns_base_path
                )
            else:
                bundles_for_resolver[ns] = bundle

        return bundles_for_resolver

    def _create_system_prompt_factory(
        self,
        bundle: "Bundle",
        session: Any,
        session_cwd: Path | None = None,
    ) -> "Callable[[], Awaitable[str]]":
        """Create a factory that produces fresh system prompt content on each call.

        The factory re-reads context files and re-processes @mentions each time,
        enabling dynamic content like AGENTS.md to be picked up immediately when
        modified during a session.

        Args:
            bundle: Bundle containing instruction, context files, and base paths.
            session: Session for capability access (e.g., extended mention resolver).
            session_cwd: Working directory for resolving local @-mentions like
                @AGENTS.md. If not provided, falls back to bundle.base_path.

        Returns:
            Async callable that returns the system prompt string.
        """

        from amplifier_foundation.mentions import BaseMentionResolver
        from amplifier_foundation.mentions import ContentDeduplicator
        from amplifier_foundation.mentions import format_context_block
        from amplifier_foundation.mentions import load_mentions
        from amplifier_foundation.mentions import load_mentions_from_file

        # Capture state for the closure
        captured_bundle = bundle
        captured_self = self
        # Use session_cwd if provided, otherwise fall back to bundle's base_path
        captured_base_path = session_cwd or bundle.base_path or Path.cwd()

        # Tracks content hashes emitted via mentions:resolved across factory calls.
        # Persists across turns so we only emit each file once per session
        # (the guard "if new_context_files or failed" skips silent turns).
        _seen_hashes: set[str] = set()

        async def factory() -> str:
            # Main instruction stays separate from context files
            main_instruction = captured_bundle.instruction or ""

            # Build bundle registry for resolver (using helper)
            bundles_for_resolver = captured_self._build_bundles_for_resolver(
                captured_bundle
            )

            # For local @-mentions (@AGENTS.md, @.amplifier/...), use session_cwd
            # Bundle-namespaced @-mentions (@foundation:path) use bundles_for_resolver
            resolver = BaseMentionResolver(
                bundles=bundles_for_resolver,
                base_path=captured_base_path,
            )

            # Fresh deduplicator each call (files may have changed)
            deduplicator = ContentDeduplicator()

            # Build mention_to_path map for context block attribution
            # This includes BOTH @mentions from instruction AND bundle context files
            mention_to_path: dict[str, Path] = {}

            # ORDER IS LOAD-BEARING. Both the deduplicator and mention_to_path are
            # insertion-ordered dicts, and format_context_block emits in that order
            # (get_unique_files iterates _content_by_hash). The instruction's own
            # @mentions are the bundle author's primary voice, so they are resolved
            # FIRST and therefore lead the context block; composed bundles' context:
            # includes (peripheral awareness files) follow. Resolving them the other
            # way round buried a root bundle's system.md behind every composed
            # bundle's includes -- 73% into a 99 KB prompt in the reported case.

            # 1. Resolve @mentions from main instruction (re-loads files each call)
            mention_results = await load_mentions(
                main_instruction,
                resolver=resolver,
                deduplicator=deduplicator,
            )

            # Add @mention results to mention_to_path for attribution.
            # Done before the context: includes below so that a file referenced both
            # ways leads its paths= label with the author's explicit @mention.
            for mr in mention_results:
                if mr.resolved_path:
                    mention_to_path[mr.mention] = mr.resolved_path

            # 2. Bundle context files (from context: section)
            # Add to deduplicator and mention_to_path for unified formatting
            for context_name, context_path in captured_bundle.context.items():
                if context_path.exists():
                    await load_mentions_from_file(context_path, resolver, deduplicator)
                    # Add to mention_to_path for attribution (context_name → path)
                    mention_to_path[context_name] = context_path

            # 3. Format ALL context as XML blocks (@mentions + bundle context)
            # format_context_block uses deduplicator for unique content and
            # mention_to_path for attribution (showing name → resolved path)
            all_context = format_context_block(deduplicator, mention_to_path)

            # ── mentions:resolved event emission ─────────────────────────────
            # Determine which files are new to this session (not yet emitted).
            all_unique = deduplicator.get_unique_files()
            new_files = [cf for cf in all_unique if cf.content_hash not in _seen_hashes]

            # Collect failed resolutions from the @mention pass.
            # Bundle context files that don't exist are silently skipped above;
            # only @mention failures carry a failure_reason.
            failed_entries = [
                {
                    "mention": mr.mention,
                    # failure_reason was added to MentionResult in amplifier_foundation ≥ current;
                    # getattr provides backward compatibility with older installed stubs.
                    "reason": getattr(mr, "failure_reason", None) or "not_found",
                }
                for mr in mention_results
                if not mr.found and getattr(mr, "failure_reason", None) is not None
            ]

            if new_files or failed_entries:
                resolutions = _build_resolutions(
                    new_files, mention_to_path, _seen_hashes
                )
                deduplicated_count = len(all_unique) - len(new_files)
                try:
                    await session.coordinator.hooks.emit(
                        _MENTIONS_RESOLVED_EVENT,
                        {
                            "source": "bundle_context",
                            "resolutions": resolutions,
                            "failed": failed_entries,
                            "deduplicated_count": deduplicated_count,
                            "turn": None,
                        },
                    )
                except Exception:
                    logger.debug(
                        "Failed to emit %s event",
                        _MENTIONS_RESOLVED_EVENT,
                        exc_info=True,
                    )
                # Update the cross-turn seen-hash tracker after a successful pass.
                for cf in new_files:
                    _seen_hashes.add(cf.content_hash)
            # ── end mentions:resolved ────────────────────────────────────────

            # Final structure: main instruction FIRST, then all context files
            if all_context:
                return f"{main_instruction}\n\n---\n\n{all_context}"
            else:
                return main_instruction

        return factory

    def create_system_prompt_factory(
        self,
        session: Any,
        *,
        session_cwd: Path | None = None,
    ) -> "Callable[[], Awaitable[str]]":
        """Create this prepared bundle's system-prompt factory for ``session``.

        The returned factory is deliberately bound to the target session.  In
        particular, mention-resolution events are emitted through that
        session's coordinator, not through a session that happened to create
        the factory.

        Args:
            session: Target session that owns factory event emission.
            session_cwd: Working directory for local @-mentions.  Defaults to
                the prepared bundle's base path.

        Returns:
            Async callable that returns this bundle's system prompt.
        """
        return self._create_system_prompt_factory(
            self.bundle, session, session_cwd=session_cwd
        )

    async def create_session(
        self,
        session_id: str | None = None,
        parent_id: str | None = None,
        approval_system: Any = None,
        display_system: Any = None,
        session_cwd: Path | None = None,
        is_resumed: bool = False,
        *,
        before_initialize: Callable[[Any], Awaitable[None]] | None = None,
    ) -> Any:
        """Create an AmplifierSession with the resolver properly mounted.

        This is a convenience method that handles the full setup:
        1. Creates AmplifierSession with mount plan
        2. Mounts the module resolver
        3. Initializes the session

        Note: Session spawning capability registration is APP-LAYER policy.
        Apps should register their own spawn capability that adapts the
        task tool's contract to foundation's spawn mechanism. See the
        end_to_end example for a reference implementation.

        Args:
            session_id: Optional session ID (for resuming existing session).
            parent_id: Optional parent session ID (for lineage tracking).
            approval_system: Optional approval system for hooks.
            display_system: Optional display system for hooks.
            session_cwd: Optional working directory for resolving local @-mentions
                like @AGENTS.md. Apps should pass their project/workspace directory.
                Defaults to bundle.base_path if not provided.
            is_resumed: Whether this session is being resumed (vs newly created).
                Controls whether session:start or session:resume events are emitted.
            before_initialize: Optional async host callback receiving the newly
                created session after resolver/working-directory capabilities are
                mounted, before module initialization and lifecycle hooks. May
                install failure policy or raise to abort. Not inherited implicitly.

        Returns:
            Initialized AmplifierSession ready for execute().

        Example:
            prepared = await bundle.prepare()
            async with prepared.create_session() as session:
                response = await session.execute("Hello!")
        """
        if self.dependency_batch is not None and not self.dependency_batch.installed:
            raise RuntimeError('Install the dependency batch before creating sessions')
        # Subscribe foundation-owned event names that are emitted by
        # amplifier-core but not in the Rust kernel's ALL_EVENTS list.
        # Idempotent and a no-op if no subscriber hooks are configured.
        from amplifier_foundation.bundle._observability import (
            FOUNDATION_OBSERVABILITY_EVENTS,
            inject_additional_events,
        )

        # A prepared bundle can create sessions with different runtime defaults.
        # Event injection and module mounts must only mutate this session's plan.
        mount_plan = deepcopy(self.mount_plan)
        inject_additional_events(mount_plan, FOUNDATION_OBSERVABILITY_EVENTS)

        from amplifier_core import AmplifierSession

        session = AmplifierSession(
            mount_plan,
            session_id=session_id,
            parent_id=parent_id,
            approval_system=approval_system,
            display_system=display_system,
            is_resumed=is_resumed,
        )

        # Mount the resolver before initialization
        await session.coordinator.mount("module-source-resolver", self.resolver)

        # Register bundle package paths for inheritance by child sessions
        # These are src/ directories from bundles like python-dev that need to be
        # on sys.path for their modules to import shared code
        if self.bundle_package_paths:
            session.coordinator.register_capability(
                "bundle_package_paths", list(self.bundle_package_paths)
            )

        # Register session working directory capability
        # This provides a unified way for tools/hooks to discover the working directory
        # instead of using Path.cwd() which returns the wrong value in server deployments.
        # The value can be updated during the session (e.g., if assistant "cd"s to subdir).
        effective_working_dir = session_cwd or self.bundle.base_path or Path.cwd()
        session.coordinator.register_capability(
            "session.working_dir", str(effective_working_dir.resolve())
        )

        # Register the mention resolver (and deduplicator) capabilities BEFORE
        # initialize() so modules mounted during session.initialize() can resolve
        # @namespace:... sources eagerly at mount time via
        # get_capability("mention_resolver") instead of getting None.
        #
        # ROOT FIX (late skill-source resolution): previously this registration
        # happened AFTER session.initialize() (guarded by "does the bundle have
        # instruction/context content"), so any module mounted during initialize()
        # -- e.g. tool-skills resolving an @namespace:skills source -- saw no
        # resolver and had to defer resolution to the first provider:request.
        # Anything that snapshots module state between mount and first prompt
        # (e.g. a CLI slash-command registry) would then see an incomplete catalog.
        #
        # Registration is unconditional (cheap to construct) because bundle
        # namespace resolution (_build_bundles_for_resolver) depends only on
        # self.bundle.source_base_paths / self.bundle.name -- both already fully
        # populated by bundle load/compose time, well before create_session() runs
        # -- and does NOT depend on whether the bundle has inline instruction or
        # context content.
        from amplifier_foundation.mentions import BaseMentionResolver
        from amplifier_foundation.mentions import ContentDeduplicator

        bundles_for_resolver = self._build_bundles_for_resolver(self.bundle)
        # Use session_cwd for local @-mentions, fall back to bundle.base_path
        resolver_base = session_cwd or self.bundle.base_path or Path.cwd()
        initial_resolver = BaseMentionResolver(
            bundles=bundles_for_resolver,
            base_path=resolver_base,
        )
        initial_deduplicator = ContentDeduplicator()
        session.coordinator.register_capability("mention_resolver", initial_resolver)
        session.coordinator.register_capability(
            "mention_deduplicator", initial_deduplicator
        )

        # Host policy must be registered before mounts and lifecycle routing.
        if before_initialize is not None:
            await before_initialize(session)
        # Initialize the session (loads all modules)
        await session.initialize()

        # Resolve any pending namespaced context references now that source_base_paths is available
        self.bundle.resolve_pending_context()

        # Capture hook metadata for SessionConfigurator using the public list_handlers() API.
        # This records which hooks are registered and which event each is bound to.
        #
        # Important limitation: the public API does NOT expose handler callables or priorities.
        # As a result, SessionConfigurator.hook_disable() works (uses public unregister(name)),
        # but hook_enable() cannot re-register a hook without a handler reference. Attempting
        # hook_enable() on a partially-captured hook raises RuntimeError with a clear message.
        #
        # The right long-term fix is to add list_handlers() metadata to include callable refs,
        # or expose a separate introspection API in amplifier-core. Until then, this is the
        # least-bad approach that uses only the stable public API and fails explicitly.
        try:
            hook_data = session.coordinator.hooks.list_handlers()
            hook_metadata: dict[str, dict[str, Any]] = {
                name: {"event": event}
                for event, names in hook_data.items()
                for name in names
            }
            session.coordinator.register_capability("hook_metadata", hook_metadata)
            logger.debug(
                "Captured %d hook registration(s) for SessionConfigurator",
                len(hook_metadata),
            )
        except Exception as exc:
            logger.debug(
                "Could not capture hook metadata for SessionConfigurator: %s", exc
            )

        # Register system prompt factory for dynamic @mention reprocessing
        # The factory is called on EVERY get_messages_for_request(), enabling:
        # - AGENTS.md changes to be picked up immediately
        # - Bundle instruction changes to take effect mid-session
        # - All @mentioned files to be re-read fresh each turn
        if (
            self.bundle.instruction
            or self.bundle.context
            or self.bundle._pending_context
        ):
            # Register mentions:resolved on the observability.events channel.
            # Guarded so empty-bundle sessions don't advertise an event that never fires.
            # See: core:docs/specs/CONTRIBUTION_CHANNELS.md
            session.coordinator.register_contributor(
                "observability.events",
                "foundation:mention-resolver",
                lambda: [_MENTIONS_RESOLVED_EVENT],
            )

            # NOTE: The "mention_resolver" / "mention_deduplicator" capabilities
            # are already registered above, BEFORE session.initialize() (see the
            # eager-resolver block earlier in this method). They are reused here
            # rather than rebuilt -- a single source of truth for the capability,
            # no duplicate BaseMentionResolver/ContentDeduplicator construction,
            # and no extra register_capability() replace() churn. The system
            # prompt factory below builds its own fresh resolver/deduplicator
            # instances per-call regardless (files may change mid-session), so
            # nothing here depends on the registered instances directly.

            # Create and register the system prompt factory
            factory = self._create_system_prompt_factory(
                self.bundle, session, session_cwd=session_cwd
            )
            context_manager = session.coordinator.get("context")
            if context_manager and hasattr(
                context_manager, "set_system_prompt_factory"
            ):
                # Context manager supports dynamic system prompt - register factory
                await context_manager.set_system_prompt_factory(factory)
            elif context_manager:
                # FALLBACK: Context manager doesn't support dynamic factory.
                # Pre-resolve @mentions now and inject as system message.
                # Trade-off: Files won't be re-read mid-session, but @mentions work.
                resolved_prompt = await factory()
                await context_manager.add_message(
                    {"role": "system", "content": resolved_prompt}
                )

        return session

    async def spawn(
        self,
        child_bundle: Bundle,
        instruction: str,
        *,
        compose: bool = True,
        parent_session: Any = None,
        session_id: str | None = None,
        orchestrator_config: dict[str, Any] | None = None,
        parent_messages: list[dict[str, Any]] | None = None,
        session_cwd: Path | None = None,
        provider_preferences: list[ProviderPreference] | None = None,
        self_delegation_depth: int = 0,
        before_initialize: Callable[[Any], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Spawn a sub-session with a child bundle.

        This is the library-level spawn method. It creates a child AmplifierSession,
        mounts modules from the bundle, executes the instruction, and returns the result.

        The app layer (CLI, API server) typically wraps this in a "spawn capability"
        function that handles additional concerns:
        - Resolving agent_name to a Bundle (this method takes a pre-resolved Bundle)
        - tool_inheritance / hook_inheritance (filtering which parent tools/hooks
          the child inherits — this is app-layer policy)
        - agent_configs (used by the app to look up agent configuration)

        See amplifier-app-cli/session_spawner.py for the reference production
        implementation of a full spawn capability.

        Args:
            child_bundle: Bundle to spawn (already resolved by app layer).
            instruction: Task instruction for the sub-session.
            before_initialize: Optional async host callback for the fresh child,
                before its modules and lifecycle hooks initialize. Hosts should
                pass the same policy installer used for root/resumed sessions.
            compose: Whether to compose child with parent bundle (default True).
            parent_session: Parent session for lineage tracking and UX inheritance.
            session_id: Optional session ID for resuming existing session.
            orchestrator_config: Optional orchestrator config to override/merge into
                the spawned session's orchestrator settings (e.g., min_delay_between_calls_ms).
            parent_messages: Optional list of messages from parent session to inject
                into child's context before execution. Enables context inheritance
                where child can reference parent's conversation history.
            provider_preferences: Optional ordered list of provider/model preferences.
                The system tries each in order until finding an available provider.
                Model names support glob patterns (e.g., "claude-haiku-*").
            self_delegation_depth: Current delegation depth for depth limiting.
                When > 0, registered as a coordinator capability so
                depth-limiting tools can read it via get_capability().

        Returns:
            Dict with "output" (response) and "session_id".

        Example:
            # App layer resolves agent name to Bundle, then calls spawn
            child_bundle = resolve_agent_bundle("bug-hunter", agent_configs)
            result = await prepared.spawn(
                child_bundle,
                "Find the bug in auth.py",
            )

            # Resume existing session
            result = await prepared.spawn(
                child_bundle,
                "Continue investigating",
                session_id=previous_result["session_id"],
            )

            # Spawn without composition (standalone bundle)
            result = await prepared.spawn(
                complete_bundle,
                "Do something",
                compose=False,
            )

            # Spawn with provider preferences (fallback chain)
            result = await prepared.spawn(
                child_bundle,
                "Analyze this code",
                provider_preferences=[
                    ProviderPreference(provider="anthropic", model="claude-haiku-*"),
                    ProviderPreference(provider="openai", model="gpt-5-mini"),
                ],
            )
        """
        # Compose with parent if requested
        effective_bundle = child_bundle
        if compose:
            effective_bundle = self.bundle.compose(child_bundle)

        # Get mount plan and create session
        child_mount_plan = effective_bundle.to_mount_plan()

        # Merge orchestrator config if provided (recipe-level override)
        if orchestrator_config:
            # Ensure orchestrator section exists
            if "orchestrator" not in child_mount_plan:
                child_mount_plan["orchestrator"] = {}
            if "config" not in child_mount_plan["orchestrator"]:
                child_mount_plan["orchestrator"]["config"] = {}
            # Merge recipe config into mount plan (recipe takes precedence)
            child_mount_plan["orchestrator"]["config"].update(orchestrator_config)

        # Apply provider preferences if specified
        # This is done before session creation so the mount plan has the right provider
        # We need to initialize a temporary session to resolve model patterns
        if provider_preferences:
            # Preserve the complete caller-selected chain on the child config.
            # A resumed child can then reapply its own routing intent before its
            # parent coordinator (and therefore its live catalog) is mounted.
            # Copy every level we expose: Bundle/agent definitions remain immutable.
            child_mount_plan["provider_preferences"] = [
                {
                    **preference.to_dict(),
                    "config": dict(preference.config),
                }
                for preference in provider_preferences
            ]
            child_mount_plan = await apply_provider_preferences_with_resolution(
                child_mount_plan,
                provider_preferences,
                # Pass parent session's coordinator for model resolution if available
                parent_session.coordinator if parent_session else None,
            )

        # Subscribe foundation-owned event names that are emitted by
        # amplifier-core but not in the Rust kernel's ALL_EVENTS list.
        # Idempotent and a no-op if no subscriber hooks are configured.
        # NOTE: This mirrors the injection in create_session() because spawn()
        # produces a fresh child_mount_plan directly from to_mount_plan() and
        # never passes through create_session().  Without this, resolve-backend
        # spawn sessions would silently drop session:config events.
        from amplifier_foundation.bundle._observability import (
            FOUNDATION_OBSERVABILITY_EVENTS,
            inject_additional_events,
        )

        inject_additional_events(child_mount_plan, FOUNDATION_OBSERVABILITY_EVENTS)

        from amplifier_core import AmplifierSession

        child_session = AmplifierSession(
            child_mount_plan,
            session_id=session_id,
            parent_id=parent_session.session_id if parent_session else None,
            approval_system=getattr(
                getattr(parent_session, "coordinator", None), "approval_system", None
            )
            if parent_session
            else None,
            display_system=getattr(
                getattr(parent_session, "coordinator", None), "display_system", None
            )
            if parent_session
            else None,
        )

        # Mount resolver and initialize
        await child_session.coordinator.mount("module-source-resolver", self.resolver)

        # Register session working directory capability for child session
        # Inherit from parent session if available, otherwise use session_cwd or defaults
        effective_child_cwd: Path
        if session_cwd:
            effective_child_cwd = session_cwd
        elif parent_session:
            # Try to inherit working_dir from parent session
            parent_wd = parent_session.coordinator.get_capability("session.working_dir")
            effective_child_cwd = (
                Path(parent_wd) if parent_wd else (self.bundle.base_path or Path.cwd())
            )
        else:
            effective_child_cwd = self.bundle.base_path or Path.cwd()
        child_session.coordinator.register_capability(
            "session.working_dir", str(effective_child_cwd.resolve())
        )

        # Register the mention resolver (and deduplicator) capabilities BEFORE
        # initialize() -- same root fix as create_session(): modules mounted
        # during child_session.initialize() (e.g. tool-skills resolving an
        # @namespace:skills source) need a real resolver at mount time, not None.
        #
        # Evidence this was previously missing entirely (worse than merely late):
        # unlike create_session(), spawn() never registered "mention_resolver" /
        # "mention_deduplicator" on the child coordinator at any point -- before
        # or after initialize(). Child sessions do not inherit capabilities from
        # the parent coordinator automatically (only session.working_dir is
        # explicitly copied above), so this was a real gap for spawned children,
        # not just a timing issue.
        from amplifier_foundation.mentions import BaseMentionResolver
        from amplifier_foundation.mentions import ContentDeduplicator

        child_bundles_for_resolver = self._build_bundles_for_resolver(
            effective_bundle
        )
        child_session.coordinator.register_capability(
            "mention_resolver",
            BaseMentionResolver(
                bundles=child_bundles_for_resolver,
                base_path=effective_child_cwd,
            ),
        )
        child_session.coordinator.register_capability(
            "mention_deduplicator", ContentDeduplicator()
        )

        if before_initialize is not None:
            await before_initialize(child_session)
        await child_session.initialize()

        # Register mentions:resolved on observability.events for child sessions.
        # spawn() bypasses create_session(), so the registration must be duplicated
        # here — guarded the same way as in create_session().
        if effective_bundle.instruction or effective_bundle.context:
            child_session.coordinator.register_contributor(
                "observability.events",
                "foundation:mention-resolver",
                lambda: [_MENTIONS_RESOLVED_EVENT],
            )

        # Register self_delegation_depth as a coordinator capability
        # tool-delegate reads this via coordinator.get_capability("self_delegation_depth")
        if self_delegation_depth > 0:
            child_session.coordinator.register_capability(
                "self_delegation_depth", self_delegation_depth
            )

        # Inject parent messages if provided (for context inheritance)
        # This allows child sessions to have awareness of parent's conversation history.
        # Only inject for new sessions, not when resuming (session_id provided).
        if parent_messages and not session_id:
            child_context = child_session.coordinator.get("context")
            if child_context and hasattr(child_context, "set_messages"):
                await child_context.set_messages(parent_messages)

        # Register system prompt factory for dynamic @mention reprocessing
        # Note: For spawned sessions, we still want dynamic system prompts so that
        # any @mentioned files are fresh (though spawn sessions are typically short-lived)
        if effective_bundle.instruction or effective_bundle.context:
            factory = self._create_system_prompt_factory(
                effective_bundle, child_session, session_cwd=session_cwd
            )
            context = child_session.coordinator.get("context")
            if context and hasattr(context, "set_system_prompt_factory"):
                await context.set_system_prompt_factory(factory)
            elif context:
                # FALLBACK: Pre-resolve @mentions for context managers without factory support
                resolved_prompt = await factory()
                await context.add_message(
                    {"role": "system", "content": resolved_prompt}
                )

        # Capture orchestrator:complete event data from child session
        from amplifier_core.models import HookResult

        completion_data: dict[str, Any] = {}

        async def _capture_orchestrator_complete(
            event: str, data: dict[str, Any]
        ) -> HookResult:
            completion_data.update(data)
            return HookResult()

        # Register temporary hook to capture structured metadata
        unregister = child_session.coordinator.hooks.register(
            "orchestrator:complete",
            _capture_orchestrator_complete,
            priority=999,  # Run last — don't interfere with other hooks
            name="_spawn_completion_capture",
        )

        # Expand @-mentions in the delegation instruction as XML context_file blocks
        # prepended inline.  The agent body is already handled by the system prompt
        # factory above; this covers the runtime task text sent by tool-delegate or
        # any other caller of spawn().
        if instruction:
            from amplifier_foundation.mentions import parse_mentions

            if parse_mentions(instruction):
                from amplifier_foundation.mentions import BaseMentionResolver
                from amplifier_foundation.mentions import ContentDeduplicator
                from amplifier_foundation.mentions import expand_mentions_in_instruction

                _instr_bundles = self._build_bundles_for_resolver(effective_bundle)
                _instr_resolver = BaseMentionResolver(
                    bundles=_instr_bundles,
                    base_path=effective_child_cwd,
                )
                instruction = await expand_mentions_in_instruction(
                    instruction,
                    resolver=_instr_resolver,
                    deduplicator=ContentDeduplicator(),
                    relative_to=effective_child_cwd,
                )

        # Execute instruction and cleanup
        try:
            response = await child_session.execute(instruction)
        finally:
            try:
                # Failed/cancelled execution can still have incurred spend.
                if parent_session:
                    await bridge_child_cost(
                        child_coordinator=child_session.coordinator,
                        parent_coordinator=parent_session.coordinator,
                        child_session_id=child_session.session_id,
                    )
            finally:
                # Unregister the temporary hook before cleanup
                unregister()
                await child_session.cleanup()

        return {
            "output": response,
            "session_id": child_session.session_id,
            # Enriched fields from orchestrator:complete event
            "status": completion_data.get("status", "success"),
            "turn_count": completion_data.get("turn_count", 1),
            "metadata": completion_data.get("metadata", {}),
        }
