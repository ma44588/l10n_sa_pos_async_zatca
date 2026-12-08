import json
from base64 import b64decode
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import requests

from odoo import fields
from odoo.tests import tagged

from odoo.addons.l10n_sa_edi.tests.common import TestSaEdiCommon

PARAM = 'l10n_sa_pos_async_zatca.%s'
REPORTING = 'invoices/reporting/single'
CLEARANCE = 'invoices/clearance/single'


def _fake_get_pcsid(self):
    """ Local read of the demo PCSID, without the certificate validity check (the demo certificate may
        be expired). No network. """
    self_sudo = self.sudo()
    return json.loads(self_sudo.l10n_sa_production_csid_json), self_sudo.l10n_sa_production_csid_certificate_id.id


def make_response(status, payload=None, raw=None):
    response = requests.models.Response()
    response.status_code = status
    response.reason = 'MOCK'
    response.url = 'https://zatca.mock/'
    if raw is not None:
        response._content = raw
    else:
        response._content = json.dumps(payload).encode() if payload is not None else b''
    response.headers['Content-Type'] = 'application/json'
    return response


def reported(warnings=()):
    return make_response(202 if warnings else 200, {
        'reportingStatus': 'REPORTED',
        'validationResults': {
            'status': 'WARNING' if warnings else 'PASS',
            'warningMessages': [{'code': c, 'message': m} for c, m in warnings],
            'errorMessages': [],
        },
    })


def rejected(code='BR-KSA-TEST', message='Rejected by the mock'):
    return make_response(400, {
        'reportingStatus': 'NOT_REPORTED',
        'validationResults': {
            'status': 'ERROR',
            'warningMessages': [],
            'errorMessages': [{'code': code, 'message': message}],
        },
    })


class ZatcaMock:
    """ Replaces requests.request. Records (url, body, kwargs) and answers from a callable
        `responder(url, body) -> Response` or raises what the responder raises. """

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def __call__(self, method, url, data=None, headers=None, **kwargs):
        body = json.loads(data) if data else {}
        self.calls.append({'method': method, 'url': url, 'body': body, 'headers': headers, 'kwargs': kwargs})
        return self.responder(url, body)

    def uuids(self):
        return [c['body'].get('uuid') for c in self.calls]


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestSaAsyncCommon(TestSaEdiCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Simulation mode, so the PIH is the journal pointer and not the sandbox genesis constant.
        # Changing the mode resets the journal certificates: load the demo ones again.
        cls.company.l10n_sa_api_mode = 'preprod'
        cls.customer_invoice_journal._l10n_sa_load_edi_demo_data()
        pcsid_data = json.loads(cls.customer_invoice_journal.l10n_sa_production_csid_json)
        cls.customer_invoice_journal.l10n_sa_production_csid_certificate_id = cls.env['certificate.certificate'].create({
            'name': 'PCSID Certificate',
            'content': b64decode(pcsid_data['binarySecurityToken']),
        })
        if not cls.customer_invoice_journal.l10n_sa_production_csid_certificate_id.is_valid:
            cls.startClassPatcher(patch(
                'odoo.addons.l10n_sa_edi.models.account_journal.AccountJournal._l10n_sa_api_get_pcsid',
                new=_fake_get_pcsid))
        cls.journal = cls.customer_invoice_journal
        cls.journal.edi_format_ids |= cls.env.ref('l10n_sa_edi.edi_sa_zatca')
        for product in (cls.product_a, cls.product_b):
            product.taxes_id = cls.tax_15
        ICP = cls.env['ir.config_parameter'].sudo()
        ICP.set_param(PARAM % 'enabled', 'True')
        ICP.set_param(PARAM % 'timeout', '15')
        # create_date is the transaction's now(): activate just before it.
        cls.env['account.move']._l10n_sa_async_stamp_activation(
            cls.env.cr.now().replace(microsecond=0) - timedelta(seconds=1))

    # ------------------------------------------------------------------

    @contextmanager
    def zatca(self, responder=None):
        mock = ZatcaMock(responder or (lambda url, body: reported()))
        with patch('requests.request', new=mock):
            yield mock

    def _new_invoice(self, partner=None, price=100.0):
        return self._create_invoice(
            partner_id=partner or self.partner_sa_simplified,
            invoice_date=fields.Date.today(),
            invoice_date_due=fields.Date.today(),
            journal_id=self.journal.id,
            invoice_line_ids=[{
                'product_id': self.product_a.id,
                'price_unit': price,
                'quantity': 1,
                'tax_ids': self.tax_15.ids,
            }],
        )

    def _async_invoice(self, partner=None, price=100.0):
        """ Post an invoice the way the POS does (with pos.order's posting context). """
        move = self._new_invoice(partner=partner, price=price)
        move.with_context(**self.env['pos.order']._get_invoice_post_context())._post()
        return move

    def _doc(self, move):
        return move.edi_document_ids.filtered(lambda d: d.edi_format_id.code == 'sa_zatca')

    def _raw(self, move):
        return self._doc(move).sudo().attachment_id.raw

    def _run_cron(self):
        self.env['account.edi.document']._cron_l10n_sa_async_report()
        self.env.invalidate_all()

    def _make_due(self, *moves):
        for move in moves:
            move.l10n_sa_async_next_attempt = fields.Datetime.now() - timedelta(minutes=1)
