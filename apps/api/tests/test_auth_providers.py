"""Secret-provider tests (HARD-13 AC10): the single, swappable secret ingress."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from scf_api.auth import providers
from scf_api.auth.providers import (
    ChainSecretProvider,
    EnvSecretProvider,
    FileSecretProvider,
    VaultSecretProvider,
    resolve_secret,
    set_default_provider,
)
from scf_contracts import legacy_names


def test_env_provider_reads_plain_value() -> None:
    provider = EnvSecretProvider(environ={"FOO": "bar"})
    assert provider.get("FOO") == "bar"
    assert provider.get("MISSING") is None


def test_env_provider_honours_file_indirection(tmp_path: Path) -> None:
    secret_file = tmp_path / "foo.secret"
    secret_file.write_text("  file-value\n")  # stripped
    provider = EnvSecretProvider(environ={"FOO_FILE": str(secret_file)})
    assert provider.get("FOO") == "file-value"


def test_env_provider_plain_wins_over_file(tmp_path: Path) -> None:
    secret_file = tmp_path / "foo.secret"
    secret_file.write_text("file-value")
    provider = EnvSecretProvider(environ={"FOO": "env-value", "FOO_FILE": str(secret_file)})
    assert provider.get("FOO") == "env-value"


def test_file_provider_reads_run_secrets_convention(tmp_path: Path) -> None:
    (tmp_path / "SCF_SECRET_KEY").write_text("mounted-key\n")
    provider = FileSecretProvider(root=tmp_path)
    assert provider.get("SCF_SECRET_KEY") == "mounted-key"
    assert provider.get("ABSENT") is None


def test_chain_returns_first_non_none() -> None:
    first = EnvSecretProvider(environ={})
    second = EnvSecretProvider(environ={"K": "from-second"})
    chain = ChainSecretProvider([first, second])
    assert chain.get("K") == "from-second"
    assert chain.get("NOPE") is None


def test_chain_precedence_first_wins() -> None:
    chain = ChainSecretProvider(
        [EnvSecretProvider(environ={"K": "first"}), EnvSecretProvider(environ={"K": "second"})]
    )
    assert chain.get("K") == "first"


def test_resolve_secret_uses_the_default_provider() -> None:
    calls: list[str] = []

    class RecordingProvider:
        name = "recording"

        def get(self, key: str) -> str | None:
            calls.append(key)
            return "resolved" if key == "SCF_SECRET_KEY" else None

    set_default_provider(RecordingProvider())
    try:
        assert resolve_secret("SCF_SECRET_KEY") == "resolved"
        assert resolve_secret("OTHER") is None
        assert calls == ["SCF_SECRET_KEY", "OTHER"]
    finally:
        set_default_provider(None)


def test_resolve_secret_is_the_ingress_for_the_auth_service() -> None:
    """AC10: the auth service resolves the master key through resolve_secret."""
    from scf_api.auth.service import _resolve_master_key

    seen: list[str] = []

    class RecordingProvider:
        name = "recording"

        def get(self, key: str) -> str | None:
            seen.append(key)
            return "service-master-key-000000" if key == "SCF_SECRET_KEY" else None

    set_default_provider(RecordingProvider())
    try:
        assert _resolve_master_key(None) == b"service-master-key-000000"
        assert "SCF_SECRET_KEY" in seen
    finally:
        set_default_provider(None)


@pytest.fixture(autouse=True)
def _reset_default_provider() -> Iterator[None]:
    # Guard against a leaked default provider from any test above.
    yield
    providers.set_default_provider(None)


class _FakeKV:
    """A Vault KV-v2 client that holds secrets at the given paths and refuses any other."""

    def __init__(self, paths: dict[str, dict[str, str]]) -> None:
        self.paths = paths
        self.secrets = self
        self.kv = self
        self.v2 = self

    def read_secret_version(self, *, path: str, mount_point: str) -> dict:
        if path not in self.paths:
            raise LookupError(f"no secret at {mount_point}/{path}")
        return {"data": {"data": self.paths[path]}}


def _vault(paths: dict[str, dict[str, str]], **kwargs: str) -> VaultSecretProvider:
    return VaultSecretProvider(
        addr="http://vault", token="t", mount="secret", client=_FakeKV(paths), **kwargs
    )


def test_vault_reads_the_new_path_first() -> None:
    paths = {"scf": {"K": "new"}, "forge": {"K": "old"}}
    assert _vault(paths, path="scf", legacy_path="forge").get("K") == "new"


def test_vault_falls_back_to_the_path_before_the_rename(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(legacy_names, "_warned", set())
    assert _vault({"forge": {"K": "old"}}, path="scf", legacy_path="forge").get("K") == "old"
    assert "the Vault path 'forge' is deprecated, use 'scf'" in caplog.text


def test_vault_without_either_path_raises_the_new_paths_error() -> None:
    with pytest.raises(LookupError, match="secret/scf"):
        _vault({}, path="scf", legacy_path="forge").get("K")


def test_a_configured_vault_path_has_no_fallback() -> None:
    with pytest.raises(LookupError, match="secret/mine"):
        _vault({"forge": {"K": "old"}}, path="mine").get("K")
