import os
import posixpath
import stat
from collections.abc import Iterable

from django.core.files.storage import FileSystemStorage, Storage

MAX_STORAGE_DEPTH = 64
MAX_STORAGE_DIRECTORIES = 10_000
MAX_STORAGE_FILES = 1_000_000


class StorageInventoryError(ValueError):
    """The backend cannot supply a safe, complete, bounded inventory."""


# Colons are ordinary in POSIX names and S3 keys ("Episode 1: Intro.mp3"); only
# Windows gives them drive/stream meaning.
UNSAFE_COMPONENT_CHARACTERS = ("/", "\\", "\x00", ":") if os.name == "nt" else ("/", "\\", "\x00")


def validate_storage_component(name: str) -> None:
    if not isinstance(name, str) or name in {"", ".", ".."} or any(c in name for c in UNSAFE_COMPONENT_CHARACTERS):
        raise StorageInventoryError(f"storage inventory refused unsafe listing component {name!r}")


def is_directory_link(path: str) -> bool:
    info = os.lstat(path)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def storage_walk_paths(
    storage: Storage, cur_dir: str = "", *, unique_files: bool = False, skip_directory_symlinks: bool = False
) -> Iterable[str]:
    """Walk portable keys iteratively; refuse unsafe or incomplete inventories."""
    if cur_dir:
        for component in cur_dir.split("/"):
            validate_storage_component(component)
    local = storage if skip_directory_symlinks and isinstance(storage, FileSystemStorage) else None
    pending = [(cur_dir, 0)]
    seen_directories = {cur_dir}
    file_count = 0
    while pending:
        directory, depth = pending.pop()
        if local and directory:
            components = directory.split("/")
            if any(is_directory_link(local.path("/".join(components[:n]))) for n in range(1, len(components) + 1)):
                continue
        dirs, files = storage.listdir(directory)
        children = []
        for name in dirs:
            validate_storage_component(name)
            child = posixpath.join(directory, name)
            if local and is_directory_link(local.path(child)):
                continue
            if child in seen_directories:
                raise StorageInventoryError(f"storage inventory repeated directory {child!r}")
            if depth >= MAX_STORAGE_DEPTH or len(seen_directories) >= MAX_STORAGE_DIRECTORIES:
                raise StorageInventoryError("storage inventory exceeded directory/depth limit")
            seen_directories.add(child)
            children.append((child, depth + 1))
        paths = []
        for name in files:
            validate_storage_component(name)
            file_count += 1
            if file_count > MAX_STORAGE_FILES:
                raise StorageInventoryError("storage inventory exceeded file limit")
            paths.append(posixpath.join(directory, name))
        # Validate the entire listing before exposing any of its paths to a writer.
        yield from dict.fromkeys(paths) if unique_files else paths
        pending.extend(reversed(children))
