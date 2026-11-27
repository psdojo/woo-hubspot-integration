from argparse import Namespace

import pytest

import utils


def test_load_env_file_parses_common_values(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nexport FIRST=plain\nSECOND='quoted value'\nTHIRD=value # note\n"
    )

    assert utils.load_env_file(env_file) == {
        "FIRST": "plain",
        "SECOND": "quoted value",
        "THIRD": "value",
    }


def test_main_defaults_to_dotenv(monkeypatch):
    monkeypatch.setattr("sys.argv", ["main.py"])

    assert utils.parse_args().env_file == str(utils.ROOT / ".env")


def test_main_accepts_explicit_env_file(monkeypatch):
    monkeypatch.setattr("sys.argv", ["main.py", "--env-file", ".env.mock"])

    assert utils.parse_args().env_file == ".env.mock"


def test_create_context_uses_env_namespace_and_validates_values(
    tmp_path, monkeypatch
):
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
    monkeypatch.setattr(utils.os, "environ", {})

    ctx = utils.create_context()

    assert ctx.namespace == "test-run"
    assert ctx.secret == "test-secret"


def test_create_context_reports_missing_required_values(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("unused=value\n")
    monkeypatch.setattr(utils, "parse_args", lambda: Namespace(env_file=str(env_file)))
    monkeypatch.setattr(utils, "load_env_file", lambda _path: {})
    monkeypatch.setattr(utils.os, "environ", {})

    with pytest.raises(utils.AppError, match="Missing required environment variables"):
        utils.create_context()


def test_start_services_starts_only_the_prod_stack(monkeypatch):
    ctx = utils.RunContext(
        env_file=utils.ROOT / ".env",
        env={"COMPOSE_PROFILES": "prod"},
        namespace="test-run",
        secret="test-secret",
    )
    calls = []
    monkeypatch.setattr(utils, "docker_compose", lambda *_args, **_kwargs: calls.append(_args))

    utils.start_services(ctx)

    assert calls[0][1:] == ("up", "-d", "--wait", "db", "wordpress")
    assert calls[1][1:] == ("run", "--rm", "wpcli")


def test_start_services_starts_mock_services_for_local(monkeypatch):
    ctx = utils.RunContext(
        env_file=utils.ROOT / ".env.mock",
        env={"COMPOSE_PROFILES": "local"},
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
        "mock-hubspot",
        "redis",
        "middleware",
    )
