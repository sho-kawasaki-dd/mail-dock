"""Concrete archive importer for the bundled readpst/lspst tools."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Thread
from time import sleep

from mail_dock.domain.errors import ConverterNotFound, OperationCancelledError
from mail_dock.domain.fetcher import CancelToken
from mail_dock.domain.importer import (
    ArchiveFolder,
    ArchiveInfo,
    BaseArchiveImporter,
    ExtractResult,
    ImportOptions,
)
from mail_dock.infrastructure.importers.lspst_parser import (
    detect_pst_format,
    parse_lspst_output,
)
from mail_dock.infrastructure.importers.readpst_locator import ReadPstLocator
from mail_dock.infrastructure.importers.readpst_runner import ReadPstRunner
from mail_dock.infrastructure.storage.pst_import_storage import PstImportStorage

_PROBE_POLL_INTERVAL_SECONDS = 0.1


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait()
        except OSError:
            pass


def _drain_probe_output(stream: object, folders: list[ArchiveFolder]) -> None:
    read_line = getattr(stream, "readline", None)
    if not callable(read_line):
        return
    while True:
        line = read_line()
        if not line:
            return
        if isinstance(line, str):
            encoded = line.encode("utf-8", errors="replace")
        elif isinstance(line, bytes):
            encoded = line
        else:
            continue
        folders.extend(parse_lspst_output(encoded))


class ReadPstImporter(BaseArchiveImporter):
    """Use readpst for extraction and lspst only for advisory probe data."""

    def __init__(self, locator: ReadPstLocator | None = None) -> None:
        self._locator = locator or ReadPstLocator()
        self._storage = PstImportStorage()

    def get_version(self) -> str:
        """Return the validated bundled converter version."""

        return self._locator.get_version()

    def probe(
        self,
        source: Path,
        *,
        cancel: CancelToken,
        on_progress: Callable[[int], None],
    ) -> ArchiveInfo:
        source = source.expanduser().resolve()
        cancel.raise_if_cancelled()
        snapshot = self._storage.snapshot_source_file(source, cancel=cancel)
        folders: list[ArchiveFolder] = []
        try:
            lspst = self._locator.resolve_lspst()
            process = subprocess.Popen(
                [str(lspst), str(source)],
                cwd=lspst.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            readers: list[Thread] = []
            if process.stdout is not None:
                reader = Thread(
                    target=_drain_probe_output,
                    args=(process.stdout, folders),
                    daemon=True,
                )
                reader.start()
                readers.append(reader)
            try:
                while process.poll() is None:
                    cancel.raise_if_cancelled()
                    sleep(_PROBE_POLL_INTERVAL_SECONDS)
            except OperationCancelledError:
                _stop_process(process)
                for reader in readers:
                    reader.join()
                raise
            for reader in readers:
                reader.join()
        except (ConverterNotFound, OSError, subprocess.SubprocessError):
            folders = []
        on_progress(len(folders))
        return ArchiveInfo(
            format=detect_pst_format(source),
            folders=folders,
            estimated_total=None,
            source_sha256=snapshot.source_sha256,
            source_size_bytes=snapshot.size_bytes,
        )

    def extract(
        self,
        source: Path,
        staging: Path,
        options: ImportOptions,
        *,
        cancel: CancelToken,
        on_progress: Callable[[int], None],
    ) -> ExtractResult:
        runner = ReadPstRunner(self._locator.resolve_readpst())
        return runner.extract(
            source,
            staging,
            options,
            cancel=cancel,
            on_progress=on_progress,
        )


__all__ = ["ReadPstImporter"]
