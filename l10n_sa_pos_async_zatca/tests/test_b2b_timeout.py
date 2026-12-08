import requests

from odoo.tests import tagged

from .common import CLEARANCE, TestSaAsyncCommon, make_response


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestB2bTimeout(TestSaAsyncCommon):

    def _cleared(self, url, body):
        return make_response(200, {
            'clearanceStatus': 'CLEARED',
            'clearedInvoice': body['invoice'],
            'validationResults': {'status': 'PASS', 'warningMessages': [], 'errorMessages': []},
        })

    def test_b2b_still_cleared_sync(self):
        """ A standard (B2B) invoice from the POS is not signed locally: it is cleared synchronously,
            with the configured timeout. """
        with self.zatca(self._cleared) as mock:
            move = self._async_invoice(partner=self.partner_sa)
            self.assertFalse(move.l10n_sa_async_state)
            self.assertEqual(len(mock.calls), 0)
            # What l10n_sa_edi_pos does right after posting a POS invoice.
            move.edi_document_ids.filtered(
                lambda d: d.state == 'to_send' and d.edi_format_id._needs_web_services()
            )._process_documents_web_services(with_commit=False)
        self.assertEqual(len(mock.calls), 1)
        self.assertTrue(mock.calls[0]['url'].endswith(CLEARANCE))
        self.assertEqual(mock.calls[0]['kwargs'].get('timeout'), 15)
        self.assertEqual(self._doc(move).state, 'sent')
        self.assertFalse(move.l10n_sa_async_state)

    def test_b2b_timeout_message(self):
        def timeout(url, body):
            raise requests.exceptions.ReadTimeout('mock timeout')

        with self.zatca(timeout) as mock:
            move = self._async_invoice(partner=self.partner_sa)
            move.edi_document_ids._process_documents_web_services(with_commit=False)
        self.assertEqual(len(mock.calls), 1)
        doc = self._doc(move)
        self.assertEqual(move.state, 'posted')
        self.assertEqual(doc.state, 'to_send')
        self.assertEqual(doc.blocking_level, 'warning')
        self.assertIn('did not answer within 15 seconds', str(doc.error))
        self.assertTrue(move.l10n_sa_chain_index, "On a timeout the ICV is kept (native behaviour)")
