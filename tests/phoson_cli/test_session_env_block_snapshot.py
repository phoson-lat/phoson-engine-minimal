"""The git ``# Environment`` block is frozen per session (prompt cache).

``git status`` changes as soon as the agent touches a new file. The block
lives in the system prompt, which leads every request, so re-reading it each
turn would miss the provider's prompt cache for the whole conversation. The
controller resolves it once per session + cwd and reuses it.
"""

from types import SimpleNamespace

import pytest

import phoson_cli.controller as controller_mod
from phoson_cli.controller import SessionController


def _stub(session_id: str = "s1", cwd: str = "/repo") -> SimpleNamespace:
    """The few attributes ``_session_env_block`` reads, without a controller."""
    stub = SimpleNamespace(
        _session=SimpleNamespace(tree=SimpleNamespace(session_id=session_id, cwd=cwd)),
        _env_block_snapshot=None,
    )
    stub._session_cwd = lambda: stub._session.tree.cwd
    return stub


@pytest.fixture
def git_reads(monkeypatch) -> list[str]:
    """Count ``_git_env_block`` calls; each returns a different block."""
    calls: list[str] = []

    def fake(cwd, force=False):  # noqa: ARG001
        calls.append(str(cwd))
        return f"\n\n# Environment\n- read #{len(calls)}"

    monkeypatch.setattr(controller_mod, "_git_env_block", fake)
    return calls


async def test_block_is_read_once_per_session(git_reads) -> None:
    stub = _stub()

    first = await SessionController._session_env_block(stub)
    second = await SessionController._session_env_block(stub)

    assert first == second
    assert len(git_reads) == 1


async def test_new_session_takes_a_new_snapshot(git_reads) -> None:
    stub = _stub()
    first = await SessionController._session_env_block(stub)

    stub._session = SimpleNamespace(tree=SimpleNamespace(session_id="s2", cwd="/repo"))
    second = await SessionController._session_env_block(stub)

    assert first != second
    assert len(git_reads) == 2


async def test_cwd_change_takes_a_new_snapshot(git_reads) -> None:
    stub = _stub()
    await SessionController._session_env_block(stub)

    stub._session.tree.cwd = "/other"
    await SessionController._session_env_block(stub)

    assert git_reads == ["/repo", "/other"]


async def test_cached_block_matches_only_its_session(git_reads) -> None:
    stub = _stub()
    assert SessionController._cached_env_block(stub, stub._session) is None

    block = await SessionController._session_env_block(stub)

    assert SessionController._cached_env_block(stub, stub._session) == block
    other = SimpleNamespace(tree=SimpleNamespace(session_id="s2", cwd="/repo"))
    assert SessionController._cached_env_block(stub, other) is None


async def test_failed_or_absent_block_is_not_frozen(monkeypatch) -> None:
    """A failed git read ("") is retried next turn instead of sticking."""
    results = iter(["", "\n\n# Environment\n- recovered"])
    monkeypatch.setattr(
        controller_mod, "_git_env_block", lambda cwd, force=False: next(results)
    )
    stub = _stub()

    assert await SessionController._session_env_block(stub) == ""
    assert stub._env_block_snapshot is None
    assert "recovered" in await SessionController._session_env_block(stub)


async def test_moving_to_a_non_repo_drops_the_old_snapshot(monkeypatch) -> None:
    """Repo A -> non-repo B: neither the request nor the estimator keeps A."""
    blocks = {"/repo": "\n\n# Environment\n- repo A", "/plain": ""}
    monkeypatch.setattr(
        controller_mod, "_git_env_block", lambda cwd, force=False: blocks[str(cwd)]
    )
    stub = _stub()
    assert "repo A" in await SessionController._session_env_block(stub)

    stub._session.tree.cwd = "/plain"

    assert SessionController._cached_env_block(stub, stub._session) is None
    assert await SessionController._session_env_block(stub) == ""
    assert stub._env_block_snapshot is None


async def test_new_snapshot_bypasses_the_directory_cache(monkeypatch) -> None:
    """A session's snapshot is a fresh git read, not a TTL-cached one."""
    forced: list[bool] = []

    def fake(cwd, force=False):  # noqa: ARG001
        forced.append(force)
        return "\n\n# Environment\n- fresh"

    monkeypatch.setattr(controller_mod, "_git_env_block", fake)

    await SessionController._session_env_block(_stub())

    assert forced == [True]
