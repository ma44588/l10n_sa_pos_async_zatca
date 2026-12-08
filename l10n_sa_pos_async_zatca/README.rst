==============================================
Saudi Arabia - POS asynchronous ZATCA reporting
==============================================

What it does
============

Without this module, a POS order that is invoiced in Saudi Arabia is signed **and** sent to
ZATCA inside the cashier's request (``l10n_sa_edi_pos`` calls the EDI web service right after
posting). A slow or unreachable ZATCA freezes the till, and because the invoice chain (ICV + PIH)
is serialized per journal, every other cashier on the same journal waits behind it.

With the module enabled:

* **Simplified (B2C) invoices from the POS** are signed locally when the order is validated:
  ICV assigned, PIH taken from the journal, hash computed, XML signed with the journal's CSID,
  Phase 2 QR (tags 1-9) built. The signed XML is stored as the EDI attachment, the journal's
  "latest hash" pointer moves forward immediately, and the receipt prints with its QR.
  **No network call is made in the POS request.**
* A scheduled action (every 5 minutes) reports the stored signed XML, byte for byte, to
  ``invoices/reporting/single``, in ICV order per journal.
* **Standard (B2B) invoices** keep the native synchronous clearance. The only change is a
  configurable HTTP timeout (default 15 s instead of a hard-coded 30 s) and a clear message on
  timeout.

The native EDI fields stay the only status users see: the EDI document of a signed invoice is
"To Send" until it is reported, then "Sent". Errors and warnings appear in the native banner of
the invoice form. No new menu, list or dashboard.

Background reporting outcomes
=============================

=====================================  ======================================================
ZATCA answer                           Result
=====================================  ======================================================
2xx ``REPORTED``                       Document "Sent", success note in the chatter
2xx ``REPORTED`` with warnings         Document "Sent", warning note listing the codes
409 (already reported)                 Document "Sent", warning note
400 with validation errors             **Rejected**: blocking error with ZATCA's codes on the
                                       invoice. Terminal: never re-signed or resent; correct it
                                       with a credit note. Later invoices are still reported.
401 / 403, missing or expired PCSID    Blocking error on the invoice; background reporting of
                                       the journal pauses (red banner on the journal's ZATCA
                                       tab, **Resume** button for accounting managers)
other 4xx (including 429)              Blocking error, not retried automatically ("Retry")
timeout, connection error, 5xx,        Stays pending with a warning, retried with backoff
unreadable 2xx                         (5, 10, 20, 40, 60, 60 ... minutes, 20 attempts, about
                                       17 hours). The journal waits so the order is kept.
unexpected exception                   Same backoff, one chatter note, the run continues with
                                       the other journals
=====================================  ======================================================

A signed invoice still unreported 20 hours after issue gets a chatter note and a To-Do activity
(for the user in ``l10n_sa_pos_async_zatca.alert_user_id``, else the administrator).

"Retry" on the invoice queues a signed invoice for the next run (it never calls ZATCA from the
button). "Retry" on a rejected invoice is refused with a message: correct it with a credit note.

Configuration
=============

The module **ships disabled**. Validate it on staging, then enable it by hand:
*Accounting > Settings > ZATCA E-Invoicing Settings > Report POS simplified invoices in the
background*. The API mode in use (Sandbox / Simulation / Production) is shown next to the toggle.

Enabling stamps ``l10n_sa_pos_async_zatca.activation_datetime``: only invoices created **and**
confirmed after that moment take the background path. Older pending invoices stay on the native
path and are never touched.

System parameters (``l10n_sa_pos_async_zatca.*``):

* ``enabled`` - ``True`` / ``False`` (default ``False``)
* ``timeout`` - seconds for every ZATCA call, 3-120 (default 15)
* ``max_attempts`` - retryable attempts before a blocking error (default 20)
* ``batch_size`` - invoices per cron run (default 200)
* ``deadline_alert_hours`` - hours after issue before the deadline alert (default 20)
* ``alert_user_id`` - optional user id for the deadline activity
* ``activation_datetime`` - set when the feature is enabled

The cron interval is edited on the scheduled action
"ZATCA: report locally signed POS simplified invoices".

The journal's ZATCA tab shows the last successful report and the number of invoices waiting.

A neutralized database never signs asynchronously (``data/neutralize.sql``), and the cron never
calls ZATCA from a neutralized database whose company is in Production mode (a staging copy
carries the production CSIDs).

Recommendation: one journal and one CSID per POS
================================================

Each sales journal has its own chain (ICV sequence, PIH pointer) and its own lock. When several
POS configs share one journal, their cashiers still take turns for the few milliseconds of local
signing, and a B2B clearance holds the journal for up to the timeout. Giving **each POS config its
own sales journal with its own onboarded EGS/CSID** removes cross-cashier contention entirely.
This is a recommendation; the module does not enforce it.

Known limits
============

* Cashiers on the same journal still serialize on local signing (milliseconds). Under
  PostgreSQL REPEATABLE READ a concurrent signer may get a serialization failure that Odoo's
  request retry resolves.
* A B2B clearance holds the journal lock for up to the timeout, so B2C signing on that journal
  waits for it.
* If a B2B clearance times out, its invoice keeps its ICV with the old PIH while simplified
  invoices signed after it chain on the journal pointer; when it is resent natively it is
  regenerated with the current pointer. This is the native retry behaviour; one journal per POS
  (above) avoids mixing B2B and B2C on one chain.
* Re-onboarding a journal is refused while invoices are pending (native sanity checks).
* A neutralized database in Production mode never reports.
* The ZATCA HTTP timeout parameter also applies to the onboarding calls made through
  ``_l10n_sa_call_api``.

ZATCA assumptions
=================

From the ZATCA E-Invoicing Developer documentation (Fatoora portal, "Reporting API" and the
"E-Invoicing Detailed Guidelines"):

* Simplified tax invoices must be reported within 24 hours of issue; standard tax invoices must
  be cleared before they are shared with the buyer.
* The chain advances with every issued invoice. A rejected simplified invoice keeps its ICV and
  hash in the chain (they were already used for the next invoice's PIH) and is corrected by a
  credit/debit note, not by re-issuing the same invoice.
* A duplicate submission of an already reported invoice is answered with HTTP 409; it is
  recorded as reported.

Overridden native methods (for porting to 19 / 20)
===================================================

============================================================  =====================================================
Method                                                         Why
============================================================  =====================================================
``pos.order._get_invoice_post_context``                        Adds ``l10n_sa_async_pos`` to the POS posting context
``account.move._post``                                         Signs eligible simplified POS invoices after posting
``account.move._compute_qr_code_str``                          QR read from the stored signed XML (native
                                                               regenerates it with the moved PIH)
``account.move._l10n_sa_is_in_chain``                          A signed invoice is in the chain (chain-head guard)
``account.move._retry_edi_documents_error_hook``               Rejected is terminal; signed is queued for the cron
``account.move.button_process_edi_web_services``               "Process now" queues instead of calling ZATCA
``account.edi.document._prepare_jobs``                         Signed documents are processed only by the cron
``account.edi.format._l10n_sa_post_zatca_edi``                 Reporting of signed invoices; journal lock for native
``account.edi.format._l10n_sa_get_invoice_content_edi``        Returns the stored signed bytes
``account.journal._l10n_sa_call_api``                          **Copied** from l10n_sa_edi 18.0: configurable
                                                               timeout and a clear timeout message (no hook exists)
============================================================  =====================================================

Porting notes:

* Odoo 19: ``ir.config_parameter.get_param`` is replaced by ``get_str`` / ``get_int``; the
  ``AttributeError`` can be swallowed silently, so ``_l10n_sa_async_param_int``,
  ``_l10n_sa_async_enabled`` and ``_l10n_sa_async_activation`` must be ported first.
  ``odoo.osv.expression`` becomes ``odoo.fields.Domain`` (not used here).
* Odoo 20: access rows, if ever added, go in ``security/ir.access.csv`` (``ir.model.access`` and
  ``ir.rule`` were merged into ``ir.access``). ``t-esc`` and ``fa-*`` icons are not used.
* Re-check the copied ``_l10n_sa_call_api`` against the target's ``l10n_sa_edi`` on every
  upgrade; it may have gained a timeout hook.
* Use ``self.env.cr`` / ``self.env.context``, never ``self._cr`` / ``self._context``.
