# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Shopee API client for Odoo Omnichannel."""

# pylint: disable-next=import-error,no-name-in-module
from odoo.addons.omni_core.adapter import OmniAdapter

from .auth import AuthMixin
from .catalog import CatalogMixin
from .escrow_wallet import FinanceMixin
from .images import ImagesMixin
from .inventory import InventoryMixin
from .orders import OrdersMixin
from .returns import ReturnsMixin
from .shipping import ShippingMixin
from .transport import TransportMixin


class ShopeeAPIClient(  # pylint: disable=too-many-ancestors
    OmniAdapter, TransportMixin, AuthMixin, OrdersMixin, FinanceMixin,
    ShippingMixin, ReturnsMixin, CatalogMixin, InventoryMixin, ImagesMixin,
):
    """API Client adapter for Shopee marketplace."""

    # OmniAdapter precedes the mixins in the MRO. Bind the Shopee implementations
    # of its hooks explicitly so they keep overriding the base adapter defaults.
    receive_orders = OrdersMixin.receive_orders
    receive_order = OrdersMixin.receive_order
    parse_order = OrdersMixin.parse_order
    run_end_datetime = OrdersMixin.run_end_datetime
    run_is_held = OrdersMixin.run_is_held
    get_locations = InventoryMixin.get_locations
    iter_export_inventory = InventoryMixin.iter_export_inventory

    def __init__(self, store_or_settings):
        if isinstance(store_or_settings, dict):
            self.store = None
            self._settings = store_or_settings
            self._store_name = self.get_settings_value('shop_name') or 'Unbound store'
        else:
            super().__init__(store_or_settings)
            self._settings = self.store._omni_adapter_settings()
            self._store_name = self.store.name

        self._run_end = None
        self._run_held = False

    @property
    def lang(self):
        """Return the default language for the adapter."""
        return 'en_US'

    def _translate(self, term):
        """Resolve a module-owned term for bound UI calls or settings-only clients."""
        env = self._bound_env()
        return env._(term) if env is not None else str(term)
