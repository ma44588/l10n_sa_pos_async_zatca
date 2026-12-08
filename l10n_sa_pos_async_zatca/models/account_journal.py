import json
from urllib.parse import urljoin

import requests
from markupsafe import Markup
from requests.exceptions import HTTPError, RequestException, Timeout

from odoo import _, fields, models

from odoo.addons.l10n_sa_edi.models.account_journal import ZATCA_API_URLS


class AccountJournal(models.Model):
    _inherit = 'account.journal'

    l10n_sa_async_halt_reason = fields.Text(
        string="ZATCA background reporting paused", copy=False, readonly=True,
        help="Set when ZATCA refuses this journal's credentials. Background reporting of the journal "
             "waits until the PCSID is fixed and Resume is pressed.",
    )
    l10n_sa_async_last_success = fields.Datetime(
        string="Last successful ZATCA report", compute='_compute_l10n_sa_async_indicators',
        help="Most recent time a locally signed POS invoice of this journal was reported to ZATCA.",
    )
    l10n_sa_async_pending_count = fields.Integer(
        string="Invoices waiting to be reported", compute='_compute_l10n_sa_async_indicators',
        help="Locally signed POS invoices of this journal not yet reported to ZATCA.",
    )

    def _compute_l10n_sa_async_indicators(self):
        # Derived from the invoices, never stored on the journal: the reporting cron must not write
        # the journal row that local signing locks.
        Move = self.env['account.move']
        ids = [jid for jid in self._origin.ids if jid]
        last_success, pending = {}, {}
        if ids:
            last_success = {
                journal.id: value for journal, value in Move._read_group(
                    [('journal_id', 'in', ids), ('l10n_sa_async_state', '=', 'reported')],
                    ['journal_id'], ['l10n_sa_async_reported_at:max'])
            }
            pending = {
                journal.id: count for journal, count in Move._read_group(
                    [('journal_id', 'in', ids), ('l10n_sa_async_state', '=', 'signed')],
                    ['journal_id'], ['__count'])
            }
        for journal in self:
            journal.l10n_sa_async_last_success = last_success.get(journal._origin.id, False)
            journal.l10n_sa_async_pending_count = pending.get(journal._origin.id, 0)

    def action_l10n_sa_async_resume(self):
        self.ensure_one()
        moves = self.env['account.move'].search([
            ('journal_id', '=', self.id),
            ('l10n_sa_async_state', '=', 'signed'),
            ('l10n_sa_async_last_status', '=', 'auth'),
        ])
        if moves:
            moves.write({'l10n_sa_async_next_attempt': fields.Datetime.now()})
            moves.edi_document_ids.filtered(
                lambda d: d.edi_format_id.code == 'sa_zatca' and d.state == 'to_send'
            ).write({'error': False, 'blocking_level': False})
        self.l10n_sa_async_halt_reason = False
        self.env['account.move']._l10n_sa_async_trigger_cron()
        return True

    def _l10n_sa_call_api(self, request_data, request_url, method):
        """
            Copy of l10n_sa_edi 18.0 AccountJournal._l10n_sa_call_api (account_journal.py:544-606).
            Copied because the native method hard-codes timeout=30 and offers no hook for it.
        """
        api_url = ZATCA_API_URLS[self.company_id.l10n_sa_api_mode]
        request_url = urljoin(api_url, request_url)
        status_code = False
        # CHANGED vs l10n_sa_edi 18.0: configurable timeout (system parameter), default 15 seconds.
        timeout = self.env['account.move']._l10n_sa_async_param_int('timeout', 15, 3, 120)
        try:
            request_response = requests.request(method, request_url, data=request_data.get('body'),
                                                headers={
                                                    **self._l10n_sa_api_headers(),
                                                    **request_data.get('header')
                                                }, timeout=timeout)
            request_response.raise_for_status()
        except (ValueError, HTTPError) as ex:
            # The 400 case means that it is rejected by ZATCA, but we need to update the hash as done for accepted.
            # In the 401+ cases, it is like the server is overloaded e.g. and we still need to resend later.  We do not
            # erase the index chain (excepted) because for ZATCA, one ICV (index chain) needs to correspond to one invoice.
            if (status_code := ex.response.status_code) not in {400, 409}:
                return {
                    'error': (Markup("<b>[%s]</b>") % status_code) + _("Server returned an unexpected error: %(error)s",
                               error=(request_response.text or str(ex))),
                    'blocking_level': 'warning',
                    'status_code': status_code,
                    'excepted': True,
                }
        except Timeout:
            # CHANGED vs l10n_sa_edi 18.0: a clear message instead of the raw exception text. Same keys as
            # native, so native keeps the ICV and sends the invoice again later.
            return {
                'error': _("ZATCA did not answer within %s seconds. The invoice is saved and will be sent again "
                           "automatically; reprint the receipt once it is cleared.", timeout),
                'blocking_level': 'warning',
                'excepted': True,
            }
        except RequestException as ex:
            # Usually only happens if a Timeout occurs. In this case we're not sure if the invoice was accepted or
            # rejected, or if it even made it to ZATCA
            return {'error': str(ex), 'blocking_level': 'warning', 'excepted': True}

        if request_response.status_code == '303':
            return {'error': _('Clearance and reporting seem to have been mixed up. '),
                    'blocking_level': 'warning', 'excepted': True}

        try:
            response_data = request_response.json()
        except json.decoder.JSONDecodeError:
            return {
                'error': _("JSON response from ZATCA could not be decoded"),
                'blocking_level': 'error'
            }
        response_data['status_code'] = request_response.status_code

        if status_code == 409:
            return response_data

        val_res = response_data.get('validationResults', {})
        if not request_response.ok and (val_res.get('errorMessages') or val_res.get('warningMessages')):
            error = "" if not status_code else Markup("<b>[%s]</b>") % (status_code)
            if isinstance(response_data, dict) and val_res.get('errorMessages'):
                error += _("Invoice submission to ZATCA returned errors")
                return {
                    'error': error,
                    'json_errors': response_data,
                    'blocking_level': 'error',
                }
            error += request_response.reason
            return {
                'error': error,
                'blocking_level': 'error',
            }
        return response_data
