"""Tests for cast.checks — asset freshness system check."""

import os
from pathlib import Path

import pytest
from django.core.checks import Warning
from django.core.checks.registry import registry

from cast import checks
from cast.apps import CAST_MIDDLEWARE
from cast.appsettings import CAST_SETTING_REGISTRY
from cast.checks import (
    CAST_SETTING_TYPES,
    _find_stale_assets,
    _newest_source_mtime,
    check_asset_freshness,
    check_cast_comments_ordering,
    check_cast_required_middleware,
    check_cast_setting_types,
    check_post_body_block_setting,
    check_publication_policy_installed,
    check_removed_settings,
    check_voxhelm_transcripts_task_backend,
)


@pytest.fixture()
def asset_tree(tmp_path):
    """Create a realistic source→built tree for freshness checks."""
    # Source dir with a .ts file
    src_dir = tmp_path / "javascript" / "src"
    src_dir.mkdir(parents=True)
    ts_file = src_dir / "main.ts"
    ts_file.write_text("export const x = 1;")

    # Built manifest
    vite_dir = tmp_path / "src" / "cast" / "static" / "cast" / "vite"
    vite_dir.mkdir(parents=True)
    manifest = vite_dir / "manifest.json"
    manifest.write_text("{}")

    # pyproject.toml so _find_stale_assets recognizes it as a repo
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'test'\n")

    # Ignore creation order and the filesystem clock, even on coarse filesystems.
    os.utime(ts_file, (1, 1))
    os.utime(manifest, (1, 1))
    return tmp_path, ts_file, manifest


class TestNewestSourceMtime:
    def test_returns_none_for_empty_dir(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        assert _newest_source_mtime(empty) is None

    def test_ignores_non_source_files(self, tmp_path):
        (tmp_path / "readme.md").write_text("hello")
        assert _newest_source_mtime(tmp_path) is None

    def test_ignores_directories_with_source_extensions(self, tmp_path):
        (tmp_path / "directory.ts").mkdir()
        assert _newest_source_mtime(tmp_path) is None

    def test_finds_newest_ts_file(self, tmp_path):
        old = tmp_path / "old.ts"
        old.write_text("old")
        new = tmp_path / "new.ts"
        new.write_text("new")
        os.utime(old, (1, 1))
        os.utime(new, (3, 3))
        result = _newest_source_mtime(tmp_path)
        assert result == 3.0

    def test_returns_newest_among_multiple(self, tmp_path):
        """Ensure the newest mtime is returned regardless of iteration order."""
        new = tmp_path / "new.ts"
        new.write_text("new")
        older = tmp_path / "older.tsx"
        older.write_text("older")
        # Set explicit mtimes so the test is fully deterministic
        os.utime(new, (2, 2))
        os.utime(older, (1, 1))
        result = _newest_source_mtime(tmp_path)
        assert result == 2.0


class TestFindStaleAssets:
    def test_fresh_assets(self, asset_tree):
        repo, ts_file, manifest = asset_tree
        # Make manifest newer than source
        os.utime(manifest, (3, 3))
        assert _find_stale_assets(repo) == []

    def test_equal_mtimes_are_fresh(self, asset_tree):
        repo, ts_file, manifest = asset_tree
        assert ts_file.stat().st_mtime == manifest.stat().st_mtime == 1.0
        assert _find_stale_assets(repo) == []

    def test_stale_assets(self, asset_tree):
        repo, ts_file, manifest = asset_tree
        # Make source newer than manifest
        os.utime(ts_file, (2, 2))
        result = _find_stale_assets(repo)
        assert len(result) == 1
        assert "js-build-vite" in result[0]

    def test_missing_source_dir(self, tmp_path):
        """No source dir → no warnings."""
        (tmp_path / "pyproject.toml").write_text("")
        assert _find_stale_assets(tmp_path) == []

    def test_missing_manifest(self, asset_tree):
        """Source exists but no manifest → no warnings (not yet built)."""
        repo, ts_file, manifest = asset_tree
        manifest.unlink()
        assert _find_stale_assets(repo) == []


class TestCheckAssetFreshness:
    def test_skips_when_debug_false(self, settings):
        settings.DEBUG = False
        warnings = check_asset_freshness(None)
        assert warnings == []

    def test_skips_when_not_dev_checkout(self, settings, tmp_path, mocker):
        """No pyproject.toml above src/cast/ → skip (not a dev checkout)."""
        settings.DEBUG = True
        # No pyproject.toml in tmp_path
        mocker.patch("cast.checks.CAST_DIR", tmp_path / "src" / "cast")
        warnings = check_asset_freshness(None)
        assert warnings == []

    def test_returns_warning_when_stale(self, settings, asset_tree, mocker):
        settings.DEBUG = True
        repo, ts_file, manifest = asset_tree
        mocker.patch("cast.checks.CAST_DIR", repo / "src" / "cast")
        # Make source newer
        os.utime(ts_file, (2, 2))
        warnings = check_asset_freshness(None)
        assert len(warnings) == 1
        assert isinstance(warnings[0], Warning)
        assert warnings[0].id == "cast.W001"

    @pytest.mark.parametrize("vanishing", ["source", "manifest"])
    def test_asset_disappearance_does_not_abort_check(self, settings, asset_tree, mocker, vanishing):
        settings.DEBUG = True
        repo, ts_file, manifest = asset_tree
        mocker.patch("cast.checks.CAST_DIR", repo / "src" / "cast")
        os.utime(ts_file, (2, 2))
        extra_source = ts_file.with_name("vanishing.ts")
        extra_source.touch()
        target = extra_source if vanishing == "source" else manifest
        real_stat = Path.stat
        real_is_file = Path.is_file

        def is_file(path, *args, **kwargs):
            # The preliminary probe in the old check still sees the file.
            return path == target or real_is_file(path, *args, **kwargs)

        def stat(path, *args, **kwargs):
            if path == target:
                target.unlink()
            return real_stat(path, *args, **kwargs)

        mocker.patch.object(Path, "is_file", is_file)
        mocker.patch.object(Path, "stat", stat)
        warnings = check_asset_freshness(None)
        assert [warning.id for warning in warnings] == (["cast.W001"] if vanishing == "source" else [])

    @pytest.mark.parametrize("inaccessible", ["source", "manifest"])
    def test_asset_access_errors_are_visible(self, asset_tree, mocker, inaccessible):
        repo, ts_file, manifest = asset_tree
        target = ts_file if inaccessible == "source" else manifest
        real_stat = Path.stat

        def stat(path, *args, **kwargs):
            if path == target:
                raise PermissionError("asset unreadable")
            return real_stat(path, *args, **kwargs)

        mocker.patch.object(Path, "stat", stat)
        with pytest.raises(PermissionError, match="asset unreadable"):
            _find_stale_assets(repo)

    def test_no_warning_when_fresh(self, settings, asset_tree, mocker):
        settings.DEBUG = True
        repo, ts_file, manifest = asset_tree
        mocker.patch("cast.checks.CAST_DIR", repo / "src" / "cast")
        # Make manifest newer
        os.utime(manifest, (3, 3))
        warnings = check_asset_freshness(None)
        assert warnings == []


class TestCheckRemovedSettings:
    def test_silent_without_removed_settings(self):
        assert check_removed_settings(None) == []

    @pytest.mark.parametrize("value", ["default", "django", None])
    def test_cast_repository_is_reported_whatever_its_value(self, settings, value):
        settings.CAST_REPOSITORY = value

        [message] = check_removed_settings(None)

        assert message.id == "cast.W003"
        assert "CAST_REPOSITORY was removed" in message.msg
        assert "Delete it from your settings" in message.hint


class TestCheckCastSettingTypes:
    def test_cast_setting_types_are_derived_from_registry(self):
        expected = (
            ("CAST_COMMENTS_ENABLED", bool),
            ("CAST_COMMENTS_ALLOWED_TARGET_MODELS", list),
            ("CAST_COMMENTS_ALLOW_AUTHOR_EDITS", bool),
            ("CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER", bool),
            ("CAST_CUSTOM_THEMES", list),
            ("CAST_FOLLOW_LINKS", dict),
            ("CAST_FILTERSET_FACETS", list),
            ("CAST_IMAGE_FORMATS", list),
            ("CAST_REGULAR_IMAGE_SLOT_DIMENSIONS", list),
            ("CAST_GALLERY_IMAGE_SLOT_DIMENSIONS", list),
            ("CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB", bool),
            ("CAST_RENDITION_TASK_BACKEND", str),
            ("CAST_MEDIAHELM_API_BASE", str),
            ("CAST_MEDIAHELM_API_KEY", str),
            ("CAST_VIDEO_LONG_EDGE", int),
            ("CAST_VIDEO_MAX_FPS", int),
            ("CAST_VIDEO_ORIGINAL_ACCESS", str),
            ("CAST_FEED_ITUNES_SUMMARY", bool),
            ("CAST_FEED_ALL_EPISODES", bool),
            ("CAST_FEED_BODY_ONLY", bool),
            ("CAST_FEED_EXPLICIT_TRUE_FALSE", bool),
            ("CAST_PODLOVE_PLAYER_THEMES", dict),
            ("CAST_AUDIO_PLAYER", str),
            ("CAST_AUDIO_PLAYER_COMPACT_ON_PHONES", bool),
            ("CAST_AUDIO_UPLOAD_SINGLE_FILE", bool),
            ("CAST_POST_PHOTOS", bool),
            ("CAST_MEDIA_UPLOAD_LOCK_DIR", str),
            ("CAST_VOXHELM_SITE_SETTINGS", bool),
            ("CAST_MEDIA_STALE_MIN_AGE_DAYS", int),
            ("CAST_TRANSCRIPT_UPLOAD_MAX_BYTES", int),
            ("CAST_CODE_BLOCK_MAX_SOURCE_LENGTH", int),
            ("CAST_CODE_BLOCK_LANGUAGES", list),
            ("CAST_GALLERY_TOKEN_MAX_AGE", int),
            ("CAST_PUBLIC_IMAGES_API", bool),
            ("CAST_NEWSLETTER_TASK_BACKEND", str),
            ("CAST_NEWSLETTER_PENDING_DAYS", int),
            ("CAST_NEWSLETTER_SIGNUP_RATE_LIMIT", int),
            ("CAST_NEWSLETTER_SIGNUP_RATE_WINDOW", int),
        )
        derived = tuple(
            (name, setting.check_type)
            for name, setting in CAST_SETTING_REGISTRY.items()
            if setting.check_type is not None
        )

        assert CAST_SETTING_TYPES == expected
        assert derived == expected

    def test_valid_cast_settings(self, settings):
        settings.CAST_COMMENTS_ENABLED = True
        settings.CAST_CUSTOM_THEMES = [("plain", "Plain")]
        settings.CAST_FOLLOW_LINKS = {"apple_podcasts": "https://example.com"}
        settings.CAST_FILTERSET_FACETS = ["search"]
        settings.CAST_IMAGE_FORMATS = ["jpeg", "avif"]
        settings.CAST_REGULAR_IMAGE_SLOT_DIMENSIONS = [(1110, 740)]
        settings.CAST_GALLERY_IMAGE_SLOT_DIMENSIONS = [(1110, 740), (120, 80)]
        settings.CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB = True
        settings.CAST_PODLOVE_PLAYER_THEMES = {"default": {"main": "#333"}}

        assert check_cast_setting_types(None) == []

    def test_invalid_cast_setting_type_returns_error(self, settings):
        settings.CAST_IMAGE_FORMATS = "jpeg"

        errors = check_cast_setting_types(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E001"
        assert "CAST_IMAGE_FORMATS must be of type list." == errors[0].msg


class TestCheckPostBodyBlockSetting:
    def test_missing_or_valid_setting(self, settings):
        settings.CAST_POST_BODY_BLOCKS = None
        assert check_post_body_block_setting(None) == []

        settings.CAST_POST_BODY_BLOCKS = {
            "overview": ("tests.custom_post_body_blocks.overview_callout_block",),
            "detail": ["tests.custom_post_body_blocks.detail_callout_block"],
        }
        assert check_post_body_block_setting(None) == []

    @pytest.mark.parametrize(
        "configured, expected_message",
        [
            ("not-a-dict", "must be a dict"),
            ({"teaser": []}, "unsupported section 'teaser'"),
            ({"detail": "tests.custom_post_body_blocks.detail_callout_block"}, "must be a list or tuple"),
            ({"detail": [None]}, "must be a non-empty dotted factory path string"),
            ({"detail": ["tests.custom_post_body_blocks.missing"]}, "could not import"),
            ({"detail": ["tests.custom_post_body_blocks.not_callable"]}, "must point to a callable factory"),
            ({"detail": ["tests.custom_post_body_blocks.raising_block"]}, "raised RuntimeError"),
            ({"detail": ["tests.custom_post_body_blocks.invalid_shape_block"]}, "must return a two-item tuple"),
            ({"detail": ["tests.custom_post_body_blocks.non_string_name_block"]}, "non-string block name"),
            ({"detail": ["tests.custom_post_body_blocks.empty_name_block"]}, "empty block name"),
            ({"detail": ["tests.custom_post_body_blocks.invalid_block_instance"]}, "expected a wagtail.blocks.Block"),
            ({"detail": ["tests.custom_post_body_blocks.paragraph_collision_block"]}, "collides"),
            (
                {
                    "detail": [
                        "tests.custom_post_body_blocks.detail_callout_block",
                        "tests.custom_post_body_blocks.repeated_detail_callout_block",
                    ]
                },
                "is duplicated",
            ),
        ],
    )
    def test_invalid_setting_returns_actionable_error(self, settings, configured, expected_message):
        settings.CAST_POST_BODY_BLOCKS = configured

        errors = check_post_body_block_setting(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E004"
        assert expected_message in errors[0].msg
        assert "dotted no-argument factories" in errors[0].hint


class TestCheckCastConfiguration:
    def test_cast_comments_must_be_before_django_comments(self, settings, mocker):
        apps = list(settings.INSTALLED_APPS)
        apps.remove("cast.comments.apps.CastCommentsConfig")
        django_comments_index = apps.index("django_comments")
        apps.insert(django_comments_index + 1, "cast.comments.apps.CastCommentsConfig")
        mocker.patch("cast.checks.settings.INSTALLED_APPS", apps)

        errors = check_cast_comments_ordering(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E002"
        assert "before 'django_comments'" in errors[0].msg

    def test_required_cast_middleware_missing(self, settings, mocker):
        middleware = [mw for mw in settings.MIDDLEWARE if mw != "django_htmx.middleware.HtmxMiddleware"]
        mocker.patch("cast.checks.settings.MIDDLEWARE", middleware)

        errors = check_cast_required_middleware(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E003"
        assert "django_htmx.middleware.HtmxMiddleware" in errors[0].msg

    def test_cast_comments_ordering_with_django_comments_config_path(self, settings, mocker):
        apps = list(settings.INSTALLED_APPS)
        django_comments_index = apps.index("django_comments")
        apps[django_comments_index] = "django_comments.apps.CommentsConfig"
        apps.remove("cast.comments.apps.CastCommentsConfig")
        apps.insert(django_comments_index + 1, "cast.comments.apps.CastCommentsConfig")
        mocker.patch("cast.checks.settings.INSTALLED_APPS", apps)

        errors = check_cast_comments_ordering(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E002"
        assert "INSTALLED_APPS" in errors[0].msg

    def test_cast_comments_ordering_skips_when_cast_comments_absent(self, settings, mocker):
        apps = [
            app
            for app in settings.INSTALLED_APPS
            if app not in {"cast.comments", "cast.comments.apps.CastCommentsConfig"}
        ]
        mocker.patch("cast.checks.settings.INSTALLED_APPS", apps)

        assert check_cast_comments_ordering(None) == []

    def test_cast_comments_ordering_skips_when_django_comments_absent(self, settings, mocker):
        apps = [app for app in settings.INSTALLED_APPS if app != "django_comments"]
        mocker.patch("cast.checks.settings.INSTALLED_APPS", apps)

        assert check_cast_comments_ordering(None) == []

    def test_cast_configuration_checks_pass_when_valid(self, settings, mocker):
        middleware = list(CAST_MIDDLEWARE) + [mw for mw in settings.MIDDLEWARE if mw not in CAST_MIDDLEWARE]
        mocker.patch("cast.checks.settings.MIDDLEWARE", middleware)

        assert check_cast_comments_ordering(None) == []
        assert check_cast_required_middleware(None) == []

    def test_required_cast_middleware_all_missing(self, settings, mocker):
        middleware = [mw for mw in settings.MIDDLEWARE if mw not in set(CAST_MIDDLEWARE)]
        mocker.patch("cast.checks.settings.MIDDLEWARE", middleware)

        errors = check_cast_required_middleware(None)

        assert len(errors) == 1
        assert errors[0].id == "cast.E003"
        for middleware_entry in CAST_MIDDLEWARE:
            assert middleware_entry in errors[0].msg


class TestVoxhelmTranscriptsTaskBackendCheck:
    """cast.E009 — a configured Voxhelm needs the ``cast_transcripts`` TASKS backend.

    No ``django_db`` marker on purpose: the check must not touch the database, so
    pytest-django's database block also guards that promise.
    """

    IMMEDIATE = {"default": {"BACKEND": "django_tasks.backends.immediate.ImmediateBackend"}}

    @staticmethod
    def _configure_voxhelm(settings):
        settings.CAST_VOXHELM_API_BASE = "https://voxhelm.example.com"
        settings.CAST_VOXHELM_API_KEY = "token"

    def test_no_error_when_voxhelm_is_not_configured(self, settings, monkeypatch):
        monkeypatch.delenv("CAST_VOXHELM_API_BASE", raising=False)
        monkeypatch.delenv("CAST_VOXHELM_API_KEY", raising=False)
        settings.CAST_VOXHELM_API_BASE = ""
        settings.CAST_VOXHELM_API_KEY = ""
        settings.TASKS = self.IMMEDIATE

        assert check_voxhelm_transcripts_task_backend() == []

    def test_no_error_when_transcripts_backend_is_configured(self, settings):
        self._configure_voxhelm(settings)

        # tests/settings.py already routes a "cast_transcripts" backend.
        assert check_voxhelm_transcripts_task_backend() == []

    def test_error_when_transcripts_backend_is_missing(self, settings):
        self._configure_voxhelm(settings)
        settings.TASKS = self.IMMEDIATE

        errors = check_voxhelm_transcripts_task_backend()

        assert [error.id for error in errors] == ["cast.E009"]
        assert "cast_transcripts" in errors[0].msg
        assert "Transcript Worker" in errors[0].hint


class TestPublicationPolicyCheck:
    def test_check_is_registered(self):
        assert check_publication_policy_installed in registry.get_checks(include_deployment_checks=False)

    def test_no_error_when_publication_policy_is_installed(self):
        assert check_publication_policy_installed() == []

    def test_error_when_publication_policy_is_not_installed(self, mocker):
        from wagtail.actions.publish_revision import PublishRevisionAction

        mocker.patch.object(PublishRevisionAction, "_publish_revision", None)

        errors = check_publication_policy_installed()

        assert [error.id for error in errors] == ["cast.E010"]
        assert "publication policy hook is not installed" in errors[0].msg
        assert "startup logs" in errors[0].hint

    def test_error_when_wagtail_publish_action_is_unavailable(self, monkeypatch):
        from wagtail.actions import publish_revision

        monkeypatch.delattr(publish_revision, "PublishRevisionAction")

        errors = check_publication_policy_installed()

        assert [error.id for error in errors] == ["cast.E010"]


def test_system_check_is_registered():
    """Verify CastConfig.ready() registers check_asset_freshness.

    Merely importing cast.checks triggers @register, so the naive approach
    (check the registry) would pass even without the apps.py import.  This
    test unregisters the check, evicts the module from both sys.modules and
    the parent package attribute, calls ready(), and then verifies
    re-registration — proving the ready() → import chain works.
    """
    import sys

    import cast as cast_pkg

    # Save all originally registered cast.checks functions
    original_cast_checks = {c for c in registry.registered_checks if getattr(c, "__module__", "") == "cast.checks"}

    # Remove all cast.checks registrations and force module re-execution on next import
    registry.registered_checks -= original_cast_checks
    saved_module = sys.modules.pop("cast.checks")
    saved_attr = getattr(cast_pkg, "checks", None)
    if hasattr(cast_pkg, "checks"):
        delattr(cast_pkg, "checks")
    try:
        assert check_asset_freshness not in registry.get_checks(include_deployment_checks=False)

        from cast.apps import CastConfig

        CastConfig("cast", cast_pkg).ready()

        # Re-import creates a new function object, so match by qualified name
        check_names = {
            f"{c.__module__}.{c.__qualname__}" for c in registry.get_checks(include_deployment_checks=False)
        }
        assert "cast.checks.check_asset_freshness" in check_names
    finally:
        # Remove the newly registered functions before restoring originals
        new_checks = {c for c in registry.registered_checks if getattr(c, "__module__", "") == "cast.checks"}
        registry.registered_checks -= new_checks
        # Restore original state so other tests are unaffected
        sys.modules["cast.checks"] = saved_module
        if saved_attr is not None:
            cast_pkg.checks = saved_attr
        registry.registered_checks |= original_cast_checks


class TestCheckBlogFeedItemLimit:
    @pytest.mark.parametrize("value", [None, 1, 50])
    def test_valid_limits_pass(self, settings, value):
        from cast.checks import check_blog_feed_item_limit

        settings.CAST_BLOG_FEED_ITEM_LIMIT = value
        assert check_blog_feed_item_limit(None) == []

    @pytest.mark.parametrize("value", [0, -1, True, "10", 1.5])
    def test_invalid_limits_fail(self, settings, value):
        from cast.checks import check_blog_feed_item_limit

        settings.CAST_BLOG_FEED_ITEM_LIMIT = value
        errors = check_blog_feed_item_limit(None)
        assert [error.id for error in errors] == ["cast.E011"]


class TestCheckConversion:
    @pytest.fixture
    def turned_on(self, settings):
        settings.TASKS = {**settings.TASKS, "worker": {"BACKEND": "django_tasks.backends.dummy.DummyBackend"}}
        settings.CAST_RENDITION_TASK_BACKEND = "worker"
        settings.CAST_MEDIAHELM_API_BASE = "https://convert.example.com/service"
        settings.CAST_MEDIAHELM_API_KEY = "a-key"

    def ids(self):
        return [message.id for message in checks.check_conversion()]

    def test_is_silent_by_default(self):
        assert self.ids() == []

    def test_is_silent_with_the_service(self, turned_on):
        assert self.ids() == []

    def test_warns_if_visitors_cannot_play_any_video(self, settings):
        settings.CAST_VIDEO_ORIGINAL_ACCESS = "editors"
        assert self.ids() == ["cast.W004"]

    def test_needs_a_backend_that_can_wait(self, turned_on, settings):
        settings.CAST_RENDITION_TASK_BACKEND = "default"
        [error] = checks.check_conversion()
        assert error.id == "cast.E017" and "database backend" in error.hint
        settings.CAST_RENDITION_TASK_BACKEND = "missing"
        assert self.ids() == [], "cast.E015 reports that"

    @pytest.mark.parametrize(
        "name, value",
        [
            ("CAST_MEDIAHELM_API_BASE", ""),
            ("CAST_MEDIAHELM_API_BASE", "convert.example.com"),
            ("CAST_MEDIAHELM_API_BASE", "https://user@convert.example.com"),
            ("CAST_MEDIAHELM_API_BASE", "https://convert.example.com:port"),
            ("CAST_MEDIAHELM_API_KEY", ""),
            ("CAST_MEDIAHELM_API_KEY", "a-key\n"),
            ("CAST_VIDEO_ORIGINAL_ACCESS", "nobody"),
            ("CAST_VIDEO_LONG_EDGE", 100),
            ("CAST_VIDEO_LONG_EDGE", 1281),
            ("CAST_VIDEO_MAX_FPS", 29.97),
        ],
    )
    def test_names_wrong_settings(self, turned_on, settings, name, value):
        setattr(settings, name, value)
        [error] = checks.check_conversion()
        assert error.id == "cast.E016" and name in error.msg and "a-key" not in error.msg
