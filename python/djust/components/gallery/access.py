"""Who may open the component gallery: anyone under DEBUG, else staff."""

from functools import wraps
from typing import Any, Callable

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest


def check_gallery_access(request: Any) -> None:
    """Raise ``PermissionDenied`` unless the gallery is open to this request.

    The rule of the theme gallery and the component catalogue:
    ``DJUST_THEMING_GALLERY_PUBLIC``, by default the value of ``DEBUG``.
    """
    if getattr(settings, "DJUST_THEMING_GALLERY_PUBLIC", settings.DEBUG):
        return
    user = getattr(request, "user", None)
    if not (user is not None and user.is_authenticated and user.is_staff):
        raise PermissionDenied("Gallery is only available in DEBUG mode or for staff users.")


def gallery_access(view: Callable[..., Any]) -> Callable[..., Any]:
    """:func:`check_gallery_access` before a plain view."""

    @wraps(view)
    def checked(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        check_gallery_access(request)
        return view(request, *args, **kwargs)

    return checked


class GalleryAccessMixin:
    """:func:`check_gallery_access` for a LiveView, on every transport."""

    def check_permissions(self, request: Any) -> None:
        check_gallery_access(request)
