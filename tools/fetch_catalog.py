#!/usr/bin/env python3
"""Download the embedded catalog of Apple carrier bundles into ./embedded_catalog.

The catalog (Apple-signed carrier bundles from the iOS 27.2.1 firmware of every
supported iPhone model) is not stored in git: it is attached to the GitHub
release CATALOG_TAG.  The archive is verified by SHA-256 before extraction and
every entry must stay inside embedded_catalog/.

Replacement uses two renames and is not atomic or power-loss durable. Readers
must not use the catalog during replacement; concurrent fetches are unsupported.

Usage:  python tools/fetch_catalog.py            (skips if already present)
        python tools/fetch_catalog.py --force    (re-download and replace)
"""

from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import sys
import tempfile
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath

CATALOG_TAG = "catalog-6.5"
CATALOG_FILE = "embedded_catalog-6.5.zip"
CATALOG_SHA256 = "ddf93c9c65d792265a990add1f2ab2a3bdb4787082599763fff7a72902cdfcf7"
CATALOG_URL = (
    "https://github.com/carrierselector/CarrierSelector/releases/download/"
    f"{CATALOG_TAG}/{CATALOG_FILE}"
)

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "embedded_catalog"


def tls_context() -> ssl.SSLContext:
    # python.org builds for macOS ship without root certificates; certifi comes
    # with the dependencies (requests/pymobiledevice3), so prefer it.
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def download(url: str, destination: Path) -> str:
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=120, context=tls_context()) as response, \
            destination.open("wb") as handle:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            handle.write(chunk)
    return digest.hexdigest()


def safe_extract(archive: Path, root: Path) -> None:
    with zipfile.ZipFile(archive) as zipped:
        for info in zipped.infolist():
            path = PurePosixPath(info.filename)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "embedded_catalog":
                raise SystemExit(f"unexpected entry in the catalog archive: {info.filename}")
        zipped.extractall(root)


def matches_archive(target: Path, archive: Path) -> bool:
    """Compare every extracted file with the already hash-verified archive."""
    expected = {}
    with zipfile.ZipFile(archive) as zipped:
        for info in zipped.infolist():
            path = PurePosixPath(info.filename)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "embedded_catalog":
                raise ValueError("invalid catalog archive path")
            if info.is_dir():
                continue
            relative = PurePosixPath(*path.parts[1:])
            if not relative.parts or relative in expected or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("invalid catalog archive entry")
            expected[relative] = info
        if PurePosixPath("catalog.json") not in expected:
            raise ValueError("catalog archive has no catalog.json")
        actual = set()
        for path in target.rglob("*"):
            if path.is_symlink():
                return False
            if path.is_file():
                actual.add(PurePosixPath(path.relative_to(target).as_posix()))
            elif not path.is_dir():
                return False
        if actual != set(expected):
            return False
        for relative, info in expected.items():
            digest = hashlib.sha256()
            expected_digest = hashlib.sha256()
            with (target / Path(*relative.parts)).open("rb") as local, zipped.open(info) as source:
                while chunk := local.read(1 << 20):
                    digest.update(chunk)
                while chunk := source.read(1 << 20):
                    expected_digest.update(chunk)
            if digest.digest() != expected_digest.digest():
                return False
    return True


def recover_catalog(backup: Path, archive: Path) -> None:
    """Resolve a two-directory interrupted replacement without discarding data."""
    if matches_archive(TARGET, archive):
        shutil.rmtree(backup)
        return
    quarantine = TARGET.with_name(TARGET.name + ".incomplete-" + uuid.uuid4().hex)
    os.replace(TARGET, quarantine)
    try:
        os.replace(backup, TARGET)
    except BaseException:
        try:
            os.replace(quarantine, TARGET)
        except OSError:
            pass  # Both copies remain at the backup and quarantine paths.
        raise
    print(f"Незавершённый каталог сохранён: {quarantine}")


def main(argv: list[str]) -> int:
    force = "--force" in argv
    backup = TARGET.with_name(TARGET.name + ".backup")
    if backup.exists() and not TARGET.exists():
        os.replace(backup, TARGET)
    if not backup.exists() and (TARGET / "catalog.json").is_file() and not force:
        print(f"Каталог уже на месте: {TARGET}")
        return 0
    with tempfile.TemporaryDirectory(dir=TARGET.parent, prefix=".catalog-staging-") as temp:
        archive = Path(temp) / CATALOG_FILE
        print(f"Скачиваю {CATALOG_URL}")
        actual = download(CATALOG_URL, archive)
        if actual != CATALOG_SHA256:
            raise SystemExit(f"SHA-256 не совпадает: {actual}, ожидалось {CATALOG_SHA256}")
        if backup.exists() and TARGET.exists():
            recover_catalog(backup, archive)
            if (TARGET / "catalog.json").is_file() and not force:
                print(f"Каталог уже на месте: {TARGET}")
                return 0
        staging = Path(temp) / "extract"
        safe_extract(archive, staging)
        prepared = staging / "embedded_catalog"
        if not (prepared / "catalog.json").is_file():
            raise SystemExit("В загруженном каталоге отсутствует catalog.json")
        had_target = TARGET.exists()
        if had_target:
            os.replace(TARGET, backup)
        try:
            os.replace(prepared, TARGET)
        except BaseException:
            if had_target:
                os.replace(backup, TARGET)
            raise
        if had_target:
            shutil.rmtree(backup)
    print(f"Каталог распакован: {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
