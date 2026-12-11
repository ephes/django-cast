"""Read a local sync source relative to its configured (possibly linked) root."""

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import PurePosixPath

from django.core.files import File
from django.core.files.storage import FileSystemStorage, Storage

from ...utils import StorageInventoryError, is_directory_link, validate_storage_component


class LocalMediaSource(Storage):
    def __init__(self, storage: FileSystemStorage, report_link: Callable[[str], None]) -> None:
        self.storage = storage
        self.report_link = report_link

    def _linked_component(self, name: str) -> str | None:
        parts = PurePosixPath(name).parts
        for n in range(1, len(parts) + 1):
            key = "/".join(parts[:n])
            if is_directory_link(self.storage.path(key)):
                return key
        return None

    def _checked_path(self, name: str) -> None:
        if self._linked_component(name) is not None:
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

    def _stock(self, *names: str) -> bool:
        # Check what is bound to the instance, so per-instance overrides keep their behaviour.
        bound = [getattr(self.storage, name, None) for name in names]
        return all(
            getattr(method, "__func__", None) is getattr(FileSystemStorage, name)
            and getattr(method, "__self__", None) is self.storage
            for name, method in zip(names, bound)
        )

    def _standard_paths(self) -> bool:
        return os.name == "posix" and self._stock("path")

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        try:
            return self._listdir(path)
        except OSError as exc:
            # A queued directory may have become a link since listing its parent.
            try:
                link = self._linked_component(path)
            except OSError:
                link = None
            if link is not None:
                self.report_link(link)
                return [], []
            raise StorageInventoryError(f"could not list local media directory {path!r}: {exc}") from exc

    def _listdir(self, path: str) -> tuple[list[str], list[str]]:
        if self._standard_paths() and self._stock("listdir"):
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
            try:
                linked = is_directory_link(self.storage.path(key))
            except FileNotFoundError:
                return True  # Vanished after listing: its own copy step reports it.
            if linked:
                self.report_link(key)
                return False
            return True

        return [name for name in dirs if keep(name)], [name for name in files if keep(name)]

    def size(self, name: str) -> int:
        if self._standard_paths() and self._stock("size"):
            *parents, leaf = PurePosixPath(name).parts
            with self._directory(tuple(parents)) as directory:
                info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise OSError(f"refused linked media source {name}")
                return info.st_size
        self._checked_path(name)
        return self.storage.size(name)

    def _open(self, name: str, mode: str = "rb") -> File:
        if self._standard_paths() and self._stock("open", "_open"):
            *parents, leaf = PurePosixPath(name).parts
            with self._directory(tuple(parents)) as directory:

                def opener(filename: str, flags: int) -> int:
                    # Non-blocking, so a FIFO swapped in after listing cannot hang the open.
                    fd = os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise OSError(f"refused non-regular media source {name}")
                        os.set_blocking(fd, True)
                    except BaseException:
                        os.close(fd)
                        raise
                    return fd

                return File(open(leaf, "rb", opener=opener), name=name)
        self._checked_path(name)
        if not stat.S_ISREG(os.stat(self.storage.path(name)).st_mode):
            raise OSError(f"refused non-regular media source {name}")
        return self.storage.open(name, mode)
