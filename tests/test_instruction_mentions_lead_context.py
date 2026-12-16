"""The instruction's own @mentions must LEAD the system-prompt context block.

Defect this pins (measured, session 7132cbfd, bundle anchors-amp-dev):
``raw.system`` was one 98,896-char block whose first line was the literal
``@anchors-amp-dev:context/system.md``, followed by ``---`` and 23
``<context_file>`` blocks.  Blocks 1-22 were composed bundles' ``context:``
includes (peripheral awareness files).  Block 23 -- the LAST -- was the root
bundle's own ``context/system.md``, the file that says "You are Amplifier".
Byte offset 72,012 of 98,896: 73% into the prompt.

Cause: ``_create_system_prompt_factory`` added ``bundle.context`` includes to
the ``ContentDeduplicator`` BEFORE resolving the instruction's @mentions, and
``format_context_block`` emits in deduplicator insertion order
(``get_unique_files`` iterates ``_content_by_hash``, a plain insertion-ordered
dict -- verified by reading it; nothing sorts).

Fix: resolve instruction @mentions first, so the author's primary voice leads.

Test inventory, stated honestly:

* ``test_instruction_mention_is_the_first_context_block``     FAIL-BEFORE
* ``test_double_referenced_file_emitted_once_mention_leads``  FAIL-BEFORE
* ``test_no_instruction_mentions_output_is_byte_identical``   NO-REGRESSION GUARD
  -- this one passes on main *by construction*.  It asserts that bundles
  without instruction mentions are untouched by the reorder; a guard that
  failed on main would be pinning the bug, not the invariant.  The
  main-vs-branch byte comparison itself is in the PR body.
* ``test_mentions_resolved_payload_semantics_unchanged``      NO-REGRESSION GUARD

No shell, no platform-specific paths: runs identically on POSIX and Windows.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest

from amplifier_foundation.bundle import Bundle

_prep = importlib.import_module("amplifier_foundation.bundle._prepared")
PreparedBundle: Any = _prep.PreparedBundle
BundleModuleResolver: Any = _prep.BundleModuleResolver
MENTIONS_RESOLVED: str = _prep._MENTIONS_RESOLVED_EVENT


# ── helpers ──────────────────────────────────────────────────────────────────


class Block(NamedTuple):
    """One parsed ``<context_file>`` block."""

    paths: str
    body: str

    @property
    def first_attribution(self) -> str:
        """The leading entry of the ``paths=`` attribute."""
        return self.paths.split(", ")[0]


_BLOCK_RE = re.compile(
    r'<context_file paths="(?P<paths>[^"]*)">\n(?P<body>.*?)\n</context_file>',
    re.DOTALL,
)


def _blocks(system_prompt: str) -> list[Block]:
    """Parse ``<context_file>`` blocks out of a system prompt, in emitted order."""
    return [
        Block(paths=m.group("paths"), body=m.group("body"))
        for m in _BLOCK_RE.finditer(system_prompt)
    ]


def _make_prepared(bundle: Bundle) -> Any:
    return PreparedBundle(
        mount_plan={},
        bundle=bundle,
        resolver=BundleModuleResolver(module_paths={}),
    )


def _make_mock_session() -> MagicMock:
    mock_hooks = AsyncMock()
    mock_hooks.list_handlers = MagicMock(return_value={})
    mock_hooks.register = MagicMock(return_value=MagicMock())
    coordinator = MagicMock()
    coordinator.hooks = mock_hooks
    session = MagicMock()
    session.coordinator = coordinator
    return session


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


_ANCHORS_SYSTEM = (
    Path(__file__).parent.parent / "bundles" / "anchors" / "context" / "system.md"
)


@pytest.mark.asyncio
async def test_public_factory_uses_prepared_bundle_and_target_session(
    tmp_path: Path,
) -> None:
    """The public API keeps mention content and events owned by its target."""
    _write(tmp_path / "context" / "system.md", "TARGET SESSION BODY")
    bundle = Bundle(
        name="target-ns",
        base_path=tmp_path,
        instruction="@target-ns:context/system.md",
    )
    prepared = _make_prepared(bundle)
    target_session = _make_mock_session()

    factory = prepared.create_system_prompt_factory(
        target_session, session_cwd=tmp_path
    )
    prompt = await factory()

    assert "TARGET SESSION BODY" in prompt
    target_session.coordinator.hooks.emit.assert_called_once()
    event_name, payload = target_session.coordinator.hooks.emit.call_args.args
    assert event_name == MENTIONS_RESOLVED
    assert payload["resolutions"][0]["mention"] == "@target-ns:context/system.md"


# ── 1. FAIL-BEFORE: the instruction's mention leads the context block ────────


@pytest.mark.asyncio
async def test_instruction_mention_is_the_first_context_block(tmp_path: Path) -> None:
    """Instruction mention first, ``context:`` includes after -- in that order.

    This is the anchors-amp-dev shape in miniature: a root bundle whose whole
    instruction is a single @mention, plus composed bundles' awareness includes.
    """
    system_md = _write(
        tmp_path / "context" / "system.md",
        "You are Amplifier, configured for development OF the ecosystem itself.",
    )
    gitea = _write(tmp_path / "gitea-awareness.md", "# Gitea Environments")
    dtu = _write(tmp_path / "dtu-awareness.md", "# Digital Twin Universe")

    bundle = Bundle(
        name="ns",
        base_path=tmp_path,
        instruction="@ns:context/system.md",
        context={"gitea:context/gitea-awareness.md": gitea, "dtu:ctx.md": dtu},
    )
    prepared = _make_prepared(bundle)
    factory = prepared._create_system_prompt_factory(bundle, _make_mock_session())

    prompt = await factory()

    # The instruction itself is still the head, blocks still follow "---".
    assert prompt.startswith("@ns:context/system.md\n\n---\n\n")

    blocks = _blocks(prompt)
    assert len(blocks) == 3, f"expected 3 context_file blocks, got {len(blocks)}"

    # THE ASSERTION THIS TEST EXISTS FOR: the author's own file is block 1.
    assert blocks[0].body == system_md.read_text(encoding="utf-8")
    assert blocks[0].first_attribution.startswith("@ns:context/system.md")

    # Includes follow, in their declaration order.
    assert [b.body for b in blocks[1:]] == [
        gitea.read_text(encoding="utf-8"),
        dtu.read_text(encoding="utf-8"),
    ]

    # And "You are Amplifier" is near the head, not 73% in.
    assert "You are Amplifier" in prompt[:1500]


# ── 2. FAIL-BEFORE: double-referenced file -- one block, mention leads ───────


@pytest.mark.asyncio
async def test_double_referenced_file_emitted_once_mention_leads(
    tmp_path: Path,
) -> None:
    """A file that is BOTH a ``context:`` include and an instruction @mention.

    Emitted exactly once (content dedup), and the ``paths=`` label leads with
    the author's explicit @mention rather than the include's context name.
    """
    shared = _write(tmp_path / "context" / "system.md", "SHARED PRINCIPLES BODY")
    other = _write(tmp_path / "other.md", "unrelated awareness")

    bundle = Bundle(
        name="ns",
        base_path=tmp_path,
        instruction="@ns:context/system.md",
        context={"ns:context/system.md": shared, "other:ctx.md": other},
    )
    prepared = _make_prepared(bundle)
    factory = prepared._create_system_prompt_factory(bundle, _make_mock_session())

    prompt = await factory()
    blocks = _blocks(prompt)

    # Emitted ONCE despite two references.
    bodies = [b.body for b in blocks]
    assert bodies.count("SHARED PRINCIPLES BODY") == 1
    assert len(blocks) == 2

    shared_block = next(b for b in blocks if b.body == "SHARED PRINCIPLES BODY")

    # The mention wins the label: it leads, and it is present.
    assert shared_block.first_attribution.startswith("@ns:context/system.md")
    assert "@ns:context/system.md" in shared_block.paths

    # No information was dropped -- the include's own attribution still trails.
    assert "ns:context/system.md" in shared_block.paths

    # And it is still the FIRST block overall.
    assert blocks[0] is shared_block


# ── 3. NO-REGRESSION GUARD: no instruction mentions -> byte-identical ───────


@pytest.mark.asyncio
async def test_no_instruction_mentions_output_is_byte_identical(
    tmp_path: Path,
) -> None:
    """A bundle with an inline instruction and no @mentions is untouched.

    Passes on main by construction -- that is the point.  The reorder must be
    a no-op for every bundle whose instruction carries no @mentions, which is
    the overwhelming majority.
    """
    a = _write(tmp_path / "a.md", "AAA body")
    b = _write(tmp_path / "b.md", "BBB body")

    instruction = "You are a helpful assistant. No mentions here at all."
    bundle = Bundle(
        name="plain",
        base_path=tmp_path,
        instruction=instruction,
        context={"a:ctx.md": a, "b:ctx.md": b},
    )
    prepared = _make_prepared(bundle)
    factory = prepared._create_system_prompt_factory(bundle, _make_mock_session())

    prompt = await factory()

    expected = (
        f"{instruction}\n\n---\n\n"
        '<context_file paths="a:ctx.md">\nAAA body\n</context_file>'
        "\n\n"
        '<context_file paths="b:ctx.md">\nBBB body\n</context_file>'
    )
    assert prompt == expected


@pytest.mark.asyncio
async def test_bundle_context_prompt_is_byte_stable_across_install_roots(
    tmp_path: Path,
) -> None:
    """Moving a bundle to a new install-hash directory must not change the
    emitted system prompt (preserving provider prompt caches and thinking
    bindings across app updates)."""
    root_a = tmp_path / "payload_hash_1111"
    root_b = tmp_path / "payload_hash_2222"
    a_sys = _write(root_a / "context" / "system.md", "Core guidance.")
    b_sys = _write(root_b / "context" / "system.md", "Core guidance.")
    a_ctx = _write(root_a / "context" / "skills.md", "Skills guidance.")
    b_ctx = _write(root_b / "context" / "skills.md", "Skills guidance.")

    bundle_a = Bundle(
        name="work",
        base_path=root_a,
        instruction="@work:context/system.md",
        context={"work:context/skills.md": a_ctx},
        source_base_paths={"work": root_a},
    )
    bundle_b = Bundle(
        name="work",
        base_path=root_b,
        instruction="@work:context/system.md",
        context={"work:context/skills.md": b_ctx},
        source_base_paths={"work": root_b},
    )

    prompt_a = await _make_prepared(bundle_a)._create_system_prompt_factory(
        bundle_a, _make_mock_session()
    )()
    prompt_b = await _make_prepared(bundle_b)._create_system_prompt_factory(
        bundle_b, _make_mock_session()
    )()

    assert prompt_a == prompt_b
    assert "payload_hash_1111" not in prompt_a
    assert "payload_hash_2222" not in prompt_b
    assert 'paths="@work:context/system.md"' in prompt_a
    assert 'paths="work:context/skills.md"' in prompt_a
    assert a_sys.exists() and b_sys.exists()


# ── 4. NO-REGRESSION GUARD: mentions:resolved semantics unchanged ───────────


@pytest.mark.asyncio
async def test_mentions_resolved_payload_semantics_unchanged(tmp_path: Path) -> None:
    """Same resolutions, same failed list.  Only the ORDER of resolutions moves.

    The event's set semantics are what downstream consumers key on; this pins
    that the reorder did not add, drop, or reclassify a single entry.
    """
    system_md = _write(tmp_path / "context" / "system.md", "PRINCIPLES")
    aware = _write(tmp_path / "aware.md", "AWARENESS")

    bundle = Bundle(
        name="ns",
        base_path=tmp_path,
        instruction="@ns:context/system.md and @ns:context/missing.md",
        context={"aware:ctx.md": aware},
    )
    prepared = _make_prepared(bundle)
    session = _make_mock_session()
    factory = prepared._create_system_prompt_factory(bundle, session)

    await factory()

    session.coordinator.hooks.emit.assert_called_once()
    event_name, payload = session.coordinator.hooks.emit.call_args.args
    assert event_name == MENTIONS_RESOLVED

    got = {(r["mention"], r["resolved_path"], r["is_new"]) for r in payload["resolutions"]}
    assert got == {
        ("@ns:context/system.md", str(system_md.resolve()), True),
        ("aware:ctx.md", str(aware.resolve()), True),
    }
    assert payload["failed"] == [
        {"mention": "@ns:context/missing.md", "reason": "not_found"}
    ]
    assert payload["deduplicated_count"] == 0

    # The instruction's mention now leads the resolutions list as well.
    assert payload["resolutions"][0]["mention"] == "@ns:context/system.md"


@pytest.mark.asyncio
async def test_anchors_system_loads_session_cwd_agents_not_bundle_or_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actual anchors system mention resolves nested @AGENTS.md in session_cwd."""
    anchors_root = _ANCHORS_SYSTEM.parent.parent
    assert _ANCHORS_SYSTEM.read_text(encoding="utf-8").endswith("```\n\n@AGENTS.md\n")

    session_cwd = tmp_path / "session-cwd"
    cwd_agents = _write(
        session_cwd / "AGENTS.md",
        "SESSION CWD AGENTS\n@AGENTS.md",
    )
    bundle_root = tmp_path / "bundle-root"
    _write(bundle_root / "AGENTS.md", "BUNDLE-LOCAL AGENTS DECOY")
    process_cwd = tmp_path / "process-cwd"
    _write(process_cwd / "AGENTS.md", "PROCESS CWD AGENTS DECOY")
    monkeypatch.chdir(process_cwd)

    bundle = Bundle(
        name="host",
        base_path=bundle_root,
        source_base_paths={"anchors": anchors_root},
        instruction="@anchors:context/system.md",
    )
    prompt = await _make_prepared(bundle)._create_system_prompt_factory(
        bundle, _make_mock_session(), session_cwd=session_cwd
    )()

    assert str(cwd_agents.resolve()) in prompt
    assert prompt.count("SESSION CWD AGENTS") == 1
    assert "BUNDLE-LOCAL AGENTS DECOY" not in prompt
    assert "PROCESS CWD AGENTS DECOY" not in prompt


@pytest.mark.asyncio
async def test_anchors_system_missing_cwd_agents_is_nonfatal(tmp_path: Path) -> None:
    """Absent optional cwd AGENTS.md leaves the anchors system prompt usable."""
    bundle_root = tmp_path / "bundle-root"
    _write(bundle_root / "AGENTS.md", "BUNDLE-LOCAL AGENTS DECOY")
    session_cwd = tmp_path / "session-cwd"
    session_cwd.mkdir()
    bundle = Bundle(
        name="host",
        base_path=bundle_root,
        source_base_paths={"anchors": _ANCHORS_SYSTEM.parent.parent},
        instruction="@anchors:context/system.md",
    )

    prompt = await _make_prepared(bundle)._create_system_prompt_factory(
        bundle, _make_mock_session(), session_cwd=session_cwd
    )()

    assert "You are Amplifier" in prompt
    assert "BUNDLE-LOCAL AGENTS DECOY" not in prompt
