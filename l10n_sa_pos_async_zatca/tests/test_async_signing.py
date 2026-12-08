from datetime import timedelta

from lxml import etree

from odoo import fields
from odoo.tests import tagged

from .common import REPORTING, TestSaAsyncCommon, reported


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestAsyncSigning(TestSaAsyncCommon):

    def _pih(self, raw):
        root = etree.fromstring(raw)
        node = root.xpath('//*[local-name()="AdditionalDocumentReference"][*[local-name()="ID"][text()="PIH"]]'
                          '//*[local-name()="EmbeddedDocumentBinaryObject"]')
        return node[0].text.strip()

    def test_chain_two_invoices(self):
        """ Two simplified invoices in a row: ICV +1, PIH of #2 == hash of #1, pointer == hash of #2,
            both signed with zero HTTP calls. """
        with self.zatca() as mock:
            move1 = self._async_invoice()
            move2 = self._async_invoice()
        self.assertEqual(len(mock.calls), 0)
        self.assertEqual(move1.l10n_sa_async_state, 'signed')
        self.assertEqual(move2.l10n_sa_async_state, 'signed')
        self.assertEqual(move2.l10n_sa_chain_index, move1.l10n_sa_chain_index + 1)
        self.assertEqual(self._pih(self._raw(move2)), move1.l10n_sa_async_invoice_hash)
        self.assertEqual(self.journal.l10n_sa_latest_submission_hash, move2.l10n_sa_async_invoice_hash)
        for move in (move1, move2):
            doc = self._doc(move)
            self.assertEqual(doc.state, 'to_send')
            self.assertFalse(doc.error)
            self.assertTrue(move.l10n_sa_async_qr)
            self.assertEqual(move.l10n_sa_qr_code_str, move.l10n_sa_async_qr)

    def test_native_post_without_pos_context_is_untouched(self):
        """ An invoice posted outside the POS keeps the native path. """
        move = self._new_invoice()
        move.action_post()
        self.assertFalse(move.l10n_sa_async_state)
        self.assertFalse(move.l10n_sa_chain_index)

    def test_disabled_takes_native_path(self):
        self.env['ir.config_parameter'].sudo().set_param('l10n_sa_pos_async_zatca.enabled', 'False')
        move = self._async_invoice()
        self.assertFalse(move.l10n_sa_async_state)

    def test_before_activation_native(self):
        """ Round 3: an invoice created before the activation datetime takes the native path. """
        self.env['account.move']._l10n_sa_async_stamp_activation(fields.Datetime.now() + timedelta(hours=1))
        with self.zatca(lambda url, body: reported()) as mock:
            move = self._async_invoice()
            self.assertFalse(move.l10n_sa_async_state)
            self.assertEqual(len(mock.calls), 0)
            move.action_process_edi_web_services(with_commit=False)
        self.assertEqual(len(mock.calls), 1)
        self.assertTrue(mock.calls[0]['url'].endswith(REPORTING))
        self.assertEqual(self._doc(move).state, 'sent')
        self.assertFalse(move.l10n_sa_async_state)
