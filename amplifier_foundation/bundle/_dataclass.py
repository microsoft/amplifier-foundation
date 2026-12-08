"""Bundle dataclass - the core composable unit."""

from __future__ import annotations

import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from amplifier_foundation.bundle._prepared import PreparedBundle
    from amplifier_foundation.bundle._provider_preparation import ProviderFailurePolicy

from amplifier_foundation.bundle._provenance import (
    _prov_add as _prov_add,  # re-exported for backwards compatibility
)
from amplifier_foundation.bundle._provenance import (
    build_initial_provenance,
    capture_existing_ids,
    track_provenance,
)
from amplifier_foundation.bundle._provenance import (
    tag_container_provenance as tag_container_provenance,  # re-exported for registry
)
from amplifier_foundation.configurator._types import (
    Origin as Origin,
)
from amplifier_foundation.dicts.merge import deep_merge, merge_module_lists
from amplifier_foundation.exceptions import BundleValidationError
from amplifier_foundation.paths.construction import construct_context_path
from amplifier_foundation.sources.policy import admitted_source, source_resolution_restricted

logger = logging.getLogger(__name__)


@dataclass
class Bundle:
    """Composable unit containing mount plan config and resources.

    Bundles are the core composable unit in amplifier-foundation. They contain
    mount plan configuration and resources, producing mount plans for AmplifierSession.

    Attributes:
        name: Bundle name (namespace for @mentions).
        version: Bundle version string.
        description: Optional description.
        display_name: Optional human-readable label; does not change identity.
        includes: List of bundle URIs to include.
        namespace_root: Optional path (relative to the bundle file's own directory)
            that points to where this namespace's agents/ and context/ sub-directories
            live.  Use when the bundle YAML is in a sub-directory (e.g. behaviors/) but
            its resources live in a parent directory (e.g. the bundle root).

            Example — a bundle whose YAML sits in a ``behaviors/`` sub-directory
            while its resources live at the bundle root::

                my-bundle/
                  agents/                # resources live here ...
                  context/
                  behaviors/
                    my-bundle.yaml       # ... but the YAML lives one level down

                # inside behaviors/my-bundle.yaml
                bundle:
                  name: my-bundle
                  namespace_root: ..   # agents/ lives one level above this file

            When absent (the default), the YAML file's own directory is used.  Only
            single-level relative paths are supported; 3+ level nesting is out of scope.
        session: Session config (orchestrator, context).
        providers: List of provider configs.
        tools: List of tool configs.
        hooks: List of hook configs.
        agents: Dict mapping agent name to definition.
        context: Dict mapping context name to file path.
        instruction: System instruction from markdown body.
        base_path: Path to bundle root directory (the directory containing the bundle
            file, set at load time).
        source_base_paths: Maps each namespace name → the directory under which that
            namespace's ``agents/``, ``context/``, etc. sub-directories live.

            Invariant: the value is always the *resource root*, never:
            - the git checkout root (a common mistake fixed in the registry)
            - the location of the YAML file that declared the namespace, unless
              ``namespace_root`` is absent and the YAML is the resource root

            Populated by the registry at load time:
            - For the bundle's own namespace: ``bundle.base_path`` (default) or
              ``(bundle.base_path / bundle.namespace_root).resolve()`` when
              ``namespace_root`` is declared.
            - For included bundles: the root bundle's source root.

            If a bundle's resources live in a parent directory of its YAML file,
            declare ``bundle.namespace_root`` in the frontmatter; do NOT rely on
            filesystem heuristics here.
    """

    # Metadata
    name: str
    version: str = "1.0.0"
    description: str = ""
    includes: list[str] = field(default_factory=list)
    namespace_root: str | None = None
    # Display-only metadata; keyword-only preserves existing positional callers.
    display_name: str | None = field(default=None, kw_only=True)

    # Mount plan sections
    session: dict[str, Any] = field(default_factory=dict)
    providers: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    spawn: dict[str, Any] = field(
        default_factory=dict
    )  # Spawn config (exclude_tools, etc.)

    # Resources
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    context: dict[str, Path] = field(default_factory=dict)
    instruction: str | None = None

    # Internal
    base_path: Path | None = None
    source_base_paths: dict[str, Path] = field(
        default_factory=dict
    )  # namespace → resource root dir (where agents/, context/, etc. live)
    _pending_context: dict[str, str] = field(
        default_factory=dict
    )  # Context refs needing namespace resolution
    origins: dict[str, list[Origin]] = field(
        default_factory=dict
    )  # Tracks which behaviors contributed each item: 'category:name' -> [Origin(...), ...]

    def __post_init__(self) -> None:
        """Ensure collection fields are never None.

        Protects against callers passing None explicitly (e.g., via
        dataclasses.replace or direct construction) which bypasses
        default_factory. Without this guard, 'x in self.context' raises
        TypeError: argument of type 'NoneType' is not iterable.
        """
        if self.display_name is not None and (
            not isinstance(self.display_name, str) or not self.display_name.strip()
        ):
            raise BundleValidationError("bundle.display_name must be a non-empty string")
        if self.context is None:
            self.context = {}
        if self.source_base_paths is None:
            self.source_base_paths = {}
        if self._pending_context is None:
            self._pending_context = {}
        if self.origins is None:
            self.origins = {}

    def compose(self, *others: Bundle) -> Bundle:
        """Compose this bundle with others (later overrides earlier).

        Creates a new Bundle with merged configuration. For each section:
        - session/spawn: deep merge (nested dicts merged, later wins for scalars)
        - providers/tools/hooks: merge by module ID
        - agents: later overrides earlier (by agent name)
        - context: accumulates with namespace prefix (each bundle contributes)
        - instruction: later replaces earlier

        Args:
            others: Bundles to compose with.

        Returns:
            New Bundle with merged configuration.
        """
        # Initialize source_base_paths: copy self's or create from self's name/base_path
        initial_base_paths = (
            dict(self.source_base_paths) if self.source_base_paths else {}
        )
        if self.name and self.base_path and self.name not in initial_base_paths:
            initial_base_paths[self.name] = self.base_path

        # Prefix self's context keys with bundle name to avoid collisions during compose
        initial_context: dict[str, Path] = {}
        for key, path in self.context.items():
            if self.name and ":" not in key:
                prefixed_key = f"{self.name}:{key}"
            else:
                prefixed_key = key
            initial_context[prefixed_key] = path

        # Copy pending context (already has namespace prefixes from _parse_context)
        initial_pending_context: dict[str, str] = (
            dict(self._pending_context) if self._pending_context else {}
        )

        # Compute initial provenance using the extracted helper.
        initial_provenance = build_initial_provenance(
            self, initial_context, initial_pending_context
        )

        result = Bundle(
            name=self.name,
            version=self.version,
            description=self.description,
            display_name=self.display_name,
            includes=list(self.includes),
            namespace_root=self.namespace_root,
            session=dict(self.session),
            providers=list(self.providers),
            tools=list(self.tools),
            hooks=list(self.hooks),
            spawn=dict(self.spawn),
            agents=dict(self.agents),
            context=initial_context,
            _pending_context=initial_pending_context,
            origins=initial_provenance,
            instruction=self.instruction,
            base_path=self.base_path,
            source_base_paths=initial_base_paths,
        )

        for other in others:
            # Merge other's source_base_paths, but handle other's own namespace
            # separately below so we can use the pre-resolved path (which may
            # incorporate namespace_root) rather than falling back to base_path.
            if other.source_base_paths:
                for ns, path in other.source_base_paths.items():
                    if ns == other.name:
                        continue  # handled explicitly below
                    if ns not in result.source_base_paths:
                        result.source_base_paths[ns] = path

            # Register other's own namespace.
            # Prefer the pre-resolved path from other.source_base_paths[other.name]
            # (set by registry.py at load time, possibly incorporating namespace_root)
            # over the raw other.base_path.  This avoids filesystem heuristics here.
            if other.name and other.name not in result.source_base_paths:
                if other.name in other.source_base_paths:
                    # Use the registry-resolved path; may have been adjusted by namespace_root.
                    result.source_base_paths[other.name] = other.source_base_paths[
                        other.name
                    ]
                elif other.base_path:
                    result.source_base_paths[other.name] = other.base_path

            # Metadata: later wins
            # A label belongs to its bundle identity. Never inherit an included
            # bundle's label when the new named bundle omits its own label.
            if other.name or other.display_name is not None:
                result.display_name = other.display_name
            result.name = other.name or result.name
            result.version = other.version or result.version
            if other.description:
                result.description = other.description

            # Snapshot BEFORE any merge so track_provenance() can detect new items,
            # including session/spawn/instruction changes introduced by *other*.
            existing_ids = capture_existing_ids(result)

            # Session: deep merge
            result.session = deep_merge(result.session, other.session)

            # Spawn config: deep merge (later overrides)
            result.spawn = deep_merge(result.spawn, other.spawn)

            # Module lists: merge by module ID
            result.providers = merge_module_lists(result.providers, other.providers)
            result.tools = merge_module_lists(result.tools, other.tools)
            result.hooks = merge_module_lists(result.hooks, other.hooks)

            # Agents: later overrides
            result.agents.update(other.agents)

            # Context: accumulate with bundle prefix to avoid collisions.
            for key, path in other.context.items():
                if other.name and ":" not in key:
                    prefixed_key = f"{other.name}:{key}"
                else:
                    prefixed_key = key
                result.context[prefixed_key] = path

            # Pending context: accumulate.
            if other._pending_context:
                result._pending_context.update(other._pending_context)

            # Instruction: later replaces
            if other.instruction:
                result.instruction = other.instruction

            # Base path: use other's (the bundle being composed in) if set
            # In typical usage: result.compose(user_bundle), so other=user_bundle
            # This ensures @AGENTS.md resolves relative to user's project, not cache
            if other.base_path:
                result.base_path = other.base_path

            # Tag origins for all newly introduced items and overlay other's chain.
            track_provenance(result, other, existing_ids)

        return result

    def to_mount_plan(self) -> dict[str, Any]:
        """Compile to mount plan for AmplifierSession.

        Returns:
            Dict suitable for AmplifierSession.create().
        """
        mount_plan: dict[str, Any] = {}

        if self.session:
            mount_plan["session"] = dict(self.session)

        if self.providers:
            mount_plan["providers"] = list(self.providers)

        if self.tools:
            mount_plan["tools"] = list(self.tools)

        if self.hooks:
            mount_plan["hooks"] = list(self.hooks)

        # Agents go in mount plan for sub-session delegation
        if self.agents:
            mount_plan["agents"] = dict(self.agents)

        # Spawn config for tool filtering in spawned agents
        if self.spawn:
            mount_plan["spawn"] = dict(self.spawn)

        # Modules may add runtime defaults to nested config during mount. Keep
        # those changes out of this reusable bundle and future child plans.
        return deepcopy(mount_plan)

    async def prepare(
        self,
        install_deps: bool = True,
        source_resolver: Callable[[str, str], str] | None = None,
        progress_callback: Callable[[str, str], None] | None = None,
        strict: bool = False,
        *,
        cache_dir: Path | None = None,
        refresh_dependencies: bool = False,
        install_overrides: Path | None = None,
        provider_failure_policy: ProviderFailurePolicy | None = None,
        dependency_batch=None,
    ) -> PreparedBundle:
        """Prepare bundle for execution by activating all modules.

        Downloads and installs all modules specified in the bundle's mount plan,
        making them importable. Returns a PreparedBundle containing the mount plan
        and a module resolver for use with AmplifierSession.

        This is the turn-key method for apps that want to load a bundle and
        execute it without managing module resolution themselves.

        Args:
            install_deps: Whether to install Python dependencies for modules.
            source_resolver: Optional callback (module_id, original_source) -> resolved_source.
                Allows app-layer source override policy to be applied before activation.
                If provided, each module's source is passed through this resolver,
                enabling settings-based overrides without foundation knowing about settings.
            progress_callback: Optional callback(action, detail) for progress reporting.
                Called at key phases during preparation to report what is happening.
                Actions include "installing_package", "activating", "installing".
            strict: If True, any module that fails to activate raises
                ModuleActivationError instead of being logged and skipped.
                Mirrors BundleRegistry(strict=...), which governs include
                failures. Without this, a bundle whose modules fail to download
                still returns a PreparedBundle -- just missing capabilities.
            cache_dir: Optional app-owned module cache. Applies to initial,
                agent-specific, and lazy module activation through the prepared
                resolver. Defaults to the shared Amplifier cache; choosing a
                cache does not change AMPLIFIER_HOME or session storage.
            refresh_dependencies: Resolve module and bundle-package dependencies
                afresh (including transitive Git refs), bypassing installed-version
                shortcuts. Opt in only while preparing a NEW isolated generation,
                before recording its resolved graph; never on an ordinary resume
                or rollback. Source checkout refresh remains the caller's policy.
                Applies to agent/lazy activation through this prepared resolver too.
            install_overrides: Explicit uv overrides file for host-qualified
                dependencies such as native wheels. Replaces automatic overrides
                based on installed versions; the file is never modified.
            provider_failure_policy: Optional async callback receiving a private
                ProviderPreparationFailure. Returning accepts that provider's
                source-resolution/activation failure; raising aborts preparation.
                Provider entries remain in the plan, with failed sources blocked
                in the prepared resolver. Non-provider strictness and bundle
                package failures are unchanged. Not a routing fallback policy.
            dependency_batch: Optional DependencyBatch for isolated preparation.
                Collect dependencies across multiple bundles, then call its
                install() once before creating any session. Ordinary callers
                retain immediate installation and their existing policy.

        Returns:
            PreparedBundle with mount_plan and create_session() helper.

        Example:
            bundle = await load_bundle("git+https://...")
            prepared = await bundle.prepare()
            async with prepared.create_session() as session:
                response = await session.execute("Hello!")

            # Or manually:
            session = AmplifierSession(config=prepared.mount_plan)
            await session.coordinator.mount("module-source-resolver", prepared.resolver)
            await session.initialize()

            # With source overrides (app-layer policy):
            def resolve_with_overrides(module_id: str, source: str) -> str:
                return overrides.get(module_id) or source
            prepared = await bundle.prepare(source_resolver=resolve_with_overrides)
        """
        from amplifier_foundation.bundle._prepared import (
            BundleModuleResolver,
            PreparedBundle,
        )
        from amplifier_foundation.modules.activator import (
            BundlePackageInstallError,
            ModuleActivator,
        )

        # Get mount plan
        mount_plan = self.to_mount_plan()

        # Create activator with bundle's base_path so relative module paths
        # like ./modules/foo resolve relative to the bundle, not cwd
        activator = ModuleActivator(
            cache_dir=cache_dir,
            install_deps=install_deps,
            base_path=self.base_path,
            strict=strict,
            refresh_dependencies=refresh_dependencies,
            install_overrides=install_overrides,
            dependency_batch=dependency_batch,
        )

        # Only explicit host policy opts providers out of strict aggregate
        # preparation. Other module and bundle-package rules stay intact.
        from amplifier_foundation.bundle._provider_preparation import (
            ProviderPreparation,
        )

        provider_preparation = (
            ProviderPreparation(provider_failure_policy)
            if provider_failure_policy
            else None
        )
        modules_to_activate = []

        # Helper to apply source resolver if provided
        def resolve_source(mod_spec: dict) -> dict:
            if source_resolver and "module" in mod_spec and "source" in mod_spec:
                resolved = source_resolver(mod_spec["module"], mod_spec["source"])
                if resolved != mod_spec["source"]:
                    # Copy to avoid mutating original
                    mod_spec = {**mod_spec, "source": resolved}
            return mod_spec

        # Session orchestrator and context
        session_config = mount_plan.get("session", {})
        if isinstance(session_config.get("orchestrator"), dict):
            orch = session_config["orchestrator"]
            if "source" in orch:
                modules_to_activate.append(resolve_source(orch))
        if isinstance(session_config.get("context"), dict):
            ctx = session_config["context"]
            if "source" in ctx:
                modules_to_activate.append(resolve_source(ctx))

        # Providers, tools, hooks
        for section in ["providers", "tools", "hooks"]:
            for mod_spec in mount_plan.get(section, []):
                if isinstance(mod_spec, dict) and "source" in mod_spec:
                    if section == "providers" and provider_preparation is not None:
                        provider_preparation.specs.append((deepcopy(mod_spec), None))
                    else:
                        modules_to_activate.append(resolve_source(mod_spec))

        # Pre-activate modules declared in agent configs so child sessions
        # can find them via the inherited BundleModuleResolver.
        # Without this, spawned agent sessions fail silently when their
        # orchestrator/provider/tool modules aren't in the resolver's paths.
        agents_section = mount_plan.get("agents", {})
        def agent_declarations(values):
            for name, definition in values.items():
                yield name, definition
                if dependency_batch is not None and isinstance(definition, dict):
                    yield from agent_declarations(definition.get("agents", {}))

        for _agent_name, agent_def in agent_declarations(agents_section):
            if not isinstance(agent_def, dict):
                continue

            # Agent's session orchestrator and context
            agent_session = agent_def.get("session", {})
            if isinstance(agent_session, dict):
                agent_orch = agent_session.get("orchestrator")
                if isinstance(agent_orch, dict) and "source" in agent_orch:
                    modules_to_activate.append(resolve_source(agent_orch))

                agent_ctx = agent_session.get("context")
                if isinstance(agent_ctx, dict) and "source" in agent_ctx:
                    modules_to_activate.append(resolve_source(agent_ctx))

            # Agent's providers, tools, hooks
            for agent_section in ("providers", "tools", "hooks"):
                agent_mods = agent_def.get(agent_section, [])
                if isinstance(agent_mods, list):
                    for mod_spec in agent_mods:
                        if isinstance(mod_spec, dict) and "source" in mod_spec:
                            if (
                                agent_section == "providers"
                                and provider_preparation is not None
                            ):
                                provider_preparation.specs.append(
                                    (deepcopy(mod_spec), _agent_name)
                                )
                            else:
                                modules_to_activate.append(resolve_source(mod_spec))

        provider_sources = (
            await provider_preparation.resolve(resolve_source)
            if provider_preparation is not None
            else []
        )

        # Phase 1: schema-only modes walk.
        # Validates contributes structure; actual module activation for contributed
        # sources defers to v1.1 when contributes.tools joins.
        # Warnings are logged but do not fail prepare().
        mode_warnings = self.validate_modes()

        # CRITICAL: Install bundle packages BEFORE activating modules.
        # Modules may import from their parent bundle's package (e.g., a tool
        # module importing helpers from `amplifier_bundle_<name>`), so the package
        # must be present before activate_all(). The decision is made from the
        # modules just collected: a root is installed only when one of ITS declared
        # modules resolves inside it. A root pyproject alone is not a reason -- for
        # an application repo shipping a skills-only behavior it would install the
        # application into this environment, and fail every session when it can't.
        # An immutable host still needs executable package admission when no
        # installation is requested. The activator separates that check from
        # dependency preparation; content-only roots remain source-only.
        if install_deps or source_resolution_restricted():
            declared_sources = [
                m["source"]
                for m in [*modules_to_activate, *provider_sources]
                if isinstance(m.get("source"), str)
            ]
            admitted_module_paths = None
            if source_resolution_restricted():
                # Classify exact module paths once for this root-package loop,
                # not once per root. Actual activation still admits packages
                # afresh; these source reads never authorize executable use.
                admitted_module_paths = tuple(
                    admitted.active_path
                    for source in dict.fromkeys(declared_sources)
                    if source and (admitted := admitted_source(
                        source, base_path=activator._resolver.base_path, purpose="source"
                    )) is not None
                )
            # This bundle's own package: a failure here is a failure of the bundle
            # being prepared, so it propagates (attributed to this root).
            if self.base_path:
                await activator.activate_bundle_package(
                    self.base_path,
                    progress_callback=progress_callback,
                    module_sources=declared_sources,
                    _admitted_module_paths=admitted_module_paths,
                )
            # Included bundles' packages. Honor `strict` exactly as module
            # activation does: strict raises; otherwise the include's package is
            # skipped with a warning naming it, and any module that truly needed it
            # fails on its own, by name, in activate_all().
            for _namespace, bundle_path in self.source_base_paths.items():
                if not bundle_path or bundle_path == self.base_path:
                    continue
                try:
                    await activator.activate_bundle_package(
                        bundle_path,
                        progress_callback=progress_callback,
                        module_sources=declared_sources,
                        _admitted_module_paths=admitted_module_paths,
                    )
                except BundlePackageInstallError as exc:
                    if strict:
                        raise
                    logger.warning(
                        f"Included bundle '{_namespace}' package skipped: {exc}"
                    )

        # Activate all modules and get their paths
        module_paths = await activator.activate_all(
            modules_to_activate, progress_callback=progress_callback
        )

        if provider_preparation is not None:
            module_paths.update(
                await provider_preparation.activate(activator, progress_callback)
            )

        # Save install state to disk for fast subsequent startups
        activator.finalize()

        # Create resolver from activated paths with activator for lazy activation
        # This enables child sessions to activate agent-specific modules on-demand
        resolver = BundleModuleResolver(
            module_paths,
            activator=activator,
            source_paths=provider_preparation.source_paths
            if provider_preparation
            else None,
            source_failures=provider_preparation.failed_sources
            if provider_preparation
            else None,
        )

        # Get bundle package paths for inheritance by child sessions
        bundle_package_paths = activator.bundle_package_paths

        # Build module_exports map for deterministic provenance lookup.
        # Uses the hand-maintained KNOWN_MODULE_EXPORTS map (v1 stopgap).
        from amplifier_foundation.modules._module_exports import KNOWN_MODULE_EXPORTS

        module_exports: dict[str, list[str]] = dict(KNOWN_MODULE_EXPORTS)

        return PreparedBundle(
            mount_plan=mount_plan,
            resolver=resolver,
            bundle=self,
            dependency_batch=dependency_batch,
            bundle_package_paths=bundle_package_paths,
            mode_warnings=mode_warnings,
            module_exports=module_exports,
            provider_preparation_failures=tuple(provider_preparation.failures)
            if provider_preparation
            else (),
        )

    def resolve_context_path(self, name: str) -> Path | None:
        """Resolve context file by name.

        Args:
            name: Context name.

        Returns:
            Path to context file, or None if not found.
        """
        # Check registered context
        if name in self.context:
            return self.context[name]

        # Try constructing path from base
        if self.base_path:
            path = construct_context_path(self.base_path, name)
            if path.exists():
                return path

        return None

    def resolve_agent_path(self, name: str) -> Path | None:
        """Resolve agent file by name.

        Handles both namespaced and simple names:
        - ``"foundation:bug-hunter"`` → ``source_base_paths["foundation"] / "agents" / "bug-hunter.md"``
        - ``"bug-hunter"`` → ``self.base_path / "agents" / "bug-hunter.md"``

        For namespaced agents, the lookup key in ``source_base_paths`` is the namespace
        portion of the name.  ``source_base_paths[namespace]`` is the *resource root* for
        that namespace — the directory that contains the ``agents/`` sub-directory.

        **It is never the git checkout root and never the YAML file's directory unless
        those happen to be the resource root.**  Bundle authors whose YAML lives in a
        sub-directory but whose agents live in the parent must declare ``namespace_root``
        in the bundle frontmatter so the registry sets ``source_base_paths[name]``
        correctly at load time.

        Fallback: if the namespace is not in ``source_base_paths`` but matches
        ``self.name``, ``self.base_path`` is used as a last resort.

        Args:
            name: Agent name (may include bundle namespace prefix).

        Returns:
            Path to agent ``.md`` file, or None if not found.
        """
        # Check for namespaced agent (e.g., "foundation:bug-hunter")
        if ":" in name:
            namespace, simple_name = name.split(":", 1)

            # First, try source_base_paths for included bundles
            if namespace in self.source_base_paths:
                agent_path = (
                    self.source_base_paths[namespace] / "agents" / f"{simple_name}.md"
                )
                if agent_path.exists():
                    return agent_path

            # Fall back to self.base_path if namespace matches self.name
            if namespace == self.name and self.base_path:
                agent_path = self.base_path / "agents" / f"{simple_name}.md"
                if agent_path.exists():
                    return agent_path
        else:
            # No namespace - look in self.base_path
            simple_name = name
            if self.base_path:
                agent_path = self.base_path / "agents" / f"{simple_name}.md"
                if agent_path.exists():
                    return agent_path

        return None

    def get_system_instruction(self) -> str | None:
        """Get the system instruction for this bundle.

        Returns:
            Instruction text, or None if not set.
        """
        return self.instruction

    def resolve_pending_context(self) -> None:
        """Resolve any pending namespaced context references using source_base_paths.

        Context includes with namespace prefixes (e.g., "foundation:context/file.md")
        are stored as pending during parsing because source_base_paths isn't available
        yet. This method resolves them after composition when source_base_paths is
        fully populated.

        Call this before accessing self.context to ensure all paths are resolved.
        """
        if not self._pending_context:
            return

        for name, ref in list(self._pending_context.items()):
            # ref format: "namespace:path/to/file.md"
            if ":" not in ref:
                continue

            namespace, path_part = ref.split(":", 1)

            # Try to resolve using source_base_paths
            if namespace in self.source_base_paths:
                base = self.source_base_paths[namespace]
                resolved_path = construct_context_path(base, path_part)
                self.context[name] = resolved_path
                del self._pending_context[name]
            elif self.base_path:
                # Fallback: if namespace matches this bundle's name, use base_path
                # This handles self-referencing context includes
                if namespace == self.name:
                    resolved_path = construct_context_path(self.base_path, path_part)
                    self.context[name] = resolved_path
                    del self._pending_context[name]

    def load_agent_metadata(self) -> None:
        """Load full metadata for all agents from their .md files.

        Updates self.agents in-place with description and other meta fields
        loaded from agent .md files. Uses resolve_agent_path() to find files.

        Call after composition when source_base_paths is fully populated.
        This is similar to resolve_pending_context() which also needs
        source_base_paths for namespace resolution.

        Agents with inline definitions (description already set) are preserved;
        file metadata only fills in missing fields.
        """
        if not self.agents:
            return

        for agent_name, agent_config in self.agents.items():
            path = self.resolve_agent_path(agent_name)
            if path and path.exists():
                try:
                    file_metadata = _load_agent_file_metadata(path, agent_name)
                    # Merge: file metadata fills gaps, doesn't override explicit config
                    for key, value in file_metadata.items():
                        if key not in agent_config or not agent_config.get(key):
                            agent_config[key] = value
                except Exception as e:
                    logger.warning(
                        f"Failed to load metadata for agent '{agent_name}': {e}"
                    )

    def validate_modes(self) -> list[str]:
        """Scan modes/ directory for .md files and validate their schema.

        Phase 1 of the modes walk: schema-validation-only.  Checks that each
        mode file is parseable and that its ``contributes`` block, when present,
        is a dict.  Actual module activation for contributed sources is deferred
        to v1.1 when ``contributes.tools`` joins.

        Warnings are logged but do not fail prepare().

        Returns:
            List of warning strings (empty when everything is valid).
        """
        warnings: list[str] = []

        if not self.base_path:
            return warnings

        modes_dir = self.base_path / "modes"
        if not modes_dir.is_dir():
            return warnings

        for mode_path in sorted(modes_dir.glob("*.md")):
            try:
                meta = _load_mode_file_metadata(mode_path, fallback_name=mode_path.stem)
            except Exception as exc:
                msg = f"{mode_path.name}: failed to parse frontmatter: {exc}"
                warnings.append(msg)
                logger.warning(msg)
                continue

            contributes = meta.get("contributes", {})
            if not isinstance(contributes, dict):
                msg = (
                    f"{mode_path.name}: 'contributes' must be a dict;"
                    f" got {type(contributes).__name__}"
                )
                warnings.append(msg)
                logger.warning(msg)
                continue

            # Inner shape validation for each supported category
            _KNOWN_CONTRIBUTES_KEYS = frozenset({"agents", "context", "skills"})
            for key in contributes:
                if key not in _KNOWN_CONTRIBUTES_KEYS:
                    msg = (
                        f"{mode_path.name}: unknown key {key!r} in 'contributes'"
                        f" — expected one of {sorted(_KNOWN_CONTRIBUTES_KEYS)}"
                    )
                    warnings.append(msg)
                    logger.warning(msg)

            # agents: must be dict[str, dict]
            agents_val = contributes.get("agents")
            if agents_val is not None:
                if not isinstance(agents_val, dict):
                    msg = (
                        f"{mode_path.name}: 'contributes.agents' must be a dict"
                        f" mapping str \u2192 dict; got {type(agents_val).__name__}"
                    )
                    warnings.append(msg)
                    logger.warning(msg)
                else:
                    for agent_name, agent_cfg in agents_val.items():
                        if not isinstance(agent_cfg, dict):
                            msg = (
                                f"{mode_path.name}: 'contributes.agents[{agent_name!r}]'"
                                f" must be a dict; got {type(agent_cfg).__name__}"
                            )
                            warnings.append(msg)
                            logger.warning(msg)

            # context: must be list[str]
            context_val = contributes.get("context")
            if context_val is not None:
                if not isinstance(context_val, list):
                    msg = (
                        f"{mode_path.name}: 'contributes.context' must be a list"
                        f" of strings; got {type(context_val).__name__}"
                    )
                    warnings.append(msg)
                    logger.warning(msg)
                else:
                    for i, entry in enumerate(context_val):
                        if not isinstance(entry, str):
                            msg = (
                                f"{mode_path.name}: 'contributes.context[{i}]'"
                                f" must be a string; got {type(entry).__name__}"
                            )
                            warnings.append(msg)
                            logger.warning(msg)

            # skills: must be list[str]
            skills_val = contributes.get("skills")
            if skills_val is not None:
                if not isinstance(skills_val, list):
                    msg = (
                        f"{mode_path.name}: 'contributes.skills' must be a list"
                        f" of strings; got {type(skills_val).__name__}"
                    )
                    warnings.append(msg)
                    logger.warning(msg)
                else:
                    for i, entry in enumerate(skills_val):
                        if not isinstance(entry, str):
                            msg = (
                                f"{mode_path.name}: 'contributes.skills[{i}]'"
                                f" must be a string; got {type(entry).__name__}"
                            )
                            warnings.append(msg)
                            logger.warning(msg)

        return warnings

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_path: Path | None = None) -> Bundle:
        """Create Bundle from parsed dict (from YAML/frontmatter).

        Args:
            data: Dict with bundle configuration.
            base_path: Path to bundle root directory.

        Returns:
            Bundle instance.

        Raises:
            BundleValidationError: If providers, tools, or hooks contain malformed items.
        """
        bundle_meta = data.get("bundle", {})
        bundle_name = bundle_meta.get("name", "")
        namespace_root = bundle_meta.get("namespace_root")

        # Validate module lists before using them
        providers = _validate_module_list(
            data.get("providers", []), "providers", bundle_name, base_path
        )
        tools = _validate_module_list(
            data.get("tools", []), "tools", bundle_name, base_path
        )
        hooks = _validate_module_list(
            data.get("hooks", []), "hooks", bundle_name, base_path
        )

        # Parse context - returns (resolved, pending) tuple
        resolved_context, pending_context = _parse_context(
            data.get("context", {}), base_path
        )

        return cls(
            name=bundle_name,
            version=bundle_meta.get("version", "1.0.0"),
            description=bundle_meta.get("description", ""),
            display_name=bundle_meta.get("display_name"),
            includes=data.get("includes", []),
            namespace_root=namespace_root,
            session=data.get("session", {}),
            providers=providers,
            tools=tools,
            hooks=hooks,
            spawn=data.get("spawn", {}),
            agents=_parse_agents(data.get("agents", {}), base_path),
            context=resolved_context,
            _pending_context=pending_context,
            instruction=None,  # Set separately from markdown body
            base_path=base_path,
        )


def _parse_agents(
    agents_config: dict[str, Any] | str | list[Any],
    base_path: Path | None,
) -> dict[str, dict[str, Any]]:
    """Parse agents config section.

    Handles both include lists and direct definitions.

    The bundle `agents:` key is overloaded with two unrelated meanings,
    distinguished only by value TYPE:
      - dict:       the agent roster (include list / inline definitions),
                    handled entirely by this function.
      - str/list:   the "Smart Single Value" access-control declaration
                    ("all" | "none" | [agent names]) that restricts which
                    sub-agents a spawned session may delegate to. That form
                    isn't a roster at all -- it's carried through as-is by
                    the config dict (see _load_agent_file_metadata), so
                    here we simply return an empty roster rather than
                    attempting to parse it as one.
    """
    if not agents_config:
        return {}

    if isinstance(agents_config, (str, list)):
        return {}

    result: dict[str, dict[str, Any]] = {}

    # Handle include list
    if "include" in agents_config:
        for name in agents_config["include"]:
            result[name] = {"name": name}

    # Handle direct definitions
    for key, value in agents_config.items():
        if key != "include" and isinstance(value, dict):
            result[key] = value

    return result


def _load_agent_file_metadata(path: Path, fallback_name: str) -> dict[str, Any]:
    """Load agent config from a .md file.

    Extracts both metadata (name, description) from the meta: section AND
    mount plan sections (tools, providers, hooks, session) from top-level
    frontmatter. This allows agents to define their own tools that will be
    used when the agent is spawned.

    Args:
        path: Path to agent .md file
        fallback_name: Name to use if not specified in file

    Returns:
        Dict with name, description, instruction (from markdown body),
        and optionally tools, providers, hooks, session if defined.
    """
    from amplifier_foundation.io.frontmatter import parse_frontmatter

    text = path.read_text(encoding="utf-8")
    frontmatter, body = parse_frontmatter(text)

    # Agents use meta: section (not bundle:)
    meta = frontmatter.get("meta", {})
    if not meta:
        # Some agents might have flat frontmatter without meta wrapper
        if "name" in frontmatter or "description" in frontmatter:
            meta = frontmatter
        else:
            meta = {}

    result = {
        "name": meta.get("name", fallback_name),
        "description": meta.get("description", ""),
        **{k: v for k, v in meta.items() if k not in ("name", "description")},
    }

    # Extract top-level mount plan sections (tools, providers, hooks, session)
    # These are siblings to meta:, not nested inside it
    # This enables agents to define their own tools that get loaded at spawn time
    if "tools" in frontmatter:
        result["tools"] = frontmatter["tools"]
    if "providers" in frontmatter:
        result["providers"] = frontmatter["providers"]
    if "hooks" in frontmatter:
        result["hooks"] = frontmatter["hooks"]
    if "session" in frontmatter:
        result["session"] = frontmatter["session"]
    if "provider_preferences" in frontmatter:
        result["provider_preferences"] = frontmatter["provider_preferences"]

    if "model_role" in frontmatter:
        result["model_role"] = frontmatter["model_role"]

    # Top-level `agents:` is overloaded with two unrelated meanings, distinguished
    # only by value TYPE:
    #   - dict:     an agent roster (include list / inline definitions). That form
    #               is bundle-level configuration, not something an individual
    #               agent file declares about itself -- leave it dropped here, as
    #               it always has been; rosters are parsed by _parse_agents via
    #               the bundle path.
    #   - str/list: the "Smart Single Value" access-control declaration
    #               ("all" | "none" | [agent names]) that restricts which
    #               sub-agents this agent's spawned session may delegate to.
    #               This is the form we must forward so amplifier-app-cli's
    #               spawner can honor it.
    if "agents" in frontmatter:
        agents_value = frontmatter["agents"]
        if isinstance(agents_value, str):
            if agents_value not in ("all", "none"):
                raise ValueError(
                    f"Invalid 'agents' value in {path}: {agents_value!r} (str). "
                    'Expected "all", "none", a list of agent names, or a mapping '
                    "of agent definitions."
                )
            result["agents"] = agents_value
        elif isinstance(agents_value, list):
            result["agents"] = agents_value
        elif isinstance(agents_value, dict):
            pass  # roster form -- not forwarded from the agent-file layer
        else:
            raise ValueError(
                f"Invalid 'agents' value in {path}: {agents_value!r} "
                f'({type(agents_value).__name__}). Expected "all", "none", '
                "a list of agent names, or a mapping of agent definitions."
            )

    # Include instruction from markdown body (same as bundle loading does)
    if body and body.strip():
        result["instruction"] = body.strip()

    return result


def _load_mode_file_metadata(path: Path, fallback_name: str) -> dict[str, Any]:
    """Load mode config from a .md file.

    Extracts metadata from the mode: frontmatter section, including name,
    description, advertised flag, contributes block, and any additional keys.
    The markdown body is included as the instruction.

    Args:
        path: Path to mode .md file
        fallback_name: Name to use if not specified in file

    Returns:
        Dict with name, description, advertised, contributes, instruction
        (from markdown body), and any additional mode section keys.
    """
    from amplifier_foundation.io.frontmatter import parse_frontmatter

    text = path.read_text(encoding="utf-8")
    frontmatter, body = parse_frontmatter(text)

    # Modes use mode: section
    mode_section = frontmatter.get("mode", {})
    if not isinstance(mode_section, dict):
        mode_section = {}

    # Build result with backward-compatible defaults
    result: dict[str, Any] = {
        "name": mode_section.get("name", fallback_name),
        "description": mode_section.get("description", ""),
        "advertised": mode_section.get("advertised", True),
        "contributes": mode_section.get("contributes", {}) or {},
    }

    # Pass through remaining mode_section keys verbatim if not already in result
    for key, value in mode_section.items():
        if key not in result:
            result[key] = value

    # Include instruction from markdown body
    if body and body.strip():
        result["instruction"] = body.strip()

    return result


def _parse_context(
    context_config: dict[str, Any], base_path: Path | None
) -> tuple[dict[str, Path], dict[str, str]]:
    """Parse context config section.

    Handles both include lists and direct path mappings.
    Context names with bundle prefix (e.g., "foundation:file.md") are stored
    as pending for later resolution using source_base_paths.

    Returns:
        Tuple of (resolved_context, pending_context):
        - resolved_context: Dict of name -> Path for immediately resolvable paths
        - pending_context: Dict of name -> original_ref for namespaced refs needing
          deferred resolution via source_base_paths
    """
    if not context_config:
        return {}, {}

    resolved: dict[str, Path] = {}
    pending: dict[str, str] = {}

    # Handle include list
    if "include" in context_config:
        for name in context_config["include"]:
            if ":" in name:
                # Has namespace prefix - needs deferred resolution via source_base_paths
                # Store the original ref for resolution later when source_base_paths is available
                pending[name] = name
            elif base_path:
                # No namespace prefix - resolve immediately using local base_path
                resolved[name] = construct_context_path(base_path, name)

    # Handle direct path mappings (no namespace support for direct mappings)
    for key, value in context_config.items():
        if key != "include" and isinstance(value, str):
            if base_path:
                resolved[key] = base_path / value
            else:
                resolved[key] = Path(value)

    return resolved, pending


def _validate_module_list(
    items: Any,
    field_name: str,
    bundle_name: str,
    base_path: Path | None,
) -> list[dict[str, Any]]:
    """Validate that a module list contains only dicts with required keys.

    Args:
        items: The items to validate (should be a list of dicts).
        field_name: Name of the field being validated (e.g., "tools", "providers").
        bundle_name: Bundle name for error messages.
        base_path: Bundle base path for error messages.

    Returns:
        The validated items list (unchanged if valid).

    Raises:
        BundleValidationError: If items is not a list or contains non-dict items.
    """
    if not items:
        return []

    if not isinstance(items, list):
        bundle_identifier = bundle_name or str(base_path) or "unknown"
        raise BundleValidationError(
            f"Bundle '{bundle_identifier}' has malformed {field_name}: "
            f"expected list, got {type(items).__name__}.\n"
            f"Correct format: {field_name}: [{{module: 'module-id', source: 'git+https://...'}}]"
        )

    for i, item in enumerate(items):
        if not isinstance(item, dict):
            bundle_identifier = bundle_name or str(base_path) or "unknown"
            raise BundleValidationError(
                f"Bundle '{bundle_identifier}' has malformed {field_name}[{i}]: "
                f"expected dict with 'module' and 'source' keys, got {type(item).__name__} {item!r}.\n"
                f"Correct format: {field_name}: [{{module: 'module-id', source: 'git+https://...'}}]"
            )

    # Resolve relative source paths to absolute (before composition can change base_path)
    # This fixes issue #190: relative paths must be resolved at parse time
    if base_path:
        resolved_items = []
        for item in items:
            source = item.get("source", "")
            if isinstance(source, str) and (
                source.startswith("./") or source.startswith("../")
            ):
                # Resolve relative path against bundle's base_path
                resolved_source = str((base_path / source).resolve())
                # Copy dict to avoid mutating original
                item = {**item, "source": resolved_source}
            resolved_items.append(item)
        return resolved_items

    return items
