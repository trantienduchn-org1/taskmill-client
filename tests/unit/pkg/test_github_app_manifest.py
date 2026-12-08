import json
from pathlib import Path

import httpx
import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.github_app_cli import update_client_config_with_app
from taskmill_client.pkg.github_app_manifest import (
    ManifestFlowError,
    build_auto_submit_html,
    build_manifest,
    exchange_manifest_code,
    installation_url,
    manifest_post_url,
)


def test_build_manifest_uses_minimal_role_permissions() -> None:
    dev = build_manifest("dev", "http://localhost:9000/callback", app_name="my-dev")
    reviewer = build_manifest("reviewer", "http://localhost:9000/callback", app_name="my-rev")
    squad_lead = build_manifest("squad_lead", "http://localhost:9000/callback", app_name="my-sl")

    assert dev["default_permissions"]["workflows"] == "write"
    assert reviewer["default_permissions"]["contents"] == "read"
    assert reviewer["default_permissions"]["pull_requests"] == "write"
    assert squad_lead["default_permissions"]["contents"] == "write"
    assert squad_lead["default_permissions"]["issues"] == "read"


def test_qa_app_can_write_contents_to_push_e2e_tests() -> None:
    qa = build_manifest("qa", "http://localhost:9000/callback", app_name="my-qa")

    assert qa["default_permissions"]["contents"] == "write"


def test_plan_critic_app_has_read_only_permissions_including_issues() -> None:
    critic = build_manifest("plan_critic", "http://localhost:9000/callback", app_name="my-critic")

    assert critic["default_permissions"] == {
        "contents": "read",
        "issues": "read",
        "pull_requests": "read",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    }


def test_build_manifest_rejects_master_role() -> None:
    with pytest.raises(ManifestFlowError, match="unsupported role"):
        build_manifest("master", "http://localhost:9000/callback")


def test_manifest_urls() -> None:
    assert manifest_post_url(None) == "https://github.com/settings/apps/new"
    assert manifest_post_url("acme") == "https://github.com/organizations/acme/settings/apps/new"
    assert installation_url("my-bot") == "https://github.com/apps/my-bot/installations/new"


def test_build_auto_submit_html_embeds_manifest_and_state() -> None:
    manifest = build_manifest("qa", "http://localhost:1234/callback", app_name="qa-bot")
    page = build_auto_submit_html("https://github.com/settings/apps/new", manifest, "state-123")

    assert 'action="https://github.com/settings/apps/new"' in page
    assert 'name="state" value="state-123"' in page
    assert "qa-bot" in page


def test_exchange_manifest_code_parses_app_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app-manifests/code-abc/conversions"
        return httpx.Response(
            201,
            content=json.dumps(
                {
                    "id": 4242,
                    "slug": "taskmill-dev-abc",
                    "pem": "-----BEGIN RSA PRIVATE KEY-----\nTEST\n-----END RSA PRIVATE KEY-----\n",
                    "html_url": "https://github.com/apps/taskmill-dev-abc",
                }
            ),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = exchange_manifest_code("code-abc", client=client)

    assert res.app_id == 4242
    assert res.slug == "taskmill-dev-abc"
    assert "BEGIN RSA PRIVATE KEY" in res.pem


def test_exchange_manifest_code_raises_on_error() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(422, text="expired"))
    )
    with pytest.raises(ManifestFlowError, match="422"):
        exchange_manifest_code("bad", client=client)


def test_update_client_config_with_app_writes_yaml(tmp_path: Path) -> None:
    cfg = tmp_path / "client.yaml"
    cfg.write_text("server: http://localhost:8000\n", encoding="utf-8")
    raw_key_path = Path(".taskmill/github-bot/sl.private-key.pem")

    update_client_config_with_app(cfg, "squad_lead", 999, raw_key_path)

    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["server"] == "http://localhost:8000"
    assert "vsc_impersonate_mode" not in loaded
    assert loaded["github_apps"]["squad_lead"] == {
        "app_id": 999,
        "key_path": str(raw_key_path.expanduser().resolve()),
    }
