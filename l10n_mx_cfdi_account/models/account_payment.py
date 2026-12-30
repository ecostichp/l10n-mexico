import functools
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from satcfdi.create.cfd import pago20
from satcfdi.create.compute import make_impuestos_p, make_pago_totales

from odoo import Command, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Domain
from odoo.tools.float_utils import json_float_round

from odoo.addons.l10n_mx_cfdi.services import cfdi_builder

# A CFDI of type P has a single zero-amount concept plus the pagos complement.
PAYMENT_CONCEPT = {
    "ProductCode": "84111506",
    "UnitCode": "ACT",
    "Description": "Pago",
    "Quantity": 1,
    "UnitPrice": 0,
    "Subtotal": 0,
    "Total": 0,
    "TaxObject": "01",
}


class AccountPayment(models.Model):
    _inherit = "account.payment"

    cfdi_document_id = fields.Many2one(
        "l10n_mx_cfdi.document",
        string="CFDI",
        readonly=True,
        copy=False,
        compute="_compute_cfdi_document_id",
        store=True,
    )
    cfdi_document_state = fields.Selection(
        string="CFDI Status", readonly=True, related="cfdi_document_id.state"
    )

    related_cert_ids = fields.Many2many(
        "l10n_mx_cfdi.document", string="Documentos", readonly=True, copy=False
    )
    cfdi_use_id = fields.Many2one("l10n_mx_catalogs.c_uso_cfdi", string="Uso de CFDI")
    payment_form_id = fields.Many2one(
        "l10n_mx_catalogs.c_forma_pago", string="Forma de pago"
    )
    l10n_mx_cfdi_auto = fields.Boolean(
        string="CFDI Automatico", related="company_id.l10n_mx_cfdi_auto", readonly=True
    )

    l10n_mx_cfdi_enabled = fields.Boolean(
        string="CFDI Habilitado",
        related="company_id.l10n_mx_cfdi_enabled",
        readonly=True,
    )
    l10n_mx_cfdi_advance_amount = fields.Monetary(
        string="Unapplied surplus",
        compute="_compute_l10n_mx_cfdi_advance_amount",
        help="What the customer paid and no invoice took: an advance, to be "
        "invoiced with its own CFDI.",
    )
    l10n_mx_cfdi_missing_complement = fields.Boolean(
        string="Payment complement pending",
        compute="_compute_l10n_mx_cfdi_missing_complement",
        search="_search_l10n_mx_cfdi_missing_complement",
        help="The payment pays PPD invoices and has no stamped complement. "
        "Payments of a closed fiscal year are left out.",
    )

    @api.depends(
        "payment_type",
        "date",
        "move_id.state",
        "move_id.line_ids.amount_residual_currency",
        "related_cert_ids.state",
        "company_id.fiscalyear_lock_date",
    )
    def _compute_l10n_mx_cfdi_missing_complement(self):
        for payment in self:
            payment.l10n_mx_cfdi_missing_complement = (
                payment.payment_type == "inbound"
                and payment.move_id.state == "posted"
                and payment.date > (payment.company_id.fiscalyear_lock_date or date.min)
                and bool(payment._l10n_mx_cfdi_ppd_invoices())
                and not payment._l10n_mx_cfdi_published_payment_cfdi()
            )

    def _search_l10n_mx_cfdi_missing_complement(self, operator, value):
        if operator != "in":
            return NotImplemented
        closed = Domain.OR(
            Domain("company_id", "=", company.id)
            & Domain("date", "<=", company.fiscalyear_lock_date)
            for company in self.env["res.company"].sudo().search([])
            if company.fiscalyear_lock_date
        )
        # Stamped complements are excluded by their documents: a cancelled one
        # leaves the payment without a complement.
        stamped = self.env["l10n_mx_cfdi.document"]._search(
            [("type", "=", "P"), ("state", "=", "published")]
        )
        payments = self.sudo().search(
            ~closed
            & Domain("payment_type", "=", "inbound")
            & Domain("move_id.state", "=", "posted")
            & Domain("related_cert_ids", "not any", [("id", "in", stamped)])
        )
        # In two steps: in one, the database goes through every PPD invoice.
        invoice = "debit_move_id.move_id"
        partials = (
            self.env["account.partial.reconcile"]
            .sudo()
            .search(
                [
                    ("credit_move_id.move_id", "in", payments.move_id.ids),
                    (f"{invoice}.move_type", "=", "out_invoice"),
                    (f"{invoice}.cfdi_required", "=", True),
                    (f"{invoice}.payment_method_id.code", "=", "PPD"),
                ]
            )
        )
        moves = partials.credit_move_id.move_id
        return [("id", "in", payments.filtered(lambda p: p.move_id in moves).ids)]

    @api.depends(
        "move_id.state", "move_id.line_ids.amount_residual_currency", "payment_type"
    )
    def _compute_l10n_mx_cfdi_advance_amount(self):
        for payment in self:
            amount = 0.0
            # The payment states changed with Odoo 18: its posted entry decides.
            if payment.payment_type == "inbound" and payment.move_id.state == "posted":
                amount = -sum(
                    payment._l10n_mx_cfdi_open_receivable_lines().mapped(
                        "amount_residual_currency"
                    )
                )
            payment.l10n_mx_cfdi_advance_amount = max(amount, 0.0)

    def _l10n_mx_cfdi_open_receivable_lines(self):
        self.ensure_one()
        return self.move_id.line_ids.filtered(
            lambda line: (
                line.account_id.account_type == "asset_receivable"
                and not line.reconciled
            )
        )

    def action_l10n_mx_cfdi_invoice_advance(self):
        """Invoice the surplus of the payment as an advance, and apply it.

        The SAT asks for an income CFDI of an advance: PUE, with the payment
        form it was received with, and a single concept 84111506 «Anticipo del
        bien o servicio», unit ACT, its taxes included in the amount. The
        invoice is posted, stamped and reconciled with the surplus of the
        payment.

        A pending payment complement is stamped first. If the advance fails
        afterwards, the next attempt reuses that stamp: it is of the payment.

        The user asks for both stamps with the button, so they do not depend
        on the automatic stamping of the company.
        """
        self.ensure_one()
        amount = self.l10n_mx_cfdi_advance_amount
        if amount <= 0:
            raise UserError(
                self.env._("The payment %s has no surplus to invoice.", self.name)
            )
        company = self.company_id
        product = company._l10n_mx_cfdi_advance_product()
        if not product:
            raise UserError(self.env._("Set the advance product in the CFDI settings."))
        if self.l10n_mx_cfdi_missing_complement:
            self.create_payment_cfdi()
        invoice = (
            self.env["account.move"]
            .with_company(company)
            .create(self._l10n_mx_cfdi_advance_invoice_vals(product, amount))
        )
        invoice.action_post()
        if invoice.cfdi_document_id.state != "published":
            invoice.action_generate_cfdi()
        (
            self._l10n_mx_cfdi_open_receivable_lines()
            + invoice.line_ids.filtered(
                lambda line: line.account_id.account_type == "asset_receivable"
            )
        ).reconcile()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": invoice.id,
            "view_mode": "form",
        }

    def _l10n_mx_cfdi_advance_invoice_vals(self, product, amount):
        self.ensure_one()
        company = self.company_id
        partner = self.partner_id.commercial_partner_id
        taxes = (
            product.taxes_id.filtered(lambda tax: tax.company_id == company)
            or company.account_sale_tax_id
        )
        fiscal_position = (
            self.env["account.fiscal.position"]
            .with_company(company)
            ._get_fiscal_position(partner)
        )
        taxes = fiscal_position.map_tax(taxes)
        return {
            "move_type": "out_invoice",
            "cfdi_required": True,
            "company_id": company.id,
            "partner_id": self.partner_id.id,
            "currency_id": self.currency_id.id,
            "invoice_date": fields.Date.context_today(self),
            "fiscal_position_id": fiscal_position.id,
            "document_tax_mode": "tax_excluded",
            "payment_method_id": self.env.ref("l10n_mx_catalogs.c_metodo_pago_PUE").id,
            "payment_form_id": self.payment_form_id.id,
            "invoice_line_ids": [
                Command.create(
                    {
                        "product_id": product.id,
                        "name": "Anticipo del bien o servicio",
                        "quantity": 1,
                        "price_unit": self._l10n_mx_cfdi_advance_price_unit(
                            taxes, amount
                        ),
                        "tax_ids": [Command.set(taxes.ids)],
                    }
                )
            ],
        }

    def _l10n_mx_cfdi_advance_price_unit(self, taxes, amount):
        """Price unit without taxes whose total with ``taxes`` is ``amount``."""
        self.ensure_one()
        currency = self.currency_id
        rounding = self.company_id.tax_calculation_rounding_method

        def total(price_unit, special_mode=False):
            return taxes._get_tax_details(
                price_unit,
                1.0,
                precision_rounding=currency.rounding,
                rounding_method=rounding,
                special_mode=special_mode,
                document_tax_mode="tax_excluded",
            )

        base = currency.round(total(amount, "total_included")["total_excluded"])
        # A rounded base can miss the amount by a cent: try its neighbours.
        for candidate in (base, base - currency.rounding, base + currency.rounding):
            if not currency.compare_amounts(total(candidate)["total_included"], amount):
                return candidate
        return base

    @api.depends("related_cert_ids")
    def _compute_cfdi_document_id(self):
        for payment in self:
            payment.cfdi_document_id = False
            payment.cfdi_document_id = payment.related_cert_ids.filtered(
                lambda x: x.type == "P" and x.state == "published"
            )

    def action_generate_cfdi(self):
        self.ensure_one()

        if self._l10n_mx_cfdi_published_payment_cfdi():
            raise ValidationError(self.env._("The payment already has a related CFDI."))

        # A vendor payment has no complement: nothing to do, nor to check.
        if self.payment_type == "inbound":
            self.create_payment_cfdi()

    def _l10n_mx_cfdi_check_pays_invoices(self):
        """A payment complement needs an invoice paid by the payment.

        A surplus may remain: the surplus of an overpayment is an advance with
        its own income CFDI. The complement reports the whole amount received
        (Monto) and relates only what was applied to each invoice (ImpPagado).
        """
        if not self._l10n_mx_cfdi_complement_invoices():
            raise ValidationError(self.env._("The payment does not pay any invoice."))

    def _l10n_mx_cfdi_complement_invoices(self):
        """Invoices its payment complement relates: those the payment pays,
        except the advance invoice of its own surplus."""
        self.ensure_one()
        return self.reconciled_invoice_ids.filtered(
            lambda invoice: not invoice._l10n_mx_cfdi_is_advance()
        )

    def _l10n_mx_cfdi_published_payment_cfdi(self):
        """Published payment complement of the payment.

        Read from the documents, not from ``cfdi_document_id``: that stored
        field is not recomputed when its document is cancelled.
        """
        self.ensure_one()
        return self.related_cert_ids.filtered_domain(
            [("type", "=", "P"), ("state", "=", "published")]
        )

    def _l10n_mx_cfdi_ppd_invoices(self):
        """Invoices paid by the payment that need a payment complement."""
        self.ensure_one()
        return self.reconciled_invoice_ids.filtered(
            lambda invoice: (
                invoice.cfdi_required and invoice.payment_method_id.code == "PPD"
            )
        )

    def _l10n_mx_cfdi_stamp_on_reconcile(self):
        """Stamp the complement once the payment is fully applied.

        A payment has a single complement with all its invoices, which can be
        added one by one, so nothing is stamped while it has a balance left.
        When that balance is really a surplus, the user stamps the complement
        without it (``action_generate_cfdi``): the surplus is an advance with
        its own income CFDI, applied later with a credit note. From then on it
        cannot pay another PPD invoice, which would have no complement.
        """
        self.ensure_one()
        ppd_invoices = self._l10n_mx_cfdi_ppd_invoices()
        if not ppd_invoices:
            return
        complement = self._l10n_mx_cfdi_published_payment_cfdi()
        if not complement:
            if not self._l10n_mx_cfdi_open_receivable_lines():
                self.create_payment_cfdi()
            return
        unstamped = ppd_invoices.filtered(
            lambda invoice: not invoice.related_cert_ids & complement
        )
        if unstamped:
            raise UserError(
                self.env._(
                    "The payment %(payment)s already has its payment complement, "
                    "so its surplus cannot pay %(invoices)s. Invoice the surplus "
                    "as an advance and apply it with a credit note.",
                    payment=self.name,
                    invoices=", ".join(unstamped.mapped("name")),
                )
            )

    def create_payment_cfdi(self):
        """Create payment-type ('P') CFDI matching invoice payments if needed."""

        self.ensure_one()

        if self.payment_type != "inbound":
            raise ValidationError(self.env._("You can only create customer payments."))

        self._l10n_mx_cfdi_check_pays_invoices()

        payment_complement = self.prepare_payment_cfdi()

        invoices = self._l10n_mx_cfdi_complement_invoices()
        issuer = invoices.issuer_id
        issuer.ensure_one()

        receiver = invoices.receiver_id
        if not receiver:
            receiver = invoices.related_cert_ids.filtered_domain(
                [("type", "=", "I"), ("state", "=", "published")]
            ).mapped("receiver_id")[0]

        receiver.ensure_one()

        payment_cfdi = self.env["l10n_mx_cfdi.document"].create(
            {
                "type": "P",
                "issuer_id": issuer.id,
                "receiver_id": receiver.id,
                "related_payment_id": self.id,
            }
        )

        self.cfdi_use_id = self.env.ref("l10n_mx_catalogs.c_uso_cfdi_CP01").id

        try:
            fecha = self.move_id._format_cfdi_date_str(self.date)
            cfdi = self._l10n_mx_cfdi_payment_comprobante(
                issuer,
                receiver,
                payment_complement,
                fecha,
                payment_cfdi.serie,
                payment_cfdi.folio,
                invoices._l10n_mx_cfdi_issue_zip(),
            )

            payment_cfdi.publish(cfdi)
        except Exception:
            payment_cfdi.unlink()
            raise
        # Stamped: from here on nothing may drop the document.
        self.update(
            {
                "related_cert_ids": [(4, payment_cfdi.id)],
                "cfdi_document_id": payment_cfdi.id,
            }
        )
        steps = [functools.partial(self._l10n_mx_cfdi_link_to_invoices, payment_cfdi)]
        if self.move_id:
            steps.append(
                functools.partial(
                    self.move_id._l10n_mx_cfdi_post_document_attachments, payment_cfdi
                )
            )
        payment_cfdi._l10n_mx_cfdi_after_stamp(self, steps)

    def _l10n_mx_cfdi_link_to_invoices(self, payment_cfdi):
        for invoice in self._l10n_mx_cfdi_complement_invoices():
            invoice.related_cert_ids |= payment_cfdi

    def prepare_payment_cfdi(self):
        self.ensure_one()

        related_documents = []

        for invoice in self._l10n_mx_cfdi_complement_invoices():
            if not invoice.cfdi_document_id:
                raise ValidationError(
                    self.env._(
                        "Error al emitir CFDI tipo Comprobante de Pago. "
                        "La factura %s no tiene CFDI",
                        invoice.name,
                    )
                )

            existent_invoice_cfdi = invoice.related_cert_ids.filtered_domain(
                [("type", "=", "I"), ("state", "=", "published")]
            )
            existent_invoice_cfdi.ensure_one()

            existent_payments_cfdi = invoice.related_cert_ids.filtered_domain(
                [("type", "=", "P"), ("state", "=", "published")]
            )

            previous_balance, amount_paid = self._cfdi_docto_imp_amounts(invoice)

            objeto_imp, impuestos_dr = self._l10n_mx_cfdi_impuestos_dr(
                amount_paid, invoice, previous_balance
            )

            equivalencia = self._cfdi_docto_equivalencia_dr(invoice)

            docto = pago20.DoctoRelacionado(
                id_documento=existent_invoice_cfdi.uuid,
                moneda_dr=invoice.currency_id.name,
                num_parcialidad=len(existent_payments_cfdi) + 1,
                imp_saldo_ant=self._cfdi_amount(previous_balance, invoice.currency_id),
                imp_pagado=self._cfdi_amount(amount_paid, invoice.currency_id),
                objeto_imp_dr=objeto_imp,
                serie=existent_invoice_cfdi.serie or None,
                folio=existent_invoice_cfdi.folio or None,
                equivalencia_dr=equivalencia,
                impuestos_dr=impuestos_dr,
            )
            # Facturama Multiemisor expects MetodoDePagoDR (PUE/PPD) on each
            # related document; defaulting to PPD mismatches paid PUE invoices.
            metodo_dr = (
                invoice.payment_method_id.code if invoice.payment_method_id else None
            )
            if not metodo_dr and existent_invoice_cfdi.related_invoice_id:
                related_invoice = existent_invoice_cfdi.related_invoice_id
                if related_invoice.payment_method_id:
                    metodo_dr = related_invoice.payment_method_id.code
            if metodo_dr:
                docto["MetodoDePagoDR"] = metodo_dr
            related_documents.append(docto)

        forma_pago = self._cfdi_payment_form_code()
        # Monto is recomputed by satcfdi Pagos as sum(ImpPagado/EquivalenciaDR);
        # pass the payment amount as a seed for same-currency consistency.
        pago = pago20.Pago(
            fecha_pago=self.move_id._l10n_mx_cfdi_payment_datetime(self.date),
            forma_de_pago_p=forma_pago,
            moneda_p=self.currency_id.name,
            monto=self._cfdi_amount(self.amount, self.currency_id),
            # satcfdi make_pago_totales does monto * TipoCambioP; None is stored
            # when omitted incorrectly, so always pass 1 for MXN.
            tipo_cambio_p=self._cfdi_tipo_cambio_p(),
            docto_relacionado=related_documents,
        )
        pagos = pago20.Pagos(pago=[pago])
        self._cfdi_align_pago_monto(pagos)
        # satcfdi computes Totales in Pagos() (before the alignment above) and
        # multiplies by TipoCambioP without rounding: recompute them in MXN
        # with 2 decimals.
        pagos["Totales"] = self._l10n_mx_cfdi_pagos_totales(pagos)
        return pagos

    @api.model
    def _l10n_mx_cfdi_impuestos_dr(self, amount_paid, invoice, previous_balance):
        """Return ``(ObjetoImpDR, ImpuestosDR)`` of ``amount_paid`` of ``invoice``."""
        tax_data = self._compute_taxes(amount_paid, invoice, previous_balance)
        if not tax_data:
            return "01", None
        traslados = []
        retenciones = []
        for tax in tax_data:
            factor_type = tax.get("FactorType") or "Tasa"
            payload = {
                "base_dr": self._cfdi_amount(tax["Base"], invoice.currency_id),
                "impuesto_dr": cfdi_builder.tax_code_from_name(tax["Name"]),
                "tipo_factor_dr": factor_type,
            }
            # An exempt tax has neither rate nor amount.
            if factor_type != "Exento":
                payload["tasa_o_cuota_dr"] = cfdi_builder._dec_tasa(tax["Rate"])
                payload["importe_dr"] = self._cfdi_amount(
                    tax["Total"], invoice.currency_id
                )
            if tax["IsRetention"]:
                retenciones.append(pago20.RetencionDR(**payload))
            else:
                traslados.append(pago20.TrasladoDR(**payload))
        return "02", pago20.ImpuestosDR(
            traslados_dr=traslados or None,
            retenciones_dr=retenciones or None,
        )

    @api.model
    def _l10n_mx_cfdi_pagos_totales(self, pagos):
        """Totales of ``pagos``, in MXN with 2 decimals.

        satcfdi computes them in Pagos() and multiplies by TipoCambioP without
        rounding.
        """
        return {
            key: value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if isinstance(value, Decimal)
            else value
            for key, value in make_pago_totales(pagos["Pago"]).items()
        }

    @api.model
    def _l10n_mx_cfdi_payment_comprobante(
        self, issuer, receiver, pagos, fecha, serie, folio, zip_code=None
    ):
        """Comprobante of type P with the ``pagos`` complement.

        ``zip_code`` is the place of issue (LugarExpedicion), the one of the
        issuer by default.

        To the generic RFC (XAXX010101000) it has no InformacionGlobal, which
        belongs to the global Ingreso CFDI: Finkok rejects it elsewhere
        (CFDI40130), and the payment complements to the generic RFC it has
        stamped have none.
        """
        zip_code = zip_code or issuer.zip
        receiver_data = {
            "Name": receiver.name,
            "Rfc": receiver.vat,
            "CfdiUse": self.env.ref("l10n_mx_catalogs.c_uso_cfdi_CP01").code,
            "FiscalRegime": receiver.tax_regime.code,
            "TaxZipCode": receiver.zip,
        }
        if receiver.vat == "XAXX010101000":
            receiver_data["TaxZipCode"] = zip_code
            receiver_data["FiscalRegime"] = "616"
        # Keep Exportacion=01 (CFDI 4.0 / Facturama Multiemisor). Stripping
        # it made Multiemisor return ASP.NET "La solicitud no es válida."
        return cfdi_builder.build_comprobante(
            issuer=issuer,
            receiver=receiver_data,
            conceptos=[dict(PAYMENT_CONCEPT)],
            tipo_de_comprobante="P",
            lugar_expedicion=zip_code,
            moneda="XXX",
            # Serie and Folio are optional; a document without them (e.g. a
            # compensation) must omit them: satcfdi cannot write False.
            serie=serie or None,
            folio=folio or None,
            fecha=fecha,
            complemento=pagos,
            exportacion="01",
        )

    @api.model
    def _cfdi_amount(self, amount, currency):
        """Return ``amount`` as a Decimal with the decimals of ``currency``.

        ``Decimal(str(500.0))`` keeps a single decimal ("500.0") and satcfdi
        carries that exponent into BaseP/ImporteP and Totales; PACs such as
        Finkok reject it (CRPER654: amounts must have the decimals supported
        by the currency).
        """
        return Decimal(str(amount)).quantize(
            Decimal(1).scaleb(-currency.decimal_places), rounding=ROUND_HALF_UP
        )

    def _cfdi_docto_imp_amounts(self, invoice):
        """Return ``(ImpSaldoAnt, ImpPagado)`` in invoice (MonedaDR) currency.

        ``account.partial.reconcile.amount`` is company currency; ImpPagado must
        use the debit/invoice currency amount so sum(ImpPagado/EquivalenciaDR)
        matches Monto (payment currency) within SAT/Facturama limits.
        """
        self.ensure_one()
        amount_paid = 0.0
        previous_balance = invoice.amount_residual
        for partial in invoice.line_ids.matched_credit_ids:
            if partial.credit_move_id.move_id != self.move_id:
                continue
            # Prefer invoice-currency amount; fall back to company amount.
            paid = float(partial._l10n_mx_cfdi_applied()[0]) or partial.amount
            amount_paid += paid
            previous_balance += paid
        return (
            json_float_round(previous_balance, 2),
            json_float_round(amount_paid, 2),
        )

    def _cfdi_align_pago_monto(self, pagos):
        """Ensure Pago.Monto matches payment amount when currencies align.

        satcfdi overwrites Monto from ImpPagado/EquivalenciaDR. When the
        payment and all related documents share a currency, force Monto to the
        registered payment amount (2 dp) and scale the single ImpPagado if the
        reconcile residual drifted by a cent. A larger difference is the
        surplus of an overpayment: it was not paid to the invoice, so ImpPagado
        stays and Monto is the whole amount received.
        """
        self.ensure_one()
        pago_nodes = pagos.get("Pago") or []
        if not pago_nodes:
            return
        pago = pago_nodes[0]
        payment_amount = self._cfdi_amount(self.amount, self.currency_id)
        doctos = list(pago.get("DoctoRelacionado") or [])
        if not doctos:
            return
        same_currency = all(
            str(d.get("MonedaDR") or self.currency_id.name) == self.currency_id.name
            for d in doctos
        )
        if not same_currency:
            self._cfdi_convert_pago_amounts(pago, doctos)
            # What was received, also when a surplus was not paid to an invoice.
            pago["Monto"] = payment_amount
            return
        paid_sum = sum(Decimal(str(d.get("ImpPagado") or 0)) for d in doctos)
        if paid_sum == payment_amount:
            pago["Monto"] = payment_amount
            return
        if (
            len(doctos) == 1
            and paid_sum
            and abs(payment_amount - paid_sum) <= Decimal("0.01")
        ):
            # Absorb 1-cent reconcile drift into ImpPagado / balances.
            docto = doctos[0]
            delta = payment_amount - Decimal(str(docto.get("ImpPagado") or 0))
            docto["ImpPagado"] = payment_amount
            if docto.get("ImpSaldoAnt") is not None:
                docto["ImpSaldoAnt"] = Decimal(str(docto["ImpSaldoAnt"])) + delta
            if docto.get("ImpSaldoInsoluto") is not None:
                docto["ImpSaldoInsoluto"] = (
                    Decimal(str(docto["ImpSaldoAnt"])) - payment_amount
                )
        pago["Monto"] = payment_amount

    def _cfdi_convert_pago_amounts(self, pago, doctos):
        """Set Monto and ImpuestosP in the payment currency.

        satcfdi divides ImpPagado by EquivalenciaDR without rounding, and adds
        up the taxes of the documents without converting them.

        BaseP and ImporteP carry 6 decimals, not those of the currency: the PAC
        divides by EquivalenciaDR again and rejects any other rounding
        (CRP20268 and CRP20274).
        """
        self.ensure_one()
        monto = Decimal(0)
        converted = []
        for docto in doctos:
            rate = docto.get("EquivalenciaDR") or Decimal(1)
            monto += docto["ImpPagado"] / rate
            taxes = {}
            for key, nodes in (docto.get("ImpuestosDR") or {}).items():
                taxes[key] = [
                    {
                        **node,
                        **{
                            field: node[field] / rate
                            for field in ("BaseDR", "ImporteDR")
                            if node.get(field) is not None
                        },
                    }
                    for node in nodes or []
                ]
            converted.append({"ImpuestosDR": taxes})
        pago["Monto"] = self._cfdi_amount(monto, self.currency_id)
        impuestos_p = make_impuestos_p(converted)
        for nodes in (impuestos_p or {}).values():
            for node in nodes:
                for field in ("BaseP", "ImporteP"):
                    if node.get(field) is not None:
                        node[field] = node[field].quantize(
                            Decimal("0.000001"), rounding=ROUND_HALF_UP
                        )
        pago["ImpuestosP"] = impuestos_p

    def _cfdi_payment_form_code(self):
        """SAT FormaDePagoP from the payment (not the journal entry).

        ``account.payment.register`` stores ``payment_form_id`` on the payment.
        The related ``move_id`` often has no Forma de pago, which previously
        sent ``PaymentForm: "False"`` to Facturama ("Forma de pago inválida").
        The SAT does not accept 99 (to be defined), the form of a PPD invoice.
        """
        self.ensure_one()
        form = self.payment_form_id or self.move_id.payment_form_id
        if not form:
            invoices = self.reconciled_invoice_ids
            form = invoices[:1].payment_form_id if invoices else form
        code = form.code if form else False
        if not code or code == "99":
            raise ValidationError(
                self.env._(
                    "Payment form (Forma de pago) is required to generate a "
                    "payment CFDI (complemento de pago)."
                )
            )
        return code

    def _cfdi_tipo_cambio_p(self):
        """MXN pesos per 1 unit of payment currency (TipoCambioP)."""
        self.ensure_one()
        mxn = self.env.ref("base.MXN")
        if self.currency_id == mxn:
            return Decimal("1")
        # SAT allows up to 6 decimal places for TipoCambioP.
        return self._cfdi_exchange_rate(mxn, Decimal("0.000001"))

    def _cfdi_docto_equivalencia_dr(self, invoice):
        """Units of document currency per 1 unit of payment currency.

        What the reconciliation applied, so ImpPagado = Monto x EquivalenciaDR.
        It is the rate of the date of the payment, unless it was registered
        with what was received and the difference as an exchange difference:
        then Odoo applies another rate, e.g. the one of the bank.
        """
        self.ensure_one()
        if invoice.currency_id == self.currency_id:
            return Decimal("1")
        # SAT allows up to 10 decimal places for EquivalenciaDR.
        precision = Decimal("0.0000000001")
        partials = invoice.line_ids.matched_credit_ids.filtered(
            lambda partial: partial.credit_move_id.move_id == self.move_id
        )
        company_currency = self.company_id.currency_id
        if partials and company_currency in (self.currency_id | invoice.currency_id):
            applied = [partial._l10n_mx_cfdi_applied() for partial in partials]
            paid = sum(amounts[0] for amounts in applied)
            received = sum(amounts[1] for amounts in applied)
            if paid and received:
                return (paid / received).quantize(precision, rounding=ROUND_HALF_UP)
        return self._cfdi_exchange_rate(invoice.currency_id, precision)

    def _cfdi_exchange_rate(self, to_currency, precision):
        """Units of ``to_currency`` per 1 unit of payment currency.

        ``_convert(1.0)`` would round the rate to the decimals of
        ``to_currency``.
        """
        self.ensure_one()
        rate = self.currency_id._get_conversion_rate(
            self.currency_id, to_currency, self.company_id, self.date
        )
        return Decimal(str(rate or 1.0)).quantize(precision, rounding=ROUND_HALF_UP)

    def _compute_taxes(self, amount_paid, invoice, previous_balance=None):
        """Taxes of ``amount_paid``, in proportion to the taxes of the invoice.

        The taxes are those of the CFDI concepts of the invoice, grouped by
        tax, factor type and rate. So each rate keeps its own base when an
        invoice mixes them, and exempt taxes, which have no tax line in Odoo,
        are included. As satcfdi does for partial payments, each amount is the
        rounded share paid so far minus the rounded share paid before, so the
        payments of an invoice add up to its taxes.

        ``previous_balance`` is the balance before this payment (ImpSaldoAnt);
        by default, nothing was paid before.
        """
        currency = invoice.currency_id
        total = Decimal(str(invoice.amount_total))
        if not total:
            return []
        if previous_balance is None:
            previous_balance = invoice.amount_total
        paid_before = total - Decimal(str(previous_balance))
        share_before = paid_before / total
        share_after = (paid_before + Decimal(str(amount_paid))) / total

        groups = {}
        for item in invoice.gather_invoice_cfdi_items_data():
            for tax in item.get("Taxes", []):
                key = (tax["Name"], tax["IsRetention"], tax["FactorType"], tax["Rate"])
                group = groups.setdefault(
                    key, dict(tax, Base=Decimal(0), Total=Decimal(0))
                )
                group["Base"] += Decimal(str(tax["Base"]))
                group["Total"] += Decimal(str(tax["Total"]))

        def share(amount):
            return self._cfdi_amount(
                amount * share_after, currency
            ) - self._cfdi_amount(amount * share_before, currency)

        return [
            dict(
                group,
                Base=float(share(group["Base"])),
                Total=float(share(group["Total"])),
            )
            for group in groups.values()
        ]

    def cancel_payment_cfdi(self):
        self.ensure_one()

        for cfdi in self.related_cert_ids:
            if cfdi.state == "published":
                cfdi.cancel("02")
