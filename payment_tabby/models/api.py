import json
import logging
import pprint
from .. import const
from .dd import DataDog


from uuid import uuid4

import requests

from odoo import _
from odoo.addons.payment import utils as payment_utils

_logger = logging.getLogger(__name__)

class TabbyAPI:

    def __init__(self, provider, country_code = None, transaction = None):
        self.public_key = provider.tabby_public_key
        self.secret_key = provider.tabby_secret_key
        self.env = provider.env
        self.country_code = country_code or 'AE'

        if transaction:
            self.country_code = provider.get_merchant_code_from_currency(transaction.currency_id.name)

    def get_tabby_domain(self, mcode):
        d1 = 'dev' if const.TABBY_DEV_DOMAINS else ('sa' if mcode == 'SA' else 'ai')
        d2 = 'tabbysa' if (const.TABBY_DEV_DOMAINS and mcode == 'SA') else 'tabby'
        return f"{d2}.{d1}"

    def _get_base_api_url(self, mcode):
        return f"https://api.{self.get_tabby_domain(mcode)}/api/"

    def _get_endpoint_url(self, mcode, endpoint):
        return f"{self._get_base_api_url(mcode)}{endpoint}"

    def _get_headers(self, mcode=None):
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.secret_key}",
        }
        if mcode:
            headers["X-Merchant-Code"] = mcode
        return headers

    def _request(self, method, endpoint, data=None, mcode=None, retry=False):

        if not self.secret_key:
            return {'status':'error', 'message': f"No secret key configured"}

        url = self._get_endpoint_url(mcode or self.country_code, endpoint)
        headers = self._get_headers(mcode)

        if (method not in ['POST', 'GET', 'PUT', 'DELETE']):
            raise ValueError("Unsupported HTTP method")

        try:
            response = requests.request(method, url, headers=headers, data=json.dumps(data) if data else None, timeout=10)
            response.raise_for_status()

            rjson = None
            try:
                rjson = response.json()
            except json.JSONDecodeError:
                pass
            log_data = {
                "request.url" : url,
                "request.body" : data,
                "request.method" : method,
                "response.body" : rjson or response.text,
                "response.status" : response.status_code,
                "response.error" : ''
            }
            if mcode:
                log_data["X-Merchant-Code"] = mcode
            DataDog.ddlog(self.env, 'info', 'api call', data=log_data);
        except requests.exceptions.RequestException as e:
            _logger.error('Tabby API Request Failed: %s', e)
            # No response on a timeout or a connection error
            response = e.response
            rjson = None
            if response is not None:
                try:
                    rjson = response.json()
                except ValueError:
                    pass
            log_data = {
                "request.url" : url,
                "request.body" : data,
                "request.method" : method,
                "response.body" : (rjson or response.text) if response is not None else None,
                "response.status" : response.status_code if response is not None else None,
                "response.error" : str(e)
            }
            if mcode:
                log_data["X-Merchant-Code"] = mcode
            DataDog.ddlog(self.env, 'info', 'api call', data=log_data);
            if response is None:
                if retry:
                    result = self._request(method, endpoint, data=data, mcode=mcode)
                    if result.get('status') != 'error':
                        return result
                    return {"status": "error", "message": _("No answer from Tabby. Check the payment in the Tabby merchant dashboard before you try again.")}
                return {"status": "error", "message": _("Unable to connect to Tabby at the moment. Please try again or use an alternative payment method.")}
            error = rjson if isinstance(rjson, dict) else {"message": str(e)}
            return {**error, "status": "error"}

        try:
            return response.json()
        except json.JSONDecodeError:
            _logger.warning("Tabby API response error: %s", response.text)
            return {"status": "error", "message": "Failed to decode JSON response"}

    def createSession(self, data):
        return self._request("POST", f'v2/checkout', data=data)

    def get_payment(self, payment_id):
        return self._request("GET", f'v2/payments/{payment_id}')

    # Captures and refunds are safe to retry: Tabby processes a reference_id only once

    def capture(self, payment_id, data):
        return self._request("POST", f'v2/payments/{payment_id}/captures', data=data, retry=True);

    def refund(self, payment_id, data):
        return self._request("POST", f'v2/payments/{payment_id}/refunds', data=data, retry=True);

    def close(self, payment_id):
        return self._request("POST", f'v2/payments/{payment_id}/close');

    def register_webhooks(self, webhook_url, mcodes):
        for mcode in mcodes:
            hooks = self.get_webhooks(mcode)
            if self.isNotAuthorized(hooks):
                _logger.error('Merchant code %s not found when registering webhook.', mcode)
                continue

            _logger.info("Webhook object: %s", hooks);
            hook = next((h for h in hooks if isinstance(h, dict) and 'url' in h and h['url'] == webhook_url), None)
            registered = False
            if hook:
                registered = True
                if self.getIsTest() != hook.get('is_test', False):
                    self.update_webhook(hook.get('id'), webhook_url, mcode)
                    _logger.info('Updated webhook for mcode %s to is_test=%s', mcode, self.getIsTest())

                _logger.info('Webhook already registered for mcode %s: %s', mcode, webhook_url)
                continue
            if not registered:
                response = self.register_webhook(webhook_url, mcode)
                _logger.info('Registered webhook for mcode %s: %s', mcode, response)

    def unregister_webhooks(self, webhook_url, mcodes):
        for mcode in mcodes:
            hooks = self.get_webhooks(mcode)
            if isinstance(hooks, dict) and hooks.get('status', '') == 'error':
                _logger.error('Merchant code %s not found when unregistering webhook.', mcode)
                continue;
            if self.isNotAuthorized(hooks):
                _logger.error('Merchant code %s not found when unregistering webhook.', mcode)
                continue

            hook = next((h for h in hooks if h.get('url') == webhook_url), None)
            if hook:
                _logger.info('Unregistering webhook for mcode %s: %s, %s', mcode, webhook_url, hook)
                self.delete_webhook(hook.get('id'), mcode)

    def isNotAuthorized(self, response):
        if isinstance(response, dict):
            return response.get('errorType') in ['not_authorized', 'not_found']
        return getattr(response, 'errorType', None) in ['not_authorized', 'not_found']

    def getIsTest(self):
        return self.secret_key.startswith('sk_test_')

    def get_webhooks(self, mcode):
        webhooks = self._request("GET", f"v1/webhooks", mcode=mcode)
        if isinstance(webhooks, dict):
            if webhooks.get('error') or webhooks.get('status') == 'error' or self.isNotAuthorized(webhooks):
                return webhooks
            return [webhooks]
        return webhooks if isinstance(webhooks, list) else []

    def register_webhook(self, webhook_url, mcode):
        data = {
            "url": webhook_url,
            "is_test": self.secret_key.startswith('sk_test_'),
        }
        return self._request("POST", f"v1/webhooks", data=data, mcode=mcode)

    def update_webhook(self, hook_id, webhook_url, mcode):
        data = {
            "url": webhook_url,
        }
        return self._request("PUT", f"v1/webhooks/{hook_id}", data=data, mcode=mcode)

    def delete_webhook(self, hook_id, mcode):
        return self._request("DELETE", f"v1/webhooks/{hook_id}", mcode=mcode)
