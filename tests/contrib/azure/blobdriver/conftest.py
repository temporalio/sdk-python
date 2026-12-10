"""Fixtures for Azure Blob Storage tests against a pytest-managed local Azurite."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from azure.storage.blob.aio import BlobServiceClient

_AZURITE_VERSION = "3.38.0"

# Azurite's well-known development account. These are public, emulator-only
# credentials documented by Microsoft, not secrets.
_ACCOUNT_NAME = "devstoreaccount1"
_ACCOUNT_KEY = (
    "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/"
    "K1SZFPTOtr/KBHBeksoGMGw=="
)


def _azurite_command(config: pytest.Config) -> list[str]:
    installed = shutil.which("azurite-blob")
    if installed:
        return [installed]
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        pytest.fail(
            "Azure Blob Storage tests need Azurite: install Node.js 22+ so pytest "
            "can install it, or put azurite-blob on PATH"
        )
    assert config.cache is not None
    cache = config.cache.mkdir("azurite") / _AZURITE_VERSION
    entrypoint = (
        cache / "node_modules" / "azurite" / "dist" / "src" / "blob" / "main.js"
    )
    cache.mkdir(parents=True, exist_ok=True)
    # Parallel workers share one install; the others wait for it.
    lock = cache / "install.lock"
    deadline = time.monotonic() + 600
    while not entrypoint.is_file():
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if time.monotonic() > deadline:
                pytest.fail(f"Timed out waiting for Azurite install; remove {lock}")
            time.sleep(0.5)
            continue
        try:
            if not entrypoint.is_file():
                _install_azurite(npm, cache)
        finally:
            os.close(fd)
            lock.unlink()
    return [node, str(entrypoint)]


def _install_azurite(npm: str, cache: Path) -> None:
    # Install into a staging directory so an interrupted install is never used.
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        subprocess.run(
            [
                npm,
                "install",
                "--prefix",
                staging,
                "--no-save",
                "--no-audit",
                "--no-fund",
                "--ignore-scripts",
                f"azurite@{_AZURITE_VERSION}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        (Path(staging) / "node_modules").rename(cache / "node_modules")


def _connection_string(endpoint: str) -> str:
    return (
        f"DefaultEndpointsProtocol=http;AccountName={_ACCOUNT_NAME};"
        f"AccountKey={_ACCOUNT_KEY};BlobEndpoint={endpoint};"
    )


@pytest.fixture(scope="session")
def azurite_blob_endpoint(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    command = _azurite_command(pytestconfig)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/{_ACCOUNT_NAME}"
    workdir = tmp_path_factory.mktemp("azurite")
    log_path = workdir / "server.log"
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [
                *command,
                "--blobHost",
                "127.0.0.1",
                "--blobPort",
                str(port),
                "--inMemoryPersistence",
                # Newer clients may send service versions Azurite does not list yet.
                "--skipApiVersionCheck",
                "--disableTelemetry",
            ],
            cwd=workdir,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            started = time.monotonic()
            deadline = started + 60
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1):
                        pass
                except urllib.error.HTTPError:
                    # Any HTTP response means the server is accepting requests.
                    break
                except OSError:
                    time.sleep(0.1)
                else:
                    break
            else:
                pytest.fail(
                    f"Azurite failed to start (exit code {process.poll()}, "
                    f"{time.monotonic() - started:.1f}s):\n{log_path.read_text()}"
                )
            if process.poll() is not None:
                pytest.fail(f"Azurite exited early:\n{log_path.read_text()}")
            yield endpoint
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.fixture
def azure_container() -> str:
    return f"temporal-test-{uuid.uuid4().hex[:20]}"


@pytest.fixture
async def azure_blob_service(
    azurite_blob_endpoint: str, azure_container: str
) -> AsyncIterator[BlobServiceClient]:
    async with BlobServiceClient.from_connection_string(
        _connection_string(azurite_blob_endpoint)
    ) as service:
        await service.create_container(azure_container)
        try:
            yield service
        finally:
            await service.delete_container(azure_container)
