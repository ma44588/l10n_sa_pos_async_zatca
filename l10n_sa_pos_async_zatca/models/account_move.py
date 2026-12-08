import hashlib
import logging
from datetime import timedelta

from lxml import etree
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

PARAM = 'l10n_sa_pos_async_zatca.%s'
CRON_XMLID = 'l10n_sa_pos_async_zatca.ir_cron_l10n_sa_async_report'


class AccountMove(models.Model):
    _inherit = 'account.move'

    # Technical fields: no view shows them. The native EDI document (state, error, blocking level)
    # stays the only status the users see.
    l10n_sa_async_state = fields.Selection(
        selection=[
            ('signed', 'Signed locally, pending reporting'),
            ('reported', 'Reported to ZATCA'),
            ('rejected', 'Rejected by ZATCA'),
        ],
        string="ZATCA background reporting state",
        copy=False, readonly=True, index='btree_not_null',
    )
    l10n_sa_async_invoice_hash = fields.Char(
        string="ZATCA signed invoice hash", copy=False, readonly=True,
        help="Hash of the signed XML, used as the Previous Invoice Hash (PIH) of the next invoice of the journal.",
    )
    l10n_sa_async_qr = fields.Char(string="ZATCA QR from the signed XML", copy=False, readonly=True)
    l10n_sa_async_xml_sha256 = fields.Char(string="SHA-256 of the stored signed XML", copy=False, readonly=True)
    l10n_sa_async_signed_at = fields.Datetime(string="ZATCA signed at", copy=False, readonly=True)
    l10n_sa_async_reported_at = fields.Datetime(string="ZATCA reported at", copy=False, readonly=True)
    l10n_sa_async_last_attempt = fields.Datetime(string="ZATCA last reporting attempt", copy=False, readonly=True)
    l10n_sa_async_next_attempt = fields.Datetime(string="ZATCA next reporting attempt", copy=False, readonly=True)
    l10n_sa_async_attempts = fields.Integer(string="ZATCA reporting attempts", copy=False, readonly=True)
    l10n_sa_async_last_status = fields.Char(string="ZATCA last reporting outcome", copy=False, readonly=True)
    l10n_sa_async_deadline_alerted = fields.Boolean(string="ZATCA deadline alert sent", copy=False, readonly=True)

    # -------------------------------------------------------------------------
    # Configuration helpers
    # -------------------------------------------------------------------------

    @api.model
    def _l10n_sa_async_param_int(self, key, default, lo, hi):
        """ Integer system parameter, with a fallback to `default` when it is missing, not a number
            or outside [lo, hi]. """
        raw = self.env['ir.config_parameter'].sudo().get_param(PARAM % key)
        if raw in (False, None, ''):
            return default
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            _logger.warning("ZATCA async: system parameter %s is not a whole number; using the default %s",
                            PARAM % key, default)
            return default
        if not lo <= value <= hi:
            _logger.warning("ZATCA async: system parameter %s is outside [%s, %s]; using the default %s",
                            PARAM % key, lo, hi, default)
            return default
        return value

    @api.model
    def _l10n_sa_async_enabled(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(PARAM % 'enabled')
        return str(raw or '').strip().lower() in ('1', 'true', 'yes', 'on')

    @api.model
    def _l10n_sa_async_activation(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(PARAM % 'activation_datetime')
        if not raw:
            return False
        try:
            return fields.Datetime.to_datetime(raw)
        except ValueError:
            _logger.warning("ZATCA async: system parameter %s is not a datetime", PARAM % 'activation_datetime')
            return False

    @api.model
    def _l10n_sa_async_stamp_activation(self, when=None):
        """ Store the moment the background reporting was switched on: only invoices created and
            confirmed after it take the asynchronous path. """
        when = when or fields.Datetime.now()
        self.env['ir.config_parameter'].sudo().set_param(
            PARAM % 'activation_datetime', fields.Datetime.to_string(when))
        _logger.info("ZATCA async: activation datetime set to %s", fields.Datetime.to_string(when))
        return when

    @api.model
    def _l10n_sa_async_backoff(self, attempts):
        """ Minutes to wait before the next attempt: 5, 10, 20, 40, then 60. """
        return min(5 * 2 ** max(attempts - 1, 0), 60)

    @api.model
    def _l10n_sa_async_trigger_cron(self):
        cron = self.env.ref(CRON_XMLID, raise_if_not_found=False)
        if cron:
            cron._trigger()

    def _l10n_sa_async_zatca_doc(self):
        self.ensure_one()
        return self.edi_document_ids.filtered(lambda d: d.edi_format_id.code == 'sa_zatca')[:1]

    # -------------------------------------------------------------------------
    # Local signing (no network call)
    # -------------------------------------------------------------------------

    def _l10n_sa_async_is_eligible(self):
        self.ensure_one()
        if not self._l10n_sa_async_enabled():
            return False
        activation = self._l10n_sa_async_activation()
        if not activation:
            # Enabled by hand without going through the settings: start from now.
            activation = self._l10n_sa_async_stamp_activation()
        if (
            self.country_code != 'SA'
            or self.move_type not in ('out_invoice', 'out_refund')
            or self.state != 'posted'
            or self.l10n_sa_async_state
            or self.l10n_sa_chain_index
            or not self._l10n_sa_is_simplified()
        ):
            return False
        doc = self._l10n_sa_async_zatca_doc()
        if not doc or doc.state != 'to_send':
            return False
        if not self.journal_id._l10n_sa_ready_to_submit_einvoices():
            return False
        if not self.create_date or self.create_date < activation:
            return False
        if not self.l10n_sa_confirmation_datetime or self.l10n_sa_confirmation_datetime < activation:
            return False
        return True

    @api.model
    def _l10n_sa_async_extract_qr(self, signed_xml):
        root = etree.fromstring(signed_xml)
        nodes = root.xpath('//*[local-name()="ID"][text()="QR"]/following-sibling::*/*')
        return (nodes[0].text or '').strip() if nodes else ''

    def _l10n_sa_async_sign(self):
        """ Assign the ICV, chain on the journal's latest hash, sign, store the signed XML as the EDI
            attachment and move the journal's pointer forward, all locally. The journal row is locked
            only for this local work. On a signing failure the move stays on the native path. """
        edi_format = self.env.ref('l10n_sa_edi.edi_sa_zatca')
        ubl = self.env['account.edi.xml.ubl_21.zatca']
        signed = self.env['account.move']
        for move in self:
            journal = move.journal_id
            doc = move._l10n_sa_async_zatca_doc()
            try:
                with self.env.cr.savepoint():
                    # NO KEY UPDATE: excludes other signers of this journal without blocking the
                    # FOR KEY SHARE taken by other cashiers' account_move inserts.
                    self.env.cr.execute(
                        "SELECT id FROM account_journal WHERE id = %s FOR NO KEY UPDATE", [journal.id])
                    journal.invalidate_recordset(['l10n_sa_latest_submission_hash', 'l10n_sa_chain_sequence_id'])
                    move.l10n_sa_chain_index = journal._l10n_sa_edi_get_next_chain_index()
                    unsigned_xml = move._l10n_sa_generate_unsigned_data()  # UUID + signature, PIH = journal pointer
                    _pcsid_data, certificate_id = journal._l10n_sa_api_get_pcsid()  # local read
                    certificate = self.env['certificate.certificate'].sudo().browse(certificate_id)
                    signed_xml = edi_format._l10n_sa_get_signed_xml(move, unsigned_xml, certificate)
                    invoice_hash = ubl._l10n_sa_generate_invoice_xml_hash(signed_xml).decode()
                    qr = self._l10n_sa_async_extract_qr(signed_xml)
                    if not qr:
                        raise UserError(_("The signed XML has no QR code."))
                    attachment = self.env['ir.attachment'].sudo().create({
                        'name': ubl._export_invoice_filename(move),
                        'raw': signed_xml,
                        'res_model': 'account.move',
                        'res_id': move.id,
                        'mimetype': 'application/xml',
                    })
                    # The document stays 'to_send': the native UI keeps showing it as pending.
                    doc.sudo().write({'attachment_id': attachment.id, 'error': False, 'blocking_level': False})
                    # The chain advances at signing time.
                    journal.sudo().l10n_sa_latest_submission_hash = invoice_hash
                    now = fields.Datetime.now()
                    move.write({
                        'l10n_sa_async_state': 'signed',
                        'l10n_sa_async_invoice_hash': invoice_hash,
                        'l10n_sa_async_qr': qr,
                        'l10n_sa_async_xml_sha256': hashlib.sha256(signed_xml).hexdigest(),
                        'l10n_sa_async_signed_at': now,
                        'l10n_sa_async_attempts': 0,
                        'l10n_sa_async_next_attempt': now,
                        'l10n_sa_async_last_status': False,
                    })
                signed |= move
            except (UserError, ValueError, TypeError, IndexError, etree.LxmlError) as e:
                self.env.invalidate_all()
                reason = e.args[0] if isinstance(e, UserError) and e.args else e.__class__.__name__
                _logger.warning("ZATCA async: local signing of move %s failed, it stays on the native flow: %s",
                                move.id, reason)
        if signed:
            self._l10n_sa_async_trigger_cron()
        return signed

    # -------------------------------------------------------------------------
    # Overrides
    # -------------------------------------------------------------------------

    def _post(self, soft=True):
        posted = super()._post(soft)
        if self.env.context.get('l10n_sa_async_pos'):
            to_sign = posted.filtered(lambda m: m._l10n_sa_async_is_eligible())
            if to_sign:
                to_sign._l10n_sa_async_sign()
        return posted

    @api.depends('l10n_sa_async_qr')
    def _compute_qr_code_str(self):
        # For a locally signed invoice the QR is the one inside the signed XML: the native compute
        # regenerates the template with the journal's current PIH, which has moved on since.
        async_moves = self.filtered('l10n_sa_async_qr')
        for move in async_moves:
            move.l10n_sa_qr_code_str = move.l10n_sa_async_qr
        super(AccountMove, self - async_moves)._compute_qr_code_str()

    def _l10n_sa_is_in_chain(self):
        # A locally signed invoice is in the chain: its ICV and hash are final.
        if self and all(m.l10n_sa_async_state for m in self):
            return True
        return super()._l10n_sa_is_in_chain()

    def _retry_edi_documents_error_hook(self):
        if any(m.l10n_sa_async_state == 'rejected' for m in self):
            raise UserError(_("This invoice was rejected by ZATCA and cannot be sent again. "
                              "Correct it with a credit note."))
        signed = self.filtered(lambda m: m.l10n_sa_async_state == 'signed')
        if signed:
            signed.write({
                'l10n_sa_async_attempts': 0,
                'l10n_sa_async_next_attempt': fields.Datetime.now(),
                'l10n_sa_async_last_status': False,
            })
            halted = signed.journal_id.filtered('l10n_sa_async_halt_reason')
            if halted:
                # sudo: the halt reason is a technical field of this integration; a billing user who
                # may press Retry on an invoice has no write access on journals.
                halted.sudo().write({'l10n_sa_async_halt_reason': False})
            self._l10n_sa_async_trigger_cron()
        return super()._retry_edi_documents_error_hook()

    def button_process_edi_web_services(self):
        self.ensure_one()
        if self.l10n_sa_async_state == 'signed':
            self.write({'l10n_sa_async_next_attempt': fields.Datetime.now()})
            self._l10n_sa_async_trigger_cron()
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'type': 'info',
                    'message': _("Queued: this invoice will be reported to ZATCA in the background."),
                    'sticky': False,
                },
            }
        return super().button_process_edi_web_services()

    # -------------------------------------------------------------------------
    # Background reporting helpers (called by the cron)
    # -------------------------------------------------------------------------

    def _l10n_sa_async_post_alert(self, bootstrap_cls, title, subtitle, content=''):
        """ Chatter alert with the same markup as native l10n_sa_edi _l10n_sa_log_results. """
        self.ensure_one()
        self.with_context(no_new_invoice=True).message_post(body=Markup("""
                <div role='alert' class='alert alert-%s'>
                    <h4 class='alert-heading'>%s</h4>
                    <p class='mb-0'>
                        %s
                    </p>
                    %s
                    <p class='mb-0'>
                        %s
                    </p>
                </div>
            """) % (bootstrap_cls, title, subtitle, Markup("<hr>") if content else "", content))

    @api.model
    def _l10n_sa_async_format_messages(self, status_code, messages):
        content = Markup("<b>[%s] </b>") % status_code if status_code else Markup()
        return content + Markup("<br/>").join(
            Markup("<b>%s</b> : %s") % (code, message) for code, message in messages)

    def _l10n_sa_async_log_result(self, kind, status_code=None, messages=()):
        self.ensure_one()
        if kind == 'reported':
            self._l10n_sa_async_post_alert('success', _("Invoice Successfully Submitted to ZATCA"), '')
        elif kind == 'warning':
            self._l10n_sa_async_post_alert(
                'warning', _("Invoice was Accepted by ZATCA (with Warnings)"),
                _('The invoice was accepted by ZATCA, but returned warnings. Please, check the response below:'),
                self._l10n_sa_async_format_messages(status_code, messages))
        elif kind == 'duplicate':
            self._l10n_sa_async_post_alert(
                'warning', _("Warning: Invoice was already successfully reported to ZATCA"),
                _("This invoice was already successfully reported to ZATCA. Please, check the response below:"),
                self._l10n_sa_async_format_messages(status_code, messages))
        elif kind == 'rejected':
            self._l10n_sa_async_post_alert(
                'danger', _("Invoice was rejected by ZATCA"),
                _('The invoice was rejected by ZATCA. Please, check the response below:'),
                self._l10n_sa_async_format_messages(status_code, messages))

    def _l10n_sa_async_mark_unexpected_failure(self):
        """ An unexpected exception while reporting this invoice: back off, note it once, and give a
            blocking error once the maximum number of attempts is reached. """
        self.ensure_one()
        max_attempts = self._l10n_sa_async_param_int('max_attempts', 20, 1, 100)
        attempts = self.l10n_sa_async_attempts + 1
        next_attempt = fields.Datetime.now() + timedelta(minutes=self._l10n_sa_async_backoff(attempts))
        previous_status = self.l10n_sa_async_last_status
        self.write({
            'l10n_sa_async_attempts': attempts,
            'l10n_sa_async_last_attempt': fields.Datetime.now(),
            'l10n_sa_async_next_attempt': next_attempt,
            'l10n_sa_async_last_status': 'exception',
        })
        if previous_status != 'exception':
            self.with_context(no_new_invoice=True).message_post(body=_(
                "Background reporting to ZATCA failed with an unexpected error; "
                "it will be retried automatically at %s.",
                fields.Datetime.to_string(next_attempt)))
        if attempts >= max_attempts:
            self._l10n_sa_async_zatca_doc().write({
                'error': _("Background reporting to ZATCA failed %(attempts)s times with an unexpected error. "
                           "Press Retry once the cause is fixed.", attempts=attempts),
                'blocking_level': 'error',
            })

    @api.model
    def _l10n_sa_async_alert_user(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(PARAM % 'alert_user_id')
        if raw:
            try:
                user = self.env['res.users'].browse(int(raw)).exists()
            except (TypeError, ValueError):
                user = self.env['res.users']
            if user and user.active:
                return user
            _logger.warning("ZATCA async: system parameter %s is not an active user; using the administrator",
                            PARAM % 'alert_user_id')
        return self.env.ref('base.user_admin')

    @api.model
    def _l10n_sa_async_alert_deadlines(self):
        """ Native alert (chatter note + activity) on signed invoices that are still unreported close
            to ZATCA's 24-hour reporting window. """
        hours = self._l10n_sa_async_param_int('deadline_alert_hours', 20, 1, 23)
        limit = fields.Datetime.now() - timedelta(hours=hours)
        moves = self.search([
            ('l10n_sa_async_state', '=', 'signed'),
            ('l10n_sa_confirmation_datetime', '<=', limit),
            ('l10n_sa_async_deadline_alerted', '=', False),
        ], limit=500)
        if not moves:
            return
        user = self._l10n_sa_async_alert_user()
        for move in moves:
            note = _("This simplified invoice has not been reported to ZATCA %s hours after issue; "
                     "ZATCA requires reporting within 24 hours.", hours)
            move.with_context(no_new_invoice=True).message_post(body=note)
            move.activity_schedule(
                'mail.mail_activity_data_todo',
                user_id=user.id,
                summary=_("Report this invoice to ZATCA"),
                note=note,
            )
        moves.write({'l10n_sa_async_deadline_alerted': True})
