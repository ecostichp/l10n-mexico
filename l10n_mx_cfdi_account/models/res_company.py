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

    def _l10n_mx_cfdi_advance_price(self, taxes, amount, currency):
        """``(price_unit, document_tax_mode)`` of a line whose total, with its
        ``taxes``, is ``amount``.

        The price goes without taxes when a price in cents gives the amount.
        With a 16% tax, one amount in seven has none (3.46 gives 4.01 and 3.47
        gives 4.03): then the price includes its taxes, and Odoo splits it.
        """
        self.ensure_one()

        def total(price_unit, tax_mode, special_mode=False):
            return taxes._get_tax_details(
                price_unit,
                1.0,
                precision_rounding=currency.rounding,
                rounding_method=self.tax_calculation_rounding_method,
                special_mode=special_mode,
                document_tax_mode=tax_mode,
            )

        base = currency.round(
            total(amount, "tax_excluded", "total_included")["total_excluded"]
        )
        for price_unit, tax_mode in (
            (base, "tax_excluded"),
            (base - currency.rounding, "tax_excluded"),
            (base + currency.rounding, "tax_excluded"),
            (amount, "tax_included"),
        ):
            included = total(price_unit, tax_mode)["total_included"]
            if not currency.compare_amounts(included, amount):
                return price_unit, tax_mode
        return base, "tax_excluded"
