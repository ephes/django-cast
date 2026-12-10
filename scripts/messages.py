"""Regenerate the German catalog of the cast package; --check only compares.

Usage (from the repository root):
    uv run python scripts/messages.py          # update django.po and compile django.mo
    uv run python scripts/messages.py --check  # exit 1 if the committed pair is stale

Extraction runs on a copy of ``src/cast`` so a check never touches the tree and
only the package's own sources are scanned (never ``build/``, ``example/`` or
``tests/``). The volatile ``POT-Creation-Date`` header is kept from the
committed catalog, so an unchanged source tree yields an identical ``.po``.

The check compares what the catalogs say, not their bytes: ``.po`` files after
``msgcat --no-location --no-wrap --sort-output`` and ``.mo`` files as parsed
message tables. Line wrapping, reference comments and ``msgfmt``'s layout differ
between gettext versions without changing a translation.
"""

import gettext
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import django
from django.conf import settings
from django.core.management import call_command
from django.core.management.commands.makemessages import Command as MakeMessagesCommand

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "cast"
LOCALES = ["de"]
# Static assets are built bundles; quickstart templates belong to generated projects.
IGNORED = ["static", "quickstart_templates", "__pycache__"]
CREATION_DATE = re.compile(rb'^"POT-Creation-Date: .*"$', re.MULTILINE)


class MakeMessages(MakeMessagesCommand):
    # Leave new msgids untranslated instead of guessing fuzzy matches.
    msgmerge_options = [*MakeMessagesCommand.msgmerge_options, "--no-fuzzy-matching"]


def catalog_paths(package: Path, locale: str) -> tuple[Path, Path]:
    directory = package / "locale" / locale / "LC_MESSAGES"
    return directory / "django.po", directory / "django.mo"


def compiled_catalog(path: Path) -> dict | None:
    """Return the messages of a compiled catalog, or None if it is missing or unreadable."""
    try:
        with path.open("rb") as handle:
            return dict(gettext.GNUTranslations(handle)._catalog)  # type: ignore[attr-defined]
    except Exception:  # OSError, struct.error, UnicodeDecodeError, ...: unreadable counts as stale
        return None


def normalized_po(path: Path) -> bytes | None:
    """Return the entries of a .po file without wrapping and locations, or None if unreadable."""
    command = ["msgcat", "--no-location", "--no-wrap", "--sort-output", str(path)]
    result = subprocess.run(command, capture_output=True, check=False)
    return result.stdout if path.exists() and result.returncode == 0 else None


def generate(staged: Path) -> None:
    previous = {}
    for locale in LOCALES:
        po, mo = catalog_paths(staged, locale)
        if po.exists():
            # Unwrap first, so a header field split over several lines is read whole.
            subprocess.run(["msgcat", "--no-wrap", "-o", str(po), str(po)], check=False)
        match = CREATION_DATE.search(po.read_bytes()) if po.exists() else None
        previous[locale] = match.group() if match else None
        mo.unlink(missing_ok=True)
    cwd = Path.cwd()
    try:
        os.chdir(staged)
        call_command(
            MakeMessages(),
            locale=LOCALES,
            domain="django",
            ignore_patterns=[f"{name}/*" for name in IGNORED],
            add_location="file",
            no_obsolete=True,
            verbosity=0,
        )
        for locale in LOCALES:
            po, _ = catalog_paths(staged, locale)
            if previous[locale] is not None:
                date = previous[locale]
                po.write_bytes(CREATION_DATE.sub(lambda _match: date, po.read_bytes(), count=1))
        call_command("compilemessages", locale=LOCALES, verbosity=0)
    finally:
        os.chdir(cwd)


def main(check: bool) -> int:
    if not settings.configured:
        settings.configure(USE_I18N=True)
    django.setup()
    stale = []
    with TemporaryDirectory(prefix="cast-messages-") as temporary:
        staged = Path(temporary) / "cast"
        shutil.copytree(PACKAGE, staged, ignore=shutil.ignore_patterns(*IGNORED, "*.pyc"))
        generate(staged)
        for locale in LOCALES:
            (new_po, new_mo), (po, mo) = catalog_paths(staged, locale), catalog_paths(PACKAGE, locale)
            if check:
                current_po = normalized_po(po)
                if current_po is None or current_po != normalized_po(new_po):
                    stale.append(po)
                current_mo = compiled_catalog(mo)
                if current_mo is None or current_mo != compiled_catalog(new_mo):
                    stale.append(mo)
            else:
                po.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(new_po, po)
                shutil.copyfile(new_mo, mo)
    if check and stale:
        for path in stale:
            print(f"Stale translation catalog: {path.relative_to(ROOT)}", file=sys.stderr)
        print("Run `just messages` and commit the result.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(check="--check" in sys.argv[1:]))
