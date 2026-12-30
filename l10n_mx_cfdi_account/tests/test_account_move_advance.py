from unittest.mock import patch
from uuid import uuid4

from lxml import etree

from odoo import Command, fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form
from odoo.tools.safe_eval import safe_eval

from odoo.addons.l10n_mx_cfdi.tests.common import ACTIVE_CFDI_RESPONSE

from .common import CFDIAccountTestCommon


class TestAccountMoveAdvance(CFDIAccountTestCommon):
    """An advance applied to an invoice, as the SAT guide asks for (Anexo 20,
    apéndice 6, "Facturación aplicando anticipo con CFDI de egreso")."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company.l10n_mx_cfdi_auto = True
        cls.advance_product = cls.env.ref("l10n_mx_cfdi_account.product_advance")

    def setUp(self):
        super().setUp()
        self.iva = self._iva_tax()
        self.advance_product.taxes_id = self.iva
        self.stamped = []
        self.reject = None

        def create_cfdi(service, cfdi, issuer=None):
            if cfdi["TipoDeComprobante"] == self.reject:
                # pylint: disable=translation-required
                raise UserError("Rejected by the PAC")
            self.stamped.append(cfdi)
            return dict(ACTIVE_CFDI_RESPONSE, uuid=str(uuid4()))

        patcher = patch.object(
            type(self.service), "create_cfdi", autospec=True, side_effect=create_cfdi
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _advance(self, amount, partner=None):
        """A customer payment of ``amount``, invoiced as an advance."""
        payment = self.env["account.payment"].create(
            {
                "payment_type": "inbound",
                "partner_type": "customer",
                "partner_id": (partner or self.customer).id,
                "amount": amount,
                "payment_form_id": self.env.ref("l10n_mx_catalogs.c_forma_pago_03").id,
            }
        )
        payment.action_post()
        action = payment.action_l10n_mx_cfdi_invoice_advance()
        self.stamped.clear()
        return self.env["account.move"].browse(action["res_id"])

    def _invoice(self, price_unit, method="PUE", **extra):
        """A draft invoice of ``price_unit`` plus IVA."""
        return self._create_cfdi_invoice(
            payment_method_id=self.env.ref(
                f"l10n_mx_catalogs.c_metodo_pago_{method}"
            ).id,
            invoice_line_ids=[
                Command.create(
                    {
                        "product_id": self.cfdi_product.id,
                        "quantity": 1,
                        "price_unit": price_unit,
                        "tax_ids": [Command.set(self.iva.ids)],
                    }
                )
            ],
            **extra,
        )

    def _relation(self, cfdi):
        """``(TipoRelacion, UUIDs)`` of a stamped CFDI."""
        relations = cfdi.get("CfdiRelacionados")
        if not relations:
            return None
        relation = relations[0] if isinstance(relations, list) else relations
        uuids = relation["CfdiRelacionado"]
        return relation["TipoRelacion"], [
            uuid if isinstance(uuid, str) else uuid["UUID"] for uuid in uuids
        ]

    def test_advance_applied_to_a_paid_invoice(self):
        advance = self._advance(1160.0)
        invoice = self._invoice(2000.0)
        self.assertEqual(invoice.l10n_mx_cfdi_advance_available, 1160.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertEqual(invoice.l10n_mx_cfdi_advance_ids, advance)
        self.assertEqual(invoice.l10n_mx_cfdi_advance_available, 0.0)
        self.assertFalse(self.stamped)
        invoice.action_post()

        # First the invoice, for its whole amount, related to the advance.
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        income, egreso = self.stamped
        self.assertEqual(
            self._relation(income), ("07", [advance.cfdi_document_id.uuid])
        )
        self.assertAlmostEqual(float(income["Total"]), 2320.0)
        # Then the credit note, related to the invoice and not to the advance.
        self.assertEqual(
            self._relation(egreso), ("07", [invoice.cfdi_document_id.uuid])
        )
        self.assertEqual(egreso["FormaPago"], "30")
        self.assertEqual(egreso["MetodoPago"], "PUE")
        self.assertEqual(egreso["Receptor"]["UsoCFDI"], income["Receptor"]["UsoCFDI"])
        self.assertAlmostEqual(float(egreso["Total"]), 1160.0)
        self.assertEqual(len(egreso["Conceptos"]), 1)
        concept = egreso["Conceptos"][0]
        self.assertEqual(concept["ClaveProdServ"], "84111506")
        self.assertEqual(concept["ClaveUnidad"], "ACT")
        self.assertEqual(concept["Descripcion"], "Aplicación de anticipo")
        self.assertEqual(float(concept["Cantidad"]), 1.0)
        self.assertAlmostEqual(float(concept["ValorUnitario"]), 1000.0)
        self.assertEqual(str(egreso["Fecha"])[:10], str(income["Fecha"])[:10])
        self.assertGreaterEqual(str(egreso["Fecha"]), str(income["Fecha"]))

        refund = advance.l10n_mx_cfdi_advance_refund_ids
        self.assertEqual(refund.state, "posted")
        self.assertEqual(refund.cfdi_document_id.state, "published")
        self.assertEqual(refund.amount_residual, 0.0)
        self.assertEqual(refund.invoice_date, invoice.invoice_date)
        self.assertEqual(
            refund.invoice_line_ids.account_id, advance.invoice_line_ids.account_id
        )
        self.assertEqual(invoice.amount_residual, 1160.0)
        self.assertEqual(advance.l10n_mx_cfdi_advance_left, 0.0)
        self.assertFalse(invoice.l10n_mx_cfdi_advance_pending)

    def test_complement_starts_from_what_is_left(self):
        """Ap. 9 of the guide: $1,160,000.00 less an advance of $348,000.00."""
        self._advance(348000.0)
        invoice = self._invoice(1000000.0, "PPD")
        invoice.action_l10n_mx_cfdi_apply_advance()
        invoice.action_post()
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        self.assertEqual(self.stamped[0]["FormaPago"], "99")
        self.assertEqual(invoice.amount_residual, 812000.0)
        self._register_invoice_payment(invoice)
        self.assertEqual(self.stamped[2]["TipoDeComprobante"], "P")
        docto = self.stamped[2]["Complemento"]["Pago"][0]["DoctoRelacionado"][0]
        self.assertEqual(int(docto["NumParcialidad"]), 1)
        self.assertAlmostEqual(float(docto["ImpSaldoAnt"]), 812000.0)
        self.assertAlmostEqual(float(docto["ImpPagado"]), 812000.0)
        self.assertAlmostEqual(float(docto["ImpSaldoInsoluto"]), 0.0)

    def test_advance_that_pays_a_whole_ppd_invoice(self):
        """The credit note lowers the invoice: there is no complement of it."""
        self._advance(1160.0)
        invoice = self._invoice(1000.0, "PPD")
        invoice.action_l10n_mx_cfdi_apply_advance()
        invoice.action_post()
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        self.assertEqual(invoice.amount_residual, 0.0)

    def test_what_is_left_goes_to_the_next_invoice(self):
        first = self._advance(1160.0)
        second = self._advance(580.0)
        invoice = self._invoice(200.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        # The oldest one is enough: the CFDI is not related to the other.
        self.assertEqual(invoice.l10n_mx_cfdi_advance_ids, first)
        invoice.action_post()
        self.assertEqual(invoice.amount_residual, 0.0)
        self.assertAlmostEqual(first.l10n_mx_cfdi_advance_left, 928.0)

        other = self._invoice(2000.0)
        self.assertAlmostEqual(other.l10n_mx_cfdi_advance_available, 1508.0)
        other.action_l10n_mx_cfdi_apply_advance()
        self.assertEqual(other.l10n_mx_cfdi_advance_ids, first + second)
        self.stamped.clear()
        other.action_post()
        self.assertEqual(
            [c["TipoDeComprobante"] for c in self.stamped], ["I", "E", "E"]
        )
        self.assertCountEqual(
            self._relation(self.stamped[0])[1],
            (first + second).mapped("cfdi_document_id.uuid"),
        )
        self.assertAlmostEqual(other.amount_residual, 2320.0 - 1508.0)
        self.assertEqual(first.l10n_mx_cfdi_advance_left, 0.0)
        self.assertEqual(second.l10n_mx_cfdi_advance_left, 0.0)

    def test_amounts_to_the_cent(self):
        """4.02 is not the total of any price in cents plus 16%."""
        advance = self._advance(4.02)
        self.assertAlmostEqual(advance.amount_total, 4.02)
        self.assertEqual(advance.amount_residual, 0.0)
        invoice = self._invoice(100.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        invoice.action_post()
        self.assertAlmostEqual(float(self.stamped[1]["Total"]), 4.02)
        self.assertAlmostEqual(invoice.amount_residual, 111.98)
        self.assertEqual(advance.l10n_mx_cfdi_advance_left, 0.0)
        for cents in range(1, 400):
            amount = cents / 100
            price_unit, tax_mode = self.company._l10n_mx_cfdi_advance_price(
                self.iva, amount, self.company.currency_id
            )
            total = self.iva._get_tax_details(
                price_unit,
                1.0,
                precision_rounding=0.01,
                document_tax_mode=tax_mode,
            )["total_included"]
            self.assertAlmostEqual(total, amount, places=2, msg=amount)

    def test_description_of_a_product_with_a_reference(self):
        self.advance_product.default_code = "ANT"
        advance = self._advance(116.0)
        line = advance.invoice_line_ids
        self.assertEqual(
            line._l10n_mx_cfdi_description(), "Anticipo del bien o servicio"
        )

    def test_rejected_credit_note_is_made_again(self):
        """The invoice keeps its CFDI, and the button only makes what is missing."""
        advance = self._advance(1160.0)
        invoice = self._invoice(2000.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.reject = "E"
        invoice.action_post()
        self.assertEqual(invoice.cfdi_document_id.state, "published")
        self.assertTrue(invoice.l10n_mx_cfdi_advance_pending)
        self.assertFalse(advance.l10n_mx_cfdi_advance_refund_ids)
        self.assertEqual(invoice.amount_residual, 2320.0)
        self.assertIn("Rejected by the PAC", invoice.message_ids[0].body)
        with self.assertRaises(UserError), self.env.cr.savepoint():
            invoice.action_l10n_mx_cfdi_apply_advance()

        self.reject = None
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        self.assertFalse(invoice.l10n_mx_cfdi_advance_pending)
        self.assertEqual(invoice.amount_residual, 1160.0)
        with self.assertRaises(UserError):
            invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertEqual(len(self.stamped), 2)

    def test_stamped_without_the_company_setting(self):
        self._advance(1160.0)
        self.company.l10n_mx_cfdi_auto = False
        invoice = self._invoice(2000.0)
        invoice.action_post()
        # Posted but not stamped yet: it is still in time.
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertFalse(self.stamped)
        invoice.action_generate_cfdi()
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        self.assertEqual(invoice.amount_residual, 1160.0)

    def test_stamped_invoice_takes_no_advance(self):
        invoice = self._invoice(1000.0)
        invoice.action_post()
        self._advance(1160.0)
        self.assertEqual(invoice.l10n_mx_cfdi_advance_available, 0.0)
        with self.assertRaises(UserError):
            invoice.action_l10n_mx_cfdi_apply_advance()

    def test_invoice_with_another_relation(self):
        replaced = self._invoice(1000.0)
        replaced.action_post()
        self._advance(1160.0)
        invoice = self._invoice(
            1000.0,
            cfdi_document_relation_type=self.env.ref(
                "l10n_mx_catalogs.c_tipo_relacion_4"
            ).id,
            cfdi_document_relations=[Command.set(replaced.cfdi_document_id.ids)],
        )
        with self.assertRaises(UserError):
            invoice.action_l10n_mx_cfdi_apply_advance()

    def test_advances_that_cannot_be_applied(self):
        other = self.customer.copy({"name": "Other customer"})
        self._advance(1160.0, other)
        given_back = self._advance(232.0)
        refund = given_back._reverse_moves(
            [{"invoice_date": fields.Date.context_today(given_back)}]
        )
        refund.payment_form_id = given_back.payment_form_id
        refund.action_post()
        self.assertEqual(given_back.l10n_mx_cfdi_advance_left, 0.0)
        invoice = self._invoice(1000.0)
        self.assertEqual(invoice.l10n_mx_cfdi_advance_available, 0.0)
        with self.assertRaises(UserError):
            invoice.action_l10n_mx_cfdi_apply_advance()

    def test_advance_taken_by_another_invoice(self):
        self._advance(1160.0)
        invoice = self._invoice(1000.0)
        other = self._invoice(1000.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        other.action_l10n_mx_cfdi_apply_advance()
        other.action_post()
        self.stamped.clear()
        with self.assertRaises(UserError):
            invoice.action_post()
        self.assertFalse(self.stamped)

    def test_only_related_to_what_is_applied(self):
        """The invoice is lowered after choosing its advances."""
        first = self._advance(116.0)
        self._advance(116.0)
        invoice = self._invoice(150.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertEqual(len(invoice.l10n_mx_cfdi_advance_ids), 2)
        invoice.invoice_line_ids.price_unit = 50.0
        invoice.action_post()
        self.assertEqual(invoice.l10n_mx_cfdi_advance_ids, first)
        self.assertEqual(
            self._relation(self.stamped[0]), ("07", [first.cfdi_document_id.uuid])
        )
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I", "E"])
        self.assertAlmostEqual(first.l10n_mx_cfdi_advance_left, 58.0)

    def test_remove_advances(self):
        self._advance(1160.0)
        invoice = self._invoice(1000.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        invoice.action_l10n_mx_cfdi_remove_advances()
        self.assertFalse(invoice.l10n_mx_cfdi_advance_ids)
        self.assertFalse(invoice.cfdi_document_relation_type)
        self.assertFalse(invoice.cfdi_document_relations)
        invoice.action_post()
        self.assertEqual([c["TipoDeComprobante"] for c in self.stamped], ["I"])
        self.assertIsNone(self._relation(self.stamped[0]))
        with self.assertRaises(UserError):
            invoice.action_l10n_mx_cfdi_remove_advances()

    def test_button_and_notice(self):
        self._advance(1160.0)
        invoice = self._invoice(2000.0)
        view = self.env.ref("account.view_move_form")
        arch = etree.fromstring(invoice.get_view(view.id, "form")["arch"])
        button = arch.xpath("//button[@name='action_l10n_mx_cfdi_apply_advance']")[0]

        def visible():
            return not safe_eval(
                button.get("invisible"),
                {
                    name: invoice[name]
                    for name in (
                        "l10n_mx_cfdi_advance_available",
                        "l10n_mx_cfdi_advance_pending",
                    )
                },
            )

        self.assertTrue(visible())
        with Form(invoice) as form:
            self.assertEqual(form.l10n_mx_cfdi_advance_available, 1160.0)
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertFalse(visible())
        self.reject = "E"
        invoice.action_post()
        self.assertTrue(visible())
        self.reject = None
        invoice.action_l10n_mx_cfdi_apply_advance()
        self.assertFalse(visible())

    def test_place_of_issue_of_the_branch(self):
        """LugarExpedicion is the postal code of the branch, not of the issuer."""
        zip_code = self.env["l10n_mx_catalogs.c_codigo_postal"].search(
            [("code", "=", "23400")], limit=1
        ) or self.env["l10n_mx_catalogs.c_codigo_postal"].create(
            {"code": "23400", "state_code": "BCS"}
        )
        self._advance(116.0)
        invoice = self._invoice(1000.0, "PPD")
        invoice.journal_id.l10n_mx_cfdi_zip_id = zip_code
        self.customer.vat = "XAXX010101000"
        invoice.action_l10n_mx_cfdi_apply_advance()
        invoice.action_post()
        self._register_invoice_payment(invoice)
        self.assertEqual(
            [c["TipoDeComprobante"] for c in self.stamped], ["I", "E", "P"]
        )
        for cfdi in self.stamped:
            self.assertEqual(cfdi["LugarExpedicion"], "23400")
            # The SAT asks for the same one in a CFDI to the general public.
            self.assertEqual(cfdi["Receptor"]["DomicilioFiscalReceptor"], "23400")
        invoice.journal_id.l10n_mx_cfdi_zip_id = False
        self.assertEqual(invoice._l10n_mx_cfdi_issue_zip(), self.issuer.zip)

    def test_payment_method_and_form_must_match(self):
        """The SAT guide: to be paid later is PPD with the form 99."""
        undefined = self.env.ref("l10n_mx_catalogs.c_forma_pago_99")
        transfer = self.env.ref("l10n_mx_catalogs.c_forma_pago_03")
        for method, form in (("PUE", undefined), ("PPD", transfer)):
            invoice = self._invoice(1000.0, method, payment_form_id=form.id)
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                invoice.action_post()
        self.assertFalse(self.stamped)
        self._invoice(1000.0, "PPD", payment_form_id=undefined.id).action_post()
        self.assertEqual(self.stamped[0]["FormaPago"], "99")
