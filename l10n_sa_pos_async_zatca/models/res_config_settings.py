from odoo import api, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    l10n_sa_async_enabled = fields.Boolean(
        string="Report POS simplified invoices in the background",
        config_parameter='l10n_sa_pos_async_zatca.enabled',
        help="POS simplified (B2C) invoices are signed locally and the receipt prints at once; "
             "a scheduled action reports them to ZATCA within minutes. Standard (B2B) invoices are "
             "still cleared before the receipt prints.",
    )
    l10n_sa_async_timeout = fields.Integer(
        string="ZATCA request timeout (seconds)",
        config_parameter='l10n_sa_pos_async_zatca.timeout',
        default=15,
        help="Maximum wait for an answer from ZATCA, for clearance and for background reporting (3 to 120).",
    )
    l10n_sa_async_activation = fields.Char(
        string="Background reporting active since",
        compute='_compute_l10n_sa_async_activation',
        help="Only invoices created and confirmed after this moment are reported in the background.",
    )

    @api.depends('l10n_sa_async_enabled')
    def _compute_l10n_sa_async_activation(self):
        value = self.env['ir.config_parameter'].sudo().get_param('l10n_sa_pos_async_zatca.activation_datetime') or False
        for settings in self:
            settings.l10n_sa_async_activation = value

    def set_values(self):
        Move = self.env['account.move']
        was_enabled = Move._l10n_sa_async_enabled()
        super().set_values()
        if not was_enabled and Move._l10n_sa_async_enabled():
            Move._l10n_sa_async_stamp_activation()
