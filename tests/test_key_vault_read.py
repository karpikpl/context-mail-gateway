"""The Key Vault secret read, with the network and the Azure identity replaced."""
import sys
import types

import pytest


@pytest.fixture
def vault(monkeypatch):
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"value": " s3cret \n", "id": "https://vault.example/secrets/x/v7", "contentType": "application/x-pem-file"}

    def get(url, headers, timeout):
        calls.append((url, headers, timeout))
        return Response()

    class Credential:
        def get_token(self, scope):
            assert scope == "https://vault.azure.net/.default"
            return types.SimpleNamespace(token="tok")

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get))
    monkeypatch.setitem(sys.modules, "azure", types.ModuleType("azure"))
    monkeypatch.setitem(sys.modules, "azure.identity", types.SimpleNamespace(DefaultAzureCredential=Credential))
    return calls


def test_the_approval_token_is_read_with_the_identity_and_trimmed(vault):
    from gateway.delivery import SecretToken
    assert SecretToken("https://vault.example/secrets/x/")() == "s3cret"
    assert vault == [("https://vault.example/secrets/x?api-version=7.4", {"Authorization": "Bearer tok"}, 15)]


def test_the_certificate_read_returns_the_pem_and_its_version(vault, monkeypatch):
    from gateway import server
    monkeypatch.setattr(server, "secret_to_pem", lambda value, content_type: f"pem:{value.strip()}:{content_type}")
    assert server._key_vault_secret("https://vault.example/secrets/x") == (
        "pem:s3cret:application/x-pem-file", "https://vault.example/secrets/x/v7")
    assert vault == [("https://vault.example/secrets/x?api-version=7.4", {"Authorization": "Bearer tok"}, 15)]
