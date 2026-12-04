"""`fs.mentions` del sidecar: candidatos `@` del composer.

Cubre el ranking (prefijo > subcadena > subsecuencia), el walk acotado del
workspace (sin árboles ruidosos), el límite de candidatos y la caché del walk
(TTL): teclear `@` no puede re-caminar el árbol en cada tecla.
"""

import pytest

from phoson_bridge.server import Bridge


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """Un Bridge sin estado y un workspace de prueba con el cwd puesto ahí."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n")
    (tmp_path / "src" / "helper.ts").write_text("export const x = 1;\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n")
    (tmp_path / "README.md").write_text("# Readme\n")
    # El walk del engine nunca desciende a node_modules.
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "left-pad.js").write_text("")
    monkeypatch.chdir(tmp_path)
    instance = object.__new__(Bridge)
    instance._mention_walk = None
    return instance


# ── Ranking ────────────────────────────────────────────────────────────────


def test_rank_prefers_prefix_then_substring_then_subsequence():
    rank = Bridge._rank_mention
    assert rank("src/app.py", "src/") == 0  # prefijo
    assert rank("src/app.py", "app") == 1  # subcadena
    assert rank("src/app.py", "sap") == 2  # subsecuencia
    assert rank("README.md", "zzz") is None  # sin match


def test_empty_query_matches_everything():
    assert Bridge._rank_mention("anything", "") == 0


# ── fs.mentions ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_walks_workspace_and_skips_noise(bridge):
    result = await bridge._fs_mentions({"query": ""})
    paths = [c["path"] for c in result["candidates"]]
    assert "README.md" in paths
    assert "src/app.py" in paths
    assert "docs/" in paths  # los directorios vienen con "/" final
    assert not any(p.startswith("node_modules") for p in paths)


@pytest.mark.asyncio
async def test_dirs_have_no_size_files_do(bridge):
    result = await bridge._fs_mentions({"query": ""})
    by_path = {c["path"]: c for c in result["candidates"]}
    assert by_path["README.md"]["dir"] is False
    assert by_path["README.md"]["size"] == len("# Readme\n")
    assert by_path["src/"]["dir"] is True
    assert by_path["src/"]["size"] is None


@pytest.mark.asyncio
async def test_query_ranks_prefix_first(bridge):
    result = await bridge._fs_mentions({"query": "src/ap"})
    assert result["candidates"][0]["path"] == "src/app.py"


@pytest.mark.asyncio
async def test_limit_is_respected(bridge):
    result = await bridge._fs_mentions({"query": "", "limit": 2})
    assert len(result["candidates"]) == 2
    # Un límite absurdo se recorta al máximo, no revienta.
    result = await bridge._fs_mentions({"query": "", "limit": 10_000})
    assert len(result["candidates"]) <= Bridge._MENTIONS_MAX_LIMIT


@pytest.mark.asyncio
async def test_walk_is_cached_within_ttl(bridge, monkeypatch):
    import phoson_cli.file_mentions as fm

    calls = 0
    original = fm.iter_candidate_paths

    def counting_walk(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(fm, "iter_candidate_paths", counting_walk)
    await bridge._fs_mentions({"query": ""})
    await bridge._fs_mentions({"query": "src"})
    await bridge._fs_mentions({"query": "read"})
    assert calls == 1, "el walk se cachea: teclear no re-camina el árbol"


@pytest.mark.asyncio
async def test_bad_limit_falls_back_to_default(bridge):
    result = await bridge._fs_mentions({"query": "", "limit": "no-un-numero"})
    assert result["candidates"]  # devuelve candidatos con el límite por defecto
