# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
"""Single source of truth for Shopee product codes and SKU selection."""

import unicodedata

IS_FALSE = '0'


def build_product_code(item_id, model_id=None):
    """Return '<item_id>-<model_id>'; items without models use '0'."""
    return f'{item_id}-{model_id or IS_FALSE}'


def split_product_code(code):
    """Inverse of build_product_code; a bare '<item_id>' is accepted as model 0."""
    item_id, sep, model_id = str(code).partition('-')
    return int(item_id), int(model_id) if sep else 0


def pick_sku(item):
    """Select best available SKU from model/variation/item."""
    for key in ('model_sku', 'variation_sku', 'item_sku'):
        value = (item.get(key) or '').strip()
        if value:
            return value
    return ''


ATTRIBUTE_CODE_PREFIX = 'shopee-attr-'
ATTRIBUTE_VALUE_CODE_PREFIX = 'shopee-attr-value-'


def normalize_attribute_code_part(value):
    """Normalize either a component or an existing Shopee attribute code."""
    return unicodedata.normalize('NFC', value or '').strip().casefold()


def build_attribute_code(name):
    """Generate external code for attribute."""
    return f'{ATTRIBUTE_CODE_PREFIX}{normalize_attribute_code_part(name)}'


def build_attribute_value_code(name, option):
    """Generate external code for attribute value."""
    return f'{ATTRIBUTE_VALUE_CODE_PREFIX}{normalize_attribute_code_part(name)}-{normalize_attribute_code_part(option)}'


def normalize_tiers(tier_variation):
    """Shopee tier_variation -> [{'name', 'options', 'option_images'}] with placeholders for blanks."""
    tiers = []
    for t_idx, tier in enumerate(tier_variation or []):
        options, images = [], []
        for o_idx, opt in enumerate(tier.get('option_list') or []):
            options.append((opt.get('option') or '').strip() or f'Option {o_idx + 1}')
            images.append((opt.get('image') or {}).get('image_url') or '')
        tiers.append({
            'name': (tier.get('name') or '').strip() or f'Tier {t_idx + 1}',
            'options': options,
            'option_images': images,
        })
    return tiers
