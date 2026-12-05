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


def make_context() -> utils.RunContext:
    return utils.RunContext(
        env_file=utils.ROOT / ".env",
        env={
            "COMPOSE_PROFILES": "local",
            "WORDPRESS_URL": "http://localhost:8081",
            "WEBHOOK_URL": "http://middleware:3000/webhooks/woocommerce",
            "HUBSPOT_BASE_URL": "http://localhost:8089",
        },
        namespace="test-run",
        secret="test-secret",
    )


def test_capture_environment_and_report_generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_context()
    ctx.steps.append(
        {
            "time": "2026-12-03T07:16:08+00:00",
            "argv": ["docker", "compose", "-p", "test-run", "stop", "redis"],
            "rc": 0,
            "stderr": "Container test-run-redis-1  Stopped",
        }
    )
    monkeypatch.setattr(utils, "ARTIFACTS", tmp_path / "artifacts")

    def fake_run(cmd: list[str], **_kwargs: object) -> object:
        if "eval" in cmd:
            out = json.dumps({"wordpress": "6.6.2", "php": "8.3.10", "options": {}})
        elif "redis-cli" in cmd:
            out = "5\n0\n"
        elif "ps" in cmd:
            out = json.dumps({"Service": "redis", "State": "running", "Extra": "ignored"})
        elif "logs" in cmd:
            out = (
                "redis-1  | 2026-12-03T07:15:17.100Z 1:M * Ready to accept connections tcp\n"
                "redis-1  | 2026-12-03T07:16:08.100Z 1:signal-handler Received SIGTERM\n"
                "redis-1  | 2026-12-03T07:18:00.100Z 1:M * Ready to accept connections tcp"
            )
        elif cmd[:2] == ["git", "rev-parse"]:
            out = "abc1234"
        else:
            out = "ok"

        class Res:
            returncode = 0
            stdout = out
            stderr = ""

        return Res()

    monkeypatch.setattr(utils.subprocess, "run", fake_run)

    data = utils.capture_environment(ctx)
    assert data["env"]["hubspot_mode"] == "mock"
    assert data["env"]["git_commit"] == "abc1234"
    assert data["wordpress"] == {"wordpress": "6.6.2", "php": "8.3.10", "options": {}}
    assert data["redis"] == {"dbsize": "5", "queue_len": "0"}
    assert data["docker_ps"] == [{"Service": "redis", "State": "running"}]
    timeline = data["service_timeline"]
    assert timeline["started_at"] == "2026-12-03T07:15:17.100Z"
    assert timeline["stopped_at"] == "2026-12-03T07:16:08.100Z"
    assert timeline["restarted_at"] == "2026-12-03T07:18:00.100Z"
    assert [e["action"] for e in timeline["events"]] == ["start", "stop", "start"]
    assert timeline["caused_by"][0]["argv"][-2:] == ["stop", "redis"]

    reconciliation = [{"sync_key": "k1", "hubspot_deal_id": "d1"}]
    run_dir = utils.report_generate(data, reconciliation)
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["reconciliation"] == reconciliation
    assert report["service_timeline"] == timeline
    assert (run_dir / "environment_logs.log").read_text(encoding="utf-8").startswith("redis-1")


def test_capture_environment_handles_command_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = make_context()
    ctx.env["COMPOSE_PROFILES"] = "prod"
    ctx.env["HUBSPOT_BASE_URL"] = "https://api.hubapi.com"

    class Res:
        returncode = 1
        stdout = ""
        stderr = "boom\nline2"

    monkeypatch.setattr(utils.subprocess, "run", lambda *_a, **_kw: Res())

    data = utils.capture_environment(ctx)
    assert data["env"]["hubspot_mode"] == "live"
    assert data["wordpress"] == {"error": "ERR(1): boom\nline2"}
    assert data["redis"] == "ERR(1): boom\nline2"
    assert data["service_timeline"]["started_at"] is None
    assert data["service_timeline"]["events"] == []


def test_reconcile_orders_passes_raw_hubspot_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = make_context()
    responses = iter(
        [
            {
                "results": [
                    {
                        "id": "deal-1",
                        "properties": {
                            "createdate": "2026-12-03T01:09:44.700Z",
                            "hs_lastmodifieddate": "1764568800000",
                            "dealstage": "appointmentscheduled",
                        },
                    }
                ]
            },
            {"results": []},
        ]
    )
    monkeypatch.setattr(utils, "hubspot_api", lambda *_a, **_kw: next(responses))

    orders = [
        {
            "sync_key": "woocommerce:test-run:10",
            "webhook_status": "active",
        },
        {
            "sync_key": "woocommerce:test-run:11",
            "webhook_status": "disabled",
        },
    ]

    assert utils.reconcile_orders(ctx, orders) == [
        {
            "sync_key": "woocommerce:test-run:10",
            "hubspot_deal_id": "deal-1",
            "hubspot_deal_created_at": "2026-12-03T01:09:44.700Z",
            "hubspot_deal_updated_at": "1764568800000",
            "hubspot_deal_stage": "appointmentscheduled",
        },
        {
            "sync_key": "woocommerce:test-run:11",
            "hubspot_deal_id": None,
            "hubspot_deal_created_at": None,
            "hubspot_deal_updated_at": None,
            "hubspot_deal_stage": None,
        },
    ]


def test_main_record_order_collects_webhook_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main

    ctx = make_context()
    ctx.env["HUBSPOT_SOURCE_NAMESPACE"] = "woo"
    ctx.env["QUEUE_HOOK"] = "woocommerce_deliver_webhook_async"
    polled: list[str] = []
    wp_calls: list[tuple[tuple[str, ...], bool]] = []

    def fake_wp(_ctx: object, *args: str, check: bool = True) -> str:
        wp_calls.append((args, check))
        if "create" in args:
            return "42\n"
        if "webhook" in args:
            return "active\n"
        return ""

    def fake_poll(_ctx: object, _t: str, _p: str, val: str) -> dict[str, object]:
        polled.append(val)
        return {}

    monkeypatch.setattr(utils, "wp", fake_wp)
    monkeypatch.setattr(utils, "poll_hubspot", fake_poll)

    order = main.record_order(ctx, "7", check=False, wait_hubspot=True)

    assert (("action-scheduler", "run", "--hooks=woocommerce_deliver_webhook_async"), False) in wp_calls
    assert polled == ["woo:test-run:42"]
    assert order == {
        "sync_key": "woo:test-run:42",
        "webhook_status": "active",
    }

