import hashlib
import json
from base64 import b64decode
from unittest.mock import patch

import requests

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_sa_pos_async_zatca.models.account_edi_format import AccountEdiFormat

from .common import REPORTING, TestSaAsyncCommon, make_response, rejected, reported

CRON_LOGGER = 'odoo.addons.l10n_sa_pos_async_zatca.models.account_edi_document'


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestAsyncCron(TestSaAsyncCommon):

    def _snapshot(self, move):
        return (move.l10n_sa_chain_index, move.l10n_sa_uuid, hashlib.sha256(self._raw(move)).hexdigest())

    def test_reports_in_icv_order(self):
        move1 = self._async_invoice()
        move2 = self._async_invoice()
        with self.zatca() as mock:
            self._run_cron()
        self.assertEqual(mock.uuids(), [move1.l10n_sa_uuid, move2.l10n_sa_uuid])
        self.assertTrue(all(c['url'].endswith(REPORTING) for c in mock.calls))
        for move in (move1, move2):
            self.assertEqual(self._doc(move).state, 'sent')
            self.assertEqual(move.l10n_sa_async_state, 'reported')
        self.assertTrue(self.journal.l10n_sa_async_last_success)
        self.assertEqual(self.journal.l10n_sa_async_pending_count, 0)

    def test_rejection_does_not_block(self):
        move1 = self._async_invoice()
        move2 = self._async_invoice()
        before = (self._snapshot(move1), self._snapshot(move2))
        pointer = self.journal.l10n_sa_latest_submission_hash

        def responder(url, body):
            return rejected('BR-KSA-98') if body['uuid'] == move1.l10n_sa_uuid else reported()

        with self.zatca(responder) as mock:
            self._run_cron()
        self.assertEqual(len(mock.calls), 2)
        self.assertEqual(move1.l10n_sa_async_state, 'rejected')
        doc1 = self._doc(move1)
        self.assertEqual(doc1.state, 'to_send')
        self.assertEqual(doc1.blocking_level, 'error')
        self.assertIn('BR-KSA-98', str(doc1.error))
        self.assertEqual(move2.l10n_sa_async_state, 'reported')
        self.assertEqual(self._doc(move2).state, 'sent')
        self.assertEqual((self._snapshot(move1), self._snapshot(move2)), before)
        self.assertEqual(self.journal.l10n_sa_latest_submission_hash, pointer)

    def test_timeout_retry_no_double_send(self):
        move1 = self._async_invoice()
        move2 = self._async_invoice()
        state = {'fail': True}

        def responder(url, body):
            if body['uuid'] == move1.l10n_sa_uuid and state['fail']:
                raise requests.exceptions.ReadTimeout('mock timeout')
            return reported()

        with self.zatca(responder) as mock:
            # Run 1: #1 times out, #2 waits (chain order).
            self._run_cron()
            self.assertEqual(mock.uuids(), [move1.l10n_sa_uuid])
            self.assertEqual(move1.l10n_sa_async_state, 'signed')
            self.assertEqual(move2.l10n_sa_async_state, 'signed')
            self.assertEqual(self._doc(move1).blocking_level, 'warning')
            self.assertGreater(move1.l10n_sa_async_next_attempt, fields.Datetime.now())
            # Run 2, before next_attempt: nothing is sent.
            self._run_cron()
            self.assertEqual(len(mock.calls), 1)
            # Run 3, once due: #1 then #2.
            state['fail'] = False
            self._make_due(move1)
            self._run_cron()
        self.assertEqual(mock.uuids(), [move1.l10n_sa_uuid, move1.l10n_sa_uuid, move2.l10n_sa_uuid])
        self.assertEqual(move1.l10n_sa_async_state, 'reported')
        self.assertEqual(move2.l10n_sa_async_state, 'reported')
        # The retry sent the same bytes.
        self.assertEqual(mock.calls[0]['body'], mock.calls[1]['body'])

    def test_reported_bytes_equal_signed(self):
        move = self._async_invoice()
        raw = self._raw(move)
        qr_before = move.l10n_sa_qr_code_str
        sha_before = move.l10n_sa_async_xml_sha256
        with self.zatca() as mock:
            self._run_cron()
        self.assertEqual(len(mock.calls), 1)
        self.assertEqual(b64decode(mock.calls[0]['body']['invoice']), raw)
        self.assertEqual(mock.calls[0]['body']['uuid'], move.l10n_sa_uuid)
        self.assertEqual(self._raw(move), raw)
        self.assertEqual(move.l10n_sa_qr_code_str, qr_before)
        self.assertEqual(move.l10n_sa_async_xml_sha256, sha_before)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), sha_before)

    def test_retry_rejected_no_http(self):
        move = self._async_invoice()
        with self.zatca(lambda url, body: rejected()) as mock:
            self._run_cron()
        self.assertEqual(move.l10n_sa_async_state, 'rejected')
        before = self._snapshot(move)
        with self.zatca() as mock:
            with self.assertRaises(UserError):
                move.action_retry_edi_documents_error()
        self.assertEqual(len(mock.calls), 0)
        self.assertEqual(self._snapshot(move), before)
        self.assertEqual(move.l10n_sa_async_state, 'rejected')

    def test_retry_signed_blocking_error(self):
        """ Retry stays valid for a signed invoice with a blocking error (credentials): it is queued for
            the cron, never sent from the button. """
        move = self._async_invoice()
        with self.zatca(lambda url, body: make_response(401, {})):
            self._run_cron()
        self.assertEqual(self._doc(move).blocking_level, 'error')
        self.assertTrue(self.journal.l10n_sa_async_halt_reason)
        with self.zatca() as mock:
            move.action_retry_edi_documents_error()
            self.assertEqual(len(mock.calls), 0)
            self.assertFalse(self._doc(move).blocking_level)
            self.assertFalse(self.journal.l10n_sa_async_halt_reason)
            self._run_cron()
        self.assertEqual(len(mock.calls), 1)
        self.assertEqual(move.l10n_sa_async_state, 'reported')

    def test_process_now_queues(self):
        move = self._async_invoice()
        with self.zatca() as mock:
            action = move.button_process_edi_web_services()
        self.assertEqual(len(mock.calls), 0)
        self.assertEqual(action['tag'], 'display_notification')

    def test_cron_never_updates_journal(self):
        """ Round 4 #1: the cron writes no account_journal row on a successful run, so it cannot
            invalidate the snapshot of a cashier signing on the same journal. """
        self._async_invoice()
        self._async_invoice()
        self.env.flush_all()
        journal_write_date = self.journal.write_date
        cr_class = type(self.env.cr)
        original_execute = cr_class.execute
        statements = []

        def spy(cr_self, query, *args, **kwargs):
            statements.append(str(getattr(query, 'code', query)))
            return original_execute(cr_self, query, *args, **kwargs)

        with self.zatca(), patch.object(cr_class, 'execute', spy):
            self.env['account.edi.document']._cron_l10n_sa_async_report()
            self.env.flush_all()
        self.assertTrue(statements)
        self.assertFalse([s for s in statements if 'update "account_journal"' in s.lower()])
        self.env.invalidate_all()
        self.assertEqual(self.journal.write_date, journal_write_date)

    def test_unexpected_exception_isolated(self):
        """ Round 4 #2: an unexpected exception on #1 does not crash the run; #1 backs off with one
            note; #2 of the same journal waits for this run. """
        move1 = self._async_invoice()
        move2 = self._async_invoice()
        original = AccountEdiFormat._l10n_sa_async_report

        def boom(self_format, invoice):
            if invoice == move1:
                raise RuntimeError('mock unexpected')
            return original(self_format, invoice)

        messages_before = len(move1.message_ids)
        with self.zatca() as mock, patch.object(AccountEdiFormat, '_l10n_sa_async_report', boom), \
                mute_logger(CRON_LOGGER):
            self._run_cron()
            self.assertGreater(move1.l10n_sa_async_next_attempt, fields.Datetime.now())
            self.assertEqual(move1.l10n_sa_async_last_status, 'exception')
            self.assertEqual(len(move1.message_ids), messages_before + 1)
            self.assertEqual(move2.l10n_sa_async_state, 'signed')
            self.assertEqual(len(mock.calls), 0)
            # Same failure on the next due run: no second note.
            self._make_due(move1)
            self._run_cron()
            self.assertEqual(len(move1.message_ids), messages_before + 1)
            self.assertEqual(move1.l10n_sa_async_attempts, 2)

    def _process(self, move):
        self._doc(move).with_context(l10n_sa_async_report=True)._process_documents_web_services(with_commit=False)
        self.env.invalidate_all()

    def test_http_classes(self):
        cases = [
            (make_response(500, {'message': 'down'}), 'signed', 'warning', 'http_5xx'),
            (make_response(200, raw=b''), 'signed', 'warning', 'malformed'),
            (make_response(200, raw=b'{not json'), 'signed', 'warning', 'malformed'),
            (make_response(200, {'reportingStatus': 5}), 'signed', 'warning', 'malformed'),
            (make_response(429, {}), 'signed', 'error', 'http_4xx'),
            (make_response(409, {'validationResults': {'errorMessages': [
                {'code': 'Invoice-Errors', 'message': 'already reported'}]}}), 'reported', False, 'reported'),
            (reported(warnings=[('BR-KSA-W', 'a warning')]), 'reported', False, 'reported'),
        ]
        for response, state, level, last_status in cases:
            with self.subTest(status=response.status_code, last_status=last_status):
                move = self._async_invoice()
                with self.zatca(lambda url, body, r=response: r) as mock:
                    self._process(move)
                self.assertEqual(len(mock.calls), 1)
                self.assertEqual(move.l10n_sa_async_state, state)
                self.assertEqual(move.l10n_sa_async_last_status, last_status)
                doc = self._doc(move)
                self.assertEqual(doc.blocking_level, level)
                self.assertEqual(doc.state, 'sent' if state == 'reported' else 'to_send')

    def test_http_401_halts_journal(self):
        move1 = self._async_invoice()
        move2 = self._async_invoice()
        with self.zatca(lambda url, body: make_response(401, {})) as mock:
            self._run_cron()
            self.assertEqual(len(mock.calls), 1)
            self.assertEqual(self._doc(move1).blocking_level, 'error')
            self.assertTrue(self.journal.l10n_sa_async_halt_reason)
            self._run_cron()
            self.assertEqual(len(mock.calls), 1)
        self.assertEqual(move2.l10n_sa_async_state, 'signed')
        self.journal.action_l10n_sa_async_resume()
        self.assertFalse(self.journal.l10n_sa_async_halt_reason)
        self.assertFalse(self._doc(move1).blocking_level)

    def test_no_secret_in_logs(self):
        self._async_invoice()
        pcsid = json.loads(self.journal.sudo().l10n_sa_production_csid_json)
        with self.zatca(), self.assertLogs('odoo.addons.l10n_sa_pos_async_zatca', level='DEBUG') as logs:
            self._run_cron()
        text = '\n'.join(logs.output)
        self.assertIn('ZATCA async report', text)
        self.assertNotIn(pcsid['secret'], text)
        self.assertNotIn(pcsid['binarySecurityToken'], text)
