import json

from taskmill_client.pkg.activity_redactor import (
    SENSITIVE_PLACEHOLDER,
    UNCORRELATED_RESULT_PLACEHOLDER,
    ActivityRedactor,
)


def test_activity_redactor_exact_env() -> None:
    env = {
        "GH_TOKEN": "super_secret_gh_token_123",
        "DATABASE_URL": "postgresql://usr:secret_pwd_456@localhost:5432/db",
        "SOME_KEY": "my_api_key_secret_789",
    }
    redactor = ActivityRedactor(env=env)

    text = "Calling with token super_secret_gh_token_123 and key my_api_key_secret_789"
    redacted = redactor.redact_text(text)
    assert "super_secret_gh_token_123" not in redacted
    assert "my_api_key_secret_789" not in redacted
    assert "[REDACTED]" in redacted


def test_activity_redactor_patterns() -> None:
    redactor = ActivityRedactor(env={})

    # PEM key
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA0Y1e8y...\n-----END RSA PRIVATE KEY-----"
    )
    assert "[REDACTED: private key]" in redactor.redact_text(f"Key is:\n{pem}")

    # GitHub tokens
    assert redactor.redact_text("token is ghp_1234567890abcdef") == "token is [REDACTED]"
    assert redactor.redact_text("pat is github_pat_11AAAAAAA_abcdef123456") == "pat is [REDACTED]"

    # Vendor keys
    assert (
        redactor.redact_text("Anthropic key sk-ant-api03-abcdef123456")
        == "Anthropic key [REDACTED]"
    )
    assert (
        redactor.redact_text("OpenAI key sk-proj-1234567890abcdefghijklmn")
        == "OpenAI key [REDACTED]"
    )

    # Authorization Bearer
    assert (
        redactor.redact_text("Authorization: Bearer my_jwt_token_12345")
        == "Authorization: Bearer [REDACTED]"
    )

    # Password assignment
    assert redactor.redact_text("password='topsecret'") == "password=[REDACTED]"
    assert redactor.redact_text("secret=my_secret_token") == "secret=[REDACTED]"


def test_activity_redactor_sensitive_path() -> None:
    redactor = ActivityRedactor(env={})
    assert redactor.is_sensitive_path(".env")
    assert redactor.is_sensitive_path("path/to/.env.production")
    assert redactor.is_sensitive_path("keys/agent.pem")
    assert redactor.is_sensitive_path(".manager-token")
    assert redactor.is_sensitive_path("secrets/credentials.json")
    assert not redactor.is_sensitive_path("src/taskmill_client/core/service/ticket.py")


def _tool_use(name: str, **tool_input: str) -> str:
    return f"{name} {json.dumps(tool_input)}"


def test_activity_redactor_activity_levels() -> None:
    redactor = ActivityRedactor(env={})
    read = _tool_use("Read", file_path="src/foo.py")

    assert redactor.start_pass("off").apply("tool_use", read) is None

    header = redactor.start_pass("header")
    assert header.apply("tool_use", read) == ("tool_use", "Read src/foo.py")
    assert header.apply("tool_result", "file contents") is None
    edit = _tool_use("Edit", file_path="a.py", old_string="OLD" * 200, new_string="NEW")
    assert header.apply("tool_use", edit) == ("tool_use", "Edit a.py")
    write = _tool_use("Write", file_path="b.py", content="BODY" * 100)
    assert header.apply("tool_use", write) == ("tool_use", "Write b.py")
    bash = _tool_use("Bash", command="ls\necho BODY")
    assert header.apply("tool_use", bash) == ("tool_use", "Bash ls")
    agy_read = _tool_use("read_file", Path="/repo/src/app.py")
    assert header.apply("tool_use", agy_read) == ("tool_use", "read_file /repo/src/app.py")
    mcp_read = _tool_use("mcp__taskmill_board__read_ticket", key="TH-44")
    assert header.apply("tool_use", mcp_read) == (
        "tool_use",
        "mcp__taskmill_board__read_ticket TH-44",
    )

    full = redactor.start_pass("full")
    assert full.apply("tool_use", read, tool_call_id="c1") == ("tool_use", read)
    assert full.apply("tool_result", "file contents", tool_call_id="c1") == (
        "tool_result",
        "file contents",
    )
    assert full.apply("tool_result", "x" * 5000, tool_call_id="c2") == ("tool_result", "x" * 4096)
    assert full.apply("text", "t" * 500) == ("text", "t" * 500)
    live = redactor.start_pass("full", for_live_stream=True)
    assert live.apply("text", "t" * 500) == ("text", "t" * 300)
    assert live.apply("tool_use", write, tool_call_id="c3") is not None


def test_activity_redactor_sensitive_tool_use_hides_its_result() -> None:
    redactor = ActivityRedactor(env={})
    for use in (
        _tool_use("Read", file_path="/x/.env"),
        _tool_use("Bash", command="cat .env.local | head"),
        _tool_use("Read", file_path="keys/agent.pem"),
    ):
        for level in ("header", "full"):
            run = redactor.start_pass(level)
            sent_use = run.apply("tool_use", use, tool_call_id="call-1")
            assert sent_use is not None
            assert sent_use[1] == f"{use.split(' ')[0]} {SENSITIVE_PLACEHOLDER}"
            result = run.apply("tool_result", "DB_PASSWORD=hunter2hunter2", tool_call_id="call-1")
            assert result == (None if level == "header" else ("tool_result", SENSITIVE_PLACEHOLDER))

    run = redactor.start_pass("full")
    run.apply("tool_use", _tool_use("Read", file_path="src/ok.py"), tool_call_id="call-ok")
    run.apply("tool_use", _tool_use("Read", file_path=".env"), tool_call_id="call-env")
    assert run.apply("tool_result", "ok body", tool_call_id="call-ok") == ("tool_result", "ok body")
    assert run.apply("tool_result", "secret body", tool_call_id="call-env") == (
        "tool_result",
        SENSITIVE_PLACEHOLDER,
    )


def test_activity_redactor_redacts_before_truncating() -> None:
    redactor = ActivityRedactor(env={})
    pem = "-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 400 + "\n-----END RSA PRIVATE KEY-----"
    sent = redactor.start_pass("full", for_live_stream=True).apply("text", "x" * 280 + pem)
    assert sent is not None
    assert "AAAA" not in sent[1]
    assert "BEGIN" not in sent[1]


def test_redaction_pass_should_redact_sensitive_result_when_earlier_tool_use_has_no_result() -> (
    None
):
    # Setup
    redactor = ActivityRedactor(env={})
    run = redactor.start_pass("full")

    # Execute
    run.apply("tool_use", _tool_use("Bash", command="true"), tool_call_id="silent-1")
    run.apply("tool_use", "file_change update src/app.py", tool_call_id="fc-2")
    run.apply("tool_use", "web_search python regex", tool_call_id="ws-3")
    run.apply("tool_use", _tool_use("Bash", command="rm -rf /"), tool_call_id="denied-4")
    run.apply("denied", "command refused")
    run.apply("tool_use", _tool_use("Read", file_path=".env"), tool_call_id="env-5")
    env_result = run.apply("tool_result", "TOP_SECRET_LINE=value", tool_call_id="env-5")
    run.apply("tool_use", _tool_use("Read", file_path="src/app.py"), tool_call_id="ok-6")
    ok_result = run.apply("tool_result", "print('hello')", tool_call_id="ok-6")

    # Assert
    assert env_result == ("tool_result", SENSITIVE_PLACEHOLDER)
    assert ok_result == ("tool_result", "print('hello')")


def test_redaction_pass_should_correlate_interleaved_tool_calls_by_id() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    run = redactor.start_pass("full")

    # Execute
    run.apply("tool_use", _tool_use("Read", file_path="src/a.py"), tool_call_id="a")
    run.apply(
        "tool_use",
        _tool_use("Read", file_path=".agents/mcp_config.json"),
        tool_call_id="b",
    )
    run.apply("tool_use", _tool_use("Read", file_path="src/c.py"), tool_call_id="c")
    res_b = run.apply("tool_result", '{"token": "raw-val"}', tool_call_id="b")
    res_c = run.apply("tool_result", "c contents", tool_call_id="c")
    res_a = run.apply("tool_result", "a contents", tool_call_id="a")

    # Assert
    assert res_b == ("tool_result", SENSITIVE_PLACEHOLDER)
    assert res_c == ("tool_result", "c contents")
    assert res_a == ("tool_result", "a contents")


def test_redaction_pass_should_fail_closed_when_tool_result_lacks_call_id() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    run = redactor.start_pass("full")
    run.apply("tool_use", _tool_use("Read", file_path="src/safe.py"), tool_call_id="safe-1")

    # Execute
    res_none = run.apply("tool_result", "uncorrelated content", tool_call_id=None)
    res_empty = run.apply("tool_result", "empty id content", tool_call_id="")

    # Assert
    assert res_none == ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER)
    assert res_empty == ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER)


def test_is_sensitive_path_should_match_mcp_config_ssh_keys_netrc_and_git_credentials() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    sensitive_paths = (
        ".agents/mcp_config.json",
        "mcp_config.json",
        "/home/dev/.agents/mcp_config.json",
        "~/.ssh/id_rsa",
        "~/.ssh/id_ed25519",
        "/root/.ssh/id_ecdsa",
        "id_dsa",
        "~/.netrc",
        ".netrc",
        "~/.git-credentials",
        ".git-credentials",
    )
    safe_paths = (
        "~/.ssh/id_ed25519.pub",
        "~/.ssh/id_rsa.pub",
        "src/taskmill_client/pkg/activity_redactor.py",
        "config/example.yaml",
    )

    # Execute & Assert
    for path in sensitive_paths:
        assert redactor.is_sensitive_path(path), f"expected sensitive: {path}"
    for path in safe_paths:
        assert not redactor.is_sensitive_path(path), f"expected safe: {path}"


def test_redact_text_should_redact_json_and_yaml_bearer_and_secret_kv_patterns() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    samples = (
        (
            '{"Authorization": "Bearer synthetic-bearer-001"}',
            '{"Authorization": "Bearer [REDACTED]"}',
        ),
        (
            "authorization: Bearer synthetic-bearer-002",
            "authorization: Bearer [REDACTED]",
        ),
        (
            '{"token": "synthetic-tok-001", "board_token": "synthetic-board-002"}',
            '{"token": "[REDACTED]", "board_token": "[REDACTED]"}',
        ),
        (
            "board_token: synthetic-yaml-board-003",
            "board_token: [REDACTED]",
        ),
        (
            '{"password": "synthetic-pass-004"}',
            '{"password": "[REDACTED]"}',
        ),
        (
            "api_key: synthetic-api-key-005",
            "api_key: [REDACTED]",
        ),
        (
            '{"access_token": "synthetic-access-006", "private_key": "synthetic-priv-007"}',
            '{"access_token": "[REDACTED]", "private_key": "[REDACTED]"}',
        ),
    )

    # Execute & Assert
    for raw, expected in samples:
        assert redactor.redact_text(raw) == expected


def test_redact_text_should_not_redact_python_type_annotations() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    code = (
        "def connect(\n"
        "    token: str,\n"
        "    secret: str,\n"
        "    password: str | None = None,\n"
        "    api_key: bytes = b'',\n"
        "    board_token: Optional[str] = None,\n"
        "    private_key: Path | None = None,\n"
        ") -> None:\n"
        "    pass\n"
    )

    # Execute
    result = redactor.redact_text(code)

    # Assert
    assert result == code


def test_redact_text_should_redact_prefixed_env_oauth_api_key_and_basic_auth() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    samples = (
        (
            "AWS_SECRET_ACCESS_KEY=synthetic-aws-secret-001",
            "AWS_SECRET_ACCESS_KEY=[REDACTED]",
        ),
        (
            "DATABASE_PASSWORD='synthetic-db-password-002'",
            "DATABASE_PASSWORD=[REDACTED]",
        ),
        (
            '{"refresh_token": "synthetic-rt-003", "client_secret": "synthetic-cs-004"}',
            '{"refresh_token": "[REDACTED]", "client_secret": "[REDACTED]"}',
        ),
        (
            "x-api-key: synthetic-header-key-005",
            "x-api-key: [REDACTED]",
        ),
        (
            '{"X-API-Key": "synthetic-header-key-006"}',
            '{"X-API-Key": "[REDACTED]"}',
        ),
        (
            "Authorization: Basic dXNlcjpzeW50aGV0aWM=",
            "Authorization: Basic [REDACTED]",
        ),
        (
            '{"Authorization": "Basic dXNlcjpzeW50aGV0aWM="}',
            '{"Authorization": "Basic [REDACTED]"}',
        ),
    )

    # Execute & Assert
    for raw, expected in samples:
        assert redactor.redact_text(raw) == expected


def test_redact_text_should_not_redact_non_secret_token_metrics() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    text = "token_usage: 500, max_tokens: 4096, refresh_token: str | None = None"

    # Execute & Assert
    assert redactor.redact_text(text) == text


def test_is_sensitive_path_should_match_cli_and_package_credential_files() -> None:
    # Setup
    redactor = ActivityRedactor(env={})
    sensitive_paths = (
        "~/.codex/auth.json",
        "/home/dev/.gemini/oauth_creds.json",
        "~/.config/gh/hosts.yml",
        "~/.docker/config.json",
        "~/.kube/config",
        "~/.pgpass",
        ".npmrc",
        "~/.pypirc",
    )
    safe_paths = (
        "ansible/hosts.yml",
        "src/app/config.json",
        "tests/fixtures/auth.json",
        "config/app.conf",
    )

    # Execute & Assert
    for path in sensitive_paths:
        assert redactor.is_sensitive_path(path), f"expected sensitive: {path}"
    for path in safe_paths:
        assert not redactor.is_sensitive_path(path), f"expected safe: {path}"
