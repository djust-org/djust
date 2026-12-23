"""Two browser windows, one table: the page follows a change made in the admin."""

from typing import Any

from djust import LiveView, event_handler
from djust_rentals.models import MaintenanceRequest, Property


class LiveQueryDemoView(LiveView):
    """Shows maintenance requests and refreshes when anything writes to their table.

    There is no signal, channel name or push here: ``live_queries`` is all of it.
    """

    template_name = "demos/live_query.html"
    exposure_policy = "explicit"
    login_required = False  # The public demo only renders and adds sample rows.
    live_queries = [MaintenanceRequest]

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        requests = MaintenanceRequest.objects.order_by("-pk")
        return {**super().get_context_data(**kwargs), "requests": requests[:20]}

    @event_handler()
    def add_sample(self) -> None:
        """Add a row, so the page has something to edit in the admin."""
        place = Property.objects.order_by("pk").first() or Property.objects.create(
            name="Sample house",
            address="1 Main Street",
            property_type="house",
            bedrooms=2,
            bathrooms=1,
            square_feet=900,
            monthly_rent=1200,
            security_deposit=1200,
        )
        number = MaintenanceRequest.objects.count() + 1
        MaintenanceRequest.objects.create(
            property=place, title=f"Sample request {number}", description="Added by the demo."
        )
