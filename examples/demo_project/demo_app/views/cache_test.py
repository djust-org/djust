"""
Cache Test - automated testing for @cache decorator
"""

from djust import LiveView, state
from djust.decorators import cache, debounce, event_handler


class CacheTestView(LiveView):
    """
    Automated test for @cache decorator functionality.

    The page's script searches laptop, nothing, laptop, mouse, nothing. The
    third and the fifth search are repeats: they show their own query, and
    ``search`` does not run for them.
    """

    exposure_policy = "explicit"
    query = state("")
    server_calls = state(0, persist="server")
    template_name = 'tests/cache_test.html'

    @event_handler()
    @debounce(wait=0.5)
    @cache(ttl=300, key_params=["query"])
    def search(self, query: str = "", **kwargs):
        """Search handler with debouncing and caching."""
        self.query = query
        self.server_calls += 1  # counts the runs: a repeated call leaves it alone
