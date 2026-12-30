Use this module after the PAC connection, issuers, and series are configured in
``l10n_mx_cfdi`` (see that module's Configuration).

## Customers

1. In the Invoicing app, go to Customers > Customers.
2. Create or open a customer with the correct VAT (RFC) and fiscal name.
3. On the **CFDI** tab, set:

   - Fiscal regime
   - Default CFDI usage
   - Default payment method
   - Default payment form

## Products

1. Go to Customers > Products (or open a product from Inventory).
2. Open an existing product or create a new one and enter the general
   information.
3. On the **CFDI** tab, set the SAT product code and unit of measure.

## Invoices

1. Go to Customers > Invoices and create a new record.
2. Select the customer. The fiscal data on the partner CFDI tab is required for
   stamping.
3. Add products that have a SAT product code.
4. Open the **CFDI** tab and set the payment method and payment form.
5. Confirm the invoice; it is stamped with the Mexican authority through the
   configured PAC. If **Check SAT list 69-B** is enabled in the CFDI
   settings (disabled by default), the module checks SAT list 69-B before
   signing and refuses the stamp if the customer RFC is listed as Presunto or
   Definitivo. Generic RFCs (``XAXX010101000`` / ``XEXX010101000``) are
   skipped. The list is stored in Odoo and refreshed daily by the scheduled
   action **CFDI: Refresh SAT list 69-B**.
6. Open the linked CFDI document from the invoice (or from the CFDI documents
   menu). The form opens with the PDF and XML. A PAC download error does not
   block the form; the files appear once the PAC returns them.
7. Use Send to deliver the invoice to the customer.

### Import CFDI

- Attach the vendor bill XML file in the chatter.
- Click the **Load from file** button.

## Payments

A payment of PPD invoices needs a payment complement. With automatic stamping,
it is stamped when the whole payment is applied to invoices, in a single CFDI
with all of them: they can be added to the payment one by one.

While a payment has a balance left, its complement is not stamped and the
payment shows a warning. To list these payments, use the **Payment complement
pending** filter. Payments of a closed fiscal year are left out.

The payment shows one button at a time:

- **Stamp complement and advance**, when the complement is pending and the balance
  is really a surplus: it stamps the complement with the invoices already paid,
  and then the income CFDI of the surplus.
- **Stamp payment complement**, when the complement is pending and there is no
  balance left.
- **Invoice the advance**, when only the income CFDI of the surplus is pending.

## Advances

The SAT asks for three CFDIs to apply an advance: the one of the advance, the one
of the invoice for its whole amount, related to the advance, and a credit note
that applies it.

1. In the draft invoice of a customer with advances, click **Apply advance**. The
   oldest ones needed to pay the invoice are related to it. To undo it, click
   **Remove advances**.
2. Confirm the invoice. Once it is stamped, the credit note of each advance is
   made, stamped and applied to it. What is left of an advance stays for the next
   invoice.
3. If a credit note fails, the invoice shows a warning: click **Apply advance**
   again.

An advance cannot be applied to an invoice that is already stamped, because its
CFDI must be related to the advance. It is only an advance when the product or
its price were not known when it was paid: otherwise the SAT asks for a PPD
invoice of the whole sale, with a payment complement of each payment.

## Place of issue

The CFDI must have the postal code of the branch that issues it. If a branch has
its own sales journal, set it in **CFDI place of issue** of the journal. Without
it, the postal code of the issuer is used.
