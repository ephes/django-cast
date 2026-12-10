from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import django_comments
from django.apps import apps
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.contrib.sites.shortcuts import get_current_site
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import router, transaction
from django.db.models import QuerySet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
    HttpResponseRedirect,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, render, resolve_url
from django.template.loader import render_to_string
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from django_comments import signals
from django_comments.forms import COMMENT_MAX_LENGTH
from django_comments.views.comments import CommentPostBadRequest
from django_comments.views.moderation import perform_flag
from django_comments.views.utils import next_redirect
from wagtail.models import Page

from cast.audio_access import page_is_publicly_viewable, user_can_edit_page

from . import appsettings, author_edits
from .receivers import record_owned_comment
from .throttle import comment_post_retry_after
from .utils import (
    comment_target_is_accessible,
    comment_target_model_is_allowed,
    comments_are_open,
    get_comment_context_data,
    get_comment_template_name,
)

if TYPE_CHECKING:
    from django.forms.boundfield import BoundField

    from .forms import CastCommentForm
    from .models import BaseComment


logger = logging.getLogger(__name__)


def _notify_comment_observers(comment: BaseComment, request: HttpRequest) -> None:
    responses = signals.comment_was_posted.send_robust(
        sender=comment.__class__, comment=comment, request=request, cast_ownership_recorded=True
    )
    failures = sum(isinstance(response, Exception) for _, response in responses)
    if failures:
        logger.warning("%d comment observer(s) failed after commit", failures)


def _new_comment(form: CastCommentForm, request: HttpRequest) -> BaseComment | None:
    """Build the unsaved comment for the current site from a valid form.

    ``CastCommentForm`` turns off the stock same-day duplicate check, which
    answers with a stored comment whenever the submitted author fields
    (including the private email) and text match: that proves no authorship,
    and re-saving the stored row would re-moderate it, reassign its user and
    grant ownership to the submitter. A configured form that still returns a
    stored comment is refused (``None``) before any side effect.
    """
    comment = form.get_comment_object(site_id=cast(Any, get_current_site(request)).id)
    return comment if comment._state.adding else None


STORED_COMMENT_REFUSED = "The comment form returned a stored comment; a post must create a new one."


def _render_comment_preview(
    request: HttpRequest, form: CastCommentForm, target: Any, next: str | None
) -> HttpResponse:
    """Render the stock preview/error page from the already validated form (never saves)."""
    meta = target._meta
    template_list = [
        f"comments/{meta.app_label}_{meta.model_name}_preview.html",
        f"comments/{meta.app_label}_preview.html",
        f"comments/{meta.app_label}/{meta.model_name}/preview.html",
        f"comments/{meta.app_label}/preview.html",
        "comments/preview.html",
    ]
    context = {"comment": form.data.get("comment", ""), "form": form, "next": form.data.get("next", next)}
    return render(request, template_list, context)


@csrf_protect
@require_POST
def post_comment_ajax(request: HttpRequest, using: str | None = None) -> HttpResponse:
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    if not is_ajax:
        return HttpResponseBadRequest("Expecting Ajax call")

    if "preview" not in request.POST:
        retry_after = comment_post_retry_after(request)
        if retry_after is not None:
            return _too_many_posts(retry_after, ajax=True, object_id=request.POST.get("object_pk"))

    data = request.POST.copy()
    if request.user.is_authenticated:
        if not data.get("name", ""):
            data["name"] = request.user.get_full_name() or request.user.username
        if not data.get("email", ""):
            data["email"] = request.user.email

    target, error = _resolve_comment_target(data, using)
    if error is not None:
        return error
    if not comments_are_open(target):
        return CommentPostBadRequest("Comments are closed for this object.")
    if not comment_target_is_accessible(target, request):
        return HttpResponseForbidden("Comments are unavailable for this object.")

    is_preview = "preview" in data
    form = django_comments.get_form()(target, data=data, is_preview=is_preview)

    if form.security_errors():
        return CommentPostBadRequest(f"The comment form failed security verification: {form.security_errors()}")

    if is_preview:
        comment = _new_comment(form, request) if not form.errors else None
        if comment is None and not form.errors:
            return CommentPostBadRequest(STORED_COMMENT_REFUSED)
        return _ajax_result(request, form, "preview", comment, object_id=data.get("object_pk"))
    if form.errors:
        return _ajax_result(request, form, "post", object_id=data.get("object_pk"))

    comment = _new_comment(form, request)
    if comment is None:
        return CommentPostBadRequest(STORED_COMMENT_REFUSED)
    # No client IP is stored (behind a reverse proxy REMOTE_ADDR is the proxy):
    # ``ip_address`` keeps the model default, so new comments get NULL.
    if request.user.is_authenticated:
        comment.user = request.user

    responses = signals.comment_will_be_posted.send(sender=comment.__class__, comment=comment, request=request)
    for receiver, response in responses:
        if response is False:
            return CommentPostBadRequest(f"comment_will_be_posted receiver {receiver.__name__} killed the comment")

    parent_id = getattr(comment, "parent_id", None)

    with transaction.atomic(using=using):
        error = _current_target_error(request, using)
        if error is not None:
            return error
        if parent_id:
            # Coordinate with delete on the parent row: lock it and reject a reply to
            # a parent that is no longer a valid target (removed or author-deleted), so
            # no child is created under a deleted parent. (An *edited* but still-public
            # parent correctly accepts replies — the invariant is that a comment is
            # never edited or deleted *after* a reply exists, which the edit/delete
            # path enforces via its own re-check.)
            comment_model = django_comments.get_model()
            try:
                # select_related(None) drops the manager's join to the nullable
                # ``user`` FK: Postgres rejects ``FOR UPDATE`` over the nullable
                # side of an outer join. We only need to lock the comment row.
                parent = comment_model.objects.using(using).select_related(None).select_for_update().get(pk=parent_id)
            except comment_model.DoesNotExist:
                return CommentPostBadRequest("The parent comment is not available for this object.")
            error = _validate_comment_parent(comment, parent)
            if error is not None:
                return error
        comment.save(using=using)
        record_owned_comment(sender=comment.__class__, comment=comment, request=request)
        transaction.on_commit(lambda: _notify_comment_observers(comment, request), using=using)
    return _ajax_result(request, form, "post", comment, object_id=data.get("object_pk"))


TOO_MANY_POSTS_MESSAGE = "Too many comments were posted from your connection. Please try again later."


def _too_many_posts(retry_after: int, *, ajax: bool, object_id: str | None = None) -> HttpResponse:
    """429 for a rate-limited post."""
    response: HttpResponse
    if ajax:
        # Same shape as a validation failure, so the bundled script shows the
        # message next to the comment field.
        response = JsonResponse(
            {
                "success": False,
                "action": "post",
                "errors": {"comment": TOO_MANY_POSTS_MESSAGE},
                "object_id": object_id,
                "use_threadedcomments": bool(appsettings.USE_THREADEDCOMMENTS),
            },
            status=429,
        )
    else:
        response = HttpResponse(TOO_MANY_POSTS_MESSAGE, status=429, content_type="text/plain; charset=utf-8")
    response["Retry-After"] = str(retry_after)
    return response


def _resolve_comment_target(
    data: QueryDict, using: str | None = None, *, lock: bool = False
) -> tuple[object | None, HttpResponse | None]:
    ctype = data.get("content_type")
    object_pk = data.get("object_pk")
    if ctype is None or object_pk is None:
        return None, CommentPostBadRequest("Missing content_type or object_pk field.")

    try:
        model = apps.get_model(ctype)
        # This policy runs before touching the selected model's manager. Even
        # DEBUG responses must not distinguish private rows by their existence.
        if not comment_target_model_is_allowed(model):
            return None, CommentPostBadRequest("Comments are unavailable for this target.")
        targets = model._default_manager.using(using)
        if lock:
            targets = targets.select_related(None).select_for_update()
        target = targets.get(pk=object_pk)
    except (TypeError, ValueError, LookupError, AttributeError, ObjectDoesNotExist, ValidationError):
        return None, CommentPostBadRequest("Comments are unavailable for this target.")
    return target, None


def _current_target_error(request: HttpRequest, using: str | None) -> HttpResponse | None:
    """After moderation, lock and admit the current target inside the save transaction."""
    target, error = _resolve_comment_target(request.POST, using, lock=True)
    if error is not None:
        return error
    if not comments_are_open(target):
        return CommentPostBadRequest("Comments are closed for this object.")
    if not comment_target_is_accessible(target, request):
        return HttpResponseForbidden("Comments are unavailable for this object.")
    return None


def _ajax_result(
    request: HttpRequest,
    form: CastCommentForm,
    action: str,
    comment: BaseComment | None = None,
    object_id: str | None = None,
) -> HttpResponse:
    success = True
    json_errors: dict[str, str] = {}

    if form.errors:
        for field_name in form.errors:
            field = form[field_name]
            json_errors[field_name] = _render_errors(field)
        success = False

    json_return: dict[str, object] = {
        "success": success,
        "action": action,
        "errors": json_errors,
        "object_id": object_id,
        "use_threadedcomments": bool(appsettings.USE_THREADEDCOMMENTS),
    }

    if comment is not None:
        context = get_comment_context_data(comment, action)
        context["request"] = request
        # A freshly saved comment is inserted client-side from this html, so it
        # must already carry the owner's edit/delete controls and raw-text source
        # (ownership was recorded just before this on the post path). Skipped for
        # unsaved previews (pk is None), which must not show controls.
        if getattr(comment, "pk", None) is not None:
            context.update(author_edits.comment_action_context(request, comment))
        template_name = get_comment_template_name(comment)
        comment_html = render_to_string(template_name, context, request=request)

        parent_id = getattr(comment, "parent_id", None)
        json_return.update(
            {
                "html": comment_html,
                # Serialize ids as strings so non-integer comment PKs (e.g. UUIDs)
                # round-trip safely to the client.
                "comment_id": str(comment.pk),
                "parent_id": str(parent_id) if parent_id is not None else None,
            }
        )
        # For every poster, including anonymous ones: a held comment awaits
        # approval. Spam is removed (``is_removed``), so this flag does not
        # reveal the spam filter's verdict. Unsaved previews never await it.
        json_return["awaiting_approval"] = comment_awaits_approval(comment)
        if request.user.is_staff:
            json_return["is_moderated"] = not bool(getattr(comment, "is_public", True))

    return JsonResponse(json_return)


def comment_awaits_approval(comment: BaseComment) -> bool:
    """True for a saved comment held for approval: not public and not removed (spam)."""
    return (
        not comment._state.adding
        and not bool(getattr(comment, "is_public", True))
        and not bool(getattr(comment, "is_removed", False))
    )


def comment_done(request: HttpRequest) -> HttpResponse:
    """Confirmation page of the stock post view, overriding ``comments-comment-done``.

    Like the stock view it passes the comment named by ``?c=``. The held notice
    follows only the ``awaiting_approval`` flag that :func:`post_comment` adds
    to its own redirect, so the page does not reveal any other comment's state.
    """
    comment = None
    if "c" in request.GET:
        try:
            comment = django_comments.get_model().objects.get(pk=request.GET["c"])
        except (ObjectDoesNotExist, ValueError, ValidationError):
            comment = None
    context = {"comment": comment, "awaiting_approval": request.GET.get("awaiting_approval") == "1"}
    return render(request, "comments/posted.html", context)


def _validate_comment_parent(comment: BaseComment, parent: BaseComment) -> HttpResponse | None:
    """Require a reply parent to be visible and inside the comment's target boundary."""
    if not _parent_matches(comment.content_type_id, comment.object_pk, comment.site_id, parent):
        return CommentPostBadRequest("The parent comment is not available for this object.")
    return None


def _parent_matches(content_type_id: int, object_pk: object, site_id: int, parent: BaseComment) -> bool:
    return (
        parent.content_type_id == content_type_id
        and str(parent.object_pk) == str(object_pk)
        and parent.site_id == site_id
        and parent.is_public
        and not parent.is_removed
    )


def _validate_locked_parent_for_target(
    target: Any, parent_id: str, site_id: int, using: str | None
) -> HttpResponse | None:
    """Lock and validate a non-Ajax reply parent before the post view saves."""
    comment_model = django_comments.get_model()
    try:
        parent = comment_model.objects.using(using).select_related(None).select_for_update().get(pk=parent_id)
    except (comment_model.DoesNotExist, ValueError, TypeError, ValidationError):
        return CommentPostBadRequest("The parent comment is not available for this object.")

    expected_content_type = ContentType.objects.db_manager(using).get_for_model(target)
    if not _parent_matches(expected_content_type.pk, target.pk, site_id, parent):
        return CommentPostBadRequest("The parent comment is not available for this object.")
    return None


def _render_errors(field: BoundField) -> str:
    template = f"{appsettings.CRISPY_TEMPLATE_PACK}/layout/field_errors.html"
    return render_to_string(
        template,
        {
            "field": field,
            "form_show_errors": True,
        },
    )


def _is_ajax(request: HttpRequest) -> bool:
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _generic_denial() -> HttpResponse:
    """Identical response for not-found / not-owned / ineligible (no oracle)."""
    return HttpResponseForbidden("This comment cannot be edited or deleted.")


def _author_action_guard(request: HttpRequest, action: str) -> HttpResponse | None:
    """Shared preamble for the edit/delete endpoints.

    Returns a rejection response, or ``None`` when the request may proceed (a
    present, session-owned ``comment_id`` is guaranteed in ``request.POST``).
    Ownership here is the cheap session check; the row-locked re-check of
    eligibility happens in ``_load_locked_actionable``.
    """
    if not _is_ajax(request):
        return HttpResponseBadRequest("Expecting Ajax call")
    if not author_edits.author_edits_enabled():
        return HttpResponseNotFound(f"Comment {action} is not enabled.")
    if author_edits.rate_limited(request, action):
        response = HttpResponse("Too many requests.", status=429)
        response["Retry-After"] = str(appsettings.EDIT_RATE_WINDOW)
        return response
    session = getattr(request, "session", None)
    comment_id = request.POST.get("comment_id")
    if session is None or not comment_id or not author_edits.owns_id(session, comment_id):
        return _generic_denial()
    return None


def _load_locked_actionable(
    request: HttpRequest, model: type[Any], comment_id: str, using: str | None
) -> BaseComment | HttpResponse:
    """Inside an open transaction: lock the comment and confirm it is still
    actionable (public, not removed, not answered) and its target is accessible.
    Returns the locked comment, or
    a denial response. Ownership was already established in the preamble and is
    request-stable, so it is not re-checked here."""
    try:
        # select_related(None) drops the manager's join to the nullable ``user``
        # FK so ``FOR UPDATE`` is valid on Postgres (it rejects locking the
        # nullable side of an outer join); we only need to lock the comment row.
        comment = model.objects.using(using).select_related(None).select_for_update().get(pk=comment_id)
    except (model.DoesNotExist, ValueError, TypeError, ValidationError):
        return _generic_denial()
    if not author_edits.comment_is_actionable(comment):
        return _generic_denial()
    if not comment_target_is_accessible(comment.content_object, request):
        return _generic_denial()
    return comment


def _rendered_comment_json(request: HttpRequest, comment: BaseComment, extra: dict[str, object]) -> HttpResponse:
    context = get_comment_context_data(comment, "post")
    context["request"] = request
    context.update(author_edits.comment_action_context(request, comment))
    template_name = get_comment_template_name(comment)
    comment_html = render_to_string(template_name, context, request=request)
    payload: dict[str, object] = {
        "success": True,
        "comment_id": str(comment.pk),
        "html": comment_html,
        "is_public": bool(getattr(comment, "is_public", True)),
    }
    payload.update(extra)
    return JsonResponse(payload)


def _validate_comment_text(data: QueryDict) -> tuple[str | None, HttpResponse | None]:
    """Validate only the editable text + honeypot; identity fields are immutable."""
    if data.get("honeypot"):
        return None, CommentPostBadRequest("The comment form failed security verification.")
    text = (data.get("comment") or "").strip()
    if not text:
        return None, HttpResponseBadRequest("This field is required.")
    if len(text) > COMMENT_MAX_LENGTH:
        return None, HttpResponseBadRequest(f"Ensure this value has at most {COMMENT_MAX_LENGTH} characters.")
    return text, None


@csrf_protect
@require_POST
def post_comment(request: HttpRequest, next: str | None = None, using: str | None = None) -> HttpResponse:
    """Stock ``django_comments`` post view, overriding its URL.

    Current targets and reply parents are locked and checked after moderation,
    before saving. Previews and invalid forms render the stock preview templates
    from the already validated form; only this view saves.
    This applies independently of author-edit support.
    CSRF and method checks are enforced on this wrapper before target resolution.
    """
    if "preview" not in request.POST:
        retry_after = comment_post_retry_after(request)
        if retry_after is not None:
            return _too_many_posts(retry_after, ajax=False)
    target, error = _resolve_comment_target(request.POST, using)
    if error is not None:
        return error
    if not comments_are_open(target):
        return CommentPostBadRequest("Comments are closed for this object.")
    if not comment_target_is_accessible(target, request):
        return HttpResponseForbidden("Comments are unavailable for this object.")
    parent_id = request.POST.get("parent")
    data = request.POST.copy()
    if request.user.is_authenticated:
        if not data.get("name", ""):
            data["name"] = request.user.get_full_name() or request.user.get_username()
        if not data.get("email", ""):
            data["email"] = request.user.email
    form = django_comments.get_form()(target, data=data)
    if form.security_errors():
        return CommentPostBadRequest(
            f"The comment form failed security verification: {escape(str(form.security_errors()))}"
        )
    if form.errors or "preview" in data:
        return _render_comment_preview(request, form, target, next)

    current_site = cast(Any, get_current_site(request))
    comment = _new_comment(form, request)
    if comment is None:
        return CommentPostBadRequest(STORED_COMMENT_REFUSED)
    # No client IP is stored; see post_comment_ajax.
    if request.user.is_authenticated:
        comment.user = request.user

    responses = signals.comment_will_be_posted.send(sender=comment.__class__, comment=comment, request=request)
    for receiver, response in responses:
        if response is False:
            return CommentPostBadRequest(f"comment_will_be_posted receiver {receiver.__name__} killed the comment")

    with transaction.atomic(using=using):
        error = _current_target_error(request, using)
        if error is not None:
            return error
        if parent_id:
            error = _validate_locked_parent_for_target(target, parent_id, current_site.id, using)
            if error is not None:
                return error
        comment.save(using=using)
        record_owned_comment(sender=comment.__class__, comment=comment, request=request)
        transaction.on_commit(lambda: _notify_comment_observers(comment, request), using=using)
    return _posted_redirect(request, next or "comments-comment-done", comment)


def _posted_redirect(request: HttpRequest, fallback: str, comment: BaseComment) -> HttpResponse:
    """Like the stock ``next_redirect(..., c=pk)``, with this post's held flag.

    The bundled form posts its current URL as ``next``. That URL may still carry
    ``c`` and ``awaiting_approval`` from an earlier post on the page; they are
    replaced, so a published comment never inherits an earlier approval notice.
    Both the posted and the rebuilt URL must pass the host check (rebuilding can
    normalize a URL), otherwise the fallback is used.
    """
    params = [("c", str(comment.pk))]
    if comment_awaits_approval(comment):
        params.append(("awaiting_approval", "1"))

    def with_params(url: str) -> str:
        parts = urlsplit(url)
        query = [
            (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("c", "awaiting_approval")
        ]
        return urlunsplit(parts._replace(query=urlencode(query + params)))

    allowed_hosts = {request.get_host()}
    next_url = str(request.POST.get("next") or "")
    # The host check parses safely (a malformed URL fails it), so only a checked
    # URL is rebuilt; the rebuilt one is checked again.
    target = (
        with_params(next_url) if url_has_allowed_host_and_scheme(url=next_url, allowed_hosts=allowed_hosts) else ""
    )
    if not url_has_allowed_host_and_scheme(url=target, allowed_hosts=allowed_hosts):
        target = with_params(resolve_url(fallback))
    return HttpResponseRedirect(target)


@csrf_protect
@require_POST
def post_comment_edit_ajax(request: HttpRequest, using: str | None = None) -> HttpResponse:
    guard = _author_action_guard(request, "editing")
    if guard is not None:
        return guard
    comment_id = request.POST["comment_id"]

    text, error = _validate_comment_text(request.POST)
    if error is not None:
        return error

    model = django_comments.get_model()
    with transaction.atomic(using=using):
        loaded = _load_locked_actionable(request, model, comment_id, using)
        if isinstance(loaded, HttpResponse):
            return loaded
        comment = loaded

        revision = author_edits.comment_revision(comment)
        if request.POST.get("revision") != revision:
            return JsonResponse(
                {"success": False, "conflict": True, "current_comment": comment.comment, "revision": revision},
                status=409,
            )

        # Only the text is mutable; identity fields are preserved from the stored
        # comment and never read from the request.
        comment.comment = text

        # Re-moderate through the same signal path as a new post (no comment_was_posted).
        responses = signals.comment_will_be_posted.send(sender=comment.__class__, comment=comment, request=request)
        for receiver, response in responses:
            if response is False:
                return CommentPostBadRequest(f"comment_will_be_posted receiver {receiver.__name__} killed the comment")

        comment.save(using=using)
        author_edits.mark_edited(comment)

    return _rendered_comment_json(
        request, comment, {"action": "edit", "edited": True, "revision": author_edits.comment_revision(comment)}
    )


@csrf_protect
@require_POST
def post_comment_delete_ajax(request: HttpRequest, using: str | None = None) -> HttpResponse:
    guard = _author_action_guard(request, "deletion")
    if guard is not None:
        return guard
    comment_id = request.POST["comment_id"]

    model = django_comments.get_model()
    with transaction.atomic(using=using):
        loaded = _load_locked_actionable(request, model, comment_id, using)
        if isinstance(loaded, HttpResponse):
            return loaded
        comment = loaded

        # Soft delete: hide robustly across query/template paths, keep the row for
        # staff to restore in Django admin, and record the author deletion.
        comment.is_removed = True
        comment.is_public = False
        comment.save(using=using)
        author_edits.mark_deleted(comment)

    return JsonResponse({"success": True, "action": "delete", "comment_id": str(comment.pk)})


def comment_target_redirect(request: HttpRequest, content_type_id: str, object_id: str) -> HttpResponse:
    """Redirect to a comment target page the requester may view.

    Replaces django-contrib-comments' stock ``comments-url-redirect`` route
    (Django's ``contenttypes.views.shortcut``), which redirects to the
    ``get_absolute_url()`` of any object of any content type without checking
    permissions. That leaked draft and view-restricted post URLs and, on sites
    whose user model defines ``get_absolute_url``, every username.

    Only Wagtail pages are resolved. A page must be publicly viewable for this
    request, or editable by the logged-in user. Everything else returns 404.
    """
    try:
        content_type = ContentType.objects.get_for_id(int(content_type_id))
    except (ValueError, ContentType.DoesNotExist):
        raise Http404("Content type not found.")
    model_class = content_type.model_class()
    if model_class is None or not issubclass(model_class, Page):
        raise Http404("Content type not found.")
    try:
        page = cast(Page, model_class._default_manager.get(pk=object_id)).specific
    except (ObjectDoesNotExist, ValueError, ValidationError):
        raise Http404("Page not found.")
    if not (page_is_publicly_viewable(page, request) or user_can_edit_page(page, getattr(request, "user", None))):
        raise Http404("Page not found.")
    url = page.get_url(request=request)
    if not url:
        raise Http404("Page has no URL.")
    return HttpResponseRedirect(url)


def _comment_is_visible_to(comment: BaseComment, request: HttpRequest) -> bool:
    """True when the comment is shown publicly and its target is viewable for this request."""
    if not getattr(comment, "is_public", True) or getattr(comment, "is_removed", False):
        return False
    return comment_target_is_accessible(comment.content_object, request)


def _get_flaggable_comment(request: HttpRequest, comments: QuerySet[BaseComment], comment_id: int) -> BaseComment:
    comment = get_object_or_404(comments, pk=comment_id, site_id=cast(Any, get_current_site(request)).pk)
    user = cast(Any, request.user)
    if not user.has_perm("django_comments.can_moderate") and not _comment_is_visible_to(comment, request):
        raise Http404("Comment not found.")
    return comment


@csrf_protect
@login_required
def flag_comment(request: HttpRequest, comment_id: int, next: str | None = None) -> HttpResponse:
    """Show or flag the same comment that passed the requester's visibility check."""
    model = django_comments.get_model()
    comments = model._default_manager.all()
    if request.method == "POST":
        using = router.db_for_write(model)
        with transaction.atomic(using=using):
            # Clear the manager's nullable user join before locking on PostgreSQL.
            locked = comments.using(using).select_related(None).select_for_update()
            comment = _get_flaggable_comment(request, locked, comment_id)
            perform_flag(request, comment)
        return next_redirect(request, fallback=next or "comments-flag-done", c=comment.pk)

    comment = _get_flaggable_comment(request, comments, comment_id)
    return render(request, "comments/flag.html", {"comment": comment, "next": next})
