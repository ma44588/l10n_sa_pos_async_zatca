-- A neutralized copy never signs POS invoices asynchronously.
UPDATE ir_config_parameter
   SET value = 'False'
 WHERE key = 'l10n_sa_pos_async_zatca.enabled';
