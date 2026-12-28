from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Name after their UUID the documents without folio, stored as "False".

    Their files are renamed too, and the copies of them attached to other
    records, such as the invoice. It runs at the end so that the fields other
    modules relate to the name are updated.
    """
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    documents = env["l10n_mx_cfdi.document"].search(
        [("folio", "=", False), ("name", "=like", "%False")]
    )
    for document in documents:
        old_name = document.name
        document._compute_name()
        for extension in ("xml", "pdf"):
            old_filename = f"{old_name}.{extension}"
            if document[f"{extension}_filename"] != old_filename:
                continue
            filename = f"{document.name or document.id}.{extension}"
            document[f"{extension}_filename"] = filename
            stored = env["ir.attachment"].search(
                [
                    ("res_model", "=", document._name),
                    ("res_id", "=", document.id),
                    ("res_field", "=", f"{extension}_file"),
                ],
                limit=1,
            )
            if stored:
                env["ir.attachment"].search(
                    [("name", "=", old_filename), ("checksum", "=", stored.checksum)]
                ).name = filename
