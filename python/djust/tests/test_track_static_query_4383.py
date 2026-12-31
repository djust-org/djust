"""``dj-track-static`` judges a URL versioned by its query, opt-in (#4383).

An app that serves ``/static/app.css?v=<hash>`` (one file name every release
serves, so a rolling deploy never 404s an asset) is judged by asking the
storage for the URL now. Off by default: a storage that signs its URLs answers
a new query on every call.
"""

from __future__ import annotations

import itertools

from django.contrib.staticfiles.storage import StaticFilesStorage
from django.test import override_settings

from djust._internal.render.track_static import stale_static_urls

VERSION = {"v": "new"}


class QueryVersionedStorage(StaticFilesStorage):
    def url(self, name):
        return super().url(name) + "?v=" + VERSION["v"]


class OptedInStorage(QueryVersionedStorage):
    track_static_compare_urls = True


_COUNTER = itertools.count()


class SignedStorage(StaticFilesStorage):
    track_static_compare_urls = False

    def url(self, name):
        return super().url(name) + "?sig=%d" % next(_COUNTER)


def _storage(backend, **extra):
    return override_settings(
        STATIC_URL="/static/",
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": f"{__name__}.{backend}"},
        },
        **extra,
    )


OLD = "/static/css/app.css?v=old"
NEW = "/static/css/app.css?v=new"


class TestCompareUrls:
    def test_off_by_default(self):
        with _storage("QueryVersionedStorage"):
            assert stale_static_urls([OLD]) == []

    def test_setting_reports_an_older_query(self):
        with _storage("QueryVersionedStorage", DJUST_TRACK_STATIC_COMPARE_URLS=True):
            assert stale_static_urls([OLD, NEW]) == [OLD]

    def test_storage_attribute_opts_in(self):
        with _storage("OptedInStorage"):
            assert stale_static_urls([OLD]) == [OLD]
            assert stale_static_urls([NEW]) == []

    def test_signed_storage_left_off_reports_nothing(self):
        with _storage("SignedStorage"):
            assert stale_static_urls([OLD, NEW]) == []

    def test_outside_static_url_is_not_judged(self):
        with _storage("QueryVersionedStorage", DJUST_TRACK_STATIC_COMPARE_URLS=True):
            assert (
                stale_static_urls(["/other/app.css?v=old", "https://cdn.example.com/a.css"]) == []
            )

    def test_a_storage_error_is_not_judged(self):
        class Boom(StaticFilesStorage):
            track_static_compare_urls = True

            def url(self, name):
                raise ValueError("missing")

        globals()["Boom"] = Boom
        try:
            with _storage("Boom"):
                assert stale_static_urls([OLD]) == []
        finally:
            del globals()["Boom"]
