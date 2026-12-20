from odoo.tools import sql


def migrate(cr, version):
    """Give ir_ui_view.visibility (website) a database default.

    website makes ``visibility`` required (default ``public``) but leaves its
    column without a database default. Updating this module loads it before
    website, so a new view is inserted before website's field is known, with a
    NULL visibility, and the update fails. website does the same for
    ``ir_model_fields.website_form_blacklisted``.
    """
    if sql.column_exists(cr, "ir_ui_view", "visibility"):
        cr.execute(
            "ALTER TABLE ir_ui_view ALTER COLUMN visibility SET DEFAULT 'public'"
        )
