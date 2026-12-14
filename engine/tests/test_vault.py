import os

import pytest

from core.vault import DpapiCipher, FileKeyCipher, Vault, VaultError


@pytest.fixture
def vault(tmp_path):
    return Vault(tmp_path / "vault.enc", FileKeyCipher(tmp_path / "vault.key"))


def test_round_trip_and_persistence(tmp_path, vault):
    vault.set("OPENAI_API_KEY", "sk-test-123")
    vault.set("anthropic.primary", "sk-ant-456")
    reopened = Vault(tmp_path / "vault.enc", FileKeyCipher(tmp_path / "vault.key"))
    assert reopened.names() == ["OPENAI_API_KEY", "anthropic.primary"]
    assert reopened.get("OPENAI_API_KEY") == "sk-test-123"
    assert reopened.delete("OPENAI_API_KEY") and not reopened.delete("OPENAI_API_KEY")
    assert reopened.names() == ["anthropic.primary"]


def test_ciphertext_hides_secrets(tmp_path, vault):
    vault.set("KEY", "plain-secret-value")
    raw = (tmp_path / "vault.enc").read_bytes()
    assert raw.startswith(b"AIOVAULT") and b"plain-secret-value" not in raw and b"KEY" not in raw
    assert (os.stat(tmp_path / "vault.enc").st_mode & 0o777) == 0o600
    assert (os.stat(tmp_path / "vault.key").st_mode & 0o777) == 0o600


def test_tampering_is_detected(tmp_path, vault):
    vault.set("KEY", "v")
    raw = bytearray((tmp_path / "vault.enc").read_bytes())
    raw[-1] ^= 0xFF
    (tmp_path / "vault.enc").write_bytes(bytes(raw))
    with pytest.raises(VaultError, match="integrity"):
        vault.get("KEY")


def test_wrong_key_cannot_open(tmp_path, vault):
    vault.set("KEY", "v")
    other = Vault(tmp_path / "vault.enc", FileKeyCipher(tmp_path / "other.key"))
    with pytest.raises(VaultError):
        other.names()


def test_backend_mismatch_is_reported(tmp_path, vault):
    vault.set("KEY", "v")

    class FakeDpapi:
        backend_id = 1
        name = "dpapi"

    with pytest.raises(VaultError, match="different backend"):
        Vault(tmp_path / "vault.enc", FakeDpapi()).names()


def test_not_a_vault(tmp_path, vault):
    (tmp_path / "vault.enc").write_bytes(b"hello")
    with pytest.raises(VaultError, match="not an AI Orchestrator vault"):
        vault.names()


@pytest.mark.parametrize("bad", ["", "has space", "../x", "a" * 65, "semi;colon"])
def test_names_are_validated(vault, bad):
    with pytest.raises(VaultError):
        vault.set(bad, "v")


def test_empty_vault(vault):
    assert vault.names() == [] and vault.get("NOPE") is None


@pytest.mark.skipif(os.name == "nt", reason="checks the non-Windows guard")
def test_dpapi_refuses_off_windows():
    with pytest.raises(VaultError):
        DpapiCipher()


@pytest.mark.skipif(os.name != "nt", reason="DPAPI exists only on Windows")
def test_dpapi_round_trip(tmp_path):  # pragma: no cover - runs on Windows CI
    v = Vault(tmp_path / "vault.enc", DpapiCipher())
    v.set("KEY", "windows-secret")
    assert Vault(tmp_path / "vault.enc", DpapiCipher()).get("KEY") == "windows-secret"
