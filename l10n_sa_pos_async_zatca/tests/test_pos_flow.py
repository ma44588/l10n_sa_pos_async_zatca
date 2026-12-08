import uuid

from odoo import Command, fields
from odoo.tests import tagged

from .common import TestSaAsyncCommon


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestPosFlow(TestSaAsyncCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product_a.write({'available_in_pos': True, 'taxes_id': [Command.set(cls.tax_15.ids)]})
        cls.cash_pm = cls.env['pos.payment.method'].create({
            'name': 'Cash SA async',
            'journal_id': cls.company_data['default_journal_cash'].id,
            'company_id': cls.company.id,
        })
        cls.pos_config = cls.env['pos.config'].create({
            'name': 'SA async POS',
            'company_id': cls.company.id,
            'invoice_journal_id': cls.journal.id,
            'payment_method_ids': [Command.set(cls.cash_pm.ids)],
        })

    def _order_vals(self, session, partner):
        price = 100.0
        taxes = self.tax_15.compute_all(price, session.currency_id, 1, product=self.product_a, partner=partner)
        total = taxes['total_included']
        order_uuid = str(uuid.uuid4())
        return {
            'uuid': order_uuid,
            'name': 'Order %s' % order_uuid,
            'session_id': session.id,
            'partner_id': partner.id,
            'pricelist_id': self.pos_config.pricelist_id.id,
            'fiscal_position_id': False,
            'user_id': self.env.uid,
            'sequence_number': 1,
            'date_order': fields.Datetime.to_string(fields.Datetime.now()),
            'amount_paid': total,
            'amount_return': 0,
            'amount_tax': total - taxes['total_excluded'],
            'amount_total': total,
            'to_invoice': True,
            'state': 'paid',
            'last_order_preparation_change': '{}',
            'lines': [Command.create({
                'product_id': self.product_a.id,
                'qty': 1,
                'price_unit': price,
                'discount': 0,
                'price_subtotal': taxes['total_excluded'],
                'price_subtotal_incl': total,
                'tax_ids': [Command.set(self.tax_15.ids)],
                'pack_lot_ids': [],
            })],
            'payment_ids': [Command.create({
                'amount': total,
                'name': fields.Datetime.now(),
                'payment_method_id': self.cash_pm.id,
            })],
        }

    def test_pos_order_signed_no_http(self):
        """ A simplified invoice from a POS order (generate_pdf=False, as the SA POS UI sends it):
            signed locally, QR present, zero HTTP calls, EDI document pending. """
        self.pos_config.with_company(self.company).open_ui()
        session = self.pos_config.current_session_id
        session.set_opening_control(0, None)
        with self.zatca() as mock:
            self.env['pos.order'].with_company(self.company).with_context(generate_pdf=False).sync_from_ui(
                [self._order_vals(session, self.partner_sa_simplified)])
        order = session.order_ids
        self.assertEqual(len(order), 1)
        move = order.account_move
        self.assertTrue(move, "The POS order must be invoiced")
        self.assertEqual(len(mock.calls), 0)
        self.assertEqual(move.l10n_sa_async_state, 'signed')
        doc = self._doc(move)
        self.assertEqual(doc.state, 'to_send')
        self.assertFalse(doc.error)
        self.assertTrue(order.l10n_sa_invoice_qr_code_str)
        self.assertEqual(order.l10n_sa_invoice_qr_code_str, move.l10n_sa_async_qr)
