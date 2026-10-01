"""Small cross-platform secret store with explicit secure fallbacks."""

from __future__ import annotations

import base64
import ctypes
import getpass
import json
import os
import shutil
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Dict, Optional

from .portable import AppPaths


SERVICE = "CompanyMailOps"


class SecretStore:
    def __init__(self, root: Optional[Path] = None) -> None:
        self.paths = AppPaths.discover(root)
        self.fallback_path = self.paths.root / "secrets.json"

    def set(self, alias: str, value: str) -> str:
        self._validate_alias(alias)
        if not value:
            raise ValueError("Secret value cannot be empty")
        if sys.platform == "darwin" and shutil.which("security"):
            self._set_darwin(alias, value)
        elif os.name == "nt":
            self._set_windows(alias, value)
        elif shutil.which("secret-tool"):
            subprocess.run(
                ["secret-tool", "store", "--label", "Company MailOps {}".format(alias),
                 "service", SERVICE, "account", alias],
                input=value, check=True, capture_output=True, text=True,
            )
        else:
            self._fallback_set(alias, value)
        return "secret:{}".format(alias)

    @staticmethod
    def _set_darwin(alias: str, value: str) -> None:
        """Store in the login keychain without the secret ever appearing in argv.

        ``security add-generic-password -w <value>`` puts the value in the process
        argument list, readable by any local process through ``ps``. The only other
        ``-w`` form (no value, last option) prompts on the controlling terminal, which a
        non-interactive caller cannot answer. ``security -i`` reads commands from stdin,
        so the command, with the value as hex (``-X``, which also avoids quoting), travels
        over a pipe instead. Alias and service are validated or constant, so the command
        line cannot be injected into.

        ``security -i`` exits 0 even when its command fails, so the write is verified by
        reading it back.
        """
        command = "add-generic-password -U -a {} -s {} -X {}\n".format(alias, SERVICE, value.encode("utf-8").hex())
        subprocess.run(["security", "-i"], input=command, check=True, capture_output=True, text=True)
        stored = subprocess.run(
            ["security", "find-generic-password", "-w", "-a", alias, "-s", SERVICE],
            check=False, capture_output=True, text=True,
        )
        if stored.returncode != 0 or stored.stdout.strip() != value.strip():
            raise RuntimeError("The macOS keychain did not store secret {}".format(alias))

    def get(self, reference: str) -> str:
        alias = reference.split(":", 1)[1] if reference.startswith("secret:") else reference
        self._validate_alias(alias)
        environment_name = "MAILOPS_SECRET_{}".format(alias.upper().replace("-", "_"))
        if os.environ.get(environment_name):
            return os.environ[environment_name]
        if sys.platform == "darwin" and shutil.which("security"):
            result = subprocess.run(
                ["security", "find-generic-password", "-w", "-a", alias, "-s", SERVICE],
                check=False, capture_output=True, text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        elif os.name == "nt":
            value = self._get_windows(alias)
            if value:
                return value
        elif shutil.which("secret-tool"):
            result = subprocess.run(
                ["secret-tool", "lookup", "service", SERVICE, "account", alias],
                check=False, capture_output=True, text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        values = self._fallback_encoded()
        if alias in values:
            return base64.b64decode(values[alias].encode("ascii")).decode("utf-8")
        raise ValueError("Secret {} is not configured".format(alias))

    def delete(self, alias: str) -> bool:
        self._validate_alias(alias)
        removed = False
        if sys.platform == "darwin" and shutil.which("security"):
            result = subprocess.run(
                ["security", "delete-generic-password", "-a", alias, "-s", SERVICE],
                check=False, capture_output=True, text=True,
            )
            removed = result.returncode == 0
        elif os.name == "nt":
            removed = self._delete_windows(alias)
        elif shutil.which("secret-tool"):
            result = subprocess.run(
                ["secret-tool", "clear", "service", SERVICE, "account", alias],
                check=False, capture_output=True, text=True,
            )
            removed = result.returncode == 0
        values = self._fallback_encoded()
        if alias in values:
            del values[alias]
            self._write_fallback(values)
            removed = True
        return removed

    @staticmethod
    def _validate_alias(alias: str) -> None:
        if not alias or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for character in alias):
            raise ValueError("Secret aliases may contain only letters, numbers, hyphens, and underscores")

    def _fallback_encoded(self) -> Dict[str, str]:
        if not self.fallback_path.exists():
            return {}
        return json.loads(self.fallback_path.read_text(encoding="utf-8"))

    def _fallback_set(self, alias: str, value: str) -> None:
        values = self._fallback_encoded()
        values[alias] = base64.b64encode(value.encode("utf-8")).decode("ascii")
        self._write_fallback(values)

    def _write_fallback(self, values: Dict[str, str]) -> None:
        self.paths.ensure()
        self.fallback_path.write_text(json.dumps(values, sort_keys=True), encoding="utf-8")
        try:
            self.fallback_path.chmod(0o600)
        except OSError:
            pass

    if os.name == "nt":
        class _DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    def _windows_crypt(self, value: bytes, decrypt: bool = False) -> bytes:
        if os.name != "nt":
            return value
        source_buffer = ctypes.create_string_buffer(value)
        source = self._DATA_BLOB(len(value), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
        target = self._DATA_BLOB()
        function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
        if decrypt:
            ok = function(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target))
        else:
            ok = function(ctypes.byref(source), SERVICE, None, None, None, 0, ctypes.byref(target))
        if not ok:
            raise OSError("Windows DPAPI could not protect the secret")
        try:
            return ctypes.string_at(target.pbData, target.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(target.pbData)

    def _windows_path(self) -> Path:
        return self.paths.root / "secrets.dpapi.json"

    def _windows_values(self) -> Dict[str, str]:
        path = self._windows_path()
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _set_windows(self, alias: str, value: str) -> None:
        values = self._windows_values()
        values[alias] = base64.b64encode(self._windows_crypt(value.encode("utf-8"))).decode("ascii")
        self.paths.ensure()
        self._windows_path().write_text(json.dumps(values, sort_keys=True), encoding="utf-8")

    def _get_windows(self, alias: str) -> str:
        value = self._windows_values().get(alias)
        if not value:
            return ""
        return self._windows_crypt(base64.b64decode(value), decrypt=True).decode("utf-8")

    def _delete_windows(self, alias: str) -> bool:
        values = self._windows_values()
        if alias not in values:
            return False
        del values[alias]
        self._windows_path().write_text(json.dumps(values, sort_keys=True), encoding="utf-8")
        return True


def prompt_and_store(alias: str, prompt: str, root: Optional[Path] = None) -> str:
    return SecretStore(root).set(alias, getpass.getpass(prompt))
