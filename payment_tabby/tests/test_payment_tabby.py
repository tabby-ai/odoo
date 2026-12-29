from unittest.mock import patch

import requests
from psycopg2 import OperationalError
from psycopg2.errors import LockNotAvailable

from odoo.exceptions import ValidationError
from odoo.http import root
from odoo.tests import tagged
from odoo.addons.payment.models.payment_transaction import PaymentTransaction
from odoo.addons.payment.tests.common import PaymentCommon
from odoo.addons.payment.tests.http_common import PaymentHttpCommon

from ..models.api import TabbyAPI
from ..models.dd import DataDog

PAYMENT_ID = '01a00000-0000-7000-8000-000000000001'


class TabbyCommon(PaymentCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.aed = cls._enable_currency('AED')
        with patch.object(TabbyAPI, '_request', return_value=[]):
            cls.tabby = cls._prepare_provider('tabby', update_values={
                'tabby_public_key': 'pk_test_00000000-0000-0000-0000-000000000000',
                'tabby_secret_key': 'sk_test_00000000-0000-0000-0000-000000000000',
            })
        cls.provider = cls.tabby
        cls.currency = cls.aed
        cls.amount = 100.0
        cls.payment_method = cls.env.ref('payment_tabby.payment_method_tabby_installments')
        cls.payment_method_id = cls.payment_method.id

    def setUp(self):
        super().setUp()
        self.calls = []
        self.payment = self._payment('CREATED')
        self.api_errors = {}
        for target, name, new in (
            (TabbyAPI, '_request', self._tabby_request),
            (DataDog, 'ddlog', lambda *args, **kwargs: None),
        ):
            patcher = patch.object(target, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The cron commits after each transaction
        patcher = patch.object(self.env.cr, 'commit', lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _payment(self, status, captures=(), refunds=()):
        return {
            'id': PAYMENT_ID, 'status': status, 'amount': '100.00', 'currency': 'AED',
            'captures': [{'id': f'c{i}', 'amount': a, 'reference_id': r} for i, (a, r) in enumerate(captures)],
            'refunds': [{'id': f'r{i}', 'amount': a, 'reference_id': r} for i, (a, r) in enumerate(refunds)],
        }

    def _tabby_request(self, method, endpoint, data=None, **kwargs):
        """ Tabby in memory: one payment, idempotent by reference_id. """
        action = endpoint.split('/')[-1] if method == 'POST' else 'get'
        self.calls.append((action, data))
        if action in self.api_errors:
            return {'status': 'error', 'error': self.api_errors[action]}
        payment = self.payment
        if action == 'captures' and payment['status'] != 'AUTHORIZED':
            return {'status': 'error', 'error': 'could not capture not authorized payments'}
        rows = {'captures': payment['captures'], 'refunds': payment['refunds']}.get(action)
        if rows is not None and data['reference_id'] not in [r['reference_id'] for r in rows]:
            rows.append({'id': f'{action}{len(rows)}', 'amount': data['amount'], 'reference_id': data['reference_id']})
        if action == 'close' or sum(float(c['amount']) for c in payment['captures']) >= 100:
            payment['status'] = 'CLOSED'
        return payment

    def _tabby_tx(self, state='pending', **values):
        return self._create_transaction('redirect', state=state, provider_reference=PAYMENT_ID, **values)

    def _count(self, action):
        return len([c for c in self.calls if c[0] == action])


@tagged('post_install', '-at_install')
class TestTabbyStatus(TabbyCommon):

    def _update(self, tx):
        tx._tabby_update_payment_status()
        return tx.state

    def test_authorized_is_captured(self):
        self.payment = self._payment('AUTHORIZED')
        self.assertEqual(self._update(self._tabby_tx()), 'done')
        self.assertEqual(self._count('captures'), 1)

    def test_authorized_manual_capture(self):
        self.tabby.capture_manually = True
        self.payment = self._payment('AUTHORIZED')
        with patch.object(type(self.env['ir.cron']), '_trigger') as trigger:
            self.assertEqual(self._update(self._tabby_tx()), 'authorized')
        self.assertTrue(trigger.called)
        self.assertEqual(self._count('captures'), 0)

    def test_order_is_confirmed_by_one_process(self):
        tx = self._tabby_tx('done')
        name = '_post_process' if hasattr(PaymentTransaction, '_post_process') else '_finalize_post_processing'
        with patch.object(type(tx), '_tabby_lock', side_effect=LockNotAvailable):
            with self.assertRaises(OperationalError):
                getattr(tx, name)()
        self.assertFalse(tx.is_post_processed)
        with patch.object(type(tx), '_tabby_lock', autospec=True, side_effect=type(tx)._tabby_lock) as lock:
            getattr(tx, name)()
        self.assertTrue(lock.called)

    def test_closed_by_tabby_auto_capture(self):
        self.payment = self._payment('CLOSED', captures=[('100.00', '')])
        self.assertEqual(self._update(self._tabby_tx()), 'done')

    def test_closed_without_capture_is_not_paid(self):
        self.payment = self._payment('CLOSED')
        self.assertEqual(self._update(self._tabby_tx()), 'cancel')

    def test_closed_after_partial_capture_is_not_paid(self):
        self.payment = self._payment('CLOSED', captures=[('40.00', '')])
        self.assertEqual(self._update(self._tabby_tx()), 'error')

    def test_closed_and_refunded_stays_paid(self):
        self.payment = self._payment('CLOSED', captures=[('100.00', '')], refunds=[('100.00', 'x')])
        self.assertEqual(self._update(self._tabby_tx()), 'done')

    def test_paid_after_cancel(self):
        self.payment = self._payment('AUTHORIZED')
        self.assertEqual(self._update(self._tabby_tx('cancel')), 'done')

    def test_api_error_changes_nothing(self):
        self.api_errors['get'] = 'unavailable'
        self.assertEqual(self._update(self._tabby_tx()), 'pending')

    def test_failed_capture_is_retried_by_cron(self):
        tx = self._tabby_tx()
        self.payment = self._payment('AUTHORIZED')
        self.api_errors['captures'] = 'unavailable'
        self.env['payment.transaction']._cron_tabby_check_pending()
        self.assertEqual(tx.state, 'authorized')
        self.api_errors.clear()
        self.env['payment.transaction']._cron_tabby_check_pending()
        self.assertEqual(tx.state, 'done')

    def test_manual_capture_after_tabby_auto_capture(self):
        self.tabby.capture_manually = True
        tx = self._tabby_tx('authorized')
        self.payment = self._payment('CLOSED', captures=[('100.00', '')])
        try:
            (getattr(tx, '_capture', None) or tx._send_capture_request)(amount_to_capture=100)
        except ValidationError:
            pass  # 17.0 and 18.0 show the error, 19.0 stores it on the capture transaction
        self.env['payment.transaction']._cron_tabby_check_pending()
        self.assertEqual(tx.state, 'done')

    def test_cron_updates_every_pending_transaction(self):
        txs = [self._tabby_tx(reference=f'pending {i}') for i in range(3)]
        self.payment = self._payment('REJECTED')
        self.env['payment.transaction']._cron_tabby_check_pending()
        self.assertEqual([tx.state for tx in txs], ['error'] * 3)
        self.assertTrue(all(tx.state_message for tx in txs))

    def test_cron_window_and_scope(self):
        tx = self._tabby_tx()
        self._tabby_tx('draft', reference='no payment').provider_reference = False
        self.payment = self._payment('EXPIRED')
        self.env.cr.execute("UPDATE payment_transaction SET create_date = create_date - interval '40 minutes' WHERE id = %s", [tx.id])
        self.env['payment.transaction']._cron_tabby_check_pending()
        self.assertEqual(tx.state, 'error')
        self.assertEqual(self._count('get'), 1)

    def test_crons_run_without_a_limit(self):
        for name in ('ir_cron_tabby_check_pending', 'ir_cron_tabby_check_webhooks'):
            cron = self.env.ref(f'payment_tabby.{name}')
            self.assertTrue(cron.active)
            if 'numbercall' in cron._fields:
                self.assertEqual(cron.numbercall, -1)

    def test_exhausted_cron_is_enabled_again(self):
        cron = self.env.ref('payment_tabby.ir_cron_tabby_check_pending')
        if 'numbercall' not in cron._fields:
            self.skipTest('Odoo 17 only')
        for numbercall, expected in ((0, True), (-1, False)):
            cron.write({'active': False, 'numbercall': numbercall})
            self.env['payment.provider']._setup_tabby_crons()
            self.assertEqual((cron.active, cron.numbercall), (expected, -1))

    def test_currencies_of_other_providers(self):
        currencies = self.dummy_provider._get_supported_currencies()
        self.assertIn(self.env.ref('base.USD'), currencies)
        self.assertNotIn(self.env.ref('base.USD'), self.tabby._get_supported_currencies())

    def test_buyer_without_a_phone(self):
        self.partner.phone = False
        order = self.env['sale.order'].create({'partner_id': self.partner.id})
        self.assertFalse(self._tabby_tx(sale_order_ids=[(6, 0, order.ids)]).get_buyer_object(order)['phone'])

    def test_down_payment_amount(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {'product_id': self.env['product.product'].create({'name': 'Test', 'list_price': 100}).id})],
        })
        tx = self._tabby_tx(amount=30, sale_order_ids=[(6, 0, order.ids)])
        payment = tx.get_payment_object(order)
        self.assertEqual(payment['amount'], '30.00')
        self.assertEqual(payment['order_history'], [])

    def test_webhooks_without_available_currencies(self):
        self.tabby.available_currency_ids = False
        codes = []
        with patch.object(TabbyAPI, 'register_webhooks', lambda api, webhook_url, mcodes: codes.extend(mcodes)):
            self.tabby._register_webhooks()
        self.assertIn('AE', codes)

    def test_partial_captures(self):
        self.tabby.capture_manually = True
        self.payment = self._payment('AUTHORIZED')
        tx = self._tabby_tx('authorized')
        capture = getattr(tx, '_capture', None) or tx._send_capture_request
        capture(amount_to_capture=40)
        self.assertEqual((tx.state, tx.child_transaction_ids.state), ('authorized', 'done'))
        capture(amount_to_capture=60)
        self.assertEqual(tx.state, 'done')

    def test_refund_is_available(self):
        self.assertEqual(self.payment_method.support_refund, 'partial')

    def test_void(self):
        self.payment = self._payment('AUTHORIZED')
        tx = self._tabby_tx('authorized')
        tx.action_void()
        self.assertEqual(tx.state, 'cancel')

    def test_failed_void_keeps_authorization(self):
        self.payment = self._payment('AUTHORIZED')
        self.api_errors['close'] = 'unavailable'
        tx = self._tabby_tx('authorized')
        try:
            tx.action_void()
        except ValidationError:
            pass  # 17.0 and 18.0 show the error, 19.0 stores it on the void transaction
        self.assertEqual(tx.state, 'authorized')

    def test_two_partial_refunds(self):
        self.payment = self._payment('CLOSED', captures=[('100.00', '')])
        tx = self._tabby_tx('done')
        tx.action_refund(30)
        tx.action_refund(30)
        refunds = [data['reference_id'] for action, data in self.calls if action == 'refunds']
        self.assertEqual(len(set(refunds)), 2)
        self.assertEqual(tx.child_transaction_ids.mapped('state'), ['done', 'done'])

    def test_capture_with_a_used_reference(self):
        self.tabby.capture_manually = True
        self.payment = self._payment('AUTHORIZED', captures=[('40.00', 'P-Test Transaction')])
        tx = self._tabby_tx('authorized')
        try:
            (getattr(tx, '_capture', None) or tx._send_capture_request)(amount_to_capture=60)
        except ValidationError:
            pass
        self.assertNotIn('done', tx.child_transaction_ids.mapped('state'))

    def test_refund_with_a_used_reference(self):
        self.payment = self._payment('CLOSED', captures=[('100.00', '')], refunds=[('30.00', 'R-Test Transaction')])
        tx = self._tabby_tx('done')
        try:
            tx.action_refund(20)
        except ValidationError:
            pass
        self.assertNotIn('done', tx.child_transaction_ids.mapped('state'))


@tagged('post_install', '-at_install')
class TestTabbyRequest(TabbyCommon):

    def setUp(self):
        super().setUp()
        self.original = self._original_request

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._original_request = staticmethod(TabbyAPI._request)

    def _send(self, name, *args):
        with patch.object(TabbyAPI, '_request', self.original), \
             patch.object(requests, 'request', side_effect=requests.exceptions.ReadTimeout('timeout')) as mock:
            return getattr(TabbyAPI(self.tabby), name)(*args), mock

    def test_timeout_is_an_error(self):
        response, mock = self._send('get_payment', PAYMENT_ID)
        self.assertEqual(response['status'], 'error')
        self.assertEqual(mock.call_count, 1)

    def test_refund_is_retried_with_the_same_reference(self):
        response, mock = self._send('refund', PAYMENT_ID, {'amount': '10', 'reference_id': 'R-1'})
        self.assertEqual(response['status'], 'error')
        self.assertEqual(mock.call_count, 2)
        self.assertEqual(mock.call_args_list[0], mock.call_args_list[1])
        self.assertIn('merchant dashboard', response['message'])


@tagged('post_install', '-at_install')
class TestTabbyRoutes(TabbyCommon, PaymentHttpCommon):

    def _return(self, result):
        return self.url_open(f'/payment/tabby/{result}?payment_id={PAYMENT_ID}', allow_redirects=False).headers['Location']

    def test_cancel_of_a_paid_payment(self):
        for result in ('cancel', 'failure'):
            with self.subTest(result):
                tx = self._tabby_tx(reference=result)
                self.payment = self._payment('AUTHORIZED')
                self.assertTrue(self._return(result).endswith('/payment/status'))
                self.assertEqual(tx.state, 'done')
                tx.provider_reference = False

    def test_cancel_before_tabby_expires_the_payment(self):
        tx = self._tabby_tx()
        self.assertTrue(self._return('cancel').endswith('/shop/payment'))
        self.assertEqual(tx.state, 'cancel')

    def test_success_after_cancel(self):
        tx = self._tabby_tx('cancel')
        self.payment = self._payment('AUTHORIZED')
        self.assertTrue(self._return('success').endswith('/payment/status'))
        self.assertEqual(tx.state, 'done')

    def test_failure_without_a_final_status(self):
        tx = self._tabby_tx()
        self._return('failure')
        self.assertEqual(tx.state, 'cancel')

    def test_return_keeps_the_newer_cart(self):
        def new_order():
            return self.env['sale.order'].create({
                'partner_id': self.partner.id, 'website_id': self.env['website'].search([], limit=1).id,
            })
        order, newer = new_order(), new_order()
        self._tabby_tx(sale_order_ids=[(6, 0, order.ids)])
        order.state = 'sent'
        session = self.authenticate(None, None)
        for cart, expected in ((newer, newer), (order, order)):
            with self.subTest(cart=cart):
                session['sale_order_id'] = cart.id
                root.session_store.save(session)
                self._return('cancel')
                self.assertEqual(root.session_store.get(session.sid)['sale_order_id'], expected.id)
        self.assertEqual(order.state, 'draft')

    def test_failure(self):
        tx = self._tabby_tx()
        self.payment = self._payment('REJECTED')
        self.assertTrue(self._return('failure').endswith('/shop/payment'))
        self.assertEqual(tx.state, 'error')

    def test_webhook_does_not_trust_its_body(self):
        tx = self._tabby_tx()
        with self.assertLogs('odoo.addons.payment_tabby.controllers.main', 'INFO') as logs:
            response = self._make_json_request(self._build_url('/payment/tabby/webhook'), data={
                'id': PAYMENT_ID, 'status': 'authorized', 'buyer': {'phone': '500000001'}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(tx.state, 'pending')
        self.assertNotIn('500000001', ''.join(logs.output))
