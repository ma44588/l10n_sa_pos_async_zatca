{
    'name': 'Saudi Arabia - POS asynchronous ZATCA reporting',
    'version': '18.0.1.0.0',
    'category': 'Accounting/Localizations/EDI',
    'summary': 'Sign POS simplified (B2C) invoices locally, report them to ZATCA from a cron',
    'description': """
Simplified (B2C) invoices created by the Point of Sale are signed locally at
order validation (ICV, PIH, hash, signature, QR) and the receipt prints at once.
A cron reports the stored signed XML to ZATCA in the background, in chain order,
with retries. Standard (B2B) invoices keep the native synchronous clearance, with
a configurable HTTP timeout. Ships disabled: see README.rst.
""",
    'author': 'Unlimited Solutions',
    'license': 'LGPL-3',
    'depends': ['l10n_sa_edi_pos', 'account_edi', 'mail'],
    'data': [
        'data/ir_config_parameter.xml',
        'data/ir_cron.xml',
        'views/account_journal_views.xml',
        'views/res_config_settings_views.xml',
    ],
    'installable': True,
    'application': False,
}
