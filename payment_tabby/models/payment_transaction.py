import logging
from . import api as TabbyAPI
from datetime import datetime, timedelta
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError
from werkzeug.urls import url_decode, url_parse
from .. import const

_logger = logging.getLogger(__name__)

class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    def _get_specific_processing_values(self, processing_values):
        """Create Tabby session during RPC processing so ValidationError renders cleanly on checkout."""
        res = super()._get_specific_processing_values(processing_values)
        if self.provider_code != 'tabby':
            return res

        session = self._tabby_create_session(processing_values)

        if isinstance(session, dict) and session.get('status') == 'created':
            installments = session.get('configuration', {}).get('available_products', {}).get('installments') or []
            if installments and installments[0].get('web_url'):
                self.provider_reference = session.get('payment', {}).get('id')
                self._set_pending()
                # Pass web_url to _get_specific_rendering_values via processing_values
                res['tabby_web_url'] = installments[0]['web_url']
                return res
            error_msg = _("Tabby did not return a valid checkout URL. Please try again or choose another payment method.")
        else:
            error_msg = self._get_tabby_session_error_message(session)

        self._set_error(error_msg)
        self.env.cr.commit()
        raise ValidationError(error_msg)

    def _get_specific_rendering_values(self, processing_values):
        """Return Tabby redirect URL for template rendering."""
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'tabby':
            return res

        web_url = processing_values.get('tabby_web_url')
        if web_url:
            parsed_url = url_parse(web_url)
            res['is_available'] = True
            res['api_url'] = web_url
            res['params'] = url_decode(parsed_url.query)
        return res

    def _get_tabby_session_error_message(self, session):
        """Map Tabby error JSON to a user-friendly checkout error message."""
        if not isinstance(session, dict):
            return _("Unable to connect to Tabby at the moment. Please try again or use an alternative payment method.")

        error_type = str(session.get('errorType') or '').lower()
        error_detail = session.get('error') or session.get('message') or ''
        status_code = session.get('status_code') or session.get('code')

        # Handle 401 / unauthorized API credentials
        if (
            status_code in (401, 403)
            or error_type in ('unauthorized', 'forbidden')
            or 'unauthorized' in str(error_detail).lower()
        ):
            return _("Tabby payment configuration error (authentication failed). Please contact the store administrator.")

        # Handle customer credit / eligibility rejection
        if session.get('status') == 'rejected' or error_type == 'rejected':
            return _("Sorry, Tabby is unable to approve this purchase. Please use an alternative payment method for your order.")

        # Surface Tabby's error text if available, otherwise fall back to a generic message
        if isinstance(error_detail, str) and error_detail.strip():
            return _("Tabby error: %s", error_detail.strip())

        return _("Sorry, Tabby is unable to approve this purchase. Please use an alternative payment method for your order.")

    def _tabby_create_session(self, processing_values):
        """ Call Tabby API to create payment session. """
        api = TabbyAPI.TabbyAPI(provider=self.provider_id, transaction=self)
        return api.createSession(self._get_tabby_session_data(processing_values))

    def _get_tabby_session_data(self, processing_values):
        """ Prepare data for Tabby session creation. """
        order = self.sale_order_ids[:1]
        lang = self.env.context.get('lang')[:2]
        return {
            'lang': lang if lang in ['en', 'ar'] else 'en',
            'merchant_code': self.provider_id.get_merchant_code_from_currency(order.currency_id.name),
            'merchant_urls': self.provider_id._get_merchant_urls(),
            'payment': self.get_payment_object(order),
        }

    def get_payment_object(self, order):
        """ Prepare payment object for Tabby API. """
        return {
            # Less than the order total for a down payment
            'amount': self.format(order.currency_id, self.amount),
            'currency': order.currency_id.name,
            'description': "Sales order #%s" % order.name,
            'order': self.get_order_object(),
            'buyer': self.get_buyer_object(order),
            'shipping_address': self.get_shipping_address_object(order),
            'buyer_history': self.get_buyer_history_object(order),
            'order_history': self.get_order_history_object(order),
            'meta': {
                'tabby_plugin_platform': 'Odoo',
                'tabby_plugin_version': self.provider_id.get_plugin_version(),
                'txref': str(self.reference),
            }
        }

    def get_buyer_object(self, order):
        return {
            'email': order.partner_id.email,
            'name': order.partner_id.name,
            # Odoo 19 has no mobile field
            'phone': order.partner_id.phone or getattr(order.partner_id, 'mobile', False),
        }

    def get_shipping_address_object(self, order):
        shipping = order.partner_shipping_id
        return {
            'address': " ".join(filter(None, [shipping.street, shipping.street2])),
            'city': str(shipping.city),
            'zip': str(shipping.zip or ''),
        }

    def get_buyer_history_object(self, order):
        return {
            'registered_since': order.partner_id.create_date.isoformat(timespec='seconds') + "Z",
            'loyalty_level': self.get_customer_loyality_level(order),
        }

    def get_sale_order_contacts(self, order):
        partners = (
            order.partner_id |
            order.partner_invoice_id |
            order.partner_shipping_id
        ).filtered(lambda p: p)

        phones = list(set(filter(None, partners.mapped('phone'))))

        emails = list(set(filter(None, partners.mapped('email'))))

        return phones + emails

    def get_customer_loyality_level(self, order):
        contacts = self.get_sale_order_contacts(order)

        return self.env['sale.order'].search_count([
            ('state', 'in', ['sale', 'done']),
            '|',
            ('partner_id.email', 'in', contacts),
            ('partner_id.phone', 'in', contacts),
        ])

    def get_order_history_object(self, order):
        contacts = self.get_sale_order_contacts(order)
        domain = [
            ('state', 'in', list(const.ORDER_STATE_MAP.keys())),
            '|',
            ('partner_id.email', 'in', contacts),
            ('partner_id.phone', 'in', contacts),
        ]

        ho = self.env['sale.order'].search(domain, limit=10, order='date_order desc')

        return [self.get_order_history_order_object(o) for o in ho if const.ORDER_STATE_MAP.get(o.state)]

    def get_order_history_order_object(self, order):
        transaction = order.get_portal_last_transaction()
        provider_name = transaction.provider_id.name if transaction else "cod"
        return {
            'amount': self.format(order.currency_id, order.amount_total),
            'payment_method': transaction.payment_method_id.name if transaction.payment_method_id else provider_name,
            'purchased_at': order.date_order.isoformat(timespec='seconds') + "Z",
            'status': const.ORDER_STATE_MAP.get(order.state),
            'buyer': self.get_buyer_object(order),
            'shipping_address': self.get_shipping_address_object(order),
            'items': self.get_order_history_order_items_object(order),
        }
    def get_order_history_order_items_object(self, order):
        return [self.get_order_history_order_item_object(line) for line in order.order_line if line.product_id and not line.is_delivery]

    def get_order_history_order_item_object(self, line):
        return {
            'quantity': int(line.product_uom_qty),
            'title': line.product_id.name,
            'unit_price': self._get_tabby_item_unit_price(line),
            'reference_id': self._get_tabby_item_reference_id(line),
            'ordered': int(line.product_uom_qty),
            'captured': int(line.qty_invoiced),
            'shipped': int(line.qty_delivered) if hasattr(line, 'qty_delivered') else 0,
            'refunded': int(sum(
                inv_line.quantity
                for inv_line in line.invoice_lines
                if inv_line.move_id.move_type == 'out_refund' and inv_line.move_id.state == 'posted'
            )),
        }

    def _get_tabby_item_unit_price(self, line):
        return self.format(
                line.order_id.currency_id,
                line.price_total / line.product_uom_qty if line.product_uom_qty else 0.0
            )

    def _get_tabby_item_reference_id(self, line):
        return line.product_id.default_code or str(line.product_id.id)

    def get_order_object(self):
        """ Prepare order object for Tabby API. """
        order = self.sale_order_ids[:1]
        if (not order):
            return {}
        return {
            'reference_id': str(order.name),
            'shipping_amount': str(self.get_shipping_amount(order)),
            'discount_amount': str(self.get_discount_amount(order)),
            'tax_amount': str(order.amount_tax),
            'items': self.get_order_items(order),
        }
    def get_shipping_amount(self, order):
        delivery_line = order.order_line.filtered(lambda l: l.is_delivery)
        if delivery_line:
            # price_total includes all applied taxes
            return sum(delivery_line.mapped('price_total'))
        return 0.0

    def get_discount_amount(self, order):
        total_discount = 0.0
        for line in order.order_line:
            # Calculate: (Unit Price * Quantity) - Subtotal
            # This gives the raw discount amount before taxes
            line_discount = (line.price_unit * line.product_uom_qty) - line.price_subtotal
            total_discount += line_discount
        return total_discount

    def get_order_items(self, order):
        """ Prepare order items for Tabby API. """
        items = []
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        for line in order.order_line:
            if not line.product_id or line.is_delivery:
                continue
            item = {
                'title': line.name,
                'quantity': int(line.product_uom_qty),
                'unit_price': self._get_tabby_item_unit_price(line),
                'reference_id': self._get_tabby_item_reference_id(line),
                'brand': self._get_tabby_item_brand_name(line),
                'description': line.name,
                'image_url': f"{base_url}/web/image?model=product.product&id={line.product_id.id}&field=image_1920",
                'product_url': f"{base_url}/{line.product_id.website_url}",
                'category': str(line.product_id.categ_id.name or 'Uncategorized'),
            }
            items.append(item)
        return items

    def _get_tabby_item_brand_name(self, line_item):
        # Default to None
        brand_name = None

        # Ensure the line item contains a valid product reference
        if line_item.product_id:
            product = line_item.product_id
            # -------------------------------------------------------------
            # METHOD 1: Community / Custom Module Field (e.g., brand_id)
            # -------------------------------------------------------------
            if hasattr(product, 'brand_id') and product.brand_id:
                brand_name = product.brand_id.name
            # -------------------------------------------------------------
            # METHOD 2: Odoo Studio Custom Field (e.g., x_studio_brand)
            # -------------------------------------------------------------
            elif hasattr(product, 'x_studio_brand') and product.x_studio_brand:
                brand_name = product.x_studio_brand.name
            # -------------------------------------------------------------
            # METHOD 3: Native Odoo Product Attributes (Attribute named 'Brand')
            # Works in 17, 18, and 19 via product's template attribute lines
            # -------------------------------------------------------------
            elif hasattr(product, 'attribute_line_ids'):
                # Filter attribute lines looking for an attribute named 'Brand' (case-insensitive)
                brand_line = product.attribute_line_ids.filtered(
                    lambda l: l.attribute_id.name and l.attribute_id.name.strip().lower() == 'brand'
                )
                # Extract the associated value assigned to this specific variant
                if brand_line and brand_line.value_ids:
                    brand_name = brand_line.value_ids[0].name

        return brand_name

    def _send_capture_request(self, amount_to_capture=None):
        """ Override of `payment` to send a capture request to Tabby. """
        self.ensure_one()
        if amount_to_capture is not None:
            capture_tx = super()._send_capture_request(amount_to_capture=amount_to_capture)
        else:
            capture_tx = super()._send_capture_request()

        if self.provider_code != 'tabby':
            return capture_tx

        target_tx = capture_tx or self
        tabby_payment_id = (
            target_tx.source_transaction_id.provider_reference
            if target_tx.source_transaction_id
            else target_tx.provider_reference
        )
        if not tabby_payment_id:
            raise ValidationError(_("No Tabby payment ID found for this transaction."))

        api = TabbyAPI.TabbyAPI(provider=target_tx.provider_id, transaction=target_tx)
        response = api.capture(
            tabby_payment_id,
            target_tx._get_tabby_capture_data(amount_to_capture),
        )

        self._tabby_check_response(response)
        target_tx._apply_updates({'type': 'capture', 'response': response})
        return capture_tx

    def _get_tabby_capture_data(self, amount_to_capture=None):
        if self.reference != self.source_transaction_id.reference:
            return {
                'amount': str(round(amount_to_capture if amount_to_capture is not None else self.amount, self.currency_id.decimal_places)),
                'reference_id': str(self.reference),
            }
        order = self.source_transaction_id.sale_order_ids[:1]
        return {
            'amount': str(round(self.amount, self.currency_id.decimal_places)),
            'tax_amount': str(order.amount_tax),
            'shipping_amount': str(self.get_shipping_amount(order)),
            'reference_id': str(self.reference),
            'items': [
                {
                    'title': line.display_name,
                    'description': line.name,
                    'quantity': int(line.product_uom_qty),
                    'unit_price': self._get_tabby_item_unit_price(line),
                    'reference_id': self._get_tabby_item_reference_id(line)
                } for line in order.order_line if line.product_id and not line.is_delivery
            ]
        }

    def _send_refund_request(self, amount_to_refund=None):
        """ Override of `payment` to send a refund request to Tabby. """
        self.ensure_one()
        if amount_to_refund is not None:
            refund_tx = super()._send_refund_request(amount_to_refund=amount_to_refund)
        else:
            refund_tx = super()._send_refund_request()

        if self.provider_code != 'tabby':
            return refund_tx

        target_tx = refund_tx or self
        auth_txn = target_tx.source_transaction_id
        while auth_txn.source_transaction_id:
            auth_txn = auth_txn.source_transaction_id

        if not auth_txn.provider_reference:
            raise ValidationError(_("No Tabby payment ID found for this transaction."))

        refund_amount = abs(amount_to_refund if amount_to_refund is not None else target_tx.amount)

        api = TabbyAPI.TabbyAPI(provider=target_tx.provider_id, transaction=target_tx)
        response = api.refund(
            auth_txn.provider_reference,
            {
                'amount': str(refund_amount),
                'reason': f"Refund transaction {target_tx.reference}",
                'reference_id': str(target_tx.reference),
            }
        )

        self._tabby_check_response(response)
        target_tx._apply_updates({'type': 'refund', 'response': response})
        return refund_tx

    def _send_void_request(self, amount_to_void=None):
        """ Override of `payment` to send a void request to Tabby. """
        self.ensure_one()
        if amount_to_void is not None:
            void_tx = super()._send_void_request(amount_to_void=amount_to_void)
        else:
            void_tx = super()._send_void_request()

        if self.provider_code != 'tabby':
            return void_tx

        target_tx = void_tx or self
        tabby_payment_id = target_tx.source_transaction_id.provider_reference or self.provider_reference
        if not tabby_payment_id:
            raise ValidationError(_("No Tabby payment ID found for this transaction."))

        api = TabbyAPI.TabbyAPI(provider=target_tx.provider_id, transaction=target_tx)
        response = api.close(tabby_payment_id)

        self._tabby_check_response(response)
        target_tx._apply_updates({'type': 'void', 'response': response})
        return void_tx

    @api.model
    def _tabby_check_response(self, response):
        if response.get('status') == 'error':
            raise ValidationError(_("Tabby error: %s", response.get('error') or response.get('message') or ''))

    def _tabby_check_amount(self, operation):
        """ For a used reference_id Tabby returns the first capture or refund, whatever amount is sent. """
        if self.currency_id.compare_amounts(float(operation.get('amount') or 0), abs(self.amount)) != 0:
            raise ValidationError(_("Tabby already processed %s with this reference. Check the payment in the Tabby merchant dashboard.", operation.get('amount')))

    def _tabby_update_payment_status(self):
        """ Retrieve payment status from Tabby API. """
        self.ensure_one()
        api = TabbyAPI.TabbyAPI(provider=self.provider_id, transaction=self)
        payment = api.get_payment(self.provider_reference)

        payload = {'type': 'update', 'response': payment}
        if hasattr(self, '_process'):
            return self._process('tabby', payload)
        else:
            return self._apply_updates(payload)

    def _extract_amount_data(self, data):
        """ Override of `payment` to extract Tabby payment data. """
        if self.provider_code != 'tabby':
            return super()._extract_amount_data(data)

        if data.get('type') == 'void':
            return None

        payment = data.get('response')

        amount = {
            'currency_code': payment.get('currency', None),
            'amount': float(payment.get('amount') or 0),
        }

        if not amount.get('currency_code'):
            return None

        if data.get('type') == 'refund':
            refunds = [r for r in payment.get('refunds', []) if r.get('reference_id') == self.reference]

            if not refunds:
                return None

            amount['amount'] = float(refunds[0].get('amount'))
        elif data.get('type') == 'capture':
            captures = [c for c in payment.get('captures', []) if c.get('reference_id') == self.reference]
            if not captures:
                return None
            amount['amount'] = float(captures[0].get('amount'))

        return amount

    def _extract_reference(self, provider_code, payment_data):
        if provider_code != 'tabby':
            return super()._extract_reference(provider_code, payment_data)

        return (
            payment_data.get('reference')
            or payment_data.get('response', {}).get('meta', {}).get('txref')
        )

    def _process_notification_data(self, notification_data):
        """Odoo 17 & 18 hook: delegates to `_apply_updates`."""
        super()._process_notification_data(notification_data)
        if self.provider_code != 'tabby':
            return
        self._apply_updates(notification_data)

    def _apply_updates(self, payment_data):
        """Override of `payment' to update the transaction based on the payment data."""
        if self.provider_code != 'tabby':
            if hasattr(super(), '_apply_updates'):
                return super()._apply_updates(payment_data)
            return

        payment = payment_data.get('response') or {}
        req_type = payment_data.get('type')

        if req_type == 'void':
            if payment.get('status') == 'CLOSED':
                self._set_canceled();
                self.env.ref('payment.cron_post_process_payment_tx')._trigger()
            else:
                self._set_error(_("Tabby void request failed (status: %s).", payment.get('status')))
            return

        if req_type == 'refund':
            if len(payment.get('refunds', [])):
                refunds = [
                    r for r in payment.get('refunds', [])
                    if r.get('reference_id') == self.reference
                ]
                if not refunds:
                    self._set_error(_("Tabby refund response did not match reference %s.", self.reference))
                    return
                self._tabby_check_amount(refunds[0])
                self.provider_reference = refunds[0].get('id')
                self._set_done()
                self.env.ref('payment.cron_post_process_payment_tx')._trigger()
                return

        if req_type == 'capture':
            if len(payment.get('captures', [])):
                captures = [
                    c for c in payment.get('captures', [])
                    if c.get('reference_id') == self.reference
                ]
                if not captures:
                    self._set_error(_("Tabby capture response did not match reference %s.", self.reference))
                    return
                self._tabby_check_amount(captures[0])
                if not self.provider_reference:
                    self.provider_reference = captures[0].get('id')
                self._set_done()
                self.env.ref('payment.cron_post_process_payment_tx')._trigger()
                return

        status = payment.get('status')
        if status == 'error':
            _logger.error('Transaction %s not changed due to Tabby API error response.', self.reference)
            return
        if status == 'CREATED':
            if self.state == 'draft':
                self._set_pending()
                _logger.info('Transaction %s marked as pending.', self.reference)
        elif status == 'AUTHORIZED':
            # 'cancel': the customer left the Tabby page, then came back to it and paid
            if self.state in ['draft', 'pending', 'cancel']:
                self._set_authorized(extra_allowed_states=('cancel',))
                _logger.info('Transaction %s marked as authorized.', self.reference)
                self.env.ref('payment.cron_post_process_payment_tx')._trigger()
            # A capture that failed before is sent again: reference_id makes it idempotent
            if req_type == 'update' and self.state == 'authorized' and not self.provider_id.capture_manually:
                try:
                    self._send_capture_request()
                except ValidationError as e:
                    _logger.error('Capture of transaction %s failed, the cron will retry: %s', self.reference, e)
        elif status == 'CLOSED':
            self._tabby_apply_closed(payment)
        elif status == 'REJECTED':
            error_msg = _("Sorry, Tabby is unable to approve this purchase. Please use an alternative payment method for your order.")
            self._set_error(error_msg)
            _logger.info('Transaction %s marked as rejected.', self.reference)
        elif status == 'EXPIRED':
            error_msg = _("Your Tabby payment transaction has expired.")
            self._set_error(error_msg)
            _logger.info('Transaction %s marked as expired.', self.reference)
        else:
            self._set_error(_("Received unknown payment status from Tabby: %s", status))
            _logger.error('Transaction %s marked as error due to unknown status: %s', self.reference, status)
        return True

    def _tabby_apply_closed(self, payment):
        """ CLOSED means paid only if the payment was captured: a cancelled payment is CLOSED too. """
        captured = sum(float(c.get('amount') or 0) for c in payment.get('captures') or [])
        if self.currency_id.is_zero(captured):
            self._set_canceled(_("The payment was cancelled in Tabby."))
        elif self.currency_id.compare_amounts(captured, float(payment.get('amount') or 0)) < 0:
            self._set_error(_("Tabby closed the payment after a partial capture of %s.", captured))
        else:
            self._set_done(extra_allowed_states=('cancel',))
        _logger.info('Transaction %s is closed in Tabby, new state: %s.', self.reference, self.state)
        self.env.ref('payment.cron_post_process_payment_tx')._trigger()

    def _post_process(self):
        self._tabby_lock()
        return super()._post_process()

    def _finalize_post_processing(self):
        """ Same as _post_process, for Odoo 17. """
        self._tabby_lock()
        return super()._finalize_post_processing()

    def _tabby_lock(self):
        """ Let only one process confirm the order: the cron or /payment/status.

        The other one gets a database error before it changes anything, and Odoo tries again later.
        """
        tabby_txs = self.filtered(lambda tx: tx.provider_code == 'tabby')
        if tabby_txs:
            self.env.cr.execute(
                'SELECT id FROM payment_transaction WHERE id IN %s FOR NO KEY UPDATE NOWAIT',
                [tuple(tabby_txs.ids)], log_exceptions=False,
            )

    def _tabby_is_open(self):
        """ Whether Tabby may still change the state of the transaction. """
        self.ensure_one()
        # Partial captures made in Odoo update the transaction themselves
        return self.state in ('draft', 'pending', 'cancel') or (
            self.state == 'authorized'
            and not self.child_transaction_ids.filtered(lambda child: child.state in ('draft', 'done'))
        )

    @api.model
    def _cron_tabby_check_pending(self):
        # An unpaid payment usually expires within 35 minutes, the longest expiry time is 24 hours
        time_limit = fields.Datetime.now() - timedelta(hours=25)
        txs = self.search([
            ('provider_code', '=', 'tabby'),
            ('provider_reference', '!=', False),
            ('source_transaction_id', '=', False),
            ('state', 'in', ['draft', 'pending', 'authorized']),
            ('create_date', '>=', time_limit)
        ]).filtered(lambda tx: tx._tabby_is_open())

        _logger.info('Tabby cron. Total transactions: %s', len(txs))

        for tx in txs:
            try:
                tx._tabby_update_payment_status()
                self.env.cr.commit()
            except Exception as e:
                self.env.cr.rollback()
                _logger.exception('Tabby cron failed for transaction %s: %s', tx.reference, e)

    def format(self, currency, amount):
        return f"{amount:.{currency.decimal_places}f}"
