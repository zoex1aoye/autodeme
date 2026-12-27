"""用户级无感加密凭证库：优先 OS 原生 keyring，降级 ~/.autodeme/vault.enc（Fernet + 0o600）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KEYRING_SERVICE_NAME = "autodeme.db"


class SecretVaultError(RuntimeError):
    """凭证读写或解密异常（错误信息严禁包含凭证值）。"""


def default_vault_dir() -> Path:
    return (Path.home() / ".autodeme").resolve(strict=False)


class SecretVault:
    """宿主机凭证代理库：仅在本地建连瞬间内存解密，绝不进入项目账本或 LLM 上下文。"""

    def __init__(
        self,
        *,
        vault_dir: Path | None = None,
        prefer_keyring: bool = True,
    ) -> None:
        self.vault_dir = Path(vault_dir).resolve(strict=False) if vault_dir else default_vault_dir()
        self.vault_file = self.vault_dir / "vault.enc"
        self.key_file = self.vault_dir / "master.key"
        self.prefer_keyring = prefer_keyring

    @staticmethod
    def _ensure_private_file(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _get_or_create_fernet(self) -> Fernet:
        if self.key_file.is_file():
            key = self.key_file.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            self._ensure_private_file(self.key_file, key)
        return Fernet(key)

    def _load_vault_map(self) -> dict[str, str]:
        if not self.vault_file.is_file():
            return {}
        fernet = self._get_or_create_fernet()
        raw = self.vault_file.read_bytes()
        try:
            decrypted = fernet.decrypt(raw)
        except InvalidToken as exc:
            raise SecretVaultError("本地加密凭证库解密失败（master.key 不匹配或文件损坏）") from exc
        data = json.loads(decrypted.decode("utf-8"))
        return dict(data) if isinstance(data, dict) else {}

    def _save_vault_map(self, data: dict[str, str]) -> None:
        fernet = self._get_or_create_fernet()
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        encrypted = fernet.encrypt(payload)
        self._ensure_private_file(self.vault_file, encrypted)

    def _try_keyring_set(self, ref: str, secret: str) -> bool:
        if not self.prefer_keyring:
            return False
        try:
            import keyring

            keyring.set_password(KEYRING_SERVICE_NAME, ref, secret)
            return True
        except Exception:
            return False

    def _try_keyring_get(self, ref: str) -> str | None:
        if not self.prefer_keyring:
            return None
        try:
            import keyring

            return keyring.get_password(KEYRING_SERVICE_NAME, ref)
        except Exception:
            return None

    def _try_keyring_delete(self, ref: str) -> None:
        if not self.prefer_keyring:
            return
        try:
            import keyring

            keyring.delete_password(KEYRING_SERVICE_NAME, ref)
        except Exception:
            pass

    def store_secret(self, ref: str, secret: str) -> str:
        """保存凭证并返回使用的引用标识（优先 OS keyring，不可用则自动降级 vault.enc）。"""
        clean_ref = ref.strip()
        if not clean_ref:
            raise SecretVaultError("secret_ref 不能为空")
        if clean_ref.startswith("env:"):
            raise SecretVaultError("env: 引用由宿主机环境变量提供，不支持通过凭证库覆盖写入")

        if self._try_keyring_set(clean_ref, secret):
            return clean_ref

        data = self._load_vault_map()
        data[clean_ref] = secret
        self._save_vault_map(data)
        return clean_ref

    def resolve_secret(self, ref: str) -> str | None:
        """在宿主机内存按引用解析凭证：支持 `env:VAR_NAME`、OS keyring 与 `vault.enc`。"""
        clean_ref = ref.strip()
        if not clean_ref:
            return None
        if clean_ref.startswith("env:"):
            env_name = clean_ref[4:].strip()
            return os.environ.get(env_name) if env_name else None

        kr_val = self._try_keyring_get(clean_ref)
        if kr_val is not None:
            return kr_val

        data = self._load_vault_map()
        return data.get(clean_ref)

    def delete_secret(self, ref: str) -> None:
        clean_ref = ref.strip()
        if not clean_ref or clean_ref.startswith("env:"):
            return
        self._try_keyring_delete(clean_ref)
        if self.vault_file.is_file():
            data = self._load_vault_map()
            if clean_ref in data:
                del data[clean_ref]
                self._save_vault_map(data)
