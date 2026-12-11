"""Read a local sync source relative to its configured (possibly linked) root."""

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import PurePosixPath

from django.core.files import File
from django.core.files.storage import FileSystemStorage, Storage

from ...utils import is_directory_link, validate_storage_component


class LocalMediaSource(Storage):
    def __init__(self, storage: FileSystemStorage, report_link: Callable[[str], None]) -> None:
        self.storage = storage
        self.report_link = report_link

    def _checked_path(self, name: str) -> None:
        parts = PurePosixPath(name).parts
        for n in range(1, len(parts) + 1):
            if is_directory_link(self.storage.path("/".join(parts[:n]))):
                raise OSError(f"refused linked media source {name}")

    @contextmanager
    def _directory(self, parts: tuple[str, ...]) -> Iterator[int]:
        flags = os.O_RDONLY | os.O_DIRECTORY
        with ExitStack() as stack:
            directory = os.open(self.storage.path(""), flags)
            stack.callback(os.close, directory)
            for part in parts:
                directory = os.open(part, flags | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            yield directory

    def _standard_paths(self) -> bool:
        return os.name == "posix" and type(self.storage).path is FileSystemStorage.path

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        if self._standard_paths() and type(self.storage).listdir is FileSystemStorage.listdir:
            with self._directory(PurePosixPath(path).parts) as directory, os.scandir(directory) as entries:
                dirs, files = [], []
                for entry in entries:
                    if entry.is_symlink():
                        self.report_link(str(PurePosixPath(path, entry.name)))
                    elif entry.is_dir(follow_symlinks=False):
                        dirs.append(entry.name)
                    else:
                        files.append(entry.name)
                return dirs, files

        # Preserve custom storage implementations and Windows reparse-point handling.
        self._checked_path(path)
        dirs, files = self.storage.listdir(path)

        def keep(name: str) -> bool:
            validate_storage_component(name)
            key = str(PurePosixPath(path, name))
            if is_directory_link(self.storage.path(key)):
                self.report_link(key)
                return False
            return True

        return [name for name in dirs if keep(name)], [name for name in files if keep(name)]

    def size(self, name: str) -> int:
        if self._standard_paths() and type(self.storage).size is FileSystemStorage.size:
            *parents, leaf = PurePosixPath(name).parts
            with self._directory(tuple(parents)) as directory:
                info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise OSError(f"refused linked media source {name}")
                return info.st_size
        self._checked_path(name)
        return self.storage.size(name)

    def _open(self, name: str, mode: str = "rb") -> File:
        if (
            self._standard_paths()
            and type(self.storage).open is FileSystemStorage.open
            and getattr(type(self.storage), "_open") is getattr(FileSystemStorage, "_open")
        ):
            *parents, leaf = PurePosixPath(name).parts
            with self._directory(tuple(parents)) as directory:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            return File(os.fdopen(fd, "rb"), name=name)
        self._checked_path(name)
        return self.storage.open(name, mode)
