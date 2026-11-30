"""Секреты Windows Credential Manager (DPAPI) без сторонних зависимостей.

Зачем: ключ модели лежал открытым текстом в `.env` рядом с базой, и любой, кто читал
папку (бэкап, архив, чужой вход в систему), получал доступ к платному провайдеру.
Credential Manager шифрует секрет средствами Windows и привязывает его к учётной записи:
файла с ключом больше нет.

Ограничение, которое надо знать: секрет доступен только тому же пользователю Windows
на этой машине. Если приложение позже пойдёт службой под другим аккаунтом (этап 7),
читать его надо в том аккаунте, где сохраняли.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, Structure, byref, c_uint32, c_void_p, c_wchar_p

from app.infrastructure.secrets.constants import (  # noqa: F401 (реэкспорт для CLI)
    CREDENTIAL_TARGET,
    CREDENTIAL_USERNAME,
)

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class WinCredError(RuntimeError):
    """Ошибка Windows Credential Manager (кроме «не найдено»)."""


class _FILETIME(Structure):
    _fields_ = [("dwLowDateTime", c_uint32), ("dwHighDateTime", c_uint32)]


class _CREDENTIAL_ATTRIBUTEW(Structure):
    _fields_ = [
        ("Keyword", c_wchar_p),
        ("Flags", c_uint32),
        ("ValueSize", c_uint32),
        ("Value", c_void_p),
    ]


class _CREDENTIALW(Structure):
    _fields_ = [
        ("Flags", c_uint32),
        ("Type", c_uint32),
        ("TargetName", c_wchar_p),
        ("Comment", c_wchar_p),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", c_uint32),
        ("CredentialBlob", c_void_p),
        ("Persist", c_uint32),
        ("AttributeCount", c_uint32),
        ("Attributes", POINTER(_CREDENTIAL_ATTRIBUTEW)),
        ("TargetAlias", c_wchar_p),
        ("UserName", c_wchar_p),
    ]


def is_supported() -> bool:
    """Credential Manager есть только на Windows."""
    return sys.platform == "win32"


def _advapi32():
    if not is_supported():
        raise WinCredError("Credential Manager доступен только на Windows")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = [c_wchar_p, c_uint32, c_uint32, POINTER(POINTER(_CREDENTIALW))]
    api.CredReadW.restype = ctypes.c_bool
    api.CredWriteW.argtypes = [POINTER(_CREDENTIALW), c_uint32]
    api.CredWriteW.restype = ctypes.c_bool
    api.CredDeleteW.argtypes = [c_wchar_p, c_uint32, c_uint32]
    api.CredDeleteW.restype = ctypes.c_bool
    api.CredFree.argtypes = [c_void_p]
    api.CredFree.restype = None
    return api


def read_secret(target: str = CREDENTIAL_TARGET) -> str | None:
    """Прочитать секрет. None — записи нет (это не ошибка)."""
    if not is_supported():
        return None
    api = _advapi32()
    pointer = POINTER(_CREDENTIALW)()
    if not api.CredReadW(target, CRED_TYPE_GENERIC, 0, byref(pointer)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise WinCredError(f"CredReadW не смог прочитать {target!r}: код {error}")
    try:
        credential = pointer.contents
        size = int(credential.CredentialBlobSize or 0)
        if size == 0:
            return ""
        raw = ctypes.string_at(credential.CredentialBlob, size)
        return raw.decode("utf-8")
    finally:
        api.CredFree(pointer)


def write_secret(
    value: str,
    target: str = CREDENTIAL_TARGET,
    username: str = CREDENTIAL_USERNAME,
) -> None:
    """Сохранить секрет под текущим пользователем Windows (переживает перезагрузку)."""
    if not is_supported():
        raise WinCredError("Credential Manager доступен только на Windows")
    if not value:
        raise WinCredError("Пустой секрет не сохраняем")
    api = _advapi32()
    data = value.encode("utf-8")
    buffer = ctypes.create_string_buffer(data, len(data))
    credential = _CREDENTIALW()
    credential.Type = CRED_TYPE_GENERIC
    credential.TargetName = target
    credential.Comment = "AI Freelance Copilot: ключ модели"
    credential.CredentialBlobSize = len(data)
    credential.CredentialBlob = ctypes.cast(buffer, c_void_p)
    credential.Persist = CRED_PERSIST_LOCAL_MACHINE
    credential.UserName = username
    if not api.CredWriteW(byref(credential), 0):
        raise WinCredError(f"CredWriteW не сохранил {target!r}: код {ctypes.get_last_error()}")


def delete_secret(target: str = CREDENTIAL_TARGET) -> bool:
    """Удалить запись. False — её и не было."""
    if not is_supported():
        return False
    api = _advapi32()
    if api.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
        return True
    error = ctypes.get_last_error()
    if error == ERROR_NOT_FOUND:
        return False
    raise WinCredError(f"CredDeleteW не удалил {target!r}: код {error}")


def main(argv: list[str] | None = None) -> int:
    """CLI: ключ вводится скрыто и никогда не печатается.

    python -m app.infrastructure.secrets.wincred set
    python -m app.infrastructure.secrets.wincred status
    python -m app.infrastructure.secrets.wincred delete
    """
    import argparse
    import getpass

    parser = argparse.ArgumentParser(
        description="Ключ модели в Windows Credential Manager (не в .env)"
    )
    parser.add_argument("command", choices=["set", "status", "delete"])
    parser.add_argument("--target", default=CREDENTIAL_TARGET, help="имя записи")
    args = parser.parse_args(argv)

    if not is_supported():
        print("Credential Manager доступен только на Windows.")
        return 2

    if args.command == "set":
        first = getpass.getpass("Ключ модели (ввод скрыт): ")
        second = getpass.getpass("Повторите ключ: ")
        if first != second:
            print("Ключи не совпали — ничего не сохранено.")
            return 2
        if not first.strip():
            print("Пустой ключ не сохраняем.")
            return 2
        write_secret(first.strip(), target=args.target)
        print(f"Сохранено в Credential Manager: {args.target}")
        print("Уберите LLM_API_KEY из .env, чтобы система брала ключ из хранилища.")
        return 0

    if args.command == "status":
        value = read_secret(args.target)
        if value is None:
            print(f"Записи нет: {args.target}")
            return 1
        print(f"Ключ есть: {args.target} (длина {len(value)} символов, значение не выводится)")
        return 0

    removed = delete_secret(args.target)
    print(f"Удалено: {args.target}" if removed else f"Записи не было: {args.target}")
    return 0 if removed else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
