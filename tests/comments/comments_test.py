import re
from unittest.mock import Mock, patch

import pytest
from django.test import Client
from django.urls import reverse
from django_comments import get_form, get_model as get_comments_model, signals
from django_comments.forms import CommentForm

from cast.comments.receivers import NullModerator
from cast.models.moderation import NaiveBayes, SpamFilter
from cast.moderation import Moderator
from tests.factories import UserFactory


def assert_awaiting_approval(response, expected: bool) -> None:
    """The held flag of an ajax answer, or of the stock post view's redirect."""
    if response.status_code == 302:
        assert ("awaiting_approval=1" in response["Location"]) is expected
        return
    rdata = response.json()
    assert rdata["awaiting_approval"] is expected
    assert "is_moderated" not in rdata  # still staff-only


class TestPostComments:
    pytestmark = pytest.mark.django_db

    def test_comment_form_not_included(self, client, post, comments_not_enabled):
        detail_url = post.get_url()
        r = client.get(detail_url)
        assert r.status_code == 200

        content = r.content.decode("utf-8")
        assert post.title in content
        assert "form" not in r.context

    def test_comment_form_included(self, client, post, comments_enabled):
        detail_url = post.get_url()
        r = client.get(detail_url)
        assert r.status_code == 200

        content = r.content.decode("utf-8")
        assert post.title in content
        assert isinstance(r.context["form"], CommentForm)

    def test_comment_in_comment_list(self, client, post, comment, comments_enabled):
        detail_url = post.get_url()
        r = client.get(detail_url)
        assert r.status_code == 200

        assert comment in r.context["comment_list"]

    def test_add_new_comment(self, client, post, comments_enabled):
        ajax_url = reverse("comments-post-comment-ajax")
        detail_url = post.get_url()

        r = client.get(detail_url)
        content = r.content.decode("utf-8")
        security_hash_match = re.search(r'name="security_hash"[^>]*value="([^"]+)"', content)
        timestamp_match = re.search(r'name="timestamp"[^>]*value="([^"]+)"', content)
        assert security_hash_match, "security_hash not found in rendered comment form"
        assert timestamp_match, "timestamp not found in rendered comment form"
        security_hash = security_hash_match.group(1)
        timestamp = timestamp_match.group(1)

        data = {
            "content_type": "cast.post",
            "object_pk": str(post.pk),
            "comment": "new content",
            "name": "Name",
            "email": "fuz@baz.com",
            "title": "buzz",
            "security_hash": security_hash,
            "timestamp": timestamp,
        }

        r = client.post(ajax_url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        assert r.status_code == 200

        rdata = r.json()
        assert rdata["success"]
        assert "is_moderated" not in rdata
        assert rdata["awaiting_approval"] is False

        comment = get_comments_model().objects.get(pk=rdata["comment_id"])
        assert comment.comment == data["comment"]

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_custom_moderator_can_return_pending(self, client, post, comments_enabled, route, headers, status):
        class PendingModerator(NullModerator):
            def moderate(self, comment, content_object, request):
                return True

        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment awaiting moderation",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "title": "Pending",
        }
        with patch("cast.comments.receivers.default_moderator", new=PendingModerator(None)):
            response = client.post(reverse(route), data, **headers)
        assert response.status_code == status

        comment = get_comments_model().objects.get(comment=data["comment"])
        assert comment.is_public is False
        assert comment.is_removed is False
        assert_awaiting_approval(response, True)
        listing = Client().get(post.get_url())
        assert listing.status_code == 200
        assert comment not in listing.context["comment_list"]

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_new_comment_stores_no_ip_address(self, client, post, comments_enabled, route, headers, status):
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment without address",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "title": "No IP",
        }
        response = client.post(reverse(route), data, REMOTE_ADDR="203.0.113.7", **headers)
        assert response.status_code == status
        assert get_comments_model().objects.get(comment=data["comment"]).ip_address is None

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    @pytest.mark.parametrize(("hold", "expected_public"), [(True, False), ("True", True), (False, True), (None, True)])
    def test_hold_without_spamfilter_setting(
        self, client, post, comments_enabled, settings, route, headers, status, hold, expected_public
    ):
        if hold is None:
            del settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER
        else:
            settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = hold
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment without a spam filter",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "title": "Held",
        }
        assert SpamFilter.get_default() is None
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = client.post(reverse(route), data, **headers)
        assert response.status_code == status

        comment = get_comments_model().objects.get(comment=data["comment"])
        assert comment.is_public is expected_public
        assert comment.is_removed is False
        assert_awaiting_approval(response, not expected_public)
        listing = Client().get(post.get_url())
        assert (comment in listing.context["comment_list"]) is expected_public

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    @pytest.mark.parametrize("stored_state", [(True, False), (False, False), (False, True), (True, True)])
    def test_resubmission_is_a_new_comment(
        self, client, post, comments_enabled, settings, route, headers, status, stored_state
    ):
        settings.CAST_COMMENTS_ALLOW_AUTHOR_EDITS = True
        model = get_comments_model()
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment posted twice",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "title": "Twice",
        }
        assert client.post(reverse(route), data, **headers).status_code == status
        stored = model.objects.get(comment=data["comment"])
        # Moderated since; saved by an earlier version with an address.
        model.objects.filter(pk=stored.pk).update(
            ip_address="198.51.100.1", is_public=stored_state[0], is_removed=stored_state[1]
        )

        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        other = Client()
        other.force_login(UserFactory())
        preview = other.post(
            reverse("comments-post-comment-ajax"), {**data, "preview": "1"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        assert preview.json()["comment_id"] != str(stored.pk)
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = other.post(reverse(route), data, REMOTE_ADDR="203.0.113.7", **headers)

        assert response.status_code == status
        new = model.objects.exclude(pk=stored.pk).get(comment=data["comment"])
        assert new.ip_address is None
        assert (new.is_public, new.is_removed) == (False, False)  # held: no trained filter
        if status == 200:
            assert response.json()["comment_id"] == str(new.pk)
        else:
            assert f"c={new.pk}" in response["Location"]
        stored.refresh_from_db()
        assert (stored.is_public, stored.is_removed) == stored_state
        assert stored.ip_address == "198.51.100.1"
        assert stored.user_id is None
        assert str(stored.pk) not in other.session.get("cast_owned_comments", [])

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_views_refuse_a_stored_comment_from_the_form(
        self, client, post, comment, comments_enabled, settings, route, headers, status
    ):
        """A configured form whose duplicate check returns a stored row is refused before any side effect."""
        settings.CAST_COMMENTS_ALLOW_AUTHOR_EDITS = True
        stored = comment
        before = (stored.user_id, stored.is_public, stored.is_removed, stored.comment)
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment",
            "name": "Synthetic",
            "email": "synthetic@example.com",
        }
        moderator = Mock(spec=["allow", "moderate"])
        with (
            patch.object(get_form(), "check_for_duplicate_comment", side_effect=lambda new: stored),
            patch("cast.comments.receivers.default_moderator", new=moderator),
        ):
            preview = client.post(
                reverse("comments-post-comment-ajax"), {**data, "preview": "1"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
            response = client.post(reverse(route), data, **headers)

        assert preview.status_code == 400
        assert response.status_code == 400
        moderator.allow.assert_not_called()
        assert not get_comments_model().objects.filter(comment=data["comment"]).exists()
        stored.refresh_from_db()
        assert (stored.user_id, stored.is_public, stored.is_removed, stored.comment) == before
        assert str(stored.pk) not in client.session.get("cast_owned_comments", [])

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_views_keep_a_forms_get_comment_object_hook(self, client, post, comments_enabled, route, headers, status):
        form_class = get_form()
        original = form_class.get_comment_object

        def with_title(self, *args, **kwargs):
            comment = original(self, *args, **kwargs)
            comment.title = "Set by the form"
            return comment

        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment with a hook",
            "name": "Synthetic",
            "email": "synthetic@example.com",
        }
        with patch.object(form_class, "get_comment_object", with_title):
            assert client.post(reverse(route), data, **headers).status_code == status
        assert get_comments_model().objects.get(comment=data["comment"]).title == "Set by the form"

    @pytest.mark.parametrize("invalid", ["preview", "errors"])
    def test_non_ajax_preview_and_errors_render_without_saving(self, client, post, comments_enabled, invalid):
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic preview",
            "name": "Synthetic",
            "email": "synthetic@example.com" if invalid == "preview" else "not-an-email",
            "next": "/after/",
        }
        if invalid == "preview":
            data["preview"] = "1"
        before = get_comments_model().objects.count()

        response = client.post(reverse("comments-post-comment"), data, REMOTE_ADDR="203.0.113.7")

        assert response.status_code == 200
        assert response.context["comment"] == "Synthetic preview"
        assert response.context["next"] == "/after/"
        assert response.context["form"].is_valid() is (invalid == "preview")
        assert get_comments_model().objects.count() == before

    def test_non_ajax_security_error_is_rejected(self, client, post, comments_enabled):
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic comment",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "security_hash": "0" * 40,
        }
        response = client.post(reverse("comments-post-comment"), data)
        assert response.status_code == 400

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_resubmitted_reply_to_hidden_parent_is_rejected(
        self, client, post, comments_enabled, settings, route, headers, status
    ):
        model = get_comments_model()
        parent = model.objects.create(content_object=post, site_id=settings.SITE_ID, comment="Parent")
        data = {
            **get_form()(post).generate_security_data(),
            "comment": "Synthetic reply posted twice",
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "parent": str(parent.pk),
        }
        assert client.post(reverse(route), data, **headers).status_code == status
        model.objects.filter(pk=parent.pk).update(is_public=False)

        response = client.post(reverse(route), data, **headers)

        assert response.status_code == 400
        assert model.objects.filter(comment=data["comment"]).count() == 1

    def test_add_new_comment_as_staff_includes_is_moderated(self, client, post, comments_enabled):
        staff_user = UserFactory()
        staff_user.is_staff = True
        staff_user.save(update_fields=["is_staff"])
        client.force_login(staff_user)

        ajax_url = reverse("comments-post-comment-ajax")
        detail_url = post.get_url()

        r = client.get(detail_url)
        content = r.content.decode("utf-8")
        security_hash_match = re.search(r'name="security_hash"[^>]*value="([^"]+)"', content)
        timestamp_match = re.search(r'name="timestamp"[^>]*value="([^"]+)"', content)
        assert security_hash_match, "security_hash not found in rendered comment form"
        assert timestamp_match, "timestamp not found in rendered comment form"
        security_hash = security_hash_match.group(1)
        timestamp = timestamp_match.group(1)

        data = {
            "content_type": "cast.post",
            "object_pk": str(post.pk),
            "comment": "new content",
            "name": "Name",
            "email": "fuz@baz.com",
            "title": "buzz",
            "security_hash": security_hash,
            "timestamp": timestamp,
        }

        r = client.post(ajax_url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        assert r.status_code == 200

        rdata = r.json()
        assert rdata["success"]
        assert "is_moderated" in rdata


class TestAwaitingApproval:
    """Every poster learns that a held comment awaits approval; spam stays indistinguishable."""

    pytestmark = pytest.mark.django_db
    HELD_TEXT = "it will be visible for other users after approval"

    @staticmethod
    def comment_data(post, text="Synthetic comment awaiting approval", **extra):
        return {
            **get_form()(post).generate_security_data(),
            "comment": text,
            "name": "Synthetic",
            "email": "synthetic@example.com",
            "title": "Held",
            **extra,
        }

    @staticmethod
    def spam_moderator():
        class PredictSpam:
            @staticmethod
            def predict_label(_):
                return "spam"

        class StubFilter:
            model = PredictSpam()

        return Moderator(None, StubFilter())

    @pytest.mark.parametrize(
        ("route", "headers", "status"),
        [
            ("comments-post-comment-ajax", {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}, 200),
            ("comments-post-comment", {}, 302),
        ],
    )
    def test_spam_gets_no_flag(self, client, post, comments_enabled, settings, route, headers, status):
        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        data = self.comment_data(post)
        with patch("cast.comments.receivers.default_moderator", new=self.spam_moderator()):
            response = client.post(reverse(route), data, **headers)
        assert response.status_code == status
        comment = get_comments_model().objects.get(comment=data["comment"])
        assert (comment.is_public, comment.is_removed) == (False, True)
        assert_awaiting_approval(response, False)

    def test_staff_gets_flag_and_is_moderated(self, client, post, comments_enabled, settings):
        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        client.force_login(UserFactory(is_staff=True))
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = client.post(
                reverse("comments-post-comment-ajax"), self.comment_data(post), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
        rdata = response.json()
        assert (rdata["awaiting_approval"], rdata["is_moderated"]) == (True, True)

    def test_preview_is_not_awaiting_approval(self, client, post, comments_enabled, settings):
        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = client.post(
                reverse("comments-post-comment-ajax"),
                self.comment_data(post, preview="1"),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        assert response.json()["awaiting_approval"] is False

    @pytest.mark.parametrize("with_next", [False, True])
    def test_stock_post_view_shows_held_notice(self, client, post, comments_enabled, settings, with_next):
        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        extra = {"next": post.get_url()} if with_next else {}
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = client.post(reverse("comments-post-comment"), self.comment_data(post, **extra), follow=True)
        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert self.HELD_TEXT in content
        assert "your comment has been posted." not in content
        if with_next:
            notice = re.search(r'<div class="comment-moderated-message"[^>]*>', content).group(0)
            assert "display: none" not in notice

    def test_redirect_replaces_an_earlier_flag(self, client, post, comments_enabled):
        stale = f"{post.get_url()}?page=2&c=1&awaiting_approval=1#comments"
        with patch("cast.comments.receivers.default_moderator", new=Moderator(None)):
            response = client.post(reverse("comments-post-comment"), self.comment_data(post, next=stale))
        comment = get_comments_model().objects.get(comment="Synthetic comment awaiting approval")
        assert comment.is_public is True
        assert response["Location"] == f"{post.get_url()}?page=2&c={comment.pk}#comments"

    @pytest.mark.parametrize(
        "next_url", ["https://evil.example/", "/\t/evil.example/", "/\n/evil.example/", "//[::1/", ""]
    )
    def test_redirect_falls_back_for_foreign_or_normalized_next(self, client, post, comments_enabled, next_url):
        response = client.post(reverse("comments-post-comment"), self.comment_data(post, next=next_url))
        comment = get_comments_model().objects.get(comment="Synthetic comment awaiting approval")
        assert response["Location"] == f"{reverse('comments-comment-done')}?c={comment.pk}"

    def test_unsaved_comment_never_awaits_approval(self, post):
        from cast.comments.views import comment_awaits_approval

        comment = get_comments_model()(pk=12345, content_object=post, site_id=1, is_public=False, is_removed=False)
        assert comment_awaits_approval(comment) is False

    def test_post_page_hides_notice_without_flag(self, client, post, comments_enabled):
        content = client.get(post.get_url()).content.decode("utf-8")
        notice = re.search(r'<div class="comment-moderated-message"[^>]*>', content).group(0)
        assert "display: none" in notice  # rendered for every visitor, shown by the script

    def test_post_page_has_the_hidden_text_for_a_refused_comment(self, client, post, comments_enabled):
        content = client.get(post.get_url()).content.decode("utf-8")
        message = re.search(rf'<div [^>]*id="comment-failed-message-{post.pk}"[^>]*>', content).group(0)
        assert "display: none" in message
        assert 'role="alert"' in message

    def test_done_page_follows_only_the_flag(self, client, post, comments_enabled):
        held = get_comments_model().objects.create(
            content_object=post,
            site_id=1,
            comment="held",
            name="Synthetic",
            is_public=False,
            is_removed=False,
        )
        url = reverse("comments-comment-done")
        plain = client.get(url, {"c": held.pk})
        assert plain.context["comment"] == held
        assert self.HELD_TEXT not in plain.content.decode("utf-8")  # no oracle for other comments' state
        flagged = client.get(url, {"c": held.pk, "awaiting_approval": "1"})
        assert self.HELD_TEXT in flagged.content.decode("utf-8")
        for bad in ("nope", "999999"):
            assert client.get(url, {"c": bad}).context["comment"] is None
        assert client.get(url).context["comment"] is None

    def test_held_notice_is_translated(self, rf):
        from django.template.loader import render_to_string
        from django.utils import translation

        with translation.override("de"):
            html = render_to_string("comments/posted.html", {"awaiting_approval": True}, request=rf.get("/"))
        assert "nach der Freigabe" in html
        assert "Kommentar wartet auf Freigabe" in html


class TestCommentModeration:
    @classmethod
    def setup_class(cls):
        class Stub:
            pass

        class StubComment:
            name = "name"
            email = "foo@example.com"
            title = "foobar title"
            comment = "some comment"
            is_removed = False
            is_public = True

        class PredictSpam:
            @staticmethod
            def predict_label(_):
                return "spam"

        class PredictHam:
            @staticmethod
            def predict_label(_):
                return "ham"

        class SpamFilter:
            def __init__(self, model):
                self.model = model

        cls.post = post = Stub()
        cls.stub_class = Stub
        cls.comment_class = StubComment
        cls.comment = comment = StubComment()
        comment.content_object = post
        cls.request = Stub()
        cls.predict_spam = SpamFilter(PredictSpam())
        cls.predict_ham = SpamFilter(PredictHam())

    @pytest.mark.django_db
    def test_spamfilter_is_none(self):
        with patch("cast.comments.receivers.default_moderator", new=Moderator(self.stub_class, spamfilter=None)):
            signals.comment_will_be_posted.send(sender=self.comment_class, comment=self.comment, request=self.request)
            assert self.comment.is_public
            assert not self.comment.is_removed

    def test_moderated_comment_marked_is_removed(self):
        with patch(
            "cast.comments.receivers.default_moderator", new=Moderator(self.stub_class, spamfilter=self.predict_spam)
        ):
            signals.comment_will_be_posted.send(sender=self.comment_class, comment=self.comment, request=self.request)
            assert self.comment.is_removed
            assert not self.comment.is_public

    def test_moderated_comment_is_not_marked_is_removed(self):
        with patch(
            "cast.comments.receivers.default_moderator", new=Moderator(self.stub_class, spamfilter=self.predict_ham)
        ):
            signals.comment_will_be_posted.send(sender=self.comment_class, comment=self.comment, request=self.request)
            assert self.comment.is_public
            assert not self.comment.is_removed


class TestModeratorUsesCurrentSpamFilter:
    """The default moderator lives for the whole process, so it must not cache the spam filter row."""

    @staticmethod
    def make_comment():
        class StubComment:
            name = "name"
            email = "foo@example.com"
            title = "buy pills"
            comment = "cheap pills now"
            is_removed = False
            is_public = True

        return StubComment()

    @staticmethod
    def make_filter(name, label):
        model = NaiveBayes().fit([(label, "name foo@example.com buy pills cheap pills now")])
        return SpamFilter.objects.create(name=name, model=model)

    @pytest.mark.django_db
    def test_filter_installed_after_moderator_creation_is_used(self):
        moderator = Moderator(None)  # built before any SpamFilter row exists
        self.make_filter("first", "spam")

        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is True
        assert comment.is_removed
        assert not comment.is_public

    @pytest.mark.django_db
    def test_retrained_filter_is_used_by_next_comment(self):
        spamfilter = self.make_filter("default", "ham")
        moderator = Moderator(None)

        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is False
        assert comment.is_public

        spamfilter.model = NaiveBayes().fit([("spam", "name foo@example.com buy pills cheap pills now")])
        spamfilter.save()

        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is True
        assert comment.is_removed
        assert not comment.is_public

    @pytest.mark.django_db
    def test_replaced_filter_row_is_used_by_next_comment(self):
        self.make_filter("old", "ham")
        moderator = Moderator(None)
        assert moderator.moderate(self.make_comment(), None, None) is False

        SpamFilter.objects.all().delete()
        self.make_filter("new", "spam")

        assert moderator.moderate(self.make_comment(), None, None) is True

    @pytest.mark.django_db
    def test_removed_filter_falls_back_to_publishing(self):
        self.make_filter("old", "spam")
        moderator = Moderator(None)
        SpamFilter.objects.all().delete()

        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is False
        assert comment.is_public
        assert not comment.is_removed

    @pytest.mark.django_db
    def test_hold_setting_defers_to_trained_filter(self, settings):
        settings.CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True
        moderator = Moderator(None)

        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is True
        assert (comment.is_public, comment.is_removed) == (False, False)

        self.make_filter("default", "ham")
        comment = self.make_comment()
        assert moderator.moderate(comment, None, None) is False
        assert (comment.is_public, comment.is_removed) == (True, False)

    @pytest.mark.django_db
    def test_assigned_filter_is_kept_and_none_restores_lookup(self):
        self.make_filter("default", "ham")
        moderator = Moderator(None)

        class PredictSpam:
            @staticmethod
            def predict_label(_):
                return "spam"

        class StubFilter:
            model = PredictSpam()

        moderator.spamfilter = StubFilter()
        assert moderator.moderate(self.make_comment(), None, None) is True

        moderator.spamfilter = None
        assert moderator.moderate(self.make_comment(), None, None) is False


@pytest.mark.django_db
@pytest.mark.parametrize("model", [{}, NaiveBayes().fit([])])
def test_untrained_filter_falls_back_until_usable_filter_exists(client, post, model, comments_enabled):
    from django_comments import get_form

    untrained = SpamFilter.objects.create(name="untrained", model=model)
    form = get_form()(post)
    data = {
        **form.generate_security_data(),
        "name": "Synthetic",
        "email": "test@example.com",
        "title": "Synthetic",
        "comment": "ordinary synthetic comment",
    }
    response = client.post(reverse("comments-post-comment"), data)
    assert response.status_code == 302
    assert SpamFilter.get_default() is None
    moderator = Moderator(None)
    comment = TestModeratorUsesCurrentSpamFilter.make_comment()
    assert moderator.moderate(comment, None, None) is False
    # Explicitly supplied untrained rows use the same request boundary.
    assert Moderator(None, untrained).moderate(comment, None, None) is False
    trained = TestModeratorUsesCurrentSpamFilter.make_filter("trained", "spam")
    assert SpamFilter.get_default() == trained
    assert moderator.moderate(comment, None, None) is True
