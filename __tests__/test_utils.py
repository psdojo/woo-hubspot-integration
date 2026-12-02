from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path

import pytest

import utils


def test_load_env_file_parses_common_values(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nexport FIRST=plain\nSECOND='quoted value'\nTHIRD=value # note\n"
    )

    assert utils.load_env_file(env_file) == {
        "FIRST": "plain",
        "SECOND": "quoted value",
        "THIRD": "value",
    }


def test_main_defaults_to_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["main.py"])

    assert utils.parse_args().env_file == str(utils.ROOT / ".env")


def test_main_accepts_explicit_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["main.py", "--env-file", ".env.mock"])

    assert utils.parse_args().env_file == ".env.mock"


def test_create_context_uses_env_namespace_and_validates_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("unused=value\n")
    values = {
        "WORDPRESS_URL": "http://localhost:8081",
        "WOOCOMMERCE_WEBHOOK_SECRET": "test-secret",
        "HUBSPOT_ACCESS_TOKEN": "test-token",
        "HUBSPOT_BASE_URL": "http://localhost:8089",
        "HUBSPOT_SOURCE_NAMESPACE": "test-store",
        "WEBHOOK_URL": "http://middleware:3000/webhooks/woocommerce",
        "QUEUE_HOOK": "woocommerce_deliver_webhook_async",
        "HUBSPOT_RUN_NAMESPACE": "test-run",
    }
    monkeypatch.setattr(utils, "parse_args", lambda: Namespace(env_file=str(env_file)))
    monkeypatch.setattr(utils, "load_env_file", lambda _path: values)
    monkeypatch.setattr(os, "environ", {})

    ctx = utils.create_context()

    assert ctx.namespace == "test-run"
    assert ctx.secret == "test-secret"


def test_create_context_reports_missing_required_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("unused=value\n")
    monkeypatch.setattr(utils, "parse_args", lambda: Namespace(env_file=str(env_file)))
    monkeypatch.setattr(utils, "load_env_file", lambda _path: {})
    monkeypatch.setattr(os, "environ", {})

    with pytest.raises(utils.AppError, match="Missing required environment variables"):
        utils.create_context()


def test_start_services_starts_only_the_prod_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = utils.RunContext(
        env_file=utils.ROOT / ".env",
        env={"COMPOSE_PROFILES": "prod", "HUBSPOT_SOURCE_NAMESPACE": "woocommerce"},
        namespace="test-run",
        secret="test-secret",
    )
    calls = []
    monkeypatch.setattr(utils, "docker_compose", lambda *_args, **_kwargs: calls.append(_args))

    utils.start_services(ctx)

    assert calls[0][1:] == ("up", "-d", "--wait", "db", "wordpress", "redis", "middleware")
    assert calls[1][1:] == ("run", "--rm", "wpcli")


def test_start_services_starts_mock_services_for_local(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = utils.RunContext(
        env_file=utils.ROOT / ".env.mock",
        env={"COMPOSE_PROFILES": "local", "HUBSPOT_SOURCE_NAMESPACE": "woocommerce"},
        namespace="test-run",
        secret="test-secret",
    )
    calls = []
    monkeypatch.setattr(utils, "docker_compose", lambda *_args, **_kwargs: calls.append(_args))

    utils.start_services(ctx)

    assert calls[0][1:] == (
        "up",
        "-d",
        "--wait",
        "db",
        "wordpress",
        "redis",
        "middleware",
        "mock-hubspot",
    )


def test_get_azure_vm_metadata_returns_safe_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_metadata = {
        "vmId": "test-vm-id",
        "vmScaleSetName": "test-vmss",
        "vmSize": "Standard_B2ls_v2",
        "location": "centralindia",
        "zone": "1",
        "osType": "Linux",
        "subscriptionId": "secret-sub-id",
        "resourceGroupName": "secret-rg",
        "storageProfile": {
            "imageReference": {
                "offer": "0001-com-ubuntu-server-jammy",
                "sku": "22_04-lts-gen2",
                "version": "latest",
            }
        },
    }

    class MockResponse:
        def __enter__(self) -> MockResponse:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def read(self) -> bytes:
            import json
            return json.dumps(raw_metadata).encode("utf-8")

    monkeypatch.setattr(utils, "urlopen", lambda *args, **kwargs: MockResponse())
    safe = utils.get_azure_vm_metadata()
    assert safe == {
        "vmId": "test-vm-id",
        "provider": "Azure",
        "vmScaleSetName": "test-vmss",
        "vmSize": "Standard_B2ls_v2",
        "location": "centralindia",
        "zone": "1",
        "osType": "Linux",
        "image": "0001-com-ubuntu-server-jammy:22_04-lts-gen2:latest",
    }


def make_context() -> utils.RunContext:
    return utils.RunContext(
        env_file=utils.ROOT / ".env",
        env={"COMPOSE_PROFILES": "local"},
        namespace="test-run",
        secret="test-secret",
    )


def test_get_webhook_deliveries_parses_option(monkeypatch: pytest.MonkeyPatch) -> None:
    deliveries = [{"webhook_id": 1, "order_id": 11, "code": 503}]
    monkeypatch.setattr(utils, "wp", lambda *_args, **_kwargs: json.dumps(deliveries))

    assert utils.get_webhook_deliveries(make_context()) == deliveries


def test_get_webhook_deliveries_handles_missing_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(utils, "wp", lambda *_args, **_kwargs: "")

    assert utils.get_webhook_deliveries(make_context()) == []


def test_get_webhook_delivery_response_returns_latest_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deliveries = [
        {"webhook_id": 1, "order_id": 11, "code": 503, "body": "first"},
        {"webhook_id": 1, "order_id": 12, "code": 503, "body": "other order"},
        {"webhook_id": 1, "order_id": 11, "code": 503, "body": "second"},
    ]
    monkeypatch.setattr(utils, "get_webhook_deliveries", lambda _ctx: deliveries)

    response = utils.get_webhook_delivery_response(make_context(), "1", "11")

    assert response is not None
    assert response["body"] == "second"


def test_get_webhook_delivery_response_returns_none_without_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(utils, "get_webhook_deliveries", lambda _ctx: [])

    assert utils.get_webhook_delivery_response(make_context(), "1", "11") is None
