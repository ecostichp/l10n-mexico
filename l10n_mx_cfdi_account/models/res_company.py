from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    l10n_mx_cfdi_sat_69b_check = fields.Boolean(
        "Check SAT list 69-B",
        help="Refuse to sign customer invoices and credit notes when the "
        "customer RFC is on SAT list 69-B (Presunto or Definitivo).",
    )
    l10n_mx_cfdi_advance_product_id = fields.Many2one(
        "product.product",
        "Advance product",
        help="Product of the invoice of the surplus of a customer payment, an "
        "advance with its own CFDI. Its tax and income account are those of "
        "the advance. Empty: the shared «Anticipo» product.",
    )

    def _l10n_mx_cfdi_advance_product(self):
        """The product of an advance invoice of the company."""
        self.ensure_one()
        return self.l10n_mx_cfdi_advance_product_id or self.env.ref(
            "l10n_mx_cfdi_account.product_advance", raise_if_not_found=False
        )
