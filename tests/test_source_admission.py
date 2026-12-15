"""Real resolver consumers must not reach source handlers under admission."""

import asyncio
import sys
from pathlib import Path

import pytest

from amplifier_foundation import Bundle
from amplifier_foundation.bundle._prepared import (
    BundleModuleResolver,
    BundleModuleSource,
)
from amplifier_foundation.modules.activator import ModuleActivator, bundle_root_declares_module
from amplifier_foundation.paths.resolution import ResolvedSource
from amplifier_foundation.registry import BundleRegistry
from amplifier_foundation.sources import (
    SOURCE_RESOLUTION_POLICY_VERSION,
    SimpleSourceResolver,
    SourceResolutionDenied,
    source_resolution_policy,
)

URI = "git+https://example.test/provider@main"


@pytest.fixture
def no_handlers(monkeypatch):
    calls = []

    async def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Handler resolution bypassed admission")

    for name in ("file", "git", "http", "zip"):
        module = __import__("amplifier_foundation.sources." + name, fromlist=["x"])
        cls = getattr(
            module,
            {
                "file": "FileSourceHandler",
                "git": "GitSourceHandler",
                "http": "HttpSourceHandler",
                "zip": "ZipSourceHandler",
            }[name],
        )
        monkeypatch.setattr(cls, "resolve", forbidden)
    return calls


def admission(root, *, bindings=None):
    bindings = bindings or {URI: root, str(root): root}

    def admit(uri, *, base_path, purpose):
        if uri not in bindings:
            raise SourceResolutionDenied("Unbound source")
        return ResolvedSource(active_path=bindings[uri], source_root=root)

    return admit


def purpose_admission(root, bindings, packages, seen):
    """Synthetic host keeps source membership distinct from executable approval."""
    def admit(uri, *, base_path, purpose):
        seen.append((uri, purpose))
        if uri not in bindings:
            raise SourceResolutionDenied("Unbound source")
        path = bindings[uri]
        if purpose == "package" and path not in packages:
            raise SourceResolutionDenied("No qualified package")
        return ResolvedSource(path, root)
    return admit


@pytest.mark.asyncio
async def test_real_registry_and_activation_zero_handler_cache_writes(
    tmp_path, no_handlers
):
    root = tmp_path / "approved"
    root.mkdir()
    (root / "bundle.yaml").write_text("bundle:\n  name: approved\n")
    cache = tmp_path / "absent-cache"
    admit = admission(root)
    registry = BundleRegistry(tmp_path / "registry", strict=True, persist=False)
    activator = ModuleActivator(cache_dir=cache, install_deps=False)
    before = set(tmp_path.rglob("*"))
    previous_path = list(sys.path)
    try:
        with source_resolution_policy(admit):
            bundle = await registry.load(URI)
            assert bundle.name == "approved"
            assert await activator.activate("provider-test", URI) == root
            assert await activator.activate("provider-test", URI) == root
            assert await registry.load(URI) is bundle
            assert await asyncio.create_task(
                SimpleSourceResolver(cache).resolve(URI)
            ) == ResolvedSource(root, root)
            prepared = await Bundle.from_dict(
                {
                    "bundle": {"name": "consumer"},
                    "tools": [{"module": "tool-test", "source": URI}],
                }
            ).prepare(install_deps=False, strict=True, cache_dir=cache)
            assert prepared.resolver.resolve("tool-test", URI).resolve() == root
            assert ("tool-test", None, root) in prepared.resolver.prepared_sources()
    finally:
        sys.path[:] = previous_path
    assert not no_handlers
    assert not cache.exists()
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        URI,
        "https://example.test/source",
        "zip+https://example.test/source.zip",
        "file:///unbound",
        "../unbound",
        "malformed-source",
    ],
)
async def test_unbound_all_schemes_no_fallback(tmp_path, no_handlers, uri):
    def refuse(uri, *, base_path, purpose):
        raise SourceResolutionDenied("Unbound source")

    cache = tmp_path / "cache"
    with source_resolution_policy(refuse):
        with pytest.raises(SourceResolutionDenied):
            await SimpleSourceResolver(cache).resolve(uri)
    assert not cache.exists()
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["none", "relative", "missing", "escape", "symlink"])
async def test_invalid_admitted_results_refused(tmp_path, no_handlers, kind):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("external")
    link = root / "link"
    link.symlink_to(outside)
    results = {
        "none": None,
        "relative": ResolvedSource(Path("relative"), root),
        "missing": ResolvedSource(root / "missing", root),
        "escape": ResolvedSource(outside, root),
        "symlink": ResolvedSource(link, root),
    }

    def admit(uri, *, base_path, purpose):
        return results[kind]

    with source_resolution_policy(admit):
        with pytest.raises(SourceResolutionDenied):
            await SimpleSourceResolver(tmp_path / "cache").resolve(URI)
    assert not no_handlers


@pytest.mark.asyncio
async def test_resource_file_and_base_path(tmp_path, no_handlers):
    root = tmp_path / "root"
    root.mkdir()
    file = root / "behavior.yaml"
    file.write_text("bundle:\n  name: resource\n")
    seen = []

    def admit(uri, *, base_path, purpose):
        seen.append((uri, base_path, purpose))
        return ResolvedSource(file, root)

    with source_resolution_policy(admit):
        assert (
            await SimpleSourceResolver(base_path=root).resolve("./behavior.yaml")
        ).active_path == file
    assert seen == [("./behavior.yaml", root, "source")]
    assert not no_handlers


@pytest.mark.asyncio
async def test_registry_cache_disagreement_refused(tmp_path, no_handlers):
    old, new = tmp_path / "old", tmp_path / "new"
    for root in (old, new):
        root.mkdir()
        (root / "bundle.yaml").write_text("bundle:\n  name: cached\n")
    registry = BundleRegistry(tmp_path / "registry", strict=True, persist=False)
    with source_resolution_policy(admission(old)):
        await registry.load(URI)
    with source_resolution_policy(admission(new)):
        with pytest.raises(SourceResolutionDenied):
            await registry.load(URI)
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", [False, True])
async def test_prepared_reuse_mismatch_and_snapshot(tmp_path, variant):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    resolver = BundleModuleResolver(
        {} if variant else {"provider-test": old},
        source_paths={("provider-test", URI): old} if variant else None,
    )
    snapshot = resolver.prepared_sources()
    assert snapshot == (("provider-test", URI if variant else None, old),)
    with source_resolution_policy(admission(new)):
        with pytest.raises(SourceResolutionDenied):
            resolver.resolve("provider-test", URI)
        with pytest.raises(SourceResolutionDenied):
            await resolver.async_resolve("provider-test", URI)
        with pytest.raises(SourceResolutionDenied):
            BundleModuleSource(old).resolve()
        if not variant:
            with pytest.raises(SourceResolutionDenied):
                resolver.get_module_source("provider-test")


@pytest.mark.asyncio
async def test_policy_nested_isolation_reset_and_ordinary_behavior(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    admit = admission(root)
    other = admission(root)
    assert SOURCE_RESOLUTION_POLICY_VERSION == 2
    with source_resolution_policy(admit):
        with source_resolution_policy(admit):
            assert (await SimpleSourceResolver().resolve(URI)).active_path == root
        with pytest.raises(SourceResolutionDenied):
            with source_resolution_policy(other):
                pass
        with pytest.raises(TypeError):
            with source_resolution_policy(None):
                pass
    assert (await SimpleSourceResolver().resolve(str(root))).active_path == root

    async def task():
        with source_resolution_policy(admit):
            await asyncio.sleep(0)
            return (await SimpleSourceResolver().resolve(URI)).active_path

    active, ordinary = await asyncio.gather(
        task(), SimpleSourceResolver().resolve(str(root))
    )
    assert active == ordinary.active_path == root


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["registry", "activator"])
async def test_actual_consumer_unbound_no_handler_or_cache(
    tmp_path, no_handlers, consumer
):
    root = tmp_path / "approved"
    root.mkdir()
    cache = tmp_path / "cache"
    with source_resolution_policy(admission(root)):
        with pytest.raises(SourceResolutionDenied):
            if consumer == "registry":
                registry = BundleRegistry(
                    tmp_path / "registry", strict=True, persist=False
                )
                await registry.load(URI + "-unbound")
            else:
                await ModuleActivator(cache_dir=cache, install_deps=False).activate(
                    "provider-test", URI + "-unbound"
                )
    assert not cache.exists()
    assert not no_handlers


@pytest.mark.asyncio
async def test_direct_bundle_package_path_refused_before_effects(tmp_path, no_handlers):
    approved, outside = tmp_path / "approved", tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()
    (outside / "pyproject.toml").write_text(
        '[project]\nname="unapproved"\nversion="1"\n'
    )
    with source_resolution_policy(admission(approved)):
        with pytest.raises(SourceResolutionDenied):
            await ModuleActivator(cache_dir=tmp_path / "cache").activate_bundle_package(
                outside
            )
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", ["none", "external", "non-package"])
async def test_content_only_root_does_not_require_application_package(
    tmp_path, monkeypatch, no_handlers, declared
):
    root, module = tmp_path / "application", tmp_path / "other-module"
    root.mkdir()
    module.mkdir()
    (root / "bundle.yaml").write_text("bundle:\n  name: content-only\n")
    (root / "pyproject.toml").write_text(
        '[project]\nname="not-a-runtime-package"\nversion="1"\nrequires-python=">=3.99"\n'
        + ('[tool.uv]\npackage=false\n' if declared == "non-package" else '')
    )
    bindings = {URI: root, str(root): root, URI + "-tool": module}
    packages, seen = {module}, []
    sources = [] if declared == "none" else [URI + "-tool"]
    # Neither an installed distribution nor an installer decides a content read.
    def unexpected(*args, **kwargs):
        pytest.fail("Content-only root attempted package activation")
    monkeypatch.setattr("amplifier_foundation.modules.activator._distribution_installed", unexpected)
    monkeypatch.setattr(ModuleActivator, "_install_dependencies", unexpected)
    with source_resolution_policy(purpose_admission(tmp_path, bindings, packages, seen)):
        registry = BundleRegistry(tmp_path / "registry", persist=False, strict=True)
        bundle = await registry.load(URI)
        assert bundle.name == "content-only"
        await ModuleActivator(cache_dir=tmp_path / "cache").activate_bundle_package(
            root, module_sources=sources
        )
    assert all(purpose == "source" for _, purpose in seen)
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_package", [False, True])
@pytest.mark.parametrize("module_source", ["git", "local"])
async def test_needed_root_package_is_admitted_before_installed_shortcut(
    tmp_path, monkeypatch, no_handlers, allow_package, module_source
):
    root = tmp_path / "immutable-content-id"
    module = root / "modules/tool-test"
    module.mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="root-package"\nversion="1"\n')
    source = URI + "#subdirectory=modules/tool-test" if module_source == "git" else str(module)
    seen, installed = [], []
    bindings = {str(root): root, source: module}
    packages = {root, module} if allow_package else {module}
    def present(name):
        assert (str(root), "package") in seen
        installed.append(name)
        return True
    def no_cache_guess(*args, **kwargs):
        pytest.fail("Active admission used a mutable Git cache guess")
    monkeypatch.setattr("amplifier_foundation.sources.git.GitSourceHandler._get_cache_path", no_cache_guess)
    monkeypatch.setattr("amplifier_foundation.modules.activator._distribution_installed", present)
    activator = ModuleActivator(cache_dir=tmp_path / "cache")
    with source_resolution_policy(purpose_admission(tmp_path, bindings, packages, seen)):
        if allow_package:
            await activator.activate_bundle_package(root, module_sources=[source])
        else:
            with pytest.raises(SourceResolutionDenied, match="No qualified package"):
                await activator.activate_bundle_package(root, module_sources=[source])
    assert seen == [(str(root), "source"), (source, "source"), (str(root), "package")]
    assert installed == (["root-package"] if allow_package else [])
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.parametrize("outside", [False, True])
def test_active_root_containment_uses_exact_admitted_revision(tmp_path, monkeypatch, outside):
    root, other = tmp_path / "recorded-revision", tmp_path / "different-revision"
    root.mkdir()
    other.mkdir()
    module = (other if outside else root) / "module"
    module.mkdir()
    seen = []
    def no_cache_guess(*args, **kwargs):
        pytest.fail("Active admission used a mutable Git cache guess")
    monkeypatch.setattr("amplifier_foundation.sources.git.GitSourceHandler._get_cache_path", no_cache_guess)
    with source_resolution_policy(purpose_admission(tmp_path, {URI: module}, set(), seen)):
        assert bundle_root_declares_module(root, [URI]) is (not outside)
        with pytest.raises(SourceResolutionDenied, match="Unbound source"):
            bundle_root_declares_module(root, [URI + "-unbound"])
    assert seen == [(URI, "source"), (URI + "-unbound", "source")]


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_no_install_activation_still_needs_package_on_every_use(
    tmp_path, monkeypatch, no_handlers, cached
):
    root = tmp_path / "module"
    root.mkdir()
    monkeypatch.setattr(sys, "path", list(sys.path))
    packages, seen = {root}, []
    activator = ModuleActivator(cache_dir=tmp_path / "cache", install_deps=False)
    def no_install(*args, **kwargs):
        pytest.fail("No-install activation invoked installer")
    monkeypatch.setattr(activator, "_install_dependencies", no_install)
    with source_resolution_policy(purpose_admission(root, {URI: root}, packages, seen)):
        if cached:
            assert await activator.activate("tool-test", URI) == root
        before = list(sys.path)
        packages.clear()
        with pytest.raises(SourceResolutionDenied, match="No qualified package"):
            await activator.activate("tool-test", URI)
        assert sys.path == before
    assert seen == [(URI, "package")] * (2 if cached else 1)
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["sync", "async", "source", "id", "variant-sync", "variant-async", "lazy", "lazy-cached"])
async def test_prepared_and_lazy_paths_cannot_downgrade_package_admission(
    tmp_path, monkeypatch, no_handlers, access
):
    from amplifier_core.module_sources import ModuleNotFoundError as CoreModuleNotFoundError
    root = tmp_path / "module"
    root.mkdir()
    monkeypatch.setattr(sys, "path", list(sys.path))
    activator = ModuleActivator(cache_dir=tmp_path / "cache", install_deps=False)
    resolver = BundleModuleResolver(
        {} if access.startswith(("variant", "lazy")) else {"tool-test": root},
        activator,
        source_paths={("tool-test", URI): root} if access.startswith("variant") else None,
    )
    packages, seen = {root}, []
    async def read():
        if access == "source":
            return BundleModuleSource(root).resolve()
        if access == "id":
            return Path(resolver.get_module_source("tool-test"))
        if access in {"async", "variant-async", "lazy", "lazy-cached"}:
            return (await resolver.async_resolve("tool-test", URI)).resolve()
        return resolver.resolve("tool-test", URI).resolve()
    with source_resolution_policy(purpose_admission(root, {URI: root, str(root): root}, packages, seen)):
        if access != "lazy":
            assert await read() == root
        packages.clear()
        exception = CoreModuleNotFoundError if access == "lazy" else SourceResolutionDenied
        with pytest.raises(exception, match="No qualified package"):
            await read()
    assert seen and all(purpose == "package" for _, purpose in seen)
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", [None, "", "untrusted"])
async def test_unknown_purpose_refuses_before_callback_or_handler(tmp_path, no_handlers, purpose):
    def unexpected(*args, **kwargs):
        pytest.fail("Unknown purpose reached host callback")
    with source_resolution_policy(unexpected), pytest.raises(ValueError, match="purpose"):
        await SimpleSourceResolver(tmp_path / "cache").resolve(URI, purpose=purpose)
    assert not no_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("included", [False, True])
@pytest.mark.parametrize("allow_root", [False, True])
async def test_no_install_prepare_still_admits_needed_root_package(
    tmp_path, monkeypatch, no_handlers, included, allow_root
):
    root, primary = tmp_path / "bundle", tmp_path / "primary"
    module = root / "modules/tool-test"
    module.mkdir(parents=True)
    primary.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="root-package"\nversion="1"\n')
    source = URI + "#subdirectory=modules/tool-test"
    bindings = {str(root): root, str(primary): primary, source: module, str(module): module}
    packages = {root, module} if allow_root else {module}
    seen = []
    monkeypatch.setattr(sys, "path", list(sys.path))
    def no_install(*args, **kwargs):
        pytest.fail("No-install root admission attempted package installation or shortcut")
    monkeypatch.setattr(ModuleActivator, "_install_dependencies", no_install)
    monkeypatch.setattr("amplifier_foundation.modules.activator._distribution_installed", no_install)
    bundle = Bundle(
        name="consumer", base_path=primary if included else root,
        source_base_paths={"dependency": root} if included else {},
        tools=[{"module": "tool-test", "source": source}],
    )
    with source_resolution_policy(purpose_admission(tmp_path, bindings, packages, seen)):
        if allow_root:
            prepared = await bundle.prepare(install_deps=False, strict=True, cache_dir=tmp_path / "cache")
            assert prepared.resolver.resolve("tool-test", source).resolve() == module
        else:
            with pytest.raises(SourceResolutionDenied, match="No qualified package"):
                await bundle.prepare(install_deps=False, strict=True, cache_dir=tmp_path / "cache")
    assert (str(root), "package") in seen
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
async def test_root_classification_admits_each_source_once_per_preparation(
    tmp_path, monkeypatch, no_handlers
):
    from collections import Counter
    roots, modules, bindings, tools = [], [], {}, []
    for index in range(5):
        root = tmp_path / f"root-{index}"
        module = root / "modules/tool-test"
        module.mkdir(parents=True)
        (root / "pyproject.toml").write_text(
            f'[project]\nname="root-{index}"\nversion="1"\n'
        )
        uri = f"{URI}-{index}#subdirectory=modules/tool-test"
        roots.append(root)
        modules.append(module)
        bindings.update({str(root): root, str(module): module, uri: module})
        tools.append({"module": f"tool-{index}", "source": uri})
    # Two declarations share a source; classification is per distinct source,
    # while actual activation still performs package admission for both.
    tools.append({"module": "tool-alias", "source": tools[-1]["source"]})
    tools.append({"module": "tool-inert", "source": ""})
    packages, seen = set(roots + modules), []
    monkeypatch.setattr(sys, "path", list(sys.path))
    def no_install(*args, **kwargs):
        pytest.fail("Read-only admission attempted installation")
    monkeypatch.setattr(ModuleActivator, "_install_dependencies", no_install)
    monkeypatch.setattr("amplifier_foundation.modules.activator._distribution_installed", no_install)
    bundle = Bundle(
        name="consumer", base_path=roots[0],
        source_base_paths={f"root-{index}": root for index, root in enumerate(roots[1:], 1)},
        tools=tools,
    )
    with source_resolution_policy(purpose_admission(tmp_path, bindings, packages, seen)):
        for _ in range(2):
            seen.clear()
            prepared = await bundle.prepare(install_deps=False, strict=True, cache_dir=tmp_path / "cache")
            source_reads = Counter(uri for uri, purpose in seen if purpose == "source")
            package_reads = Counter(uri for uri, purpose in seen if purpose == "package")
            assert source_reads == Counter({**{str(root): 1 for root in roots},
                                           **{tool["source"]: 1 for tool in tools if tool["source"]}})
            assert package_reads == Counter([str(root) for root in roots] + [tool["source"] for tool in tools if tool["source"]])
        packages.remove(modules[0])
        with pytest.raises(SourceResolutionDenied, match="No qualified package"):
            prepared.resolver.resolve("tool-0", tools[0]["source"])
    assert not (tmp_path / "cache").exists()
    assert not no_handlers


@pytest.mark.asyncio
async def test_allow_source_fallthrough_permits_source_only_and_keeps_package_strict(
    tmp_path,
):
    packaged = tmp_path / "packaged"
    packaged.mkdir()
    (packaged / "bundle.yaml").write_text("bundle:\n  name: packaged\n")
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "bundle.yaml").write_text("bundle:\n  name: custom\n")

    seen = []

    def admit(uri, *, base_path, purpose):
        seen.append((uri, purpose))
        if uri == URI:
            return ResolvedSource(packaged, packaged)
        if purpose == "source":
            return None
        raise SourceResolutionDenied("Package is not included in the selected release")

    resolver = SimpleSourceResolver(tmp_path / "cache")
    registry = BundleRegistry(tmp_path / "registry", strict=True, persist=False)

    with source_resolution_policy(admit, allow_source_fallthrough=True):
        # Packaged source resolves directly without handlers.
        assert (await resolver.resolve(URI, purpose="source")).active_path == packaged.resolve()
        # Unpackaged content falls through to ordinary handlers.
        loaded = await registry.load(str(custom))
        assert loaded.name == "custom"
        assert (await resolver.resolve(str(custom), purpose="source")).active_path == custom.resolve()
        # Unpackaged executable package ALWAYS fails closed (even if admit returns None).
        with pytest.raises(SourceResolutionDenied):
            await resolver.resolve(str(custom), purpose="package")

    # Even if a buggy callback returns None for purpose="package", policy denies it.
    def always_none(uri, *, base_path, purpose):
        return None

    with source_resolution_policy(always_none, allow_source_fallthrough=True):
        assert (await resolver.resolve(str(custom), purpose="source")).active_path == custom.resolve()
        with pytest.raises(SourceResolutionDenied, match="prepared source"):
            await resolver.resolve(str(custom), purpose="package")
        with pytest.raises(SourceResolutionDenied, match="prepared source"):
            await ModuleActivator(cache_dir=tmp_path / "cache", install_deps=False).activate(
                "tool-custom", str(custom)
            )


@pytest.mark.asyncio
async def test_allow_source_fallthrough_nesting_and_type_checks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    admit = admission(root)

    with pytest.raises(TypeError, match="boolean"):
        with source_resolution_policy(admit, allow_source_fallthrough="yes"):  # type: ignore[arg-type]
            pass

    with source_resolution_policy(admit, allow_source_fallthrough=True):
        # Same callback and same flag may nest.
        with source_resolution_policy(admit, allow_source_fallthrough=True):
            assert (await SimpleSourceResolver().resolve(URI)).active_path == root.resolve()
        # Changing allow_source_fallthrough in a nested scope is refused.
        with pytest.raises(SourceResolutionDenied, match="cannot be replaced"):
            with source_resolution_policy(admit, allow_source_fallthrough=False):
                pass

    with source_resolution_policy(admit, allow_source_fallthrough=False):
        with pytest.raises(SourceResolutionDenied, match="cannot be replaced"):
            with source_resolution_policy(admit, allow_source_fallthrough=True):
                pass

