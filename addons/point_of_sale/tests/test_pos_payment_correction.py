from unittest.mock import patch
from uuid import uuid4

from odoo import tests
from odoo.exceptions import UserError
from odoo.addons.point_of_sale.tests.common import CommonPosTest


@tests.tagged('post_install', '-at_install')
class TestPosPaymentCorrection(CommonPosTest):

    def _order(self, total=10, tender=10, change=0):
        order, _ = self.create_backend_pos_order({
            'line_data': [{
                'product_id': self.ten_dollars_no_tax.product_variant_id.id,
                'price_unit': total,
            }],
            'payment_data': [{'payment_method_id': self.bank_payment_method.id, 'amount': total}],
        })
        payment = order.payment_ids
        payment.amount = tender
        if change:
            self.env['pos.payment'].create({
                'pos_order_id': order.id,
                'payment_method_id': self.cash_payment_method.id,
                'amount': -change,
                'is_change': True,
                'payment_date': payment.payment_date,
            })
        order._compute_prices()
        order.session_id.state = 'opened'
        return order

    def _proposal(self, method, amount=10, change=0, partner=False):
        return {
            'payment_method_id': method.id,
            'amount': amount,
            'cash_change': change,
            'partner_id': partner.id if partner else False,
            'reason': 'Correct tender',
            'evidence': '',
        }

    def test_cash_with_returned_change(self):
        order = self._order(2856, 2900, 44)
        tender = order.payment_ids.filtered(lambda p: not p.is_change)
        cash_return = order.payment_ids.filtered('is_change')
        original_uuid, original_date = tender.uuid, tender.payment_date
        proposal = self._proposal(self.cash_payment_method, 2900, 44)
        preview = order.preview_payment_correction(proposal)
        self.assertEqual(preview['after']['cash_returned'], 44)
        request = str(uuid4())
        result = order.confirm_payment_correction(proposal, preview['token'], request)
        self.assertEqual(result['state'], 'applied')
        self.assertEqual((tender.amount, cash_return.amount), (2900, -44))
        self.assertEqual(tender.payment_method_id, self.cash_payment_method)
        self.assertEqual((tender.uuid, tender.payment_date), (original_uuid, original_date))
        self.assertEqual(order.amount_paid, 2856)
        self.assertEqual(order.confirm_payment_correction(proposal, preview['token'], request), result)
        order.session_id.close_session_from_ui({self.cash_payment_method.id: 2856})
        self.assertEqual(order.session_id.state, 'closed')
        self.assertEqual(sum(order.session_id.bank_statement_line_ids.mapped('amount')), 2856)
        self.assertFalse(self.env['account.payment'].search_count([('pos_session_id', '=', order.session_id.id)]))

    def test_ordinary_payment_method_directions(self):
        different_journal = self.bank_payment_method.journal_id.copy({'name': 'Other bank journal', 'code': 'POSB2'})
        different_bank = self.bank_payment_method.copy({'name': 'Other bank method', 'journal_id': different_journal.id})
        self.pos_config_usd.payment_method_ids |= different_bank
        order = self._order()
        for target in (
            different_bank, self.credit_payment_method, self.bank_payment_method,
            self.cash_payment_method, self.credit_payment_method, self.cash_payment_method,
            self.bank_payment_method,
        ):
            with self.subTest(target=target):
                proposal = self._proposal(target, partner=self.partner_adgu)
                preview = order.preview_payment_correction(proposal)
                result = order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))
                self.assertEqual(result['state'], 'applied')
                self.assertEqual(order.payment_ids.payment_method_id, target)
                self.assertEqual(order.amount_paid, 10)

        proposal = self._proposal(different_bank, partner=self.partner_adgu)
        preview = order.preview_payment_correction(proposal)
        order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))
        order.session_id.close_session_from_ui({different_bank.id: 10, self.cash_payment_method.id: 0})
        payment = self.env['account.payment'].search([('pos_session_id', '=', order.session_id.id)])
        self.assertRecordValues(payment, [{
            'amount': 10, 'journal_id': different_journal.id, 'pos_payment_method_id': different_bank.id,
        }])

    def test_cash_rounding_and_removing_incorrect_change(self):
        self.pos_config_usd.write({
            'cash_rounding': True,
            'only_round_cash_method': True,
            'rounding_method': self.account_cash_rounding_down.id,
        })
        order = self._order(total=10.02, tender=10.02)
        cash = self._proposal(self.cash_payment_method, 12, 2)
        preview = order.preview_payment_correction(cash)
        order.confirm_payment_correction(cash, preview['token'], str(uuid4()))
        self.assertEqual(order.amount_total, 10.02)
        self.assertEqual(order.amount_paid, 10)
        self.assertEqual(order.payment_ids.filtered('is_change').amount, -2)

        bank = self._proposal(self.bank_payment_method, 10.02)
        preview = order.preview_payment_correction(bank)
        order.confirm_payment_correction(bank, preview['token'], str(uuid4()))
        self.assertFalse(order.payment_ids.filtered('is_change'))
        self.assertEqual(order.amount_paid, 10.02)

    def test_customer_and_stale_preview(self):
        order = self._order()
        proposal = self._proposal(self.credit_payment_method)
        with self.assertRaises(UserError):
            order.preview_payment_correction(proposal)
        proposal['partner_id'] = self.partner_adgu.id
        preview = order.preview_payment_correction(proposal)
        stale = dict(proposal, reason='Changed reason')
        with self.assertRaises(UserError):
            order.confirm_payment_correction(stale, preview['token'], str(uuid4()))
        result = order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))
        self.assertEqual(result['state'], 'applied')
        self.assertEqual(order.partner_id, self.partner_adgu)
        self.assertEqual(order.payment_ids.payment_method_id, self.credit_payment_method)

    def test_correction_rechecks_eligibility_at_confirmation(self):
        order = self._order()
        proposal = self._proposal(self.cash_payment_method)
        preview = order.preview_payment_correction(proposal)
        order.nb_print = 1
        with self.assertRaisesRegex(UserError, 'Only paid, unprinted orders'):
            order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))

        order.nb_print = 0
        order.account_move = self.env['account.move'].create({'move_type': 'out_invoice'}).id
        with self.assertRaisesRegex(UserError, 'without posted accounting'):
            order.preview_payment_correction(proposal)

        order.account_move = False
        order.session_id.state = 'closed'
        with self.assertRaisesRegex(UserError, 'in an open session'):
            order.preview_payment_correction(proposal)
        self.assertEqual(order.payment_ids.payment_method_id, self.bank_payment_method)

    def test_provider_unknown_then_confirmed(self):
        provider = self.bank_payment_method.copy({'name': 'Test clearing terminal'})
        self.pos_config_usd.payment_method_ids |= provider
        order = self._order()
        order.payment_ids.payment_method_id = provider
        proposal = self._proposal(self.cash_payment_method)
        method_class = type(provider)
        original = method_class._prepare_pos_payment_correction
        calls = []

        def prepare(method, role, order, payment, proposal):
            if role == 'source' and method == provider:
                return ('reverse', 'provider-transaction')
            return original(method, role, order, payment, proposal)

        def resolve(method, correction, mode):
            calls.append(mode)
            if len(calls) == 1:
                return ('not_found', False)
            if mode == 'submit':
                return ('unknown', False)
            return ('confirmed', 'provider-confirmed')

        with patch.object(method_class, '_prepare_pos_payment_correction', prepare), patch.object(
            method_class, '_resolve_pos_payment_correction', resolve,
        ):
            preview = order.preview_payment_correction(proposal)
            result = order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))
            self.assertEqual(result['state'], 'pending')
            result = order.resume_payment_correction(result['correction_id'])
            self.assertEqual(result['state'], 'unknown')
            self.assertEqual(order.get_pending_payment_correction()['correction_id'], result['correction_id'])
            self.assertEqual(order.payment_ids.payment_method_id, provider)
            with self.assertRaises(UserError):
                order.session_id._validate_session_accounting()
            result = order.resume_payment_correction(result['correction_id'])
            self.assertEqual(result['state'], 'applied')
            self.assertEqual(order.resume_payment_correction(result['correction_id']), result)
            self.assertEqual(calls, ['lookup', 'submit', 'lookup'])
            self.assertEqual(order.payment_ids.payment_method_id, self.cash_payment_method)

    def test_verified_provider_capture_changes_only_the_recorded_method(self):
        provider = self.bank_payment_method.copy({'name': 'Test clearing terminal'})
        self.pos_config_usd.payment_method_ids |= provider
        order = self._order()
        proposal = dict(self._proposal(provider), evidence='verified-capture')
        method_class = type(provider)
        original = method_class._prepare_pos_payment_correction

        def prepare(method, role, order, payment, proposal):
            if role == 'target' and method == provider and proposal['evidence'] == 'verified-capture':
                return ('capture', 'verified-capture')
            return original(method, role, order, payment, proposal)

        with patch.object(method_class, '_prepare_pos_payment_correction', prepare), patch.object(
            method_class, '_resolve_pos_payment_correction',
        ) as resolve:
            preview = order.preview_payment_correction(proposal)
            result = order.confirm_payment_correction(proposal, preview['token'], str(uuid4()))
            resolve.assert_not_called()
        self.assertEqual(result['state'], 'applied')
        self.assertEqual(order.payment_ids.payment_method_id, provider)
        self.assertEqual(order.payment_ids.transaction_id, 'verified-capture')
        self.assertEqual(order.payment_ids.payment_status, 'done')
