from hashlib import sha256
from json import dumps
from math import isfinite
from typing import NamedTuple
from uuid import UUID

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PaymentCorrectionPlan(NamedTuple):
    tender: models.Model
    change: models.Model
    cash_method: models.Model
    proposal: dict
    before: dict
    after: dict
    token: str
    source_reference: str | bool
    target_reference: str | bool


class PosPaymentCorrection(models.Model):
    _name = 'pos.payment.correction'
    _description = 'POS Payment Correction'

    order_id = fields.Many2one('pos.order', required=True, ondelete='restrict', index=True)
    session_id = fields.Many2one(related='order_id.session_id', store=True, index=True)
    operator_id = fields.Many2one('res.users', required=True)
    request_uuid = fields.Char(required=True)
    request_digest = fields.Char(required=True)
    token = fields.Char(required=True)
    proposal = fields.Json(required=True)
    before = fields.Json(required=True)
    after = fields.Json(required=True)
    provider_reference = fields.Char()
    provider_result = fields.Char()
    state = fields.Selection([
        ('pending', 'Pending'), ('unknown', 'Unknown'),
        ('refused', 'Refused'), ('applied', 'Applied'),
    ], required=True)

    _unique_request = models.Constraint(
        'UNIQUE(order_id, request_uuid)', 'This payment correction request already exists.',
    )

    def _status(self):
        self.ensure_one()
        messages = {
            'pending': _("The provider operation is ready to confirm."),
            'unknown': _("The provider result is unknown. Check its status before closing the session."),
            'refused': _("The provider refused the reversal. The original payment was kept."),
        }
        return {'state': self.state, 'correction_id': self.id, 'message': messages.get(self.state, False)}


class PosPaymentMethod(models.Model):
    _inherit = 'pos.payment.method'

    def _prepare_pos_payment_correction(self, role, order, payment, proposal):
        """Return (action, reference). Extensions may verify evidence, without moving money."""
        self.ensure_one()
        if self.payment_method_type == 'none' and self.type in ('cash', 'bank', 'pay_later'):
            if role == 'target' or not (payment.transaction_id or payment.payment_ref_no or payment.is_forced):
                return ('local', False)
        raise UserError(_("Corrections for payment method %s require a supported integration.", self.name))

    def _resolve_pos_payment_correction(self, correction, mode):
        """Return (outcome, reference). Submit must be idempotent for request_uuid."""
        raise UserError(_("This integration cannot safely reverse the original payment."))


class PosOrder(models.Model):
    _inherit = 'pos.order'

    def _pos_payment_correction_records(self):
        return self.env['pos.payment.correction'].sudo().search([
            ('order_id', 'in', self.ids), ('state', 'in', ('pending', 'unknown')),
        ])

    def _check_pos_payment_correction_pending(self):
        if self._pos_payment_correction_records():
            raise UserError(_("Resolve the pending payment correction before changing this order."))

    def _check_pos_payment_correction_eligible(self):
        self.ensure_one()
        self.check_access('write')
        if self.state != 'paid' or self.nb_print or self.account_move or self.session_id.state != 'opened':
            raise UserError(_("Only paid, unprinted orders in an open session without posted accounting can be corrected."))
        if self.payment_ids.account_move_id:
            raise UserError(_("A payment on this order already has an accounting entry."))

    def _payment_correction_plan(self, proposal):
        self._check_pos_payment_correction_eligible()
        tender = self.payment_ids.filtered(lambda payment: not payment.is_change)
        change = self.payment_ids - tender
        if len(tender) != 1 or len(change) > 1 or any(
            payment.foreign_currency_id and payment.foreign_currency_id != self.currency_id
            for payment in self.payment_ids
        ):
            raise UserError(_("This correction supports one tender in the order currency and its cash change."))
        if change and (change.amount >= 0 or change.payment_method_id.type != 'cash'):
            raise UserError(_("The existing change line does not record cash returned to the customer."))

        if not isinstance(proposal, dict):
            raise UserError(_("Enter the payment correction details."))
        amount = proposal.get('amount')
        cash_change = proposal.get('cash_change')
        if any(type(value) not in (int, float) or not isfinite(value) for value in (amount, cash_change)):
            raise UserError(_("Enter valid tender and change amounts."))
        reason = proposal.get('reason')
        evidence = proposal.get('evidence', '')
        if not isinstance(reason, str) or not reason.strip() or not isinstance(evidence, str):
            raise UserError(_("Enter a reason for the correction."))

        method_id, partner_id = proposal.get('payment_method_id'), proposal.get('partner_id')
        if type(method_id) is not int or (partner_id and type(partner_id) is not int):
            raise UserError(_("Select an available payment method and customer."))
        target = self.config_id.payment_method_ids.filtered(lambda method: method.id == method_id and method.active)
        if not target:
            raise UserError(_("The replacement payment method is not available on this register."))
        partner = self.env['res.partner'].browse(partner_id).exists()
        partner.check_access('read')
        if partner.company_id and partner.company_id != self.company_id:
            raise UserError(_("The customer belongs to another company."))
        if target.type == 'pay_later' and not partner:
            raise UserError(_("A customer must be set on the order to pay with a customer account."))

        currency = self.currency_id
        amount, cash_change = currency.round(amount), currency.round(cash_change)
        if amount and target.type == 'bank':
            target._check_bank_payment_journal(amount, currency.rounding)
        cash_method = change.payment_method_id or self.config_id.payment_method_ids.filtered(
            lambda method: method.type == 'cash',
        )[:1]
        if cash_change < 0 or (cash_change and (amount <= 0 or not cash_method or target.type == 'pay_later')):
            raise UserError(_("Cash returned requires a positive tender and a cash payment method."))
        total = self.amount_total
        if self.refunded_order_id and currency.is_zero(self.refunded_order_id.amount_total + total):
            total = -self.refunded_order_id.amount_paid
        net = amount - cash_change
        if self.config_id.cash_rounding and self.config_id.only_round_cash_method and target.type != 'cash':
            payable = amount + (self._get_rounded_amount(total - amount, force_round=True) if cash_change else total - amount)
        else:
            payable = self._get_rounded_amount(total, force_round=target.type == 'cash')
        if currency.compare_amounts(net, payable) or (net and amount * net <= 0):
            raise UserError(_("The tender less cash returned must match the amount due."))

        values = {
            'payment_method_id': target.id, 'partner_id': partner.id or False,
            'amount': amount, 'cash_change': cash_change,
            'reason': reason.strip(), 'evidence': evidence.strip(),
        }
        source_action, source_ref = tender.payment_method_id._prepare_pos_payment_correction(
            'source', self, tender, values,
        )
        target_action, target_ref = target._prepare_pos_payment_correction('target', self, tender, values)
        if source_action not in ('local', 'reverse') or target_action not in ('local', 'capture'):
            raise UserError(_("This payment correction is not supported by the integration."))
        if (source_action == 'reverse' and not source_ref) or (target_action == 'capture' and not target_ref):
            raise UserError(_("The integration did not provide a verified transaction reference."))
        if source_action == 'reverse' and source_ref == target_ref:
            raise UserError(_("A transaction used as the replacement cannot also be reversed."))

        def allocation(method, paid, returned, customer):
            return {
                'method': method.name, 'amount': paid, 'cash_returned': returned,
                'currency': currency.name, 'customer': customer.name or False,
            }

        before = allocation(tender.payment_method_id, tender.amount, -change.amount if change else 0, self.partner_id)
        after = allocation(target, amount, cash_change, partner)
        snapshot = (
            self.id, self.session_id.id, self.state, self.nb_print, self.partner_id.id, self.amount_total,
            [(p.id, p.payment_method_id.id, p.amount, p.payment_date, p.transaction_id) for p in self.payment_ids],
            values, before, after, cash_method.id, payable, source_action, source_ref, target_action, target_ref,
        )
        token = sha256(dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()
        return PaymentCorrectionPlan(
            tender, change, cash_method, values, before, after, token,
            source_ref if source_action == 'reverse' else False,
            target_ref if target_action == 'capture' else False,
        )

    def preview_payment_correction(self, proposal):
        self._check_pos_payment_correction_eligible()
        self._check_pos_payment_correction_pending()
        plan = self._payment_correction_plan(proposal)
        return {
            'token': plan.token, 'before': plan.before, 'after': plan.after,
            'provider_action': _("Reverse transaction %s", plan.source_reference) if plan.source_reference else False,
        }

    def _lock_payment_correction(self):
        sessions = self.session_id
        sessions.lock_for_update()
        self.lock_for_update()
        sessions.invalidate_recordset()
        self.invalidate_recordset()
        self.payment_ids.lock_for_update()
        self.payment_ids.invalidate_recordset()

    def _check_payment_correction_mutation(self):
        orders = self.filtered(lambda order: order.state == 'paid')
        if orders:
            orders._lock_payment_correction()
            orders._check_pos_payment_correction_pending()

    def get_pending_payment_correction(self):
        self.ensure_one()
        self.check_access('write')
        operation = self._pos_payment_correction_records()[:1]
        if not operation:
            return False
        return dict(operation._status(), proposal=operation.proposal)

    def confirm_payment_correction(self, proposal, token, request_uuid):
        self.ensure_one()
        self.check_access('write')
        try:
            request_uuid = str(UUID(request_uuid))
        except (ValueError, TypeError, AttributeError):
            raise UserError(_("The correction request is invalid.")) from None
        request_digest = sha256(dumps(proposal, sort_keys=True).encode()).hexdigest()
        self._lock_payment_correction()
        corrections = self.env['pos.payment.correction'].sudo()
        previous = corrections.search([('order_id', '=', self.id), ('request_uuid', '=', request_uuid)], limit=1)
        if previous:
            if previous.token != token or previous.request_digest != request_digest:
                raise UserError(_("This request was already used for a different correction."))
            return previous._status()
        self._check_pos_payment_correction_pending()
        plan = self._payment_correction_plan(proposal)
        if token != plan.token:
            raise UserError(_("The order or payment has changed. Preview the correction again."))
        operation = corrections.create({
            'order_id': self.id, 'operator_id': self.env.uid, 'request_uuid': request_uuid, 'request_digest': request_digest,
            'proposal': plan.proposal, 'token': token, 'before': plan.before, 'after': plan.after,
            'state': 'pending' if plan.source_reference else 'applied', 'provider_reference': plan.source_reference,
        })
        self.session_id._advance_payment_correction_revision()
        if not plan.source_reference:
            self._apply_payment_correction(plan, operation)
        return operation._status()

    def resume_payment_correction(self, correction_id):
        self.ensure_one()
        self.check_access('write')
        operation = self._pos_payment_correction_records().filtered(lambda item: item.id == correction_id)
        if not operation:
            operation = self.env['pos.payment.correction'].sudo().browse(correction_id).exists().filtered(
                lambda item: item.order_id.id == self.id,
            )
            if not operation:
                raise UserError(_("This correction does not belong to the order."))
            return operation._status()

        plan = self._payment_correction_plan(operation.proposal)
        if plan.token != operation.token:
            raise UserError(_("The order or payment has changed. Check the provider status before proceeding."))
        method = plan.tender.payment_method_id
        outcome, reference = method._resolve_pos_payment_correction(operation, 'lookup')
        if outcome == 'not_found' and operation.state == 'pending':
            outcome, reference = method._resolve_pos_payment_correction(operation, 'submit')

        self._lock_payment_correction()
        operation.lock_for_update()
        operation.invalidate_recordset()
        if operation.state in ('applied', 'refused'):
            return operation._status()
        if outcome == 'confirmed' and reference:
            plan = self._payment_correction_plan(operation.proposal)
            if plan.token != operation.token:
                raise UserError(_("The order or payment has changed since the provider operation was prepared."))
            operation.write({'state': 'applied', 'provider_result': reference})
            self._apply_payment_correction(plan, operation)
            self.session_id._advance_payment_correction_revision()
        elif outcome == 'refused':
            operation.write({'state': 'refused', 'provider_result': reference})
            self.session_id._advance_payment_correction_revision()
        else:
            operation.write({'state': 'unknown', 'provider_result': reference})
        return operation._status()

    def _apply_payment_correction(self, plan, operation):
        tender, change, values = plan.tender, plan.change, plan.proposal
        before, after = plan.before, plan.after
        if (self.partner_id.id or False) != values['partner_id']:
            self.partner_id = values['partner_id']
        tender_values = {'payment_method_id': values['payment_method_id'], 'amount': values['amount']}
        if tender.foreign_currency_id == self.currency_id:
            tender_values['amount_currency'] = values['amount']
        if plan.source_reference or plan.target_reference:
            tender_values.update({
                'transaction_id': plan.target_reference, 'payment_ref_no': False,
                'payment_status': 'done' if plan.target_reference else False,
                'card_type': False, 'card_brand': False, 'card_no': False, 'cardholder_name': False,
                'payment_method_authcode': False, 'payment_method_issuer_bank': False,
                'payment_method_payment_mode': False, 'ticket': False, 'is_forced': False,
            })
        tender.write(tender_values)
        if values['cash_change']:
            change_values = {'amount': -values['cash_change']}
            if change:
                if change.foreign_currency_id == self.currency_id:
                    change_values['amount_currency'] = -values['cash_change']
                change.write(change_values)
            else:
                self.env['pos.payment'].create({
                    **change_values, 'pos_order_id': self.id,
                    'payment_method_id': plan.cash_method.id, 'payment_date': tender.payment_date, 'is_change': True,
                })
        else:
            change.unlink()
        self._compute_prices()
        if not self._is_pos_order_paid():
            raise UserError(_("The corrected payment does not settle the order."))
        self.message_post(body=_(
            "Payment corrected from %(old)s %(old_amount)s to %(new)s %(new_amount)s. "
            "Cash returned: %(old_change)s → %(new_change)s. Reason: %(reason)s",
            old=before['method'], old_amount=before['amount'], new=after['method'], new_amount=after['amount'],
            old_change=before['cash_returned'], new_change=after['cash_returned'], reason=operation.proposal['reason'],
        ))

    def write(self, vals):
        if vals.keys() & {'payment_ids', 'partner_id', 'state', 'nb_print', 'account_move', 'session_id'}:
            self._check_payment_correction_mutation()
        return super().write(vals)


class PosPayment(models.Model):
    _inherit = 'pos.payment'

    @api.model_create_multi
    def create(self, vals_list):
        orders = self.env['pos.order'].browse([vals['pos_order_id'] for vals in vals_list if vals.get('pos_order_id')])
        orders._check_payment_correction_mutation()
        return super().create(vals_list)

    def write(self, vals):
        if vals.keys() - {'name'}:
            (self.pos_order_id | self.env['pos.order'].browse(vals.get('pos_order_id')))._check_payment_correction_mutation()
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_pending_correction_payment(self):
        self.pos_order_id._check_payment_correction_mutation()


class PosSession(models.Model):
    _inherit = 'pos.session'

    payment_correction_revision = fields.Integer(readonly=True, copy=False)

    def _advance_payment_correction_revision(self):
        self.ensure_one()
        self.sudo().payment_correction_revision += 1

    def _validate_session_accounting(self):
        self.lock_for_update()
        if self.env['pos.payment.correction'].sudo().search_count([
            ('session_id', '=', self.id), ('state', 'in', ('pending', 'unknown')),
        ], limit=1):
            raise UserError(_("Resolve the pending payment corrections before posting session accounting."))
        return super()._validate_session_accounting()
