from odoo import http
from odoo.http import request
import logging

from ..models.dd import DataDog

_logger = logging.getLogger(__name__)

class TabbyController(http.Controller):
    @http.route('/payment/tabby/webhook', type='http', auth='public', methods=['POST'], csrf=False)
    def tabby_webhook(self):
        data = request.get_json_data()
        _logger.info("Received Tabby webhook: payment %s, status %s", data.get('id'), data.get('status'))
        response = self._process_webhook_payload(data)
        status_code = 200 if isinstance(response, dict) and response.get('status') == 'success' else 400
        return request.make_json_response(response or {'status': 'error'}, status=status_code)

    @http.route('/payment/tabby/cancel', type='http', auth='public', methods=['GET'], csrf=False, website=True)
    def tabby_cancel(self, **kwargs):
        """ Handle the customer return after a cancelled payment. """
        return self._process_unpaid_return('cancel', kwargs)

    @http.route('/payment/tabby/failure', type='http', auth='public', methods=['GET'], csrf=False, website=True)
    def tabby_failure(self, **kwargs):
        """ Handle the customer return after a rejected payment. """
        return self._process_unpaid_return('failure', kwargs)

    def _process_unpaid_return(self, result, data):
        reference = data.get('payment_id')

        if not reference:
            DataDog.ddlog(request.env, 'error', f'Tabby {result} redirect without payment_id', data=data);
            return request.redirect('/shop')

        tx_sudo = request.env['payment.transaction'].sudo().search([('provider_reference', '=', reference)], limit=1)
        if not tx_sudo:
            DataDog.ddlog(request.env, 'error', f'No transaction found on {result} redirect', data=data);
            return request.redirect('/shop')

        # Anyone can open this link: check the payment status first
        if tx_sudo.state in ('draft', 'pending'):
            tx_sudo._tabby_update_payment_status()
        if tx_sudo.state in ('authorized', 'done'):
            return request.redirect('/shop/payment/validate')

        # Tabby may still answer CREATED right after a cancel. If the customer pays later,
        # the webhook or the success redirect restores the canceled transaction.
        if tx_sudo.state in ('draft', 'pending'):
            tx_sudo._set_canceled("Payment was not completed by the customer via Tabby.")

        for order in tx_sudo.sale_order_ids.filtered(lambda o: o.state in ('draft', 'sent')):
            # An old link must not replace a newer payment or a newer cart
            if order.get_portal_last_transaction() != tx_sudo or request.session.get('sale_order_id') not in (None, False, order.id):
                continue
            request.session['sale_order_id'] = order.id
            if order.state == 'sent':
                order.action_draft()
            # select the Tabby payment method again
            request.session['payment_last_chosen_provider_id'] = tx_sudo.provider_id.id

        return request.redirect('/shop/payment')

    @http.route('/payment/tabby/success', type='http', auth='public', methods=['GET'], csrf=False, website=True)
    def tabby_success(self, **kwargs):
        """ Handle Tabby payment success notifications. """
        reference = kwargs.get('payment_id')

        if not reference:
            DataDog.ddlog(request.env, 'error', 'Tabby success redirect without payment_id', data=kwargs);
            return request.redirect('/shop')

        tx_sudo = request.env['payment.transaction'].sudo().search([('provider_reference', '=', reference)], limit=1)
        if not tx_sudo:
            DataDog.ddlog(request.env, 'error', 'No transaction found on success redirect', data=kwargs);
            return request.redirect('/shop')

        if tx_sudo._tabby_is_open():
            tx_sudo._tabby_update_payment_status()

        return request.redirect('/shop/payment/validate')

    def _process_webhook_payload(self, webhook):
        """ Handle Tabby webhook notifications. """

        log_data = {
            'payment.id': webhook.get('id'),
            'order.reference_id': (webhook.get('order') or {}).get('reference_id'),
            'body': webhook,
        }
        DataDog.ddlog(request.env, 'info', 'webhook received', data=log_data)

        reference = webhook.get('id')

        if not reference:
            return {"status": "error", "message": "Missing id"}

        tx_sudo = request.env['payment.transaction'].sudo().search([('provider_reference', '=', reference)], limit=1)
        if not tx_sudo:
            DataDog.ddlog(request.env, 'error', 'No transaction found for webhook', data=log_data);
            return {"status": "error", "message": "Transaction not found"}

        if tx_sudo._tabby_is_open():
            tx_sudo._tabby_update_payment_status()

        return {"status": "success"}

