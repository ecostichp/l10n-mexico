from unittest.mock import patch

from lxml import etree

from odoo.exceptions import UserError
from odoo.tools.safe_eval import safe_eval

from odoo.addons.l10n_mx_cfdi.tests.common import ACTIVE_CFDI_RESPONSE

from .common import CFDIAccountTestCommon


class TestAccountPaymentAdvance(CFDIAccountTestCommon):
    """The surplus of a customer payment, invoiced as an advance."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.advance_product = cls.env.ref("l10n_mx_cfdi_account.product_advance")

    def setUp(self):
        super().setUp()
        self.iva = self._iva_tax()
        self.advance_product.taxes_id = self.iva

    def _pay(self, amount, invoice=None):
        """A customer payment of ``amount``, applied to ``invoice`` if given."""
        payment_form = self.env.ref("l10n_mx_catalogs.c_forma_pago_03")
        if invoice:
            return (
                self.env["account.payment.register"]
                .with_context(active_model="account.move", active_ids=invoice.ids)
                .create(
                    {
                        "amount": amount,
                        "payment_form_id": payment_form.id,
                        "payment_difference_handling": "open",
                    }
                )
                ._create_payments()
            )
        payment = self.env["account.payment"].create(
            {
                "payment_type": "inbound",
                "partner_type": "customer",
                "partner_id": self.customer.id,
                "amount": amount,
                "payment_form_id": payment_form.id,
            }
        )
        payment.action_post()
        return payment

    def _invoice_advance(self, payment):
        with patch.object(
            type(self.service), "create_cfdi", return_value=ACTIVE_CFDI_RESPONSE
        ):
            action = payment.action_l10n_mx_cfdi_invoice_advance()
        return self.env["account.move"].browse(action["res_id"])

    def test_advance_of_a_payment_without_invoice(self):
        payment = self._pay(1160.0)
        self.assertEqual(payment.l10n_mx_cfdi_advance_amount, 1160.0)
        advance = self._invoice_advance(payment)
        self.assertEqual(advance.state, "posted")
        self.assertEqual(advance.amount_total, 1160.0)
        self.assertEqual(advance.amount_untaxed, 1000.0)
        self.assertEqual(advance.payment_method_id.code, "PUE")
        self.assertEqual(advance.payment_form_id, payment.payment_form_id)
        line = advance.invoice_line_ids
        self.assertEqual(line.product_id, self.advance_product)
        self.assertEqual(line.name, "Anticipo del bien o servicio")
        self.assertEqual(line.tax_ids, self.iva)
        self.assertEqual(
            self.advance_product.l10n_mx_cfdi_product_code_id.code, "84111506"
        )
        self.assertEqual(
            self.advance_product.l10n_mx_cfdi_product_measurement_unit_id.code, "ACT"
        )
        self.assertTrue(payment.is_reconciled)
        self.assertEqual(advance.payment_state, "paid")
        self.assertEqual(payment.l10n_mx_cfdi_advance_amount, 0.0)
        # The button stamps, even if the company does not stamp when it posts.
        self.assertFalse(self.company.l10n_mx_cfdi_auto)
        self.assertEqual(advance.cfdi_document_id.state, "published")

    def test_advance_of_an_overpayment(self):
        invoice = self._post_cfdi_invoice(self._create_cfdi_invoice())
        self._create_published_invoice_cfdi(invoice)
        surplus = 0.58
        payment = self._pay(invoice.amount_residual + surplus, invoice)
        self.assertAlmostEqual(payment.l10n_mx_cfdi_advance_amount, surplus)
        advance = self._invoice_advance(payment)
        # The amount includes its taxes: the advance is exactly the surplus.
        self.assertAlmostEqual(advance.amount_total, surplus)
        self.assertTrue(payment.is_reconciled)
        self.assertEqual(invoice.payment_state, "paid")

    def _advance_of_a_ppd_invoice(self, auto=True):
        """An overpaid PPD invoice whose surplus is invoiced as an advance.

        Returns the payment, its invoice, the advance and the CFDIs stamped.
        """
        invoice = self._post_cfdi_invoice(
            self._create_cfdi_invoice(
                payment_method_id=self.env.ref("l10n_mx_catalogs.c_metodo_pago_PPD").id
            )
        )
        self._create_published_invoice_cfdi(invoice)
        self.company.l10n_mx_cfdi_auto = auto
        with self._mock_cfdi_publish() as create_cfdi:
            payment = self._pay(invoice.amount_residual + 116.0, invoice)
            create_cfdi.assert_not_called()
            action = payment.action_l10n_mx_cfdi_invoice_advance()
        advance = self.env["account.move"].browse(action["res_id"])
        stamped = [call.args[0] for call in create_cfdi.call_args_list]
        return payment, invoice, advance, stamped

    def test_advance_stamps_the_pending_complement_first(self):
        payment, invoice, advance, stamped = self._advance_of_a_ppd_invoice()
        self.assertEqual([c["TipoDeComprobante"] for c in stamped], ["P", "I"])
        pago = stamped[0]["Complemento"]["Pago"][0]
        self.assertEqual(len(pago["DoctoRelacionado"]), 1)
        self.assertAlmostEqual(float(pago["Monto"]), payment.amount)
        self.assertAlmostEqual(
            float(pago["DoctoRelacionado"][0]["ImpPagado"]), invoice.amount_total
        )
        self.assertAlmostEqual(advance.amount_total, 116.0)
        self.assertTrue(payment.is_reconciled)
        complement = payment._l10n_mx_cfdi_published_payment_cfdi()
        self.assertEqual(len(complement), 1)
        self.assertIn(complement, invoice.related_cert_ids)
        self.assertNotIn(complement, advance.related_cert_ids)

    def test_button_stamps_both_without_automatic_stamping(self):
        payment, __, advance, stamped = self._advance_of_a_ppd_invoice(auto=False)
        self.assertEqual([c["TipoDeComprobante"] for c in stamped], ["P", "I"])
        self.assertEqual(advance.cfdi_document_id.state, "published")
        self.assertFalse(payment.l10n_mx_cfdi_missing_complement)
        self.assertTrue(payment.is_reconciled)

    def _visible_buttons(self, payment):
        """Labels of the CFDI buttons, and number of notices, the payment shows."""
        view = self.env.ref("account.view_account_payment_form")
        arch = etree.fromstring(payment.get_view(view.id, "form")["arch"])
        values = {
            name: payment[name]
            for name in (
                "l10n_mx_cfdi_enabled",
                "l10n_mx_cfdi_missing_complement",
                "l10n_mx_cfdi_advance_amount",
                "payment_type",
                "state",
            )
        }

        def visible(node):
            return not any(
                safe_eval(element.get("invisible", "False"), dict(values))
                for element in [node, *node.iterancestors()]
            )

        buttons = arch.xpath(
            "//button[@name='action_generate_cfdi'"
            " or @name='action_l10n_mx_cfdi_invoice_advance']"
        )
        notices = arch.xpath("//div[@role='alert'][contains(., 'complement')]")
        self.assertEqual((len(buttons), len(notices)), (3, 2))
        return (
            [button.get("string") for button in buttons if visible(button)],
            len([notice for notice in notices if visible(notice)]),
        )

    def test_one_button_at_a_time(self):
        invoice = self._post_cfdi_invoice(
            self._create_cfdi_invoice(
                payment_method_id=self.env.ref("l10n_mx_catalogs.c_metodo_pago_PPD").id
            )
        )
        self._create_published_invoice_cfdi(invoice)
        payment = self._pay(invoice.amount_residual + 116.0, invoice)
        self.assertEqual(
            self._visible_buttons(payment), (["Stamp complement and advance"], 1)
        )
        with self._mock_cfdi_publish():
            payment.action_generate_cfdi()
        self.assertEqual(self._visible_buttons(payment), (["Invoice the advance"], 0))
        self._invoice_advance(payment)
        self.assertEqual(self._visible_buttons(payment), ([], 0))
        # Its complement is cancelled, and nothing is left over.
        payment._l10n_mx_cfdi_published_payment_cfdi().state = "canceled"
        payment.invalidate_recordset()
        self.assertEqual(
            self._visible_buttons(payment), (["Stamp payment complement"], 1)
        )
        # A payment without invoices only has its surplus.
        self.assertEqual(
            self._visible_buttons(self._pay(1160.0)), (["Invoice the advance"], 0)
        )

    def test_new_complement_does_not_relate_the_advance(self):
        """Stamped again, with the surplus already taken by its advance."""
        payment, invoice, advance, __ = self._advance_of_a_ppd_invoice()
        payment._l10n_mx_cfdi_published_payment_cfdi().state = "canceled"
        self.assertTrue(payment.l10n_mx_cfdi_missing_complement)
        with self._mock_cfdi_publish() as create_cfdi:
            payment.action_generate_cfdi()
        pago = create_cfdi.call_args.args[0]["Complemento"]["Pago"][0]
        self.assertEqual(len(pago["DoctoRelacionado"]), 1)
        self.assertAlmostEqual(
            float(pago["DoctoRelacionado"][0]["ImpPagado"]), invoice.amount_total
        )
        complement = payment._l10n_mx_cfdi_published_payment_cfdi()
        self.assertNotIn(complement, advance.related_cert_ids)

    def test_price_unit_matches_the_amount_to_the_cent(self):
        payment = self._pay(10.0)
        for amount in (0.01, 0.05, 0.99, 1.0, 12.34, 99.99, 2000.0, 12345.67):
            price_unit = payment._l10n_mx_cfdi_advance_price_unit(self.iva, amount)
            total = self.iva._get_tax_details(
                price_unit,
                1.0,
                precision_rounding=0.01,
                document_tax_mode="tax_excluded",
            )["total_included"]
            self.assertAlmostEqual(total, amount, places=2, msg=amount)

    def test_no_surplus_no_advance(self):
        invoice = self._post_cfdi_invoice(self._create_cfdi_invoice())
        payment = self._pay(invoice.amount_residual, invoice)
        self.assertEqual(payment.l10n_mx_cfdi_advance_amount, 0.0)
        with self.assertRaises(UserError):
            payment.action_l10n_mx_cfdi_invoice_advance()

    def test_company_advance_product(self):
        product = self.env["product.product"].create(
            {"name": "Anticipo de la empresa", "type": "service"}
        )
        self.assertEqual(
            self.company._l10n_mx_cfdi_advance_product(), self.advance_product
        )
        self.company.l10n_mx_cfdi_advance_product_id = product
        self.assertEqual(self.company._l10n_mx_cfdi_advance_product(), product)
