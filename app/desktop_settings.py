"""Desktop settings; GitHub credentials are encrypted with Windows user DPAPI."""

import base64
import ctypes
import json
import os
import re
import sys
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


def protect(data: bytes, *, decrypt: bool = False) -> bytes:
    if sys.platform != "win32":
        raise ValueError("Die geschützte Zugangsspeicherung benötigt Windows.")

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError(
            "Windows konnte den Zugang nicht entschlüsseln. Bitte auf diesem Windows-Konto neu einrichten."
            if decrypt
            else "Windows konnte den Zugang nicht geschützt speichern."
        )
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if result.data:
            ctypes.memset(result.data, 0, result.length)
            kernel.LocalFree(result.data)


def validate_token(token: str) -> str:
    token = token.strip()
    if token and not re.fullmatch(r"(?:github_pat_|gho_|ghu_)[A-Za-z0-9_]{20,2048}", token):
        if token.startswith("ghp_"):
            raise ValueError(
                "Das ist ein klassischer Token (ghp_), den GitHub Copilot nicht annimmt. "
                "Bitte über „GitHub-Zugang erstellen“ einen fein abgestuften Token "
                "(beginnt mit github_pat_) mit der Berechtigung Copilot Requests anlegen."
            )
        raise ValueError(
            "Das ist kein unterstützter GitHub-Zugangstoken. Bitte den Token einfügen, "
            "den „GitHub-Zugang erstellen“ anlegt; er beginnt mit github_pat_."
        )
    return token


def validate_extractor(url: str, model: str) -> str:
    url = url.strip().rstrip("/")
    if model not in ("navidc", "paddleocr-vl-1.6"):
        raise ValueError("Bitte ein unterstütztes PDF-Extractor-Modell auswählen.")
    if url:
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme == "http"
                and parsed.hostname in ("localhost", "127.0.0.1")
                and parsed.port
                and 1024 <= parsed.port <= 65535
                and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
                and parsed.path in ("", "/")
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Bitte eine lokale Adresse wie http://127.0.0.1:8001 eingeben.")
    return url


class SettingsStore:
    def __init__(self, profile: Path):
        self.profile = profile
        self.path = profile / "settings.json"

    def load(self) -> dict:
        if not self.path.exists():
            return {"schema": 1, "token": "", "extractor_url": "", "extractor_model": "navidc"}
        try:
            settings = json.loads(self.path.read_text(encoding="utf-8"))
            if settings["schema"] != 1:
                raise ValueError("Unbekannte Einstellungsversion.")
            encrypted = settings.get("token_dpapi", "")
            settings["token"] = (
                protect(base64.b64decode(encrypted, validate=True), decrypt=True).decode("utf-8")
                if encrypted
                else ""
            )
            validate_token(settings["token"])
            validate_extractor(settings["extractor_url"], settings["extractor_model"])
            return settings
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                "Die gespeicherten Einstellungen konnten nicht gelesen werden. "
                "Bitte den Datenordner prüfen; vorhandene Projekte bleiben erhalten."
            ) from exc

    def save(self, token: str, extractor_url: str = "", extractor_model: str = "navidc"):
        token = validate_token(token)
        url = validate_extractor(extractor_url, extractor_model)
        settings = {
            "schema": 1,
            "token_dpapi": base64.b64encode(protect(token.encode())).decode() if token else "",
            "extractor_url": url,
            "extractor_model": extractor_model,
        }
        self.profile.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def apply(self):
        settings = self.load()
        for key, value in (
            ("COPILOT_GITHUB_TOKEN", settings["token"]),
            ("PDF_EXTRACTOR_URL", settings["extractor_url"]),
            ("PDF_EXTRACTOR_MODEL", settings["extractor_model"]),
        ):
            if value:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
