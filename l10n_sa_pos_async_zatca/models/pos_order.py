from odoo import models


class PosOrder(models.Model):
    _inherit = 'pos.order'

    def _get_invoice_post_context(self):
        # Marks the posting of a POS invoice: account.move._post signs eligible simplified invoices
        # locally instead of letting them be submitted synchronously.
        return {**super()._get_invoice_post_context(), 'l10n_sa_async_pos': True}
