"""Tests for client-side secret redaction."""

from agenthub.models import SessionPushItem, TranscriptTurn
from agenthub.redactor import redact_session_item, redact_text


def test_redact_common_secrets():
    sample = "\n".join(
        [
            "OPENAI_API_KEY=sk-proj-1234567890abcdefghijklmnop",
            "gh token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
            "google: AIzaSyD-1234567890abcdefghijklmnopqrstuvw",
            "aws: AKIAIOSFODNN7EXAMPLE",
            "db: postgres://admin:SuperSecretPass99@db.example.com:5432/app",
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
            "WANDB_API_KEY=my_super_secret_wandb_token_42",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAnFakeKeyData\n-----END RSA PRIVATE KEY-----",
        ]
    )
    redacted, counts = redact_text(sample)

    assert "sk-proj-1234567890" not in redacted
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in redacted
    assert "AIzaSyD-" not in redacted
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert "SuperSecretPass99" not in redacted
    assert "eyJhbGciOiJIUzI1NiIs" not in redacted
    assert "my_super_secret_wandb_token_42" not in redacted
    assert "MIIEowIBAAKCAQEAnFakeKeyData" not in redacted

    assert counts.get("OPENAI_KEY", 0) >= 1
    assert counts.get("GITHUB_TOKEN", 0) >= 1
    assert counts.get("GOOGLE_API_KEY", 0) >= 1
    assert counts.get("AWS_ACCESS_KEY", 0) >= 1
    assert counts.get("URL_CREDENTIALS", 0) >= 1
    assert counts.get("BEARER_TOKEN", 0) >= 1
    assert counts.get("ENV_SECRET", 0) >= 1
    assert counts.get("PRIVATE_KEY", 0) >= 1


def test_redact_session_item_scrubs_all_fields():
    item = SessionPushItem(
        project_id="dir:test",
        project_name="demo",
        host_id="MacBook",
        agent="codex",
        source_session_id="s-1",
        title="Fix auth with ghp_1234567890abcdefghij123456",
        handoff_summary="Used Bearer secret_token_value_1234567890",
        dirty_patch="+API_KEY=super_secret_value_999\n",
        transcript=[
            TranscriptTurn(role="user", text="My key is sk-abcdefghijklmnopqrstuvwxyz1234"),
            TranscriptTurn(role="agent", text="Got it, configured."),
        ],
    )
    cleaned, counts = redact_session_item(item)

    assert "ghp_1234567890" not in cleaned.title
    assert "secret_token_value_1234567890" not in cleaned.handoff_summary
    assert "super_secret_value_999" not in (cleaned.dirty_patch or "")
    assert "sk-abcdefghijklmnopqrstuvwxyz1234" not in cleaned.transcript[0].text
    assert cleaned.redaction_count == sum(counts.values())
    assert cleaned.redaction_count >= 4


def test_redact_extended_secrets_and_strict_idempotency():
    sample = "\n".join(
        [
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "CLIENT_SECRET=my_oauth_client_secret_987654",
            "BOT_TOKEN=discord_bot_secret_value_12345",
            "Anthropic: sk-ant-api03-1234567890abcdefghijklmnop",
            "GitLab: glpat-1234567890abcdefghij",
            "Stripe: sk_live_1234567890abcdefghijkl",
            "NPM: npm_1234567890abcdefghijklmnop",
            "PyPI: pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4OTA",
            "Authorization: Basic dXNlcjpzZWNyZXRwYXNzd29yZA==",
            "raw_jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "url_tok=https://my_secret_oauth_token_987654@gitlab.example.com/org/repo.git",
            "config(api_key=secret_inside_parens_99)",
        ]
    )
    redacted, counts = redact_text(sample)

    for leaked in (
        "wJalrXUtnFEMI",
        "my_oauth_client_secret_987654",
        "discord_bot_secret_value_12345",
        "sk-ant-api03-1234567890",
        "glpat-1234567890",
        "sk_live_1234567890",
        "npm_1234567890",
        "pypi-AgEIcHlwaS5vcmc",
        "dXNlcjpzZWNyZXRwYXNzd29yZA==",
        "dozjgNryP4J3jVmNHl0w5N",
        "my_secret_oauth_token_987654",
        "secret_inside_parens_99",
    ):
        assert leaked not in redacted

    # Parenthesis boundary must be preserved
    assert "config(api_key=[REDACTED:ENV_SECRET])" in redacted
    assert counts.get("ANTHROPIC_KEY", 0) >= 1
    assert counts.get("GITLAB_TOKEN", 0) >= 1
    assert counts.get("STRIPE_KEY", 0) >= 1
    assert counts.get("NPM_TOKEN", 0) >= 1
    assert counts.get("PYPI_TOKEN", 0) >= 1
    assert counts.get("BASIC_AUTH", 0) >= 1
    assert counts.get("JWT", 0) >= 1

    # Strict idempotency: running redact_text again yields zero new hits
    redacted_again, counts_again = redact_text(redacted)
    assert redacted_again == redacted
    assert counts_again == {}

    # Session item idempotency + remote_url & files scrubbing
    item = SessionPushItem(
        project_id="dir:test",
        project_name="demo",
        remote_url="https://user:topsecret99@github.com/org/repo.git",
        host_id="MacBook",
        agent="codex",
        source_session_id="s-idem",
        title="Sync",
        files=["logs/token=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456.txt"],
    )
    once, c1 = redact_session_item(item)
    twice, c2 = redact_session_item(once)
    assert "topsecret99" not in (once.remote_url or "")
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in once.files[0]
    assert once.redaction_count == sum(c1.values())
    assert c2 == {}
    assert twice.redaction_count == once.redaction_count
