from uuid import uuid4

from odoo import api, fields, models, _
from odoo.tools import formatLang


class PosPaymentCorrectionWizard(models.TransientModel):
    _name = 'pos.payment.correction.wizard'
    _description = 'Correct POS Payment'

    order_id = fields.Many2one('pos.order', required=True, readonly=True)
    currency_id = fields.Many2one(related='order_id.currency_id')
    available_payment_method_ids = fields.Many2many(related='order_id.available_payment_method_ids')
    payment_method_id = fields.Many2one('pos.payment.method', required=True)
    partner_id = fields.Many2one('res.partner')
    amount = fields.Monetary(required=True)
    cash_change = fields.Monetary(string='Cash returned')
    reason = fields.Text(required=True)
    evidence = fields.Text()
    preview = fields.Text(readonly=True)
    token = fields.Char(readonly=True)
    request_uuid = fields.Char(default=lambda self: str(uuid4()), readonly=True)
    correction_id = fields.Integer(readonly=True)
    state = fields.Selection([
        ('draft', 'Draft'), ('preview', 'Preview'), ('pending', 'Pending'),
        ('unknown', 'Unknown'), ('refused', 'Refused'), ('applied', 'Applied'),
    ], default='draft', readonly=True)
    message = fields.Text(readonly=True)

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        order = self.env['pos.order'].browse(values.get('order_id') or self.env.context.get('default_order_id')).exists()
        if order:
            pending = order.get_pending_payment_correction()
            if pending:
                values.update(pending['proposal'])
                values.update({key: pending[key] for key in ('correction_id', 'state', 'message')})
                return values
            tender = order.payment_ids.filtered(lambda payment: not payment.is_change)[:1]
            values.update({
                'payment_method_id': tender.payment_method_id.id,
                'partner_id': order.partner_id.id,
                'amount': tender.amount,
                'cash_change': -sum(order.payment_ids.filtered('is_change').mapped('amount')),
            })
        return values

    def _proposal(self):
        self.ensure_one()
        return {
            'payment_method_id': self.payment_method_id.id,
            'amount': self.amount,
            'cash_change': self.cash_change,
            'partner_id': self.partner_id.id or False,
            'reason': self.reason,
            'evidence': self.evidence or '',
        }

    def _reopen(self):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Correct Payment'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_preview(self):
        self.ensure_one()
        result = self.order_id.preview_payment_correction(self._proposal())
        lines = []
        for label, allocation in [(_("Before"), result['before']), (_("After"), result['after'])]:
            lines.append(_(
                "%(label)s · %(method)s %(amount)s · Cash returned %(change)s",
                label=label, method=allocation['method'],
                amount=formatLang(self.env, allocation['amount'], currency_obj=self.currency_id),
                change=formatLang(self.env, allocation['cash_returned'], currency_obj=self.currency_id),
            ))
            if allocation['customer']:
                lines.append(_("Customer %(customer)s", customer=allocation['customer']))
        if result['provider_action']:
            lines.append(result['provider_action'])
        self.write({
            'preview': '\n'.join(lines),
            'token': result['token'],
            'state': 'preview',
        })
        return self._reopen()

    def _handle_result(self, result):
        self.write({
            'state': result['state'],
            'correction_id': result.get('correction_id') or 0,
            'message': result.get('message') or '',
        })
        return {'type': 'ir.actions.act_window_close'} if self.state == 'applied' else self._reopen()

    def action_confirm(self):
        self.ensure_one()
        return self._handle_result(self.order_id.confirm_payment_correction(
            self._proposal(), self.token, self.request_uuid,
        ))

    def action_resume(self):
        self.ensure_one()
        return self._handle_result(self.order_id.resume_payment_correction(self.correction_id))
