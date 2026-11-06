# License OPL-1 or later (https://www.odoo.com/documentation/user/14.0/legal/licenses/licenses.html#odoo-apps).
# pylint: disable=protected-access,abstract-method,no-member,duplicate-code
# pylint: disable=too-many-locals,too-many-branches,too-many-statements,too-many-return-statements
# pylint: disable=broad-exception-caught,cell-var-from-loop,consider-merging-classes-inherited
# pylint: disable=no-name-in-module,import-error
"""Shopee product import, mapping, and stock synchronization."""

import logging
import re
from markupsafe import Markup

import psycopg2.errors

from odoo import Command, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.sql import escape_like_value

from odoo.addons.omni_core.exceptions import OmniProductNotFound

from .. import const
from ..exceptions import raise_transient_error, reraise_if_transient
from ..product_code import (
    build_attribute_code,
    build_attribute_value_code,
    normalize_tiers,
    split_product_code,
)

_logger = logging.getLogger(__name__)


class OmniStore(models.Model):
    """Extend omni.store with Shopee product import and creation logic."""

    _inherit = 'omni.store'

    shopee_default_categ_id = fields.Many2one(
        'product.category',
        string='Shopee Default Category',
        help='Default category assigned to newly created Shopee products.',
    )

    def _shopee_ensure_variant_attributes(self, tier_variations):
        """Create/map external attributes and values for one item's tiers; shared by name across items."""
        self.ensure_one()
        if not tier_variations:
            return

        # Handle raw Shopee tier variation format or normalized dicts
        if isinstance(tier_variations, list) and tier_variations and 'option_list' in tier_variations[0]:
            tier_variations = normalize_tiers(tier_variations)

        attr_model = self.env['product.attribute']
        val_model = self.env['product.attribute.value']

        for tier in tier_variations:
            tier_name = (tier.get('name') or '').strip()
            if not tier_name:
                continue
            attr_code = build_attribute_code(tier_name)
            attribute = attr_model._omni_from_external(self, attr_code)
            if not attribute:
                attribute = attr_model.search([
                    ('name', '=ilike', escape_like_value(tier_name)),
                    ('create_variant', '!=', 'no_variant'),
                ], limit=1)
                if not attribute:
                    attribute = attr_model.create({
                        'name': tier_name,
                        'create_variant': 'always',
                    })
                attribute._omni_create_mapping(self, attr_code, name=tier_name)

            options = tier.get('options') or []
            for option in options:
                opt_name = (
                    option.get('option') if isinstance(option, dict) else option or ''
                ).strip()
                if not opt_name:
                    continue
                val_code = build_attribute_value_code(tier_name, opt_name)
                val = val_model._omni_from_external(self, val_code)
                if val:
                    continue
                val = val_model.search([
                    ('attribute_id', '=', attribute.id),
                    ('name', '=ilike', escape_like_value(opt_name)),
                ], limit=1)
                if not val:
                    val = val_model.create({
                        'attribute_id': attribute.id,
                        'name': opt_name,
                    })
                val._omni_create_mapping(self, val_code, name=opt_name)

    def _shopee_product_create_lock_key(self, template_code):
        """Advisory lock key (namespace, text) serializing product creation of one Shopee item."""
        return const.PRODUCT_CREATE_LOCK_NAMESPACE, f"{self.id}:{template_code}"

    def _shopee_lock_product_creation(self, template_code):
        """Make sure no other transaction creates this Shopee item's product concurrently."""
        self.ensure_one()
        message = self.env._(
            'Shopee product %(code)s is being created by another job; retry in a moment.',
            code=template_code,
        )
        cr = self.env.cr
        cr.execute(
            'SELECT pg_try_advisory_xact_lock(%s, hashtext(%s))',
            self._shopee_product_create_lock_key(template_code),
        )
        if not cr.fetchone()[0]:
            raise_transient_error(self.env, message, seconds=const.PRODUCT_CREATE_RETRY_SECONDS)

        try:
            with cr.savepoint(flush=False):
                cr.execute(
                    'SELECT id FROM omni_external_mapping '
                    'WHERE store_id = %s AND res_model = %s AND code = %s '
                    'FOR UPDATE NOWAIT',
                    (self.id, 'product.template', str(template_code)),
                    log_exceptions=False,
                )
                row = cr.fetchone()
                if row:
                    cr.execute(
                        "UPDATE omni_external_mapping SET write_date = now() at time zone 'UTC' "
                        "WHERE id = %s",
                        (row[0],),
                        log_exceptions=False,
                    )
        except (psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure) as ex:
            _logger.info(
                'Shopee "%s": product %s is being created concurrently, retrying: %s',
                self.name, template_code, ex,
            )
            raise_transient_error(self.env, message, seconds=const.PRODUCT_CREATE_RETRY_SECONDS)
        self.env['omni.external.mapping'].invalidate_model(['write_date'])

    @api.model
    def _shopee_is_concurrent_create_error(self, error):
        """True when creating externals hit a code another transaction inserted after our snapshot."""
        msg = str(getattr(error, 'args', None) and error.args[0] or error)
        if 'reference_uniq' in msg or 'uniq_reference' in msg:
            return False
        return bool(re.search(r'\b(omni_external_mapping_code_uniq|integration_\w+_external_uniq_code)\b', msg))

    def _shopee_product_creation_failure_reason(self, error):
        """One readable line explaining why the framework could not create the Shopee item."""
        message = str(getattr(error, 'args', None) and error.args[0] or error)
        if 'reference_uniq' in message or 'uniq_reference' in message:
            match = (
                re.search(r'reference\)=\(.*?, (.+?)\) already exists', message)
                or re.search(r'external_reference\)=\(.*?, (.+?)\) already exists', message)
            )
            sku = f' "{match.group(1)}"' if match else ''
            return self.env._(
                'the model SKU%(sku)s is already used by another Shopee listing; '
                'SKUs must be unique across all Shopee listings.',
                sku=sku,
            )
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        return next((line for line in lines if not line.endswith(':')), lines[0] if lines else message)

    def _shopee_record_product_warning(self, code, reference, name, reason):
        """Record line product failure warning for order chatter note."""
        cr = self.env.cr
        if not hasattr(cr, '_shopee_product_warnings'):
            cr._shopee_product_warnings = {}
        store_warnings = cr._shopee_product_warnings.setdefault(self.id, {})
        store_warnings.setdefault(str(code), {
            'code': str(code),
            'reference': reference or '',
            'name': name or '',
            'reason': str(reason),
        })

    def _try_get_odoo_product(self, product_data, force_create=False):
        """Try to find or create matching Odoo product for Shopee order line."""
        self.ensure_one()
        if self.channel == 'shopee':
            complex_code = str(product_data.get('product_id') or product_data.get('product_code') or '')
            sku = (product_data.get('reference') or product_data.get('sku') or '').strip()

            # 0. Discount Product hook
            if sku == 'SHOPEE_DISCOUNT' or complex_code == 'SHOPEE_DISCOUNT':
                if self.discount_product_id:
                    return self.discount_product_id

            # 1. Check existing mapping
            if complex_code:
                product = self.env['product.product']._omni_from_external(self, complex_code)
                if product:
                    return product

            # 2. Auto-match by SKU
            if sku:
                domain = [('default_code', '=', sku)]
                if self.company_id:
                    domain.append(('company_id', 'in', [self.company_id.id, False]))
                matched_product = self.env['product.product'].search(domain, limit=1)
                if matched_product:
                    if complex_code:
                        try:
                            with self.env.cr.savepoint():
                                matched_product._omni_create_mapping(self, complex_code, reference=sku)
                        except (psycopg2.IntegrityError, ValidationError) as ex:
                            if self._shopee_is_concurrent_create_error(ex):
                                raise_transient_error(
                                    self.env,
                                    f'Concurrent mapping creation for SKU {complex_code}: {ex}',
                                    seconds=const.PRODUCT_CREATE_RETRY_SECONDS,
                                )
                            raise
                    return matched_product

            # 3. Create product from Shopee when allowed
            if not (force_create or self.auto_create_products):
                ref_desc = f' (SKU "{sku}")' if sku else ''
                raise OmniProductNotFound(self.env._(
                    'Shopee product %(code)s%(sku)s has no matching Odoo product '
                    'and automatic product creation is off.',
                    code=complex_code,
                    sku=ref_desc,
                ))

            item_id, _model_id = split_product_code(complex_code)
            template_code = str(item_id) if item_id else ''
            if template_code:
                self._shopee_lock_product_creation(template_code)

            try:
                with self.env.cr.savepoint():
                    self._import_external_product(template_code, try_to_map=True, raise_error=True)
                    if complex_code:
                        product = self.env['product.product']._omni_from_external(self, complex_code)
                        if product:
                            return product
                    if sku:
                        product = self.env['product.product'].search([
                            ('default_code', '=', sku),
                            ('company_id', 'in', [self.company_id.id, False]),
                        ], limit=1)
                        if product:
                            return product
                    tmpl = self.env['product.template']._omni_from_external(self, template_code)
                    if tmpl:
                        return tmpl.product_variant_id or tmpl.product_variant_ids[:1]
                    raise OmniProductNotFound(self.env._(
                        'Shopee product %(code)s (SKU "%(sku)s") could not be created in Odoo.',
                        code=complex_code,
                        sku=sku,
                    ))
            except (ValidationError, UserError) as ex:
                if self._shopee_is_concurrent_create_error(ex):
                    _logger.info(
                        'Shopee "%s": product %s was created concurrently, retrying: %s',
                        self.name, complex_code, ex,
                    )
                    raise_transient_error(
                        self.env,
                        self.env._(
                            'Shopee product %(code)s was just created by another job; retry in a moment.',
                            code=complex_code,
                        ),
                        seconds=const.PRODUCT_CREATE_RETRY_SECONDS,
                    )
                reason = self._shopee_product_creation_failure_reason(ex)
                _logger.warning(
                    'Shopee "%s": cannot create product %s, using the fallback: %s',
                    self.name, complex_code, ex,
                )
                raise OmniProductNotFound(self.env._(
                    'Shopee product %(code)s (SKU "%(sku)s") could not be created in Odoo: %(reason)s',
                    code=complex_code,
                    sku=sku,
                    reason=reason,
                )) from ex

        if hasattr(super(), '_try_get_odoo_product'):
            return super()._try_get_odoo_product(product_data, force_create=force_create)

        code = product_data.get('product_id') or product_data.get('product_code') or ''
        sku = product_data.get('reference') or product_data.get('sku') or ''
        product = self._omni_find_product(code, sku)
        if product:
            return product
        if self.fallback_product_id:
            return self.fallback_product_id
        raise OmniProductNotFound(self.env._("Product not found."))

    def _omni_prepare_order_vals(self, data: dict) -> dict:
        """Prepare order vals with shopee fulfillment type."""
        vals = super()._omni_prepare_order_vals(data)
        if self.channel == 'shopee':
            fulfillment_type = data.get('shopee_fulfillment_type')
            if fulfillment_type:
                vals['omni_shopee_fulfillment_type'] = fulfillment_type
        return vals

    def _omni_prepare_order_line_vals(self, line: dict, data: dict) -> dict:
        """Prepare order line vals, falling back gracefully and recording warnings."""
        if self.channel != 'shopee':
            return super()._omni_prepare_order_line_vals(line, data)

        prod_data = {
            'product_id': line.get('product_code') or line.get('product_id') or line.get('id') or '',
            'reference': line.get('sku') or line.get('reference') or '',
            'name': line.get('name') or '',
        }
        try:
            product = self._try_get_odoo_product(prod_data)
        except OmniProductNotFound as ex:
            if not self.fallback_product_id:
                raise
            product = self.fallback_product_id
            code = prod_data['product_id']
            sku = prod_data['reference']
            self._shopee_record_product_warning(
                code=code,
                reference=sku,
                name=prod_data['name'],
                reason=self._shopee_product_creation_failure_reason(ex),
            )

        code = line.get('product_code') or line.get('id') or ''
        sku = line.get('sku') or line.get('reference') or ''
        ref = sku or code or ''
        raw_name = line.get('name') or product.display_name or ''
        if product == self.fallback_product_id:
            line_name = f"[{ref}] {raw_name}" if ref else raw_name
        else:
            line_name = raw_name

        taxes = (
            product.taxes_id.filtered(lambda t: t.company_id == self.company_id)
            if product else self.env['account.tax']
        )
        return {
            'product_id': product.id,
            'name': line_name,
            'product_uom_qty': float(line.get('qty') or 1.0),
            'price_unit': float(line.get('price_unit') or 0.0),
            'tax_ids': [Command.set(taxes.ids)] if taxes else [Command.clear()],
            'omni_external_id': str(line.get('id') or '') if line.get('id') else False,
        }

    def _omni_post_create_order(self, order, data: dict) -> None:
        """Post chatter warning if any lines used the fallback product."""
        super()._omni_post_create_order(order, data)
        if self.channel != 'shopee':
            return
        cr = self.env.cr
        warnings = getattr(cr, '_shopee_product_warnings', {}).get(self.id, {})
        if not warnings:
            return
        items = Markup('').join(
            Markup('<li>%s</li>') % self.env._(
                'SKU: %(sku)s, name: %(name)s, Shopee code: %(code)s, reason: %(reason)s',
                sku=w['reference'] or '-',
                name=w['name'],
                code=w['code'],
                reason=w['reason'],
            )
            for w in warnings.values()
        )
        order.message_post(body=Markup('%s<ul>%s</ul>') % (
            self.env._(
                'These order lines use the fallback product because no Odoo product could be matched or '
                'created from Shopee. Fix the cause, then replace the product on the line.'
            ),
            items,
        ))
        cr._shopee_product_warnings[self.id] = {}

    def _omni_create_product(self, line: dict):
        """Auto-create Odoo product template, variants, and external mappings for Shopee item."""
        self.ensure_one()
        if self.channel != 'shopee':
            return super()._omni_create_product(line)

        complex_code = str(line.get('product_code') or line.get('product_id') or '')
        item_id, _model_id = split_product_code(complex_code)
        if item_id == 0:
            return None

        template_code = str(item_id)
        self._import_external_product(template_code, try_to_map=True, raise_error=True)

        if complex_code:
            product = self.env['product.product']._omni_from_external(self, complex_code)
            if product:
                return product

        sku = (line.get('sku') or line.get('reference') or '').strip()
        if sku:
            product = self.env['product.product'].search([
                ('default_code', '=', sku),
                ('company_id', 'in', [self.company_id.id, False]),
            ], limit=1)
            if product:
                return product

        template = self.env['product.template']._omni_from_external(self, template_code)
        if template:
            return template.product_variant_id or template.product_variant_ids[:1]
        return None

    def _import_external_product(self, template_ids, try_to_map=True, raise_error=True):
        """Import external product templates and variants from Shopee, returning mappings."""
        self.ensure_one()
        del try_to_map
        if not isinstance(template_ids, (list, tuple)):
            template_ids = [template_ids]
        template_ids = [str(x) for x in template_ids]

        ext_templates = self.env['omni.external.mapping']
        ext_variants = self.env['omni.external.mapping']

        adapter = self._omni_get_adapter()
        try:
            ext_templates_data, failed_ids, errors = adapter.get_product_templates(
                template_ids, raise_error=raise_error,
            )
        except Exception as ex:
            reraise_if_transient(self.env, ex)
            errors = [str(ex)]
            if raise_error:
                raise UserError(str(ex)) from ex
            return ext_templates, ext_variants, errors, template_ids

        for template_code, template_data in (ext_templates_data or {}).items():
            template_code = str(template_code)
            try:
                with self.env.cr.savepoint():
                    self.env.cr.flush()
                    tmpl_sku = (
                        template_data.get('sku') or template_data.get('external_reference') or ''
                    ).strip()
                    variants_list = template_data.get('variants') or []

                    # 1. Validate SKUs and conflicts
                    if variants_list:
                        for var in variants_list:
                            var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                            if not var_sku:
                                raise ValidationError(
                                    self.env._('missing the external reference for model %s', var.get('id'))
                                )
                            self._omni_check_reference_conflict(
                                'product.product', var_sku, parent_code=template_code
                            )
                    elif tmpl_sku:
                        self._omni_check_reference_conflict(
                            'product.product', tmpl_sku, parent_code=template_code
                        )

                    # 2. Attributes
                    tiers = template_data.get('_shopee_tier_variations') or template_data.get('tier_variation')
                    if tiers:
                        self._shopee_ensure_variant_attributes(tiers)

                    # 3. Find or Create template
                    template = self.env['product.template']._omni_from_external(self, template_code)
                    if not template:
                        if variants_list:
                            for var in variants_list:
                                v_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if v_sku:
                                    domain = [('default_code', '=', v_sku)]
                                    if self.company_id:
                                        domain.append(('company_id', 'in', [self.company_id.id, False]))
                                    p = self.env['product.product'].search(domain, limit=1)
                                    if p:
                                        template = p.product_tmpl_id
                                        break
                        elif tmpl_sku:
                            domain = [('default_code', '=', tmpl_sku)]
                            if self.company_id:
                                domain.append(('company_id', 'in', [self.company_id.id, False]))
                            p = self.env['product.product'].search(domain, limit=1)
                            if p:
                                template = p.product_tmpl_id

                    variant_map = {}
                    if variants_list:
                        attr_values_by_attr = {}
                        for var in variants_list:
                            for val_code in var.get('_attribute_value_ids', []):
                                val = self.env['product.attribute.value']._omni_from_external(self, val_code)
                                if val:
                                    attr_values_by_attr.setdefault(
                                        val.attribute_id, self.env['product.attribute.value']
                                    )
                                    attr_values_by_attr[val.attribute_id] |= val

                        attribute_lines = [
                            (0, 0, {
                                'attribute_id': attr.id,
                                'value_ids': [(6, 0, values.ids)],
                            })
                            for attr, values in attr_values_by_attr.items()
                        ]

                        if not template:
                            tmpl_vals = {
                                'name': template_data.get('name') or '',
                                'list_price': float(template_data.get('price') or 0.0),
                                'weight': float(template_data.get('weight') or 0.0),
                                'description_sale': template_data.get('description') or False,
                                'is_storable': True,
                                'attribute_line_ids': attribute_lines,
                            }
                            if self.company_id:
                                tmpl_vals['company_id'] = self.company_id.id
                            if self.shopee_default_categ_id:
                                tmpl_vals['categ_id'] = self.shopee_default_categ_id.id
                            template = self.env['product.template'].create(tmpl_vals)
                        else:
                            if not template.attribute_line_ids and attribute_lines:
                                template.write({'attribute_line_ids': attribute_lines})

                        for var in variants_list:
                            expected_val_ids = set()
                            for val_code in var.get('_attribute_value_ids', []):
                                val = self.env['product.attribute.value']._omni_from_external(self, val_code)
                                if val:
                                    expected_val_ids.add(val.id)

                            matched_var = None
                            for p in template.product_variant_ids:
                                p_val_ids = {
                                    ptav.product_attribute_value_id.id
                                    for ptav in p.product_template_attribute_value_ids
                                }
                                if p_val_ids == expected_val_ids:
                                    matched_var = p
                                    break

                            if not matched_var:
                                var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if var_sku:
                                    matched_var = template.product_variant_ids.filtered(
                                        lambda p: p.default_code == var_sku
                                    )[:1]

                            if matched_var:
                                var_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                model_price = float(var.get('price') or 0.0)
                                extra_price = model_price - template.list_price
                                matched_var.write({
                                    'default_code': var_sku,
                                    'omni_variant_extra_price': extra_price,
                                })
                                variant_map[str(var['id'])] = matched_var

                        # Unlink unused combinations so len(template.product_variant_ids) == len(variants_list)
                        unused_variants = template.product_variant_ids.filtered(lambda p: p not in variant_map.values())
                        if unused_variants:
                            try:
                                unused_variants.unlink()
                            except Exception:
                                unused_variants.write({'active': False})

                    else:
                        if not template:
                            tmpl_vals = {
                                'name': template_data.get('name') or '',
                                'default_code': tmpl_sku or False,
                                'list_price': float(template_data.get('price') or 0.0),
                                'weight': float(template_data.get('weight') or 0.0),
                                'description_sale': template_data.get('description') or False,
                                'is_storable': True,
                            }
                            if self.company_id:
                                tmpl_vals['company_id'] = self.company_id.id
                            if self.shopee_default_categ_id:
                                tmpl_vals['categ_id'] = self.shopee_default_categ_id.id
                            template = self.env['product.template'].create(tmpl_vals)
                        else:
                            if tmpl_sku and not template.default_code:
                                template.default_code = tmpl_sku
                            if (
                                tmpl_sku
                                and template.product_variant_id
                                and not template.product_variant_id.default_code
                            ):
                                template.product_variant_id.default_code = tmpl_sku

                    # Cover image
                    image_urls = template_data.get('_shopee_image_urls') or []
                    if image_urls and not template.image_1920:
                        try:
                            img_b64 = adapter.get_image_data(image_urls[0])
                            if img_b64:
                                template.image_1920 = (
                                    img_b64.decode('ascii') if isinstance(img_b64, bytes) else str(img_b64)
                                )
                        except Exception as img_err:
                            _logger.info('Shopee "%s": failed to download image: %s', self.name, img_err)

                    # Template mapping
                    tmpl_sku = (
                        template.default_code
                        or (template.product_variant_id and template.product_variant_id.default_code)
                        or False
                    )
                    tmpl_mapping = template._omni_create_mapping(
                        self,
                        code=template_code,
                        name=template.name,
                        reference=tmpl_sku,
                    )
                    ext_templates |= tmpl_mapping

                    # Variant mappings
                    if variants_list:
                        for var in variants_list:
                            v_code = str(var['id'])
                            p = variant_map.get(v_code)
                            if not p:
                                v_sku = (var.get('sku') or var.get('external_reference') or '').strip()
                                if v_sku:
                                    p = template.product_variant_ids.filtered(lambda x: x.default_code == v_sku)[:1]
                            if p:
                                v_mapping = p._omni_create_mapping(
                                    self,
                                    code=v_code,
                                    name=p.display_name,
                                    reference=p.default_code,
                                    parent=tmpl_mapping,
                                )
                                ext_variants |= v_mapping
                    else:
                        v_code = f"{template_code}-0"
                        simple_prod = template.product_variant_id or template.product_variant_ids[:1]
                        if simple_prod:
                            v_mapping = simple_prod._omni_create_mapping(
                                self,
                                code=v_code,
                                name=simple_prod.display_name,
                                reference=simple_prod.default_code,
                                parent=tmpl_mapping,
                            )
                            ext_variants |= v_mapping

            except Exception as ex:
                reraise_if_transient(self.env, ex)
                failed_ids.append(template_code)
                errors.append(str(ex))
                if raise_error:
                    raise

        if errors and raise_error:
            raise UserError("\n".join(errors))

        return ext_templates, ext_variants, errors, list(set(failed_ids))

    def action_shopee_import_products(self):
        """Enqueue background job to import products from Shopee."""
        self.ensure_one()
        identity = f"omni-shopee-import-products-{self.id}"
        self.with_company(self.company_id).with_delay(
            channel="root.shopee",
            identity_key=identity,
        )._shopee_import_products_job()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': self.env._('Product Import Enqueued'),
                'message': self.env._('Shopee product import job has been enqueued.'),
                'type': 'success',
                'sticky': False,
            },
        }

    def _shopee_import_products_job(self):
        """Parent job: fetch template IDs from Shopee and fan out to page jobs."""
        self.ensure_one()
        adapter = self._omni_get_adapter()
        template_ids = adapter.get_product_template_ids()
        if not template_ids:
            return
        page_size = const.ITEM_CHUNK_SIZE
        for page_no, i in enumerate(range(0, len(template_ids), page_size), start=1):
            chunk = template_ids[i:i + page_size]
            identity = f"omni-shopee-import-products-{self.id}-page-{page_no}"
            self.with_company(self.company_id).with_delay(
                channel="root.shopee",
                identity_key=identity,
            )._shopee_import_products_page_job(page_no, chunk)

    def _shopee_import_products_page_job(self, page_no, chunk):
        """Page job: import one chunk of product templates."""
        del page_no
        self.ensure_one()
        self._import_external_product(chunk, try_to_map=True, raise_error=True)
