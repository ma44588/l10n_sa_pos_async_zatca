import hashlib
import json
import logging
import time
from base64 import b64encode
from datetime import timedelta
from urllib.parse import urljoin

import requests
from lxml import etree
from markupsafe import Markup

from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.l10n_sa_edi.models.account_journal import ZATCA_API_URLS

_logger = logging.getLogger(__name__)


def _messages(validation_results, key):
    """ Return [(code, message)] from validationResults[key], or None when the structure is not the
        documented one (a list of dicts with string code and message). """
    items = validation_results.get(key) or []
    if not isinstance(items, list):
        return None
    result = []
    for item in items:
        if not isinstance(item, dict):
            return None
        code, message = item.get('code'), item.get('message')
        if not isinstance(code, str) or not isinstance(message, str):
            return None
        result.append((code, message))
    return result


def _parse_body(response):
    """ Validated ZATCA response body: (reporting_status or None, warnings, errors), or None when the
        body is empty, not JSON or not in the expected shape. """
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    reporting_status = payload.get('reportingStatus')
    if reporting_status is not None and not isinstance(reporting_status, str):
        return None
    validation_results = payload.get('validationResults') or {}
    if not isinstance(validation_results, dict):
        return None
    warnings = _messages(validation_results, 'warningMessages')
    errors = _messages(validation_results, 'errorMessages')
    if warnings is None or errors is None:
        return None
    return reporting_status, warnings, errors


class AccountEdiFormat(models.Model):
    _inherit = 'account.edi.format'

    def _l10n_sa_async_lock_journal(self, journal):
        """ Same lock as local signing, taken first, so that native clearance and local signing on one
            journal serialize in one order (journal row, then the ICV sequence). """
        self.env.cr.execute("SELECT id FROM account_journal WHERE id = %s FOR NO KEY UPDATE", [journal.id])
        journal.invalidate_recordset(['l10n_sa_latest_submission_hash', 'l10n_sa_chain_sequence_id'])

    def _l10n_sa_post_zatca_edi(self, invoice):
        if invoice.l10n_sa_async_state == 'signed' and self.env.context.get('l10n_sa_async_report'):
            return self._l10n_sa_async_report(invoice)
        if invoice.l10n_sa_async_state:
            # Defensive: never re-sign nor resend a locally signed invoice outside the cron.
            doc = invoice._l10n_sa_async_zatca_doc()
            return {invoice: {'error': doc.error, 'blocking_level': doc.blocking_level} if doc.error else {}}
        if self.env['account.move']._l10n_sa_async_enabled():
            self._l10n_sa_async_lock_journal(invoice.journal_id)
        return super()._l10n_sa_post_zatca_edi(invoice)

    def _l10n_sa_get_invoice_content_edi(self, invoice):
        if invoice.l10n_sa_async_state:
            raw = invoice._l10n_sa_async_zatca_doc().sudo().attachment_id.raw
            if raw:
                return raw
        return super()._l10n_sa_get_invoice_content_edi(invoice)

    # -------------------------------------------------------------------------
    # Background reporting of a locally signed invoice
    # -------------------------------------------------------------------------

    def _l10n_sa_async_retry_result(self, invoice, outcome, attempts, max_attempts):
        Move = self.env['account.move']
        next_attempt = fields.Datetime.now() + timedelta(minutes=Move._l10n_sa_async_backoff(attempts))
        invoice.write({'l10n_sa_async_last_status': outcome, 'l10n_sa_async_next_attempt': next_attempt})
        reason = {
            'timeout': _("timeout"),
            'network': _("network error"),
            'http_5xx': _("server error"),
            'malformed': _("unreadable response"),
        }.get(outcome, outcome)
        if attempts >= max_attempts:
            return {invoice: {
                'error': _("ZATCA could not be reached (%(reason)s) after %(attempts)s attempts. "
                           "Press Retry to try again.", reason=reason, attempts=attempts),
                'blocking_level': 'error',
            }}
        return {invoice: {
            'error': _("ZATCA could not be reached (%(reason)s); retried automatically at %(when)s "
                       "(attempt %(attempt)s of %(max)s).",
                       reason=reason, when=fields.Datetime.to_string(next_attempt),
                       attempt=attempts, max=max_attempts),
            'blocking_level': 'warning',
        }}

    def _l10n_sa_async_mark_reported(self, invoice, kind, status_code, messages):
        invoice.write({
            'l10n_sa_async_state': 'reported',
            'l10n_sa_async_reported_at': fields.Datetime.now(),
            'l10n_sa_async_last_status': 'reported',
            'l10n_sa_async_next_attempt': False,
        })
        invoice._l10n_sa_async_log_result(kind, status_code, messages)
        return {invoice: {'success': True}}

    def _l10n_sa_async_report(self, invoice):
        """ Send the stored signed XML, exactly as signed, to the reporting endpoint and return the
            result in the native shape, so native post-processing sets the EDI document state. """
        Move = self.env['account.move']
        journal = invoice.journal_id
        doc = invoice._l10n_sa_async_zatca_doc()

        # 1. The stored bytes must be the signed bytes.
        raw = doc.sudo().attachment_id.raw
        invoice_hash = None
        if raw and hashlib.sha256(raw).hexdigest() == invoice.l10n_sa_async_xml_sha256:
            try:
                root = etree.fromstring(raw)
                invoice_hash = root.xpath('//*[@Id="invoiceSignedData"]/*[local-name()="DigestValue"]')[0].text
            except (etree.XMLSyntaxError, IndexError):
                invoice_hash = None
        if not invoice_hash:
            invoice.write({'l10n_sa_async_last_status': 'integrity'})
            return {invoice: {
                'error': _("The signed XML of this invoice is missing or altered; it is not re-signed. "
                           "Contact support."),
                'blocking_level': 'error',
            }}

        # 2. Credentials (local read). Never logged.
        try:
            pcsid_data, _certificate_id = journal._l10n_sa_api_get_pcsid()
        except UserError as e:
            invoice.write({'l10n_sa_async_last_status': 'auth'})
            return {invoice: {'error': e.args[0] if e.args else str(e), 'blocking_level': 'error'}}

        endpoint = ZATCA_API_URLS['apis']['reporting']
        url = urljoin(ZATCA_API_URLS[invoice.company_id.l10n_sa_api_mode], endpoint)
        body = json.dumps({
            'invoiceHash': invoice_hash,
            'uuid': invoice.l10n_sa_uuid,
            'invoice': b64encode(raw).decode(),
        })
        headers = {
            **journal._l10n_sa_api_headers(),
            'Authorization': journal._l10n_sa_authorization_header(pcsid_data),
            'Clearance-Status': '1',
        }
        timeout = Move._l10n_sa_async_param_int('timeout', 15, 3, 120)
        max_attempts = Move._l10n_sa_async_param_int('max_attempts', 20, 1, 100)
        attempts = invoice.l10n_sa_async_attempts + 1
        invoice.write({'l10n_sa_async_attempts': attempts, 'l10n_sa_async_last_attempt': fields.Datetime.now()})

        # 3. Call.
        response, outcome = None, None
        start = time.monotonic()
        try:
            response = requests.request('POST', url, data=body, headers=headers, timeout=timeout)
        except requests.exceptions.Timeout:
            outcome = 'timeout'
        except requests.exceptions.RequestException:
            outcome = 'network'
        _logger.info(
            "ZATCA async report: move=%s journal=%s endpoint=%s result=%s duration_ms=%s",
            invoice.id, journal.id, endpoint,
            response.status_code if response is not None else outcome,
            int((time.monotonic() - start) * 1000),
        )
        if response is None:
            return self._l10n_sa_async_retry_result(invoice, outcome, attempts, max_attempts)

        # 4. Classify. Nothing from the body is written before it is validated.
        status = response.status_code
        parsed = _parse_body(response)
        if status in (401, 403):
            invoice.write({'l10n_sa_async_last_status': 'auth'})
            return {invoice: {
                'error': _("ZATCA refused the credentials of journal %s; fix the PCSID then press Retry.",
                           journal.name),
                'blocking_level': 'error',
            }}
        if status >= 500:
            return self._l10n_sa_async_retry_result(invoice, 'http_5xx', attempts, max_attempts)
        if status == 409:
            messages = parsed[2] if parsed else []
            return self._l10n_sa_async_mark_reported(invoice, 'duplicate', status, messages)
        if 200 <= status < 300:
            if parsed is None or parsed[0] is None:
                return self._l10n_sa_async_retry_result(invoice, 'malformed', attempts, max_attempts)
            reporting_status, warnings, errors = parsed
            if reporting_status == 'REPORTED':
                if warnings:
                    return self._l10n_sa_async_mark_reported(invoice, 'warning', status, warnings)
                return self._l10n_sa_async_mark_reported(invoice, 'reported', status, [])
            if not errors:
                return self._l10n_sa_async_retry_result(invoice, 'malformed', attempts, max_attempts)
        if parsed is not None and parsed[2] and (200 <= status < 300 or status == 400):
            # Rejected: terminal. The ICV and hash stay in the chain; the invoice is corrected by a
            # credit note. Nothing is re-signed.
            errors = parsed[2]
            invoice.write({'l10n_sa_async_state': 'rejected', 'l10n_sa_async_last_status': 'rejected',
                           'l10n_sa_async_next_attempt': False})
            invoice._l10n_sa_async_log_result('rejected', status, errors)
            error = invoice._l10n_sa_async_format_messages(status, errors)
            return {invoice: {'error': error, 'blocking_level': 'error'}}
        # Any other 4xx (including 429): the request is wrong and would be wrong again. Not retried.
        invoice.write({'l10n_sa_async_last_status': 'http_4xx'})
        return {invoice: {
            'error': Markup("<b>[%s]</b> ") % status + _(
                "ZATCA refused the request (HTTP %s). It is not retried automatically; "
                "check the invoice and press Retry.", status),
            'blocking_level': 'error',
        }}
