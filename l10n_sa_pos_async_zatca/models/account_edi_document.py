import logging

from odoo import _, api, fields, models, modules
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Outcomes after which the rest of the journal waits for the next run (chain order is kept).
RETRYABLE_STATUSES = ('timeout', 'network', 'http_5xx', 'malformed', 'exception')


class AccountEdiDocument(models.Model):
    _inherit = 'account.edi.document'

    def _prepare_jobs(self):
        # Locally signed ZATCA documents are reported only by this module's cron: the POS paths, the
        # native EDI cron, "Process now" and "Retry" all skip them, so they never trigger an HTTP call.
        documents = self
        if not self.env.context.get('l10n_sa_async_report'):
            documents = self.filtered(
                lambda d: not (d.edi_format_id.code == 'sa_zatca' and d.move_id.l10n_sa_async_state))
        return super(AccountEdiDocument, documents)._prepare_jobs()

    @api.model
    def _l10n_sa_async_must_not_call(self, company):
        """ A neutralized copy (staging) in Production mode carries the production CSIDs: never call
            ZATCA's live endpoint from it. """
        neutralized = self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized')
        return bool(neutralized) and str(neutralized).lower() != 'false' and company.l10n_sa_api_mode == 'prod'

    @api.model
    def _cron_l10n_sa_async_report(self):
        Move = self.env['account.move']
        auto_commit = not modules.module.current_test
        zatca = self.env.ref('l10n_sa_edi.edi_sa_zatca')
        batch_size = Move._l10n_sa_async_param_int('batch_size', 200, 1, 5000)
        docs = self.search([
            ('edi_format_id', '=', zatca.id),
            ('state', '=', 'to_send'),
            ('blocking_level', '!=', 'error'),
            ('move_id.state', '=', 'posted'),
            ('move_id.l10n_sa_async_state', '=', 'signed'),
            ('move_id.journal_id.l10n_sa_async_halt_reason', '=', False),
        ])
        # Chain order: ICV ascending, per journal.
        docs = docs.sorted(lambda d: (d.move_id.journal_id.id, d.move_id.l10n_sa_chain_index))
        todo, rest = docs[:batch_size], docs[batch_size:]
        stopped_journals, done = set(), 0
        now = fields.Datetime.now()
        for doc in todo:
            move, journal = doc.move_id, doc.move_id.journal_id
            if journal.id in stopped_journals:
                continue
            if move.l10n_sa_async_next_attempt and move.l10n_sa_async_next_attempt > now:
                # Waiting for its retry time: the later invoices of the journal wait with it, so the
                # journal is reported in ICV order.
                stopped_journals.add(journal.id)
                continue
            if self._l10n_sa_async_must_not_call(move.company_id):
                _logger.warning("ZATCA async: database is neutralized and company %s is in Production mode; "
                                "journal %s is not reported", move.company_id.id, journal.id)
                stopped_journals.add(journal.id)
                continue
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT id FROM account_edi_document WHERE id = %s FOR UPDATE SKIP LOCKED", [doc.id])
                    if not self.env.cr.fetchone():
                        # Another process holds it: no double send.
                        stopped_journals.add(journal.id)
                        continue
                    doc.with_context(l10n_sa_async_report=True)._process_documents_web_services(with_commit=False)
            except UserError:
                # Native NOWAIT lock on the move failed: try again on the next run.
                self.env.invalidate_all()
                _logger.info("ZATCA async: move %s busy, journal %s deferred", move.id, journal.id)
                stopped_journals.add(journal.id)
            except Exception:  # noqa: BLE001 - per-invoice isolation (one bad invoice must not stall the run)
                _logger.exception("ZATCA async: unexpected error reporting move %s", move.id)
                self.env.invalidate_all()
                try:
                    with self.env.cr.savepoint():
                        move._l10n_sa_async_mark_unexpected_failure()
                except Exception:  # noqa: BLE001
                    _logger.exception("ZATCA async: could not record the failure of move %s", move.id)
                    self.env.invalidate_all()
                stopped_journals.add(journal.id)
            else:
                status = move.l10n_sa_async_last_status
                if status in RETRYABLE_STATUSES:
                    stopped_journals.add(journal.id)
                elif status == 'auth':
                    # Rare (401/403 or missing/expired PCSID): the only journal write of this cron.
                    journal.sudo().l10n_sa_async_halt_reason = _(
                        "ZATCA refused the credentials of this journal while reporting %(invoice)s. "
                        "Background reporting is paused for this journal: fix or renew the PCSID, "
                        "then press Resume.", invoice=move.name)
                    stopped_journals.add(journal.id)
            done += 1
            if auto_commit:
                # Commit only after the savepoint block has exited.
                self.env.cr.commit()
        try:
            with self.env.cr.savepoint():
                Move._l10n_sa_async_alert_deadlines()
        except Exception:  # noqa: BLE001
            _logger.exception("ZATCA async: deadline alerts failed")
            self.env.invalidate_all()
        if auto_commit:
            self.env.cr.commit()
        # Only invoices of journals that were not stopped can be processed by an immediate re-run.
        remaining = len(rest.filtered(lambda d: d.move_id.journal_id.id not in stopped_journals))
        self.env['ir.cron']._notify_progress(done=done, remaining=remaining)
