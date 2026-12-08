from __future__ import annotations

import io
import logging
import os
import stat

import pytest
from cryptography.fernet import Fernet

from backend.security import (
    SecretRedactionFilter,
    install_secret_redaction,
    redact_secrets,
)
from backend.store.backends.sqlite import SQLiteStore
from backend.store.crypto import (
    CredentialConfigurationError,
    CredentialDecryptionError,
    configure_key_provider,
    decrypt_token,
    encrypt_token,
    get_key_provider,
    rotate_file_key,
)


@pytest.fixture
def credential_environment(tmp_path, monkeypatch):
    key_file = tmp_path / "keys" / "credential-keys.json"
    monkeypatch.delenv("BLOGHUB_SECRET_KEY", raising=False)
    monkeypatch.delenv("BLOGHUB_SECRET_KEY_ID", raising=False)
    monkeypatch.delenv("BLOGHUB_PREVIOUS_SECRET_KEYS", raising=False)
    monkeypatch.setenv("BLOGHUB_CREDENTIAL_KEY_FILE", str(key_file))
    configure_key_provider(None)
    yield tmp_path, key_file
    configure_key_provider(None)


def _store(tmp_path) -> SQLiteStore:
    return SQLiteStore(str(tmp_path / "bloghub.db"), str(tmp_path / "blobs"))


def test_default_key_file_encrypts_without_plaintext(credential_environment):
    tmp_path, key_file = credential_environment
    store = _store(tmp_path)
    result = store.save_connection(store.SEED_USER_ID, "anthropic", "sk-ant-secret")
    raw = store._con.execute(
        "SELECT token FROM connections WHERE platform='anthropic'"
    ).fetchone()[0]

    assert result.get("token") is None
    assert raw.startswith("enc:v1:")
    assert "sk-ant-secret" not in raw
    assert store.get_connection_token(store.SEED_USER_ID, "anthropic") == "sk-ant-secret"
    if os.name == "posix":
        mode = stat.S_IMODE(key_file.stat().st_mode)
        if mode != 0o600 and str(key_file).startswith("/mnt/"):
            pytest.skip("WSL-mounted Windows filesystems do not preserve POSIX chmod")
        assert mode == 0o600


def test_startup_migrates_plaintext_and_disconnect_erases_it(credential_environment):
    tmp_path, _ = credential_environment
    store = _store(tmp_path)
    store.save_connection(store.SEED_USER_ID, "devto", "initial")
    store._con.execute(
        "UPDATE connections SET token='legacy-secret' WHERE platform='devto'"
    )
    store._con.commit()
    store._con.close()

    reopened = _store(tmp_path)
    raw = reopened._con.execute(
        "SELECT token FROM connections WHERE platform='devto'"
    ).fetchone()[0]
    assert raw.startswith("enc:v1:")
    assert "legacy-secret" not in raw
    assert reopened.get_connection_token(reopened.SEED_USER_ID, "devto") == "legacy-secret"

    reopened.delete_connection(reopened.SEED_USER_ID, "devto")
    row = reopened._con.execute(
        "SELECT token, status FROM connections WHERE platform='devto'"
    ).fetchone()
    assert tuple(row) == ("", "disconnected")


def test_startup_encrypts_existing_browser_stream_url(credential_environment):
    tmp_path, _ = credential_environment
    store = _store(tmp_path)
    store.start_browser_connection(
        store.SEED_USER_ID,
        "hashnode",
        session_id="pbs_session",
        organization_id="o_org",
        app_url="http://localhost:8083/browser-session/pbs_session",
    )
    store._con.execute(
        "UPDATE browser_connections SET app_url='http://localhost/legacy-stream'"
    )
    store._con.commit()
    store._con.close()

    reopened = _store(tmp_path)
    raw = reopened._con.execute(
        "SELECT app_url FROM browser_connections WHERE platform='hashnode'"
    ).fetchone()[0]

    assert raw.startswith("enc:v1:")
    assert "legacy-stream" not in raw
    assert reopened.get_browser_connection(
        reopened.SEED_USER_ID, "hashnode"
    )["app_url"] == "http://localhost/legacy-stream"


def test_startup_migrates_legacy_fernet_ciphertext(credential_environment):
    tmp_path, _ = credential_environment
    store = _store(tmp_path)
    _, key = get_key_provider().active_key()
    legacy = "fernet:" + Fernet(key).encrypt(b"legacy-encrypted-secret").decode()
    store.save_connection(store.SEED_USER_ID, "devto", "initial")
    store._con.execute(
        "UPDATE connections SET token=? WHERE platform='devto'", (legacy,)
    )
    store._con.commit()
    store._con.close()

    reopened = _store(tmp_path)
    raw = reopened._con.execute(
        "SELECT token FROM connections WHERE platform='devto'"
    ).fetchone()[0]
    assert raw.startswith("enc:v1:")
    assert reopened.get_connection_token(reopened.SEED_USER_ID, "devto") == "legacy-encrypted-secret"


def test_rotation_reencrypts_with_new_key(credential_environment):
    tmp_path, _ = credential_environment
    store = _store(tmp_path)
    store.save_connection(store.SEED_USER_ID, "hashnode", "hash-secret")
    old = store._con.execute(
        "SELECT token FROM connections WHERE platform='hashnode'"
    ).fetchone()[0]

    new_key_id = rotate_file_key()
    assert store.reencrypt_connection_credentials() == 1
    new = store._con.execute(
        "SELECT token FROM connections WHERE platform='hashnode'"
    ).fetchone()[0]
    assert new != old
    assert new.startswith(f"enc:v1:{new_key_id}:")
    assert decrypt_token(new) == "hash-secret"


def test_wrong_key_fails_instead_of_returning_empty(credential_environment, monkeypatch):
    encrypted = encrypt_token("important-secret")
    monkeypatch.setenv("BLOGHUB_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("BLOGHUB_SECRET_KEY_ID", "wrong")
    configure_key_provider(None)
    with pytest.raises(CredentialDecryptionError):
        decrypt_token(encrypted)


def test_store_startup_fails_when_encrypted_key_is_unavailable(
    credential_environment, monkeypatch,
):
    tmp_path, _ = credential_environment
    store = _store(tmp_path)
    store.save_connection(store.SEED_USER_ID, "openai", "sk-important")
    store._con.close()

    monkeypatch.setenv("BLOGHUB_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("BLOGHUB_SECRET_KEY_ID", "replacement-without-previous")
    configure_key_provider(None)
    with pytest.raises(CredentialDecryptionError):
        _store(tmp_path)


def test_invalid_environment_key_fails_configuration(credential_environment, monkeypatch):
    monkeypatch.setenv("BLOGHUB_SECRET_KEY", "not-a-key")
    configure_key_provider(None)
    with pytest.raises(CredentialConfigurationError):
        get_key_provider()


@pytest.mark.parametrize(
    "value",
    [
        'Authorization: Bearer sk-test-secret',
        '{"authorization":"Bearer browser-secret","status":401}',
        'api_key=sk-test-secret',
        'password=private-secret',
        '{"access_token":"oauth-secret","ok":true}',
        'Cookie: session=private; theme=dark',
        'auth_code=temporary-code',
        'callbackUrl=http://localhost/callback?code=temporary-code&state=temporary-state',
    ],
)
def test_redaction_removes_secrets(value):
    redacted = redact_secrets(value)
    assert "secret" not in redacted
    assert "temporary-code" not in redacted
    assert "private" not in redacted
    assert "[REDACTED]" in redacted


def test_logging_filter_redacts_message_and_arguments():
    record = logging.LogRecord(
        "test", logging.INFO, __file__, 1,
        "request %s", ("Authorization: Bearer sk-log-secret",), None,
    )
    assert SecretRedactionFilter().filter(record)
    assert "sk-log-secret" not in record.getMessage()

    numeric_record = logging.LogRecord(
        "test", logging.INFO, __file__, 1, "status %d", (200,), None,
    )
    assert SecretRedactionFilter().filter(numeric_record)
    assert numeric_record.getMessage() == "status 200"


def test_backend_logging_pipeline_redacts_combined_message_and_arguments(caplog):
    logger = logging.getLogger("backend.services.connection_auth")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        logger.warning(
            "Runner refused request status=%d callback_code=%s",
            429,
            "log-callback-sentinel",
        )
    assert "status=429" in caplog.text
    assert "log-callback-sentinel" not in caplog.text


def test_installed_logging_redacts_extra_in_emitted_output(monkeypatch):
    logger = logging.getLogger("backend.services.connection_auth")
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s %(metadata)s %(factory_note)s"))
    metadata = {"token": "extra-field-sentinel", "status": 429}
    previous_factory = logging.getLogRecordFactory()
    factory_calls = []

    def factory(*args, **kwargs):
        factory_calls.append(args[0])
        record = logging.LogRecord(*args, **kwargs)
        record.factory_note = "custom factory"
        return record

    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "level", logging.INFO)
    logging.setLogRecordFactory(factory)
    try:
        install_secret_redaction()
        installed_factory = logging.getLogRecordFactory()
        installed_make_record = logging.Logger.makeRecord
        install_secret_redaction()
        assert logging.getLogRecordFactory() is installed_factory
        assert logging.Logger.makeRecord is installed_make_record

        logger.info("diagnostic %d", 429, extra={"metadata": metadata})
    finally:
        logging.setLogRecordFactory(previous_factory)
        handler.close()

    line = output.getvalue()
    assert "extra-field-sentinel" not in line
    assert "diagnostic 429" in line
    assert "{'token': '[REDACTED]', 'status': 429}" in line
    assert "custom factory" in line
    assert factory_calls == [logger.name]
    assert metadata == {"token": "extra-field-sentinel", "status": 429}


def test_uvicorn_access_formatter_keeps_status_and_masks_query():
    from uvicorn.logging import AccessFormatter

    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(
        logger.name, logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "POST", "/auth/openai/status?%63ode=access-sentinel", "1.1", 200),
        None,
        extra={"metadata": {"token": "access-extra-sentinel", "status": 200}},
    )
    formatter = AccessFormatter(
        fmt='%(client_addr)s - "%(request_line)s" %(status_code)s %(metadata)s',
        use_colors=False,
    )
    line = formatter.format(record)
    assert "/auth/openai/status?[REDACTED]" in line
    assert "200 OK" in line
    assert "access-sentinel" not in line
    assert "access-extra-sentinel" not in line
    assert "{'token': '[REDACTED]', 'status': 200}" in line
