"""`permissions.setMode` del sidecar: el modo visible ask/auto/yolo.

Cubre el contrato que consume el picker del composer de Phoson Desktop:

- `config.get` reporta `permissionMode` con la misma lectura que el chip
  Shift+Tab del TUI (yolo > política durable);
- `ask`/`auto` escriben la política durable (`permissions.json`) y
  `yolo` solo mueve la bandera de sesión;
- con el engine construido, el cambio entra al gate vivo
  (`set_yolo` + `refresh_permission_policy`); sin construirlo (onboarding),
  aterriza en la config reservada.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from phoson_bridge.server import Bridge


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """Un Bridge con el store de permisos aislado y una sesión fake."""
    policy_path = tmp_path / "permissions.json"
    monkeypatch.setattr(
        "phoson_cli.permissions_store.DEFAULT_PERMISSIONS_FILE", policy_path
    )

    config = SimpleNamespace(yolo=False)
    sessions = SimpleNamespace(
        config_for=lambda _key: config,
        repl_if_built=lambda _key: None,
    )
    instance = object.__new__(Bridge)
    instance.sessions = sessions
    return SimpleNamespace(
        bridge=instance,
        config=config,
        policy_path=policy_path,
    )


def _read_policy(path):
    return json.loads(path.read_text(encoding="utf-8"))


# ── Lectura del modo (config.get → permissionMode) ────────────────────────


def test_fresh_install_reads_auto(bridge):
    # Sin permissions.json la política es la por defecto: bash no está en
    # "ask" explícito, así que el modo visible es "auto" (mismo chip que el
    # TUI en una instalación nueva).
    assert bridge.bridge._permission_mode("s1") == "auto"


def test_explicit_bash_ask_reads_ask(bridge):
    bridge.policy_path.write_text(
        json.dumps({"levels": {"bash": "ask"}}), encoding="utf-8"
    )
    assert bridge.bridge._permission_mode("s1") == "ask"


def test_yolo_flag_wins_over_policy(bridge):
    bridge.policy_path.write_text(
        json.dumps({"levels": {"bash": "ask"}}), encoding="utf-8"
    )
    bridge.config.yolo = True
    assert bridge.bridge._permission_mode("s1") == "yolo"


# ── Escritura del modo (permissions.setMode) ──────────────────────────────


@pytest.mark.asyncio
async def test_set_ask_writes_durable_policy(bridge):
    result = await bridge.bridge._permissions_set_mode(
        {"sessionId": "s1", "mode": "ask"}
    )
    assert result == {"ok": True, "mode": "ask", "permissionMode": "ask"}
    policy = _read_policy(bridge.policy_path)
    assert policy["levels"]["bash"] == "ask"
    assert "*" not in policy["levels"]


@pytest.mark.asyncio
async def test_set_auto_writes_wildcard_and_drops_bash_rule(bridge):
    bridge.policy_path.write_text(
        json.dumps({"levels": {"bash": "ask"}}), encoding="utf-8"
    )
    result = await bridge.bridge._permissions_set_mode(
        {"sessionId": "s1", "mode": "auto"}
    )
    assert result["permissionMode"] == "auto"
    policy = _read_policy(bridge.policy_path)
    assert policy["levels"]["*"] == "allow"
    assert "bash" not in policy["levels"]


@pytest.mark.asyncio
async def test_set_yolo_is_session_only(bridge):
    before = None  # sin fichero: yolo no debe crearlo
    result = await bridge.bridge._permissions_set_mode(
        {"sessionId": "s1", "mode": "yolo"}
    )
    assert result["permissionMode"] == "yolo"
    assert bridge.config.yolo is True
    assert before is None
    assert not bridge.policy_path.exists()


@pytest.mark.asyncio
async def test_set_ask_turns_yolo_off_without_touching_it_persistently(bridge):
    bridge.config.yolo = True
    result = await bridge.bridge._permissions_set_mode(
        {"sessionId": "s1", "mode": "ask"}
    )
    assert result["permissionMode"] == "ask"
    assert bridge.config.yolo is False
    policy = _read_policy(bridge.policy_path)
    assert policy["levels"]["bash"] == "ask"


@pytest.mark.asyncio
async def test_unknown_mode_raises(bridge):
    with pytest.raises(ValueError, match="desconocido"):
        await bridge.bridge._permissions_set_mode(
            {"sessionId": "s1", "mode": "turbo"}
        )


@pytest.mark.asyncio
async def test_built_session_pushes_into_live_gate(bridge):
    # Con el engine construido: `set_yolo` + `refresh_permission_policy` en el
    # controller vivo (sin esto el gate seguiría la política del arranque).
    controller = MagicMock()
    repl = SimpleNamespace(controller=controller)
    bridge.bridge.sessions.repl_if_built = lambda _key: repl

    await bridge.bridge._permissions_set_mode({"sessionId": "s1", "mode": "yolo"})
    controller.set_yolo.assert_called_once_with(True)

    controller.reset_mock()
    await bridge.bridge._permissions_set_mode({"sessionId": "s1", "mode": "auto"})
    controller.set_yolo.assert_called_once_with(False)
    controller.refresh_permission_policy.assert_called_once_with()