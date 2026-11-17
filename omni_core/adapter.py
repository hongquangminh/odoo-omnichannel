# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Omnichannel adapter definitions."""

from collections.abc import Iterator


class OmniAdapter:
    """Base adapter class for omnichannel integrations."""

    def __init__(self, store):
        self.store = store
        self.env = store.env

    def receive_orders(self, page_token=None):
        """Fetch a page of orders from the external channel."""
        raise NotImplementedError

    def receive_order(self, code):
        """Fetch a single order by external order identifier."""
        raise NotImplementedError

    def parse_order(self, raw: dict) -> dict:
        """Parse raw channel payload into normalized order values."""
        raise NotImplementedError

    def run_end_datetime(self):
        """Return the target cutoff datetime for the current import run."""
        return None

    def run_is_held(self) -> bool:
        """Return whether the current import run is currently held."""
        return False

    def get_locations(self) -> list[dict]:
        """Fetch stock locations from external channel."""
        raise NotImplementedError

    def export_inventory(self, data: dict) -> list[tuple]:
        """Export stock levels to external channel."""
        raise NotImplementedError

    def iter_export_inventory(self, data: dict) -> Iterator[list[tuple[str, str, str]]]:
        """Export stock levels, yielding per-code outcomes after each external request."""
        raise NotImplementedError
