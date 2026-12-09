import json
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import requests
from pywebpush import WebPushException

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from finance.models import (
    Account,
    AccountShare,
    BalanceAlert,
    Category,
    CategoryRule,
    LimitEvaluation,
    Notification,
    PushSubscription,
    Requisition,
    Transaction,
    TransactionLimit,
    UserAccountPreference,
    UserTransactionCategory,
)
from finance.services.gocardless import (
    GoCardlessClient,
    GoCardlessError,
)
from finance.services.push import send_limit_alert
from finance.services.requisitions import mark_requisition_dead
from finance.forms import TransactionLimitForm
from finance.services.categories import (
    annotate_counted_amount,
    annotate_effective_category,
    effective_category_for,
    ensure_excluded_category,
)
from finance.services.limits import (
    limit_window_stats,
    monthly_history,
    monthly_period_start,
    spent_in_window,
)
from finance.services.rules import (
    apply_rules,
    preview_rule,
    rule_matches,
)


def make_requisition(user, requisition_id='req-1', status='LN'):
    return Requisition.objects.create(
        user=user,
        requisition_id=requisition_id,
        institution_id='BANK',
        status=status,
        reference=f'ref-{requisition_id}',
    )


def make_account(owner, requisition, account_id='acc-1'):
    return Account.objects.create(
        requisition=requisition,
        owner=owner,
        account_id=account_id,
        institution_id='BANK',
    )


def make_transaction(account, transaction_id, amount, days_ago=0,
                     **fields):
    fields.setdefault(
        'booking_date',
        timezone.now().date() - timezone.timedelta(days=days_ago),
    )
    return Transaction.objects.create(
        account=account,
        transaction_id=transaction_id,
        amount=Decimal(amount),
        **fields,
    )


def make_category(user, name='Groceries', color=''):
    return Category.objects.create(user=user, name=name, color=color)


def make_assignment(user, transaction, category, is_manual=False,
                    excluded_amount=0):
    return UserTransactionCategory.objects.create(
        user=user,
        transaction=transaction,
        category=category,
        is_manual=is_manual,
        excluded_amount=excluded_amount,
    )


def make_subscription(user, endpoint='https://push.example.com/s/1'):
    return PushSubscription.objects.create(
        user=user,
        endpoint=endpoint,
        p256dh='p256dh-key',
        auth='auth-secret',
    )


def make_rule(user, category, priority=1, sender='', description='',
              match_type='contains', operator='AND', is_active=True,
              scope='any', exclusion='', excluded_amount=None):
    return CategoryRule.objects.create(
        user=user,
        category=category,
        priority=priority,
        counterparty_scope=scope,
        counterparty_pattern=sender,
        counterparty_match_type=match_type,
        description_pattern=description,
        description_match_type=match_type,
        description_exclusion=exclusion,
        operator=operator,
        is_active=is_active,
        excluded_amount=excluded_amount,
    )


def make_limit(**kwargs):
    account = kwargs.pop('account')
    limit = TransactionLimit.objects.create(**kwargs)
    limit.accounts.set([account])
    return limit


class AccountManagerTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)

    def test_for_user_returns_owned_accounts(self):
        account = make_account(self.user, self.req)
        self.assertIn(
            account, Account.objects.for_user(self.user)
        )

    def test_for_user_returns_shared_accounts(self):
        account = make_account(self.other, self.req, 'acc-shared')
        AccountShare.objects.create(
            account=account, shared_with=self.user
        )
        self.assertIn(
            account, Account.objects.for_user(self.user)
        )

    def test_for_user_excludes_unrelated_accounts(self):
        make_account(self.other, self.req, 'acc-other')
        self.assertNotIn(
            'acc-other',
            Account.objects.for_user(self.user).values_list(
                'account_id', flat=True
            ),
        )

    def test_for_user_deduplicates_multiple_shares(self):
        account = make_account(self.user, self.req)
        AccountShare.objects.create(
            account=account, shared_with=self.other
        )
        third = get_user_model().objects.create_user(
            username='carol', password='pw'
        )
        AccountShare.objects.create(
            account=account, shared_with=third
        )
        self.assertEqual(
            list(Account.objects.for_user(self.user)),
            [account],
        )


class TransactionManagerTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)

    def test_for_user_scopes_to_accessible_accounts(self):
        account = make_account(self.user, self.req)
        tx = make_transaction(account, 't-1', '-10.00')
        self.assertIn(
            tx, Transaction.objects.for_user(self.user)
        )

    def test_for_user_includes_shared_account_transactions(self):
        account = make_account(self.other, self.req, 'acc-shared')
        AccountShare.objects.create(
            account=account, shared_with=self.user
        )
        tx = make_transaction(account, 't-2', '-5.00')
        self.assertIn(
            tx, Transaction.objects.for_user(self.user)
        )

    def test_for_user_excludes_foreign_transactions(self):
        account = make_account(self.other, self.req, 'acc-other')
        make_transaction(account, 't-3', '-5.00')
        self.assertEqual(
            list(Transaction.objects.for_user(self.user)), []
        )

    def test_with_occurrence_date_picks_earliest(self):
        """Banks disagree which field carries the event date:
        Swedbank posts card purchases days after valueDate, other
        banks put the event in bookingDate and settle later — the
        earlier date is always when the user spent the money."""
        account = make_account(self.user, self.req)
        make_transaction(
            account, 't-1', '-5.00',
            booking_date=date(2026, 10, 2),
            value_date=date(2026, 9, 30),
        )
        make_transaction(
            account, 't-2', '-5.00',
            booking_date=date(2026, 9, 30),
            value_date=date(2026, 10, 2),
        )
        make_transaction(
            account, 't-3', '-5.00',
            booking_date=date(2026, 10, 1),
        )

        rows = {
            t.transaction_id: t.occurrence_date
            for t in Transaction.objects.with_occurrence_date()
        }
        self.assertEqual(rows['t-1'], date(2026, 9, 30))
        self.assertEqual(rows['t-2'], date(2026, 9, 30))
        self.assertEqual(rows['t-3'], date(2026, 10, 1))


class EvaluateSpendingLimitsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def run_command(self):
        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.logger'
        ) as mock_logger:
            call_command('evaluate_spending_limits')
        return mock_logger

    def test_limit_exceeded_logs_warning(self):
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-60.00', days_ago=0)
        make_transaction(self.account, 't-2', '-50.00', days_ago=0)

        mock_logger = self.run_command()
        mock_logger.warning.assert_called_once()
        self.assertIn(
            'SPENDING_LIMIT_EXCEEDED',
            mock_logger.warning.call_args[0][0],
        )

    def test_limit_alert_counts_excluded_account(self):
        """The hide flag doesn't exempt an account from a
        configured spending limit — the alert still fires."""
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)
        UserAccountPreference.objects.create(
            user=self.user, account=self.account, excluded=True
        )
        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.send_limit_alert'
        ) as mock_send:
            mock_logger = self.run_command()
        mock_logger.warning.assert_called_once()
        mock_send.assert_called_once()
        # The recorded evaluation keeps the real spend — it is
        # the audit trail of why the notification fired.
        evaluation = LimitEvaluation.objects.get(
            period_start=timezone.now().date().replace(day=1)
        )
        self.assertEqual(evaluation.spent, Decimal('150.00'))

    def test_revoked_share_limit_stops_counting(self):
        """A limit configured on a shared-in account stops
        counting once the AccountShare is revoked — the stale
        M2M row lingers but the spend must not."""
        viewer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        share = AccountShare.objects.create(
            account=self.account, shared_with=viewer
        )
        make_limit(
            account=self.account,
            user=viewer,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)
        share.delete()
        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.send_limit_alert'
        ) as mock_send:
            mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()
        mock_send.assert_not_called()

    def test_limit_not_exceeded_no_warning(self):
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-60.00', days_ago=0)

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_inactive_limit_ignored(self):
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('10.00'),
            is_active=False,
        )
        make_transaction(self.account, 't-1', '-60.00', days_ago=0)

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_incoming_transactions_ignored(self):
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('10.00'),
        )
        make_transaction(self.account, 't-1', '500.00', days_ago=0)

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_category_limit_exceeded_logs_warning(self):
        groceries = make_category(self.user)
        make_limit(
            account=self.account,
            user=self.user,
            category=groceries,
            limit_monthly=Decimal('100.00'),
        )
        make_assignment(
            self.user,
            make_transaction(self.account, 't-1', '-60.00',
                             days_ago=0),
            groceries,
        )
        make_assignment(
            self.user,
            make_transaction(self.account, 't-2', '-50.00',
                             days_ago=0),
            groceries,
        )

        mock_logger = self.run_command()
        mock_logger.warning.assert_called_once()
        self.assertIn(
            'Groceries', str(mock_logger.warning.call_args)
        )

    def test_category_limit_ignores_other_categories(self):
        groceries = make_category(self.user)
        dining = make_category(self.user, 'Dining')
        make_limit(
            account=self.account,
            user=self.user,
            category=groceries,
            limit_monthly=Decimal('100.00'),
        )
        make_assignment(
            self.user,
            make_transaction(self.account, 't-1', '-150.00',
                             days_ago=0),
            dining,
        )
        make_transaction(self.account, 't-2', '-150.00', days_ago=0)

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_sharer_category_limit_uses_own_assignments(self):
        """A shared user's limit counts their own assignments only."""
        sharer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=sharer
        )
        owner_cat = make_category(self.user, 'OwnerCat')
        sharer_cat = make_category(sharer, 'Groceries')
        make_limit(
            account=self.account,
            user=sharer,
            category=sharer_cat,
            limit_monthly=Decimal('100.00'),
        )
        tx = make_transaction(self.account, 't-1', '-150.00',
                              days_ago=0)
        # The owner's assignment must not feed the sharer's limit.
        make_assignment(self.user, tx, owner_cat)
        make_assignment(sharer, tx, sharer_cat)

        mock_logger = self.run_command()
        mock_logger.warning.assert_called_once()

    def test_owner_assignments_do_not_trigger_sharer_limit(self):
        sharer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=sharer
        )
        owner_cat = make_category(self.user, 'OwnerCat')
        sharer_cat = make_category(sharer, 'Groceries')
        make_limit(
            account=self.account,
            user=sharer,
            category=sharer_cat,
            limit_monthly=Decimal('100.00'),
        )
        make_assignment(
            self.user,
            make_transaction(self.account, 't-1', '-150.00',
                             days_ago=0),
            owner_cat,
        )

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_monthly_window_exceeded_logs_warning(self):
        start = timezone.now().date().replace(day=1)
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-150.00', booking_date=start
        )

        mock_logger = self.run_command()
        mock_logger.warning.assert_called_once()

    def test_monthly_window_excludes_previous_period(self):
        start = timezone.now().date().replace(day=1)
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-60.00', booking_date=start
        )
        make_transaction(
            self.account, 't-2', '-150.00',
            booking_date=start - timezone.timedelta(days=1),
        )

        mock_logger = self.run_command()
        mock_logger.warning.assert_not_called()

    def test_monthly_run_records_evaluation(self):
        start = timezone.now().date().replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-60.00', booking_date=start
        )

        self.run_command()

        evaluation = LimitEvaluation.objects.get(
            limit=limit, period_start=start
        )
        self.assertEqual(evaluation.spent, Decimal('60.00'))
        self.assertEqual(evaluation.threshold, Decimal('100.00'))
        self.assertFalse(evaluation.exceeded)

    def test_monthly_run_updates_existing_evaluation(self):
        start = timezone.now().date().replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-60.00', booking_date=start
        )
        self.run_command()

        make_transaction(
            self.account, 't-2', '-70.00', booking_date=start
        )
        self.run_command()

        self.assertEqual(
            LimitEvaluation.objects.filter(
                limit=limit, period_start=start
            ).count(),
            1,
        )
        evaluation = LimitEvaluation.objects.get(
            limit=limit, period_start=start
        )
        self.assertEqual(evaluation.spent, Decimal('130.00'))

    def test_monthly_run_backfills_previous_month(self):
        start = timezone.now().date().replace(day=1)
        previous = (
            start - timezone.timedelta(days=1)
        ).replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-150.00', booking_date=previous
        )

        self.run_command()

        evaluation = LimitEvaluation.objects.get(
            limit=limit, period_start=previous
        )
        self.assertEqual(evaluation.spent, Decimal('150.00'))
        self.assertTrue(evaluation.exceeded)

    def test_monthly_backfill_keeps_recorded_threshold(self):
        """A changed limit must not rewrite last month's threshold."""
        start = timezone.now().date().replace(day=1)
        previous = (
            start - timezone.timedelta(days=1)
        ).replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        LimitEvaluation.objects.create(
            limit=limit,
            period_start=previous,
            spent=Decimal('60.00'),
            threshold=Decimal('50.00'),
        )
        make_transaction(
            self.account, 't-1', '-80.00', booking_date=previous
        )

        self.run_command()

        evaluation = LimitEvaluation.objects.get(
            limit=limit, period_start=previous
        )
        self.assertEqual(evaluation.threshold, Decimal('50.00'))
        self.assertEqual(evaluation.spent, Decimal('80.00'))

    def test_no_evaluation_recorded_without_monthly_limit(self):
        make_limit(
            account=self.account,
            user=self.user,
        )

        self.run_command()

        self.assertFalse(LimitEvaluation.objects.exists())


class MonthlyPeriodStartTests(SimpleTestCase):
    def test_returns_first_of_month(self):
        self.assertEqual(
            monthly_period_start(date(2026, 9, 29)),
            date(2026, 9, 1),
        )

    def test_first_day_of_month(self):
        self.assertEqual(
            monthly_period_start(date(2026, 1, 1)),
            date(2026, 1, 1),
        )


class LimitWindowStatsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def test_stats_report_spent_and_overage(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        stats = limit_window_stats(limit)

        self.assertEqual(len(stats), 1)
        self.assertEqual(stats[0]['spent'], Decimal('150.00'))
        self.assertEqual(stats[0]['over'], Decimal('50.00'))
        self.assertEqual(stats[0]['remaining'], Decimal('-50.00'))
        self.assertEqual(stats[0]['bar_class'], 'bg-danger')

    def test_stats_under_limit(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-30.00', days_ago=0)

        stats = limit_window_stats(limit)

        self.assertEqual(stats[0]['remaining'], Decimal('70.00'))
        self.assertIsNone(stats[0]['over'])
        self.assertEqual(stats[0]['bar_class'], 'bg-success')

    def test_stats_warn_when_mostly_used(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-90.00', days_ago=0)

        stats = limit_window_stats(limit)

        self.assertEqual(stats[0]['bar_class'], 'bg-warning')

    def test_stats_empty_without_threshold(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
        )

        self.assertEqual(limit_window_stats(limit), [])

    def test_stats_single_monthly_window(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )

        stats = limit_window_stats(limit)

        self.assertEqual(len(stats), 1)
        self.assertEqual(stats[0]['label'], 'This month')

    def test_sharers_limit_counts_owner_excluded_account(self):
        """The owner's exclusion is per-user — a sharer's limit
        on the shared-in account still counts its spend."""
        viewer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=viewer
        )
        # The share endpoint auto-creates this pref row — it is
        # what made the split-EXISTS exclude match cross-user.
        UserAccountPreference.objects.create(
            user=viewer, account=self.account
        )
        limit = make_limit(
            account=self.account,
            user=viewer,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-40.00', days_ago=0)
        UserAccountPreference.objects.create(
            user=self.user, account=self.account, excluded=True
        )

        stats = limit_window_stats(limit)

        self.assertEqual(stats[0]['spent'], Decimal('40.00'))

    def test_limit_counts_tx_in_coviewers_excluded_category(self):
        """A co-viewer's is_excluded category assignment must
        not hide the transaction from the limit user's spend."""
        viewer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=viewer
        )
        limit = make_limit(
            account=self.account,
            user=viewer,
            limit_monthly=Decimal('100.00'),
        )
        tx = make_transaction(
            self.account, 't-1', '-40.00', days_ago=0
        )
        owner_cat = make_category(self.user, 'OwnerHidden')
        owner_cat.is_excluded = True
        owner_cat.save(update_fields=['is_excluded'])
        make_assignment(self.user, tx, owner_cat)
        make_assignment(viewer, tx, make_category(viewer, 'Food'))

        stats = limit_window_stats(limit)

        self.assertEqual(stats[0]['spent'], Decimal('40.00'))

    def test_monthly_history_covers_past_months(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        this_month = timezone.now().date().replace(day=1)
        last_month_end = this_month - timezone.timedelta(days=1)
        prev_month_end = (
            last_month_end.replace(day=1)
            - timezone.timedelta(days=1)
        )
        make_transaction(
            self.account, 't-1', '-60.00',
            booking_date=last_month_end,
        )
        make_transaction(
            self.account, 't-2', '-150.00',
            booking_date=prev_month_end,
        )
        make_transaction(
            self.account, 't-3', '-30.00', booking_date=this_month,
        )

        history = monthly_history(limit)

        self.assertEqual(len(history), 2)
        self.assertEqual(
            history[0]['label'], last_month_end.strftime('%b %Y')
        )
        self.assertEqual(history[0]['spent'], Decimal('60.00'))
        self.assertEqual(
            history[1]['label'], prev_month_end.strftime('%b %Y')
        )
        self.assertEqual(history[1]['spent'], Decimal('150.00'))
        self.assertEqual(history[1]['over'], Decimal('50.00'))

    def test_monthly_spend_uses_occurrence_date(self):
        """A purchase made on the last day of a month but booked
        the next month counts toward the month it happened in —
        the month boundary must not shift with posting delay."""
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        this_month = timezone.now().date().replace(day=1)
        last_month_end = this_month - timezone.timedelta(days=1)
        # Swedbank convention: valueDate holds the purchase date.
        make_transaction(
            self.account, 't-1', '-60.00',
            booking_date=this_month,
            value_date=last_month_end,
        )
        # Reverse convention: bookingDate is the event, valueDate
        # the settlement — still lands in last month.
        make_transaction(
            self.account, 't-2', '-10.00',
            booking_date=last_month_end,
            value_date=this_month,
        )

        history = monthly_history(limit)
        self.assertEqual(history[0]['spent'], Decimal('70.00'))

        stats = limit_window_stats(limit)
        self.assertEqual(stats[0]['label'], 'This month')
        self.assertEqual(stats[0]['spent'], Decimal('0.00'))

    def test_monthly_history_prefers_recorded_values(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        start = timezone.now().date().replace(day=1)
        previous = (
            start - timezone.timedelta(days=1)
        ).replace(day=1)
        LimitEvaluation.objects.create(
            limit=limit,
            period_start=previous,
            spent=Decimal('80.00'),
            threshold=Decimal('50.00'),
        )
        make_transaction(
            self.account, 't-1', '-999.00', booking_date=previous
        )

        history = monthly_history(limit)

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['spent'], Decimal('80.00'))
        self.assertEqual(history[0]['threshold'], Decimal('50.00'))
        self.assertEqual(history[0]['over'], Decimal('30.00'))

    def test_monthly_history_before_bounds_results(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        this_month = timezone.now().date().replace(day=1)
        last_month_end = this_month - timezone.timedelta(days=1)
        prev_month = (
            last_month_end.replace(day=1)
            - timezone.timedelta(days=1)
        ).replace(day=1)
        make_transaction(
            self.account, 't-1', '-10.00', booking_date=prev_month
        )
        make_transaction(
            self.account, 't-2', '-20.00',
            booking_date=last_month_end,
        )

        history = monthly_history(
            limit, before=last_month_end.replace(day=1)
        )
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['spent'], Decimal('10.00'))

    def test_selected_month_stat(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        this_month = timezone.now().date().replace(day=1)
        last_month_end = this_month - timezone.timedelta(days=1)
        last_month = last_month_end.replace(day=1)
        make_transaction(
            self.account, 't-1', '-120.00', booking_date=last_month
        )

        stats = limit_window_stats(limit, as_of=last_month_end)

        self.assertEqual(len(stats), 1)
        self.assertEqual(
            stats[0]['label'], last_month.strftime('%B %Y')
        )
        self.assertEqual(stats[0]['spent'], Decimal('120.00'))
        self.assertEqual(stats[0]['over'], Decimal('20.00'))

    def test_monthly_history_empty_without_past_data(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-10.00', days_ago=0)

        self.assertEqual(monthly_history(limit), [])


class LimitsViewTests(TestCase):
    """Limits API — the limits page is the SPA post-cutover, so
    assertions hit /api/finance/limits/ JSON instead of template
    context. Edit-prefill (?edit=) is client-side state now."""

    API = '/api/finance'

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('500.00'),
        )
        self.client.force_login(self.user)

    def get_limits(self, params=None):
        response = self.client.get(
            f'{self.API}/limits/', params or {}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def post_json(self, path, payload=None):
        return self.client.post(
            f'{self.API}{path}',
            data=json.dumps(payload or {}),
            content_type='application/json',
        )

    def test_limits_include_window_stats(self):
        limits = self.get_limits()['limits']
        self.assertEqual(len(limits), 1)
        self.assertEqual(
            [s['label'] for s in limits[0]['window_stats']],
            ['This month'],
        )

    def test_limit_row_returned_for_edit(self):
        limits = self.get_limits()['limits']
        self.assertEqual(limits[0]['id'], self.limit.pk)
        self.assertEqual(limits[0]['limit_monthly'], '500.00')

    def test_other_users_limits_not_listed(self):
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        make_limit(
            account=self.account,
            user=other,
            limit_monthly=Decimal('100.00'),
        )
        limits = self.get_limits()['limits']
        self.assertEqual(
            [limit['id'] for limit in limits], [self.limit.pk]
        )

    def test_month_param_selects_month(self):
        this_month = timezone.now().date().replace(day=1)
        last_month = (
            this_month - timezone.timedelta(days=1)
        ).replace(day=1)
        make_transaction(
            self.account, 't-1', '-120.00', booking_date=last_month
        )

        data = self.get_limits({'month': last_month.strftime('%Y-%m')})

        self.assertEqual(
            data['selected_month'], last_month.strftime('%Y-%m')
        )
        # as_of is the selected month's last day.
        self.assertEqual(
            data['as_of'],
            (this_month - timezone.timedelta(days=1)).isoformat(),
        )

    def test_invalid_month_param_ignored(self):
        data = self.get_limits({'month': 'not-a-month'})
        self.assertIsNone(data['selected_month'])

    def test_future_month_param_ignored(self):
        data = self.get_limits({'month': '2999-01'})
        self.assertIsNone(data['selected_month'])

    def test_delete_limit(self):
        response = self.post_json(
            f'/limits/{self.limit.pk}/delete/'
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertFalse(
            TransactionLimit.objects.filter(pk=self.limit.pk).exists()
        )

    def test_delete_other_users_limit_404(self):
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        foreign = make_limit(
            account=self.account,
            user=other,
            limit_monthly=Decimal('100.00'),
        )
        response = self.post_json(
            f'/limits/{foreign.pk}/delete/'
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            TransactionLimit.objects.filter(pk=foreign.pk).exists()
        )


class SyncBankTransactionsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def run_command(self, booked, pending=None, **kwargs):
        client = MagicMock()
        client.fetch_transactions.return_value = {
            'booked': booked,
            'pending': pending or [],
        }
        with patch(
            'finance.management.commands'
            '.sync_bank_transactions.GoCardlessClient',
            return_value=client,
        ):
            call_command('sync_bank_transactions', **kwargs)
        return client

    def test_upserts_booked_transactions(self):
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-09-20',
                'bookingDateTime': '2026-09-20T12:43:03Z',
                'transactionAmount': {
                    'amount': '-12.34', 'currency': 'EUR',
                },
                'creditorName': 'Shop',
                'creditorAccount': {'iban': 'LV80BANK0000435195001'},
                'remittanceInformationUnstructured': 'Shop purchase',
                'additionalInformation': 'CARD-123',
                'proprietaryBankTransactionCode': 'CARD',
                'internalTransactionId': 'int-tx-1',
                'valueDate': '2026-09-21',
                'valueDateTime': '2026-09-21T08:00:00Z',
                'endToEndId': 'E2E-42',
                'bankTransactionCode': 'PMNT-CCRD-POSD',
                'balanceAfterTransaction': {
                    'balanceAmount': {
                        'amount': '133.38', 'currency': 'EUR',
                    },
                    'balanceType': 'InterimBooked',
                },
                'additionalDataStructured': {
                    'cardInstrument': {'cardSchemeName': 'VISA'},
                },
            },
        ])
        tx = Transaction.objects.get(
            account=self.account, transaction_id='tx-1'
        )
        self.assertEqual(tx.amount, Decimal('-12.34'))
        self.assertEqual(tx.remittance_information, 'Shop purchase')
        self.assertEqual(tx.internal_transaction_id, 'int-tx-1')
        self.assertEqual(tx.booking_date_time.isoformat(),
                         '2026-09-20T12:43:03+00:00')
        self.assertEqual(tx.creditor_name, 'Shop')
        self.assertEqual(
            tx.creditor_account, {'iban': 'LV80BANK0000435195001'}
        )
        self.assertEqual(tx.additional_information, 'CARD-123')
        self.assertEqual(tx.proprietary_bank_transaction_code, 'CARD')
        self.assertEqual(tx.value_date.isoformat(), '2026-09-21')
        self.assertEqual(tx.value_date_time.isoformat(),
                         '2026-09-21T08:00:00+00:00')
        self.assertEqual(tx.end_to_end_id, 'E2E-42')
        self.assertEqual(tx.bank_transaction_code, 'PMNT-CCRD-POSD')
        self.assertEqual(
            tx.balance_after_transaction['balanceAmount']['amount'],
            '133.38',
        )
        self.assertEqual(
            tx.additional_data_structured['cardInstrument'],
            {'cardSchemeName': 'VISA'},
        )

    def test_maps_remittance_array_and_rules_match(self):
        category = make_category(self.user)
        make_rule(self.user, category, description='Revolut')
        self.run_command([
            {
                'transactionId': 'tx-2',
                'bookingDate': '2026-09-24',
                'transactionAmount': {
                    'amount': '-10.00', 'currency': 'EUR',
                },
                'remittanceInformationUnstructuredArray': [
                    'To Karlina', 'Sent from Revolut',
                ],
            },
        ])
        tx = Transaction.objects.get(
            account=self.account, transaction_id='tx-2'
        )
        self.assertEqual(
            tx.remittance_information,
            'To Karlina\nSent from Revolut',
        )
        self.assertEqual(
            tx.remittance_information_array,
            ['To Karlina', 'Sent from Revolut'],
        )
        assignment = UserTransactionCategory.objects.get(
            user=self.user, transaction=tx
        )
        self.assertEqual(assignment.category, category)

    def test_falls_back_to_internal_transaction_id(self):
        self.run_command([
            {
                'internalTransactionId': 'int-1',
                'bookingDate': '2026-09-20',
                'transactionAmount': {
                    'amount': '5.00', 'currency': 'EUR',
                },
            },
        ])
        self.assertTrue(
            Transaction.objects.filter(
                account=self.account,
                transaction_id='int-1',
            ).exists()
        )

    def test_dry_run_writes_nothing(self):
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-09-20',
                'transactionAmount': {
                    'amount': '-1.00', 'currency': 'EUR',
                },
            },
        ], dry_run=True)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_skips_unlinked_requisitions(self):
        self.req.status = 'CR'
        self.req.save()
        client = self.run_command([])
        client.fetch_transactions.assert_not_called()

    def test_sync_assigns_category_via_owner_rules(self):
        category = make_category(self.user)
        make_rule(self.user, category, sender='Shop')
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-09-20',
                'transactionAmount': {
                    'amount': '-12.34', 'currency': 'EUR',
                },
                'creditorName': 'Shop',
            },
        ])
        tx = Transaction.objects.get(
            account=self.account, transaction_id='tx-1'
        )
        assignment = UserTransactionCategory.objects.get(
            user=self.user, transaction=tx
        )
        self.assertEqual(assignment.category, category)

    def test_sync_writes_owner_and_sharer_rows(self):
        sharer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=sharer
        )
        owner_cat = make_category(self.user, 'OwnerCat')
        sharer_cat = make_category(sharer, 'SharerCat')
        make_rule(self.user, owner_cat, sender='Shop')
        make_rule(sharer, sharer_cat, sender='Shop')
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-09-20',
                'transactionAmount': {
                    'amount': '-12.34', 'currency': 'EUR',
                },
                'creditorName': 'Shop',
            },
        ])
        tx = Transaction.objects.get(
            account=self.account, transaction_id='tx-1'
        )
        self.assertEqual(
            UserTransactionCategory.objects.get(
                user=self.user, transaction=tx
            ).category,
            owner_cat,
        )
        self.assertEqual(
            UserTransactionCategory.objects.get(
                user=sharer, transaction=tx
            ).category,
            sharer_cat,
        )

    def test_stores_pending_transactions(self):
        """Pending entries lack transactionId — sync synthesizes a
        deterministic content-derived id and fills booking_date from
        valueDate (the column is NOT NULL)."""
        self.run_command([], pending=[
            {
                'valueDate': '2026-10-06',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
                'remittanceInformationUnstructured':
                    'PIRKUMS card 0.18 EUR',
            },
        ])
        tx = Transaction.objects.get(account=self.account)
        self.assertEqual(tx.status, 'pending')
        self.assertTrue(tx.transaction_id.startswith('pending-'))
        self.assertEqual(tx.booking_date, date(2026, 10, 6))
        self.assertEqual(tx.value_date, date(2026, 10, 6))
        self.assertEqual(tx.amount, Decimal('-0.18'))
        self.assertEqual(
            tx.remittance_information, 'PIRKUMS card 0.18 EUR'
        )

    def test_pending_row_is_stable_across_syncs(self):
        """The digest id keeps the same pk (and its category
        assignments) while the entry stays pending."""
        pending = [{
            'valueDate': '2026-10-06',
            'transactionAmount': {
                'amount': '-0.18', 'currency': 'EUR',
            },
        }]
        self.run_command([], pending=pending)
        tx = Transaction.objects.get(account=self.account)
        self.run_command([], pending=pending)
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(Transaction.objects.get().pk, tx.pk)

    def test_pending_row_deleted_once_it_leaves_the_list(self):
        """Snapshot semantics: a pending entry that booked (or was
        released) disappears from the pending list and its row is
        deleted — the booked row replaces it."""
        self.run_command([], pending=[
            {
                'valueDate': '2026-10-06',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
            },
        ])
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-10-07',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
            },
        ])
        tx = Transaction.objects.get(account=self.account)
        self.assertEqual(tx.status, 'booked')
        self.assertEqual(tx.transaction_id, 'tx-1')

    def test_pending_with_real_id_upgrades_to_booked(self):
        """A pending entry carrying transactionId reuses the real
        id, so booking just flips the same row's status."""
        self.run_command([], pending=[
            {
                'transactionId': 'tx-1',
                'valueDate': '2026-10-06',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
            },
        ])
        tx = Transaction.objects.get(account=self.account)
        self.assertEqual(tx.status, 'pending')
        self.run_command([
            {
                'transactionId': 'tx-1',
                'bookingDate': '2026-10-07',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
            },
        ])
        tx.refresh_from_db()
        self.assertEqual(tx.status, 'booked')
        self.assertEqual(tx.booking_date, date(2026, 10, 7))

    def test_pending_does_not_advance_sync_cursor(self):
        """date_from must come from booked rows only — a pending
        entry's (possibly future) value date can't skip bookings."""
        make_transaction(self.account, 't-1', '-1.00', days_ago=1)
        client = self.run_command([], pending=[
            {
                'valueDate': '2999-01-01',
                'transactionAmount': {
                    'amount': '-0.18', 'currency': 'EUR',
                },
            },
        ])
        _, kwargs = client.fetch_transactions.call_args
        self.assertEqual(
            kwargs['date_from'],
            timezone.now().date() - timezone.timedelta(days=1),
        )

    def test_terminal_error_marks_requisition_and_skips_siblings(
        self,
    ):
        """A 401 AccessExpiredError on the first account stamps the
        requisition EX — the sibling under the same requisition is
        never fetched."""
        make_account(self.user, self.req, account_id='acc-2')
        client = MagicMock()
        client.fetch_transactions.side_effect = GoCardlessError(
            401, '{"summary": "AccessExpiredError"}'
        )
        with patch(
            'finance.management.commands'
            '.sync_bank_transactions.GoCardlessClient',
            return_value=client,
        ):
            call_command('sync_bank_transactions')
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'EX')
        client.fetch_transactions.assert_called_once()

    def test_transient_error_leaves_requisition_linked(self):
        client = MagicMock()
        client.fetch_transactions.side_effect = GoCardlessError(
            500, 'boom'
        )
        with patch(
            'finance.management.commands'
            '.sync_bank_transactions.GoCardlessClient',
            return_value=client,
        ):
            call_command('sync_bank_transactions')
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'LN')


class RuleMatchingTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.category = make_category(self.user)

    def test_contains_matches_description(self):
        rule = make_rule(self.user, self.category,
                         description='grocery')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='Weekly grocery run',
        )
        self.assertTrue(rule_matches(rule, tx))

    def test_equals_and_starts_with(self):
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='rent september',
        )
        self.assertTrue(rule_matches(
            make_rule(self.user, self.category, description='rent',
                      match_type='starts_with'),
            tx,
        ))
        self.assertTrue(rule_matches(
            make_rule(self.user, self.category,
                      description='Rent September',
                      match_type='equals'),
            tx,
        ))
        self.assertFalse(rule_matches(
            make_rule(self.user, self.category,
                      description='september', match_type='equals'),
            tx,
        ))
        self.assertTrue(rule_matches(
            make_rule(self.user, self.category,
                      description='September', match_type='ends_with'),
            tx,
        ))
        self.assertFalse(rule_matches(
            make_rule(self.user, self.category,
                      description='rent', match_type='ends_with'),
            tx,
        ))

    def test_counterparty_any_scope_matches_debtor_or_creditor(self):
        rule = make_rule(self.user, self.category, sender='employer')
        incoming = make_transaction(
            self.account, 't-1', '500.00', debtor_name='Employer Ltd',
        )
        outgoing = make_transaction(
            self.account, 't-2', '-5.00', creditor_name='Employer Ltd',
        )
        self.assertTrue(rule_matches(rule, incoming))
        self.assertTrue(rule_matches(rule, outgoing))

    def test_counterparty_scope_targets_one_side(self):
        outgoing = make_transaction(
            self.account, 't-1', '-5.00', creditor_name='Shop',
        )
        incoming = make_transaction(
            self.account, 't-2', '500.00', debtor_name='Shop',
        )
        creditor_rule = make_rule(
            self.user, self.category, sender='shop', scope='creditor'
        )
        debtor_rule = make_rule(
            self.user, self.category, sender='shop', scope='debtor',
            priority=2,
        )
        self.assertTrue(rule_matches(creditor_rule, outgoing))
        self.assertFalse(rule_matches(creditor_rule, incoming))
        self.assertFalse(rule_matches(debtor_rule, outgoing))
        self.assertTrue(rule_matches(debtor_rule, incoming))

    def test_description_exclusion_vetoes_match(self):
        rule = make_rule(
            self.user, self.category,
            sender='shop', exclusion='refund',
        )
        normal = make_transaction(
            self.account, 't-1', '-5.00', creditor_name='Shop',
            remittance_information='card payment',
        )
        refund = make_transaction(
            self.account, 't-2', '-5.00', creditor_name='Shop',
            remittance_information='Refund for card payment',
        )
        self.assertTrue(rule_matches(rule, normal))
        self.assertFalse(rule_matches(rule, refund))

    def test_exclusion_only_rule_never_matches(self):
        rule = make_rule(self.user, self.category, exclusion='refund')
        tx = make_transaction(
            self.account, 't-1', '-5.00',
            remittance_information='card payment',
        )
        self.assertFalse(rule_matches(rule, tx))

    def test_and_requires_both_or_accepts_either(self):
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            creditor_name='Shop',
            remittance_information='card payment',
        )
        and_rule = make_rule(
            self.user, self.category,
            sender='shop', description='invoice', operator='AND',
        )
        or_rule = make_rule(
            self.user, self.category, priority=2,
            sender='shop', description='invoice', operator='OR',
        )
        self.assertFalse(rule_matches(and_rule, tx))
        self.assertTrue(rule_matches(or_rule, tx))

    def test_rule_with_no_patterns_never_matches(self):
        rule = make_rule(self.user, self.category)
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='anything',
        )
        self.assertFalse(rule_matches(rule, tx))


class ApplyRulesTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.groceries = make_category(self.user)
        self.other_cat = make_category(self.user, 'Other')

    def test_first_match_wins_by_priority(self):
        make_rule(self.user, self.groceries, priority=1,
                  description='shop')
        make_rule(self.user, self.other_cat, priority=2,
                  description='shop')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        changed = apply_rules(self.user)
        self.assertEqual(
            effective_category_for(tx, self.user), self.groceries
        )
        self.assertEqual(changed, 1)

    def test_unmatched_transaction_category_cleared(self):
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, self.groceries)
        make_rule(self.user, self.other_cat, description='nomatch')
        apply_rules(self.user)
        self.assertIsNone(effective_category_for(tx, self.user))

    def test_manual_category_never_overwritten(self):
        make_rule(self.user, self.other_cat, description='shop')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        make_assignment(
            self.user, tx, self.groceries, is_manual=True
        )
        apply_rules(self.user)
        self.assertEqual(
            effective_category_for(tx, self.user), self.groceries
        )

    def test_inactive_rules_skipped(self):
        make_rule(self.user, self.groceries, description='shop',
                  is_active=False)
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        apply_rules(self.user)
        self.assertIsNone(effective_category_for(tx, self.user))

    def test_sharer_rules_write_sharers_own_rows(self):
        AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )
        viewer_cat = make_category(self.other, 'ViewerCat')
        make_rule(self.other, viewer_cat, description='shop')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        changed = apply_rules(self.other)
        self.assertEqual(changed, 1)
        self.assertEqual(
            effective_category_for(tx, self.other), viewer_cat
        )

    def test_owner_and_sharer_assignments_stay_separate(self):
        AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )
        viewer_cat = make_category(self.other, 'ViewerCat')
        make_rule(self.user, self.groceries, description='shop')
        make_rule(self.other, viewer_cat, description='shop')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        apply_rules(self.user)
        apply_rules(self.other)
        self.assertEqual(
            effective_category_for(tx, self.user), self.groceries
        )
        self.assertEqual(
            effective_category_for(tx, self.other), viewer_cat
        )
        self.assertEqual(
            UserTransactionCategory.objects.filter(
                transaction=tx
            ).count(),
            2,
        )

    def test_share_revoke_deletes_viewer_assignments(self):
        share = AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, self.groceries)
        viewer_cat = make_category(self.other, 'ViewerCat')
        make_assignment(self.other, tx, viewer_cat)

        share.delete()

        self.assertFalse(
            UserTransactionCategory.objects.filter(
                user=self.other, transaction=tx
            ).exists()
        )
        self.assertTrue(
            UserTransactionCategory.objects.filter(
                user=self.user, transaction=tx
            ).exists()
        )


class ManualCategoryTests(TestCase):
    """Manual assign/clear endpoints —
    POST /api/finance/transactions/<id>/category[/clear]/."""

    API = '/api/finance'

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.groceries = make_category(self.user)
        self.other_cat = make_category(self.user, 'Other')
        self.tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        self.client.force_login(self.user)

    def post_json(self, path, payload=None):
        return self.client.post(
            f'{self.API}{path}',
            data=json.dumps(payload or {}),
            content_type='application/json',
        )

    def assignment(self):
        return UserTransactionCategory.objects.filter(
            user=self.user, transaction=self.tx
        ).first()

    def test_assign_writes_manual_row(self):
        resp = self.post_json(
            f'/transactions/{self.tx.pk}/category/',
            {'category': self.groceries.pk},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()['message'], 'Category "Groceries" assigned.'
        )
        row = self.assignment()
        self.assertEqual(row.category, self.groceries)
        self.assertTrue(row.is_manual)

    def test_reassign_updates_the_same_row(self):
        self.post_json(
            f'/transactions/{self.tx.pk}/category/',
            {'category': self.groceries.pk},
        )
        self.post_json(
            f'/transactions/{self.tx.pk}/category/',
            {'category': self.other_cat.pk},
        )
        # Unique (user, transaction): the second assign updates in
        # place instead of creating a second row.
        self.assertEqual(
            UserTransactionCategory.objects.filter(
                user=self.user, transaction=self.tx
            ).count(),
            1,
        )
        row = self.assignment()
        self.assertEqual(row.category, self.other_cat)
        self.assertTrue(row.is_manual)

    def test_assign_null_locks_uncategorized(self):
        make_rule(self.user, self.groceries, description='shop')
        resp = self.post_json(
            f'/transactions/{self.tx.pk}/category/', {}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()['message'], 'Marked as uncategorized.'
        )
        row = self.assignment()
        self.assertIsNone(row.category)
        self.assertTrue(row.is_manual)
        # The manual NULL survives a rules re-run — the row is
        # skipped wholesale, not re-categorized.
        apply_rules(self.user)
        row = self.assignment()
        self.assertIsNone(row.category)
        self.assertTrue(row.is_manual)

    def test_manual_row_survives_apply_rules_uncategorized(self):
        """A category-less manual row reads as uncategorized."""
        UserTransactionCategory.objects.create(
            user=self.user, transaction=self.tx, is_manual=True
        )
        self.assertIsNone(
            effective_category_for(self.tx, self.user)
        )

    def test_clear_reruns_rules_and_keeps_matching_row(self):
        make_rule(self.user, self.other_cat, description='shop')
        make_assignment(
            self.user, self.tx, self.groceries, is_manual=True
        )
        resp = self.post_json(
            f'/transactions/{self.tx.pk}/category/clear/'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()['message'],
            'Reverted to automatic categorization.',
        )
        # A rule still matches: the row stays, unflagged and
        # recategorized by the ruleset.
        row = self.assignment()
        self.assertFalse(row.is_manual)
        self.assertEqual(row.category, self.other_cat)

    def test_clear_without_matching_rule_deletes_row(self):
        make_assignment(
            self.user, self.tx, self.groceries, is_manual=True
        )
        resp = self.post_json(
            f'/transactions/{self.tx.pk}/category/clear/'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.assignment())


class EffectiveCategoryTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )

    def annotate(self, user):
        return annotate_effective_category(
            Transaction.objects.for_user(user), user
        )

    def test_owner_sees_own_assignment(self):
        tx = make_transaction(self.account, 't-1', '-10.00')
        cat = make_category(self.user)
        make_assignment(self.user, tx, cat)
        annotated = self.annotate(self.user).get(pk=tx.pk)
        self.assertEqual(annotated.effective_category_id, cat.pk)

    def test_sharer_sees_own_assignment_not_owners(self):
        tx = make_transaction(self.account, 't-1', '-10.00')
        owner_cat = make_category(self.user, 'OwnerCat')
        sharer_cat = make_category(self.other, 'SharerCat')
        make_assignment(self.user, tx, owner_cat)
        make_assignment(self.other, tx, sharer_cat)
        annotated = self.annotate(self.other).get(pk=tx.pk)
        self.assertEqual(
            annotated.effective_category_id, sharer_cat.pk
        )

    def test_sharer_sees_uncategorized_without_own_row(self):
        tx = make_transaction(self.account, 't-1', '-10.00')
        owner_cat = make_category(self.user, 'OwnerCat')
        make_assignment(self.user, tx, owner_cat)
        annotated = self.annotate(self.other).get(pk=tx.pk)
        self.assertIsNone(annotated.effective_category_id)

    def test_owner_assignments_never_leak_to_sharer(self):
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, make_category(self.user))
        self.assertIsNone(effective_category_for(tx, self.other))


class PreviewRuleTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.groceries = make_category(self.user)
        self.other_cat = make_category(self.user, 'Other')

    def preview_data(self, **overrides):
        data = {
            'category_id': str(self.groceries.pk),
            'priority': '1',
            'counterparty_scope': 'any',
            'counterparty_pattern': '',
            'counterparty_match_type': 'contains',
            'description_pattern': 'shop',
            'description_match_type': 'contains',
            'description_exclusion': '',
            'operator': 'AND',
            'is_active': 'on',
        }
        data.update(overrides)
        return data

    def test_reports_match_and_change_counts(self):
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop run',
        )
        make_transaction(
            self.account, 't-2', '-5.00',
            remittance_information='rent',
        )
        result = preview_rule(self.user, self.preview_data())
        self.assertEqual(result['match_count'], 1)
        self.assertEqual(result['apply_count'], 1)
        self.assertEqual(result['changes_total'], 1)
        self.assertEqual(
            result['changes'][0]['new_category'], 'Groceries'
        )

    def test_lower_priority_loses_first_match(self):
        make_rule(self.user, self.other_cat, priority=1,
                  description='shop')
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        result = preview_rule(
            self.user, self.preview_data(priority='2')
        )
        self.assertEqual(result['match_count'], 1)
        self.assertEqual(result['apply_count'], 0)

    def test_edit_replaces_existing_rule(self):
        rule = make_rule(self.user, self.other_cat, priority=1,
                         description='shop')
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        result = preview_rule(
            self.user,
            self.preview_data(rule_id=str(rule.pk)),
        )
        self.assertEqual(result['apply_count'], 1)
        self.assertEqual(
            result['changes'][0]['old_category'], None
        )
        self.assertEqual(
            result['changes'][0]['new_category'], 'Groceries'
        )

    def test_reports_gain_and_loss_counts(self):
        gained = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        # Stale 'Other' row — candidate would assign Groceries.
        make_assignment(self.user, gained, self.other_cat)
        lost = make_transaction(
            self.account, 't-2', '-5.00',
            remittance_information='rent',
        )
        # Stale 'Groceries' row no rule produces — would be cleared.
        make_assignment(self.user, lost, self.groceries)
        result = preview_rule(self.user, self.preview_data())
        self.assertEqual(result['gains'], 1)
        self.assertEqual(result['losses'], 1)
        self.assertEqual(result['changes_total'], 2)

    def test_error_without_category(self):
        result = preview_rule(
            self.user, self.preview_data(category_id='')
        )
        self.assertIn('error', result)

    def test_preview_writes_nothing(self):
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        preview_rule(self.user, self.preview_data())
        self.assertFalse(UserTransactionCategory.objects.exists())

    def test_preview_uses_previewing_users_assignments(self):
        """Old/new diff reflects the previewing user's own rows."""
        sharer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=sharer
        )
        owner_cat = self.groceries
        sharer_cat = make_category(sharer, 'SharerCat')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        make_assignment(self.user, tx, owner_cat)

        # The sharer previews their own rule: their row is absent, so
        # the diff is None -> their category, not the owner's.
        data = self.preview_data(category_id=str(sharer_cat.pk))
        result = preview_rule(sharer, data)
        self.assertEqual(result['changes_total'], 1)
        self.assertIsNone(result['changes'][0]['old_category'])
        self.assertEqual(
            result['changes'][0]['new_category'], 'SharerCat'
        )


class TransactionListViewTests(TestCase):
    """Transactions API — the page is the SPA post-cutover, so
    assertions hit /api/finance/transactions/ JSON instead of
    template context."""

    API = '/api/finance'

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def get_transactions(self, params=None):
        response = self.client.get(
            f'{self.API}/transactions/', params or {}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def tx_ids(self, body):
        return [t['id'] for t in body['transactions']]

    def test_shows_users_own_category(self):
        cat = make_category(self.user, 'Groceries')
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, cat)
        self.client.force_login(self.user)
        body = self.get_transactions()
        self.assertEqual(
            body['transactions'][0]['effective_category']['name'],
            'Groceries',
        )

    def test_category_filter_matches_effective_category(self):
        cat = make_category(self.user, 'Groceries')
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, cat)
        other_tx = make_transaction(self.account, 't-2', '-5.00')
        self.client.force_login(self.user)
        body = self.get_transactions({'category': str(cat.pk)})
        self.assertEqual(self.tx_ids(body), [tx.pk])
        body = self.get_transactions({'category': 'none'})
        self.assertEqual(self.tx_ids(body), [other_tx.pk])

    def test_sharer_sees_only_own_categories(self):
        AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )
        owner_cat = make_category(self.user, 'OwnerCat')
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, owner_cat)
        self.client.force_login(self.other)
        body = self.get_transactions()
        self.assertIsNone(
            body['transactions'][0]['effective_category']
        )
        self.assertNotIn(
            'OwnerCat',
            [c['name'] for c in body['categories']],
        )

    def test_sort_by_amount(self):
        small = make_transaction(self.account, 't-1', '-5.00')
        large = make_transaction(self.account, 't-2', '-50.00')
        self.client.force_login(self.user)
        body = self.get_transactions(
            {'sort': 'amount', 'direction': 'asc'}
        )
        self.assertEqual(self.tx_ids(body), [large.pk, small.pk])

    def test_sort_by_category_name(self):
        cat_b = make_category(self.user, 'Beta')
        cat_a = make_category(self.user, 'Alpha')
        tx_b = make_transaction(self.account, 't-1', '-10.00')
        tx_a = make_transaction(self.account, 't-2', '-5.00')
        make_assignment(self.user, tx_b, cat_b)
        make_assignment(self.user, tx_a, cat_a)
        self.client.force_login(self.user)
        body = self.get_transactions(
            {'sort': 'category', 'direction': 'asc'}
        )
        self.assertEqual(self.tx_ids(body), [tx_a.pk, tx_b.pk])

    def test_creditor_filter_and_options(self):
        tx = make_transaction(
            self.account, 't-1', '-10.00', creditor_name='Rimi'
        )
        make_transaction(
            self.account, 't-2', '-5.00', creditor_name='Maxima'
        )
        self.client.force_login(self.user)
        body = self.get_transactions({'creditor': 'Rimi'})
        self.assertEqual(self.tx_ids(body), [tx.pk])
        body = self.get_transactions()
        self.assertEqual(
            set(body['counterparties']), {'Rimi', 'Maxima'}
        )

    def test_creditor_falls_back_to_debtor_name(self):
        tx = make_transaction(
            self.account, 't-1', '10.00', debtor_name='Employer'
        )
        self.client.force_login(self.user)
        body = self.get_transactions({'creditor': 'Employer'})
        self.assertEqual(self.tx_ids(body), [tx.pk])

    def test_description_search(self):
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='monthly rent',
        )
        make_transaction(
            self.account, 't-2', '-5.00',
            remittance_information='groceries',
        )
        self.client.force_login(self.user)
        body = self.get_transactions({'q': 'rent'})
        self.assertEqual(self.tx_ids(body), [tx.pk])
        self.assertEqual(body['search_query'], 'rent')

    def test_account_options_and_selected_account(self):
        other = make_account(self.user, self.req, 'acc-2')
        self.client.force_login(self.user)
        body = self.get_transactions()
        self.assertEqual(len(body['accounts']), 2)
        body = self.get_transactions({'account': str(other.pk)})
        self.assertEqual(body['selected_account'], other.pk)

    def test_invalid_params_ignored(self):
        make_transaction(self.account, 't-1', '-10.00')
        self.client.force_login(self.user)
        body = self.get_transactions(
            {'account': 'x', 'category': 'x', 'sort': 'x'}
        )
        self.assertEqual(len(body['transactions']), 1)

    def test_pagination(self):
        for i in range(101):
            make_transaction(self.account, f't-{i}', '-1.00')
        self.client.force_login(self.user)

        body = self.get_transactions()
        self.assertEqual(len(body['transactions']), 100)
        self.assertEqual(body['page'], 1)

        body = self.get_transactions({'page': '2'})
        self.assertEqual(len(body['transactions']), 1)
        self.assertEqual(body['page'], 2)

        # Out-of-range and invalid pages fall back gracefully.
        body = self.get_transactions({'page': '999'})
        self.assertEqual(body['page'], 2)
        body = self.get_transactions({'page': 'abc'})
        self.assertEqual(body['page'], 1)


class CategoryOverviewViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def test_groups_by_users_own_assignments(self):
        cat = make_category(self.user, 'Groceries', color='#00ff00')
        tx = make_transaction(self.account, 't-1', '-10.00')
        make_assignment(self.user, tx, cat)
        make_transaction(self.account, 't-2', '-5.00')
        self.client.force_login(self.user)
        response = self.client.get('/api/finance/categories/overview/')
        self.assertEqual(response.status_code, 200)
        rows = response.json()['rows']
        names = {row['category_name'] for row in rows}
        self.assertEqual(names, {'Groceries', 'Uncategorized'})
        groceries = next(
            row for row in rows if row['category_name'] == 'Groceries'
        )
        # Money serializes as a JSON string; sqlite drops the
        # decimal scale ('10' vs '10.00') — compare numerically.
        self.assertEqual(
            Decimal(groceries['spent']), Decimal('10.00')
        )
        self.assertEqual(groceries['category_color'], '#00ff00')
        # The SPA's drill-down sends category_id back as ?category=;
        # the uncategorized bucket is NULL (→ 'none' client-side).
        self.assertEqual(groceries['category_id'], cat.pk)
        uncategorized = next(
            row
            for row in rows
            if row['category_name'] == 'Uncategorized'
        )
        self.assertIsNone(uncategorized['category_id'])

    def test_last_year_preset_and_monthly_breakdown(self):
        today = timezone.now().date()
        cat = make_category(self.user, 'Groceries')
        tx = make_transaction(self.account, 't-1', '-10.00', days_ago=40)
        make_assignment(self.user, tx, cat)
        # Well outside the round-year window.
        make_transaction(self.account, 't-old', '-99.00', days_ago=400)
        self.client.force_login(self.user)

        body = self.client.get(
            '/api/finance/categories/overview/'
        ).json()
        preset = next(
            p for p in body['periods'] if p['key'] == 'lastYear'
        )
        month_start = today.replace(day=1)
        prev_end = month_start - timezone.timedelta(days=1)
        self.assertEqual(preset['date_to'], prev_end.isoformat())
        self.assertEqual(
            preset['date_from'],
            month_start.replace(
                year=month_start.year - 1
            ).isoformat(),
        )
        self.assertFalse(preset['active'])

        # Selecting the preset's window marks it active and
        # yields a full year of month columns; the out-of-window
        # transaction is filtered out like the main rows.
        body = self.client.get(
            '/api/finance/categories/overview/'
            f'?from={preset["date_from"]}&to={preset["date_to"]}'
        ).json()
        preset = next(
            p for p in body['periods'] if p['key'] == 'lastYear'
        )
        self.assertTrue(preset['active'])
        monthly = body['monthly']
        self.assertEqual(len(monthly['months']), 12)
        month_key = (
            today - timezone.timedelta(days=40)
        ).strftime('%Y-%m')
        self.assertEqual(len(monthly['rows']), 1)
        row = monthly['rows'][0]
        self.assertEqual(row['category_name'], 'Groceries')
        self.assertEqual(
            Decimal(row['months'][month_key]), Decimal('10.00')
        )
        self.assertEqual(Decimal(row['total']), Decimal('10.00'))
        self.assertEqual(
            Decimal(monthly['totals']['EUR']['months'][month_key]),
            Decimal('10.00'),
        )
        self.assertEqual(
            Decimal(monthly['totals']['EUR']['total']),
            Decimal('10.00'),
        )

    def test_last_calendar_year_preset_and_monthly_breakdown(self):
        today = timezone.now().date()
        last_year = today.year - 1
        cat = make_category(self.user, 'Groceries')
        tx = make_transaction(
            self.account, 't-1', '-10.00',
            booking_date=date(last_year, 6, 15),
        )
        make_assignment(self.user, tx, cat)
        # This year's spend is outside the calendar-year window.
        make_transaction(self.account, 't-new', '-99.00')
        self.client.force_login(self.user)

        body = self.client.get(
            '/api/finance/categories/overview/'
        ).json()
        preset = next(
            p
            for p in body['periods']
            if p['key'] == 'lastCalendarYear'
        )
        self.assertEqual(preset['date_from'], f'{last_year}-01-01')
        self.assertEqual(preset['date_to'], f'{last_year}-12-31')
        self.assertFalse(preset['active'])

        # Selecting the preset's window marks it active and yields
        # the twelve calendar months as matrix columns.
        body = self.client.get(
            '/api/finance/categories/overview/'
            f'?from={preset["date_from"]}&to={preset["date_to"]}'
        ).json()
        preset = next(
            p
            for p in body['periods']
            if p['key'] == 'lastCalendarYear'
        )
        self.assertTrue(preset['active'])
        monthly = body['monthly']
        self.assertEqual(len(monthly['months']), 12)
        self.assertEqual(monthly['months'][0], f'{last_year}-01')
        self.assertEqual(monthly['months'][-1], f'{last_year}-12')
        self.assertEqual(len(monthly['rows']), 1)
        row = monthly['rows'][0]
        self.assertEqual(row['category_name'], 'Groceries')
        month_key = f'{last_year}-06'
        self.assertEqual(
            Decimal(row['months'][month_key]), Decimal('10.00')
        )
        self.assertEqual(Decimal(row['total']), Decimal('10.00'))
        self.assertEqual(
            Decimal(monthly['totals']['EUR']['months'][month_key]),
            Decimal('10.00'),
        )
        self.assertEqual(
            Decimal(monthly['totals']['EUR']['total']),
            Decimal('10.00'),
        )

    def test_bare_request_defaults_to_current_month(self):
        # One transaction this month, one older — the bare URL
        # only sees the current month's row and marks the
        # thisMonth preset active; "all time" needs an explicit
        # early bound now.
        make_transaction(self.account, 't-new', '-10.00')
        make_transaction(
            self.account, 't-old', '-50.00', days_ago=40
        )
        self.client.force_login(self.user)
        body = self.client.get(
            '/api/finance/categories/overview/'
        ).json()
        self.assertEqual(len(body['rows']), 1)
        self.assertEqual(
            Decimal(body['rows'][0]['spent']), Decimal('10.00')
        )
        self.assertEqual(
            body['date_from'],
            timezone.localdate().replace(day=1).isoformat(),
        )
        active = next(
            p for p in body['periods'] if p['key'] == 'thisMonth'
        )
        self.assertTrue(active['active'])
        all_time = next(
            p for p in body['periods'] if p['key'] == 'allTime'
        )
        self.assertFalse(all_time['active'])


class RuleViewTests(TestCase):
    """Rules API — the page is the SPA post-cutover, so assertions
    hit /api/finance/rules/* JSON endpoints."""

    API = '/api/finance'

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.category = make_category(self.user)

    def post_json(self, path, payload=None):
        return self.client.post(
            f'{self.API}{path}',
            data=json.dumps(payload or {}),
            content_type='application/json',
        )

    def test_preview_endpoint_requires_login(self):
        response = self.post_json('/rules/preview/')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'unauthenticated')

    def test_rules_list_returns_rule_conditions(self):
        make_rule(
            self.user, self.category,
            sender='Shop', scope='creditor', exclusion='refund',
        )
        self.client.force_login(self.user)
        response = self.client.get(f'{self.API}/rules/')
        self.assertEqual(response.status_code, 200)
        rule = response.json()['rules'][0]
        self.assertEqual(rule['counterparty_scope'], 'creditor')
        self.assertEqual(rule['counterparty_pattern'], 'Shop')
        self.assertEqual(rule['description_exclusion'], 'refund')

    def test_preview_endpoint_returns_json(self):
        self.client.force_login(self.user)
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        response = self.post_json(
            '/rules/preview/',
            {
                'category_id': self.category.pk,
                'priority': 1,
                'counterparty_scope': 'any',
                'counterparty_match_type': 'contains',
                'description_pattern': 'shop',
                'description_match_type': 'contains',
                'operator': 'AND',
                'is_active': True,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['changes_total'], 1)

    def test_preview_endpoint_rejects_missing_category(self):
        self.client.force_login(self.user)
        response = self.post_json(
            '/rules/preview/', {'description_pattern': 'shop'},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'bad_request')

    def test_save_rule_scoped_to_owner(self):
        rule = make_rule(self.user, self.category,
                         description='shop')
        self.client.force_login(self.other)
        response = self.post_json(
            '/rules/save/',
            {
                'rule_id': rule.pk,
                'category': self.category.pk,
                'priority': 1,
                'counterparty_scope': 'any',
                'counterparty_match_type': 'contains',
                'description_pattern': 'hijack',
                'description_match_type': 'contains',
                'operator': 'AND',
            },
        )
        self.assertEqual(response.status_code, 404)
        rule.refresh_from_db()
        self.assertEqual(rule.description_pattern, 'shop')

    def test_save_rule_applies_to_history(self):
        self.client.force_login(self.user)
        make_transaction(
            self.account, 't-1', '-10.00',
            remittance_information='shop',
        )
        response = self.post_json(
            '/rules/save/',
            {
                'category': self.category.pk,
                'priority': 1,
                'counterparty_scope': 'any',
                'counterparty_match_type': 'contains',
                'description_pattern': 'shop',
                'description_match_type': 'contains',
                'operator': 'AND',
                'is_active': True,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        tx = Transaction.objects.get(transaction_id='t-1')
        self.assertEqual(
            effective_category_for(tx, self.user), self.category
        )

    def test_move_rule_swaps_priority(self):
        other_cat = make_category(self.user, 'Other')
        first = make_rule(self.user, self.category, priority=1,
                          description='a')
        second = make_rule(self.user, other_cat, priority=2,
                           description='b')
        self.client.force_login(self.user)
        response = self.post_json(
            f'/rules/{second.pk}/move/', {'direction': 'up'},
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((second.priority, first.priority), (1, 2))


class SendLimitAlertTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )

    def test_sends_to_all_user_subscriptions(self):
        make_subscription(self.user, 'https://push.example.com/a')
        make_subscription(self.user, 'https://push.example.com/b')

        with override_settings(
            VAPID_PRIVATE_KEY='priv', VAPID_SUBJECT='mailto:t@t.dev'
        ), patch('finance.services.push.webpush') as mock_push:
            delivered = send_limit_alert(
                self.user, 'Title', 'Body', '/finance/limits/'
            )

        self.assertTrue(delivered)
        self.assertEqual(mock_push.call_count, 2)
        endpoints = {
            call.kwargs['subscription_info']['endpoint']
            for call in mock_push.call_args_list
        }
        self.assertEqual(
            endpoints,
            {
                'https://push.example.com/a',
                'https://push.example.com/b',
            },
        )
        payload = json.loads(mock_push.call_args.kwargs['data'])
        self.assertEqual(payload['url'], '/finance/limits/')
        self.assertEqual(
            mock_push.call_args.kwargs['vapid_private_key'], 'priv'
        )
        self.assertEqual(
            mock_push.call_args.kwargs['vapid_claims'],
            {'sub': 'mailto:t@t.dev'},
        )

    def test_gone_subscription_row_deleted(self):
        make_subscription(self.user)
        response = MagicMock()
        response.status_code = 410

        with override_settings(VAPID_PRIVATE_KEY='priv'), patch(
            'finance.services.push.webpush',
            side_effect=WebPushException('gone', response=response),
        ):
            delivered = send_limit_alert(self.user, 't', 'b', '/u')

        self.assertFalse(delivered)
        self.assertFalse(PushSubscription.objects.exists())

    def test_server_error_keeps_row_and_warns(self):
        make_subscription(self.user)
        response = MagicMock()
        response.status_code = 500

        with override_settings(VAPID_PRIVATE_KEY='priv'), patch(
            'finance.services.push.webpush',
            side_effect=WebPushException('boom', response=response),
        ), patch('finance.services.push.logger') as mock_logger:
            send_limit_alert(self.user, 't', 'b', '/u')

        self.assertTrue(PushSubscription.objects.exists())
        mock_logger.warning.assert_called_once()

    def test_no_keys_is_noop(self):
        make_subscription(self.user)

        with override_settings(VAPID_PRIVATE_KEY=''), patch(
            'finance.services.push.webpush'
        ) as mock_push:
            delivered = send_limit_alert(self.user, 't', 'b', '/u')

        self.assertTrue(delivered)
        mock_push.assert_not_called()

    def test_unexpected_error_keeps_row_and_logs(self):
        make_subscription(self.user)

        with override_settings(VAPID_PRIVATE_KEY='priv'), patch(
            'finance.services.push.webpush',
            side_effect=ConnectionError('offline'),
        ), patch('finance.services.push.logger') as mock_logger:
            send_limit_alert(self.user, 't', 'b', '/u')

        self.assertTrue(PushSubscription.objects.exists())
        mock_logger.exception.assert_called_once()


class LimitPushAlertCommandTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def run_command(self):
        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.send_limit_alert'
        ) as mock_send:
            call_command('evaluate_spending_limits')
        return mock_send

    def test_breach_sends_one_push_and_sets_flag(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        mock_send = self.run_command()

        mock_send.assert_called_once()
        self.assertEqual(
            mock_send.call_args[0][0].pk, self.user.pk
        )
        limit.refresh_from_db()
        self.assertIsNotNone(limit.alerted_monthly_at)

    def test_second_run_same_month_sends_nothing(self):
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        self.run_command()
        mock_send = self.run_command()

        mock_send.assert_not_called()

    def test_renotifies_after_month_rolls_over(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)
        self.run_command()

        # Pretend the last alert went out last month — a
        # still-breached window must notify again.
        TransactionLimit.objects.filter(pk=limit.pk).update(
            alerted_monthly_at=(
                timezone.now() - timezone.timedelta(days=40)
            )
        )
        mock_send = self.run_command()

        mock_send.assert_called_once()
        limit.refresh_from_db()
        self.assertGreater(
            limit.alerted_monthly_at,
            timezone.now() - timezone.timedelta(hours=1),
        )

    def test_stamp_unset_when_every_push_fails(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.send_limit_alert',
            return_value=False,
        ) as mock_send:
            call_command('evaluate_spending_limits')

        mock_send.assert_called_once()
        limit.refresh_from_db()
        self.assertIsNone(limit.alerted_monthly_at)

    def test_stamp_unset_when_send_raises(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        with patch(
            'finance.management.commands'
            '.evaluate_spending_limits.send_limit_alert',
            side_effect=RuntimeError('boom'),
        ), self.assertRaises(RuntimeError):
            call_command('evaluate_spending_limits')

        limit.refresh_from_db()
        self.assertIsNone(limit.alerted_monthly_at)

    def test_rebreach_same_month_stays_silent(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        tx = make_transaction(self.account, 't-1', '-150.00',
                              days_ago=0)
        self.run_command()

        tx.amount = Decimal('-50.00')
        tx.save()
        mock_send = self.run_command()
        mock_send.assert_not_called()
        limit.refresh_from_db()
        self.assertIsNotNone(limit.alerted_monthly_at)

        tx.amount = Decimal('-150.00')
        tx.save()
        mock_send = self.run_command()
        mock_send.assert_not_called()

    def test_monthly_breach_sends_push_and_sets_flag(self):
        start = timezone.now().date().replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-150.00', booking_date=start
        )

        mock_send = self.run_command()

        mock_send.assert_called_once()
        self.assertIn('month', mock_send.call_args[0][2])
        limit.refresh_from_db()
        self.assertIsNotNone(limit.alerted_monthly_at)

    def test_alert_text_localized_for_lv_user(self):
        from django_apps.models import UserSettings
        UserSettings.objects.create(user=self.user, language='lv')
        make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(self.account, 't-1', '-150.00', days_ago=0)

        mock_send = self.run_command()

        mock_send.assert_called_once()
        title, body = mock_send.call_args[0][1:3]
        self.assertEqual(title, 'Pārsniegts tēriņu limits')
        self.assertIn('šajā mēnesī', body)

    def test_monthly_flag_cleared_when_threshold_removed(self):
        start = timezone.now().date().replace(day=1)
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_transaction(
            self.account, 't-1', '-150.00', booking_date=start
        )
        self.run_command()
        limit.refresh_from_db()
        self.assertIsNotNone(limit.alerted_monthly_at)

        limit.limit_monthly = None
        limit.save()
        mock_send = self.run_command()

        mock_send.assert_not_called()
        limit.refresh_from_db()
        self.assertIsNone(limit.alerted_monthly_at)

        # A re-added threshold starts fresh: the still-breached
        # month alerts again.
        limit.limit_monthly = Decimal('100.00')
        limit.save()
        mock_send = self.run_command()
        mock_send.assert_called_once()


class CheckBalanceAlertsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    @staticmethod
    def fetch_result(amount='20.00', currency='EUR'):
        return {
            'acc-1': {
                'ok': True,
                'rate_limited': False,
                'balance': {
                    'balanceAmount': {
                        'amount': amount, 'currency': currency,
                    },
                    'balanceType': 'interimAvailable',
                },
                'error': None,
            },
        }

    def run_command(self, results=None, **kwargs):
        client = MagicMock()
        client.fetch_balances_parallel.return_value = (
            self.fetch_result() if results is None else results
        )
        with patch(
            'finance.management.commands'
            '.check_balance_alerts.GoCardlessClient',
            return_value=client,
        ), patch(
            'finance.management.commands'
            '.check_balance_alerts.send_limit_alert'
        ) as mock_send:
            call_command('check_balance_alerts', **kwargs)
        return mock_send, client

    def test_breach_notifies_and_sets_flag(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command()

        mock_send.assert_called_once()
        self.assertEqual(
            mock_send.call_args[0][0].pk, self.user.pk
        )
        self.assertEqual(mock_send.call_args[0][1], 'Low balance')
        self.assertIn('€20.00', mock_send.call_args[0][2])
        self.assertIn('€50.00', mock_send.call_args[0][2])
        self.assertEqual(
            mock_send.call_args[0][3], '/finance/balances/'
        )
        alert.refresh_from_db()
        self.assertIsNotNone(alert.alerted_at)
        notification = Notification.objects.get(user=self.user)
        self.assertEqual(notification.title, 'Low balance')
        self.assertIn('€20.00', notification.body)
        self.assertEqual(notification.url, '/finance/balances/')
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.last_balance['balanceAmount']['amount'],
            '20.00',
        )
        self.assertIsNotNone(self.account.balance_updated_at)

    def test_excluded_account_alerts_still_fire(self):
        """Excluding an account hides pages, not configured
        alerts — the breach still notifies."""
        UserAccountPreference.objects.create(
            user=self.user, account=self.account, excluded=True
        )
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command()
        mock_send.assert_called_once()
        alert.refresh_from_db()
        self.assertIsNotNone(alert.alerted_at)
        notification = Notification.objects.get(user=self.user)
        # The account only lives on the Accounts page now —
        # the notification links there, not the balances page.
        self.assertEqual(notification.url, '/finance/accounts/')
        self.assertEqual(
            mock_send.call_args[0][3], '/finance/accounts/'
        )

    def test_revoked_share_alert_stays_silent(self):
        """An alert left behind by a revoked AccountShare never
        fires — the user can't see the account anywhere."""
        viewer = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        share = AccountShare.objects.create(
            account=self.account, shared_with=viewer
        )
        BalanceAlert.objects.create(
            user=viewer,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        share.delete()
        mock_send, client = self.run_command()
        mock_send.assert_not_called()
        client.fetch_balances_parallel.assert_not_called()
        self.assertFalse(Notification.objects.exists())

    def test_above_threshold_stays_silent(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('10.00'),
        )
        mock_send, _ = self.run_command()
        mock_send.assert_not_called()
        alert.refresh_from_db()
        self.assertIsNone(alert.alerted_at)
        self.assertFalse(Notification.objects.exists())

    def test_second_run_within_cooldown_sends_nothing(self):
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        self.run_command()
        mock_send, _ = self.run_command()
        mock_send.assert_not_called()
        self.assertEqual(Notification.objects.count(), 1)

    def test_renotifies_once_cooldown_expires(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        self.run_command()

        # Pretend the last alert went out over the repeat cooldown
        # ago — a still-breached alert must notify again.
        BalanceAlert.objects.filter(pk=alert.pk).update(
            alerted_at=(
                timezone.now() - timezone.timedelta(hours=21)
            )
        )
        mock_send, _ = self.run_command()

        mock_send.assert_called_once()
        self.assertEqual(Notification.objects.count(), 2)
        alert.refresh_from_db()
        self.assertGreater(
            alert.alerted_at,
            timezone.now() - timezone.timedelta(hours=1),
        )

    def test_breach_notification_localized_for_lv_user(self):
        from django_apps.models import UserSettings
        UserSettings.objects.create(user=self.user, language='lv')
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command()

        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][1], 'Zems atlikums')
        self.assertIn(
            'zem tava €50.00', mock_send.call_args[0][2]
        )
        notification = Notification.objects.get(user=self.user)
        self.assertEqual(notification.title, 'Zems atlikums')
        self.assertIn('zem tava', notification.body)

    def test_recovery_clears_flag_then_realerts(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        self.run_command()
        self.run_command(results=self.fetch_result('80.00'))
        alert.refresh_from_db()
        self.assertIsNone(alert.alerted_at)

        self.run_command()
        alert.refresh_from_db()
        self.assertIsNotNone(alert.alerted_at)
        self.assertEqual(Notification.objects.count(), 2)

    def test_fetch_failure_skips_alerts(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command(results={
            'acc-1': {
                'ok': False,
                'rate_limited': True,
                'balance': None,
                'error': '429 daily limit',
            },
        })
        mock_send.assert_not_called()
        alert.refresh_from_db()
        self.assertIsNone(alert.alerted_at)
        self.assertFalse(Notification.objects.exists())
        self.account.refresh_from_db()
        self.assertIsNone(self.account.last_balance)

    def test_currency_mismatch_skips_alerts(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command(
            results=self.fetch_result('20.00', currency='USD')
        )
        mock_send.assert_not_called()
        alert.refresh_from_db()
        self.assertIsNone(alert.alerted_at)
        self.assertFalse(Notification.objects.exists())

    def test_dry_run_writes_and_pushes_nothing(self):
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command(dry_run=True)
        mock_send.assert_not_called()
        alert.refresh_from_db()
        self.assertIsNone(alert.alerted_at)
        self.assertFalse(Notification.objects.exists())
        self.account.refresh_from_db()
        self.assertIsNone(self.account.last_balance)

    def test_shared_account_fetched_once_for_two_users(self):
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        AccountShare.objects.create(
            account=self.account, shared_with=other
        )
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        BalanceAlert.objects.create(
            user=other,
            account=self.account,
            threshold=Decimal('30.00'),
        )
        mock_send, client = self.run_command()
        client.fetch_balances_parallel.assert_called_once_with(
            ['acc-1']
        )
        self.assertEqual(mock_send.call_count, 2)
        self.assertEqual(Notification.objects.count(), 2)
        self.assertTrue(
            Notification.objects.filter(user=other).exists()
        )

    def test_no_alerts_never_calls_api(self):
        _, client = self.run_command()
        client.fetch_balances_parallel.assert_not_called()

    def test_balance_without_amount_skips_alerts(self):
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command(results={
            'acc-1': {
                'ok': True,
                'rate_limited': False,
                'balance': {'balanceType': 'interimAvailable'},
                'error': None,
            },
        })
        mock_send.assert_not_called()
        self.assertFalse(Notification.objects.exists())

    def test_dead_requisition_account_never_fetched(self):
        """Alerts on a dead (non-LN) requisition's account produce
        no balance fetch and no notification — the alerts queryset
        excludes it entirely."""
        self.req.status = 'EX'
        self.req.save()
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, client = self.run_command()
        client.fetch_balances_parallel.assert_not_called()
        mock_send.assert_not_called()
        self.assertFalse(Notification.objects.exists())

    def test_dead_status_result_marks_requisition(self):
        """A terminal consent error in the fetch result stamps the
        requisition dead; the account's alerts stay skipped."""
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        mock_send, _ = self.run_command(results={
            'acc-1': {
                'ok': False,
                'rate_limited': False,
                'balance': None,
                'error': 'GoCardless API error 409: suspended',
                'dead_status': 'SU',
            },
        })
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'SU')
        mock_send.assert_not_called()
        self.assertFalse(Notification.objects.exists())

    def test_failed_fetch_reports_provider_exception(self):
        """A non-terminal fetch failure is a swallowed upstream
        outage — reported at warning level, never as an internal
        error. A dead consent stays silent."""
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        error = GoCardlessError(500, 'boom')
        with patch(
            'finance.management.commands'
            '.check_balance_alerts.capture_provider_exception'
        ) as capture:
            mock_send, _ = self.run_command(results={
                'acc-1': {
                    'ok': False,
                    'rate_limited': False,
                    'balance': None,
                    'error': 'GoCardless API error 500: boom',
                    'dead_status': None,
                    'exc': error,
                },
            })
        capture.assert_called_once_with(
            error, tags={'job': 'check_balance_alerts'}
        )
        mock_send.assert_not_called()

    def test_dead_status_result_is_not_reported(self):
        """Terminal consent errors are handled lifecycle outcomes —
        the requisition is stamped but nothing reaches Sentry."""
        BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('50.00'),
        )
        error = GoCardlessError(409, 'suspended')
        with patch(
            'finance.management.commands'
            '.check_balance_alerts.capture_provider_exception'
        ) as capture:
            self.run_command(results={
                'acc-1': {
                    'ok': False,
                    'rate_limited': False,
                    'balance': None,
                    'error': 'GoCardless API error 409: suspended',
                    'dead_status': 'SU',
                    'exc': error,
                },
            })
        capture.assert_not_called()


class PushSubscriptionEndpointTests(TestCase):
    """Push subscribe/unsubscribe API — /api/finance/push/*."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.subscribe_url = '/api/finance/push/subscribe/'
        self.unsubscribe_url = '/api/finance/push/unsubscribe/'
        self.payload = {
            'endpoint': 'https://push.example.com/sub/1',
            'keys': {'p256dh': 'key', 'auth': 'secret'},
        }

    def post_json(self, url, data):
        return self.client.post(
            url,
            data=json.dumps(data),
            content_type='application/json',
        )

    def test_subscribe_requires_login(self):
        response = self.post_json(self.subscribe_url, self.payload)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'unauthenticated')

    @override_settings(VAPID_PUBLIC_KEY='pub')
    def test_subscribe_saves_and_updates_row(self):
        self.client.force_login(self.user)
        response = self.post_json(self.subscribe_url, self.payload)
        self.assertEqual(response.status_code, 200)
        sub = PushSubscription.objects.get(user=self.user)
        self.assertEqual(sub.p256dh, 'key')

        updated = dict(self.payload)
        updated['keys'] = {'p256dh': 'key2', 'auth': 'secret2'}
        response = self.post_json(self.subscribe_url, updated)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PushSubscription.objects.count(), 1)
        sub.refresh_from_db()
        self.assertEqual(sub.p256dh, 'key2')

    @override_settings(VAPID_PUBLIC_KEY='pub')
    def test_subscribe_400_on_missing_fields(self):
        self.client.force_login(self.user)
        response = self.post_json(self.subscribe_url, {})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PUBLIC_KEY='pub')
    def test_subscribe_400_on_non_dict_body(self):
        """A non-object JSON body is rejected by schema validation —
        the API has no 'Invalid JSON body' fallback like the old
        view did."""
        self.client.force_login(self.user)
        response = self.client.post(
            self.subscribe_url,
            data='[1, 2]',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PUBLIC_KEY='pub')
    def test_subscribe_400_on_non_dict_keys(self):
        self.client.force_login(self.user)
        response = self.post_json(self.subscribe_url, {
            'endpoint': 'https://push.example.com/sub/1',
            'keys': 'not-a-dict',
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PUBLIC_KEY='')
    def test_subscribe_400_when_vapid_unconfigured(self):
        self.client.force_login(self.user)
        response = self.post_json(self.subscribe_url, self.payload)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PUBLIC_KEY='pub')
    def test_subscribe_reassigns_foreign_endpoint(self):
        make_subscription(self.other, self.payload['endpoint'])
        self.client.force_login(self.user)
        response = self.post_json(self.subscribe_url, self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PushSubscription.objects.count(), 1)
        sub = PushSubscription.objects.get()
        self.assertEqual(sub.user, self.user)

    def test_unsubscribe_deletes_own_row(self):
        sub = make_subscription(
            self.user, self.payload['endpoint']
        )
        self.client.force_login(self.user)
        response = self.post_json(
            self.unsubscribe_url, {'endpoint': sub.endpoint}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PushSubscription.objects.exists())

    def test_unsubscribe_404_for_foreign_endpoint(self):
        sub = make_subscription(
            self.other, self.payload['endpoint']
        )
        self.client.force_login(self.user)
        response = self.post_json(
            self.unsubscribe_url, {'endpoint': sub.endpoint}
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(PushSubscription.objects.exists())

    def test_unsubscribe_404_when_absent(self):
        self.client.force_login(self.user)
        response = self.post_json(
            self.unsubscribe_url,
            {'endpoint': 'https://push.example.com/none'},
        )
        self.assertEqual(response.status_code, 404)


class DeadRequisitionStatusTests(SimpleTestCase):
    """GoCardlessError.dead_requisition_status — terminal consent
    errors need BOTH the HTTP status and a body marker."""

    def status(self, code, body):
        return GoCardlessError(code, body).dead_requisition_status

    def test_401_access_expired_summary_marks_ex(self):
        body = json.dumps({
            'summary': 'AccessExpiredError',
            'detail': 'The access has expired',
        })
        self.assertEqual(self.status(401, body), 'EX')

    def test_401_access_expired_type_marks_ex(self):
        body = json.dumps({'type': 'AccessExpiredError'})
        self.assertEqual(self.status(401, body), 'EX')

    def test_401_non_json_substring_fallback_marks_ex(self):
        self.assertEqual(
            self.status(401, 'AccessExpiredError raised'), 'EX'
        )

    def test_bare_401_without_marker_is_not_dead(self):
        self.assertIsNone(
            self.status(401, json.dumps({'detail': 'unauthorized'}))
        )
        self.assertIsNone(self.status(401, 'unauthorized'))

    def test_409_suspended_marks_su(self):
        body = json.dumps({
            'summary': 'Account suspended',
            'detail': (
                'This account or its consent was suspended due '
                'to numerous errors'
            ),
        })
        self.assertEqual(self.status(409, body), 'SU')

    def test_409_suspended_in_detail_only_marks_su(self):
        body = json.dumps({'detail': 'consent suspended'})
        self.assertEqual(self.status(409, body), 'SU')

    def test_bare_409_without_marker_is_not_dead(self):
        self.assertIsNone(
            self.status(409, json.dumps({'summary': 'Conflict'}))
        )

    def test_marker_on_wrong_status_is_not_dead(self):
        body = json.dumps({'summary': 'AccessExpiredError'})
        self.assertIsNone(self.status(200, body))
        self.assertIsNone(self.status(409, body))
        self.assertIsNone(
            self.status(429, json.dumps({'summary': 'suspended'}))
        )

    def test_non_json_body_is_not_dead(self):
        self.assertIsNone(self.status(500, 'boom'))
        self.assertIsNone(self.status(409, 'not json'))

    def test_null_body_is_not_dead(self):
        self.assertIsNone(self.status(401, None))


class MarkRequisitionDeadTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def test_marks_status_once(self):
        mark_requisition_dead(self.account, 'EX')
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'EX')

    def test_same_status_is_noop(self):
        self.req.status = 'SU'
        self.req.save()
        with self.assertNumQueries(0):
            mark_requisition_dead(self.account, 'SU')
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'SU')


class FetchBalancesParallelTests(TestCase):
    def make_client(self):
        return GoCardlessClient(secret_id='sid', secret_key='key')

    def test_results_carry_dead_status_key(self):
        """Every branch reports `dead_status` — None for ok and
        non-GoCardless failures, the stamped status for terminal
        consent errors."""
        client = self.make_client()
        with patch.object(
            client,
            'fetch_account_balance',
            return_value={'balanceType': 'interimAvailable'},
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertIsNone(results['acc-1']['dead_status'])
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=requests.HTTPError('boom'),
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertIsNone(results['acc-1']['dead_status'])
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=GoCardlessError(
                401, '{"summary": "AccessExpiredError"}'
            ),
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertEqual(results['acc-1']['dead_status'], 'EX')

    def test_429_flags_result_as_rate_limited(self):
        client = self.make_client()
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=GoCardlessError(429, 'rate limited'),
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertFalse(results['acc-1']['ok'])
        self.assertTrue(results['acc-1']['rate_limited'])

    def test_other_errors_are_not_rate_limited(self):
        client = self.make_client()
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=GoCardlessError(500, 'boom'),
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertFalse(results['acc-1']['ok'])
        self.assertFalse(results['acc-1']['rate_limited'])

    def test_failures_carry_the_exception_object(self):
        """``exc`` lets callers report the failure to Sentry —
        the exception object itself, never a formatted string
        (``str(exc)`` can embed credential-bearing URLs)."""
        client = self.make_client()
        error = GoCardlessError(500, 'boom')
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=error,
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertIs(results['acc-1']['exc'], error)
        http_error = requests.HTTPError('boom')
        with patch.object(
            client,
            'fetch_account_balance',
            side_effect=http_error,
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertIs(results['acc-1']['exc'], http_error)
        with patch.object(
            client,
            'fetch_account_balance',
            return_value={'balanceType': 'interimAvailable'},
        ):
            results = client.fetch_balances_parallel(['acc-1'])
        self.assertIsNone(results['acc-1']['exc'])


class LiveBalancesViewTests(TestCase):
    """Balances API — the page is the SPA post-cutover; assertions
    hit /api/finance/balances/ JSON."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.pref = UserAccountPreference.objects.create(
            user=self.user, account=self.account
        )
        self.url = '/api/finance/balances/'
        self.client.force_login(self.user)

    def test_lists_stored_balance(self):
        self.account.last_balance = {
            'balanceAmount': {'amount': '99.00', 'currency': 'EUR'},
            'balanceType': 'interimAvailable',
        }
        self.account.balance_updated_at = timezone.now()
        self.account.save()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        account = response.json()['accounts'][0]
        self.assertEqual(
            account['last_balance']['balanceAmount']['amount'],
            '99.00',
        )
        self.assertEqual(
            account['last_balance']['balanceType'],
            'interimAvailable',
        )
        self.assertIsNotNone(account['balance_updated_at'])

    def test_does_not_call_gocardless(self):
        with patch('finance.api.GoCardlessClient') as client_cls:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        client_cls.assert_not_called()

    def test_no_stored_balance_is_null(self):
        response = self.client.get(self.url)
        account = response.json()['accounts'][0]
        self.assertIsNone(account['last_balance'])

    def test_excluded_accounts_not_listed(self):
        self.pref.included_in_balance_check = False
        self.pref.save()
        response = self.client.get(self.url)
        self.assertEqual(response.json()['accounts'], [])


class RefreshBalancesViewTests(TestCase):
    """Refresh API — /api/finance/balances/refresh/."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.pref = UserAccountPreference.objects.create(
            user=self.user, account=self.account
        )
        self.url = '/api/finance/balances/refresh/'
        self.client.force_login(self.user)

    def post_refresh(self, results):
        client = MagicMock()
        client.fetch_balances_parallel.return_value = results
        with patch(
            'finance.api.GoCardlessClient', return_value=client
        ):
            return self.client.post(
                self.url,
                data='{}',
                content_type='application/json',
            )

    def ok_results(self, amount='123.45'):
        return {
            'acc-1': {
                'ok': True,
                'rate_limited': False,
                'balance': {
                    'balanceAmount': {
                        'amount': amount,
                        'currency': 'EUR',
                    },
                    'balanceType': 'interimAvailable',
                },
                'error': None,
            },
        }

    def rate_limited_results(self):
        return {
            'acc-1': {
                'ok': False,
                'rate_limited': True,
                'balance': None,
                'error': 'GoCardless API error 429: rate limited',
            },
        }

    def test_requires_post(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 405)

    def test_success_stores_balance(self):
        response = self.post_refresh(self.ok_results())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.last_balance['balanceAmount']['amount'],
            '123.45',
        )
        self.assertIsNotNone(self.account.balance_updated_at)

    def test_success_message(self):
        response = self.post_refresh(self.ok_results())
        body = response.json()
        self.assertIn('Updated 1 balance(s)', body['message'])
        self.assertEqual(body['updated'], 1)

    def test_rate_limited_falls_back_to_stored_balance(self):
        self.account.last_balance = {
            'balanceAmount': {'amount': '99.00', 'currency': 'EUR'},
            'balanceType': 'interimAvailable',
        }
        updated_at = timezone.now()
        self.account.balance_updated_at = updated_at
        self.account.save()
        response = self.post_refresh(self.rate_limited_results())
        body = response.json()
        self.assertIn('daily API limit', body['message'])
        self.assertIn('last stored balance', body['message'])
        self.assertEqual(body['rate_limited'], 1)
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.last_balance['balanceAmount']['amount'],
            '99.00',
        )
        self.assertEqual(self.account.balance_updated_at, updated_at)

    def test_no_included_accounts_warns_without_api_call(self):
        self.pref.included_in_balance_check = False
        self.pref.save()
        with patch(
            'finance.api.GoCardlessClient'
        ) as client_cls:
            response = self.client.post(
                self.url,
                data='{}',
                content_type='application/json',
            )
        client_cls.assert_not_called()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['success'])
        self.assertIn('No accounts are included', body['message'])

    def test_all_accounts_dead_returns_relink_needed(self):
        """Every balance-check account sits under a dead
        requisition — nothing is fetched and the response asks
        for a relink with the dead status in params."""
        self.req.status = 'EX'
        self.req.save()
        with patch(
            'finance.api.GoCardlessClient'
        ) as client_cls:
            response = self.client.post(
                self.url,
                data='{}',
                content_type='application/json',
            )
        client_cls.assert_not_called()
        body = response.json()
        self.assertFalse(body['success'])
        self.assertEqual(body['code'], 'requisitionNotLinked')
        self.assertEqual(body['params']['status'], 'EX')
        self.assertEqual(body['updated'], 0)

    def test_mixed_dead_and_live_fetches_only_live(self):
        """Dead-requisition accounts drop out of the fetch set but
        live ones are still fetched."""
        dead_req = make_requisition(
            self.user, requisition_id='req-dead', status='EX'
        )
        dead_account = make_account(
            self.user, dead_req, account_id='acc-dead'
        )
        UserAccountPreference.objects.create(
            user=self.user, account=dead_account
        )
        client = MagicMock()
        client.fetch_balances_parallel.return_value = (
            self.ok_results()
        )
        with patch(
            'finance.api.GoCardlessClient', return_value=client
        ):
            response = self.client.post(
                self.url,
                data='{}',
                content_type='application/json',
            )
        client.fetch_balances_parallel.assert_called_once_with(
            ['acc-1']
        )
        body = response.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['updated'], 1)

    def test_terminal_result_marks_requisition_dead(self):
        """A terminal consent error in the fetch result stamps the
        requisition — future runs LN-filter it out."""
        response = self.post_refresh({
            'acc-1': {
                'ok': False,
                'rate_limited': False,
                'balance': None,
                'error': (
                    'GoCardless API error 401: AccessExpiredError'
                ),
                'dead_status': 'EX',
            },
        })
        body = response.json()
        self.assertFalse(body['success'])
        self.assertEqual(body['failed'], 1)
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'EX')


class RequisitionCallbackCurrencyTests(TestCase):
    """Account currency fallback when the bank reports no real
    currency in the details payload."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        self.client.force_login(self.user)
        make_requisition(self.user)
        session = self.client.session
        session['requisition_id'] = 'req-1'
        session.save()

    def link_account(self, details):
        client = MagicMock()
        client.get_requisition_data.return_value = {
            'status': 'LN',
            'accounts': ['acc-1'],
        }
        client.get_account_details.return_value = details
        with patch(
            'finance.views.GoCardlessClient', return_value=client
        ):
            self.client.get(reverse('finance:callback'))
        return Account.objects.get(account_id='acc-1')

    def test_xxx_currency_falls_back_to_eur(self):
        account = self.link_account({'currency': 'XXX'})
        self.assertEqual(account.currency, 'EUR')

    def test_missing_currency_falls_back_to_eur(self):
        account = self.link_account({})
        self.assertEqual(account.currency, 'EUR')

    def test_real_currency_is_kept(self):
        account = self.link_account({'currency': 'USD'})
        self.assertEqual(account.currency, 'USD')


class RequisitionCallbackRelinkTests(TestCase):
    """Relink reconciliation by IBAN — GoCardless account ids are
    requisition-scoped, so a relink returns fresh ids. A unique
    IBAN match under a dead (non-LN) requisition reattaches the
    original Account row instead of duplicating it."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        self.client.force_login(self.user)
        # The dead consent the user is replacing.
        self.old_req = make_requisition(
            self.user, requisition_id='req-old', status='EX'
        )
        self.old_account = make_account(
            self.user, self.old_req, account_id='acc-old'
        )
        self.old_account.iban = 'LV80BANK0000435195001'
        self.old_account.name = 'Checking'
        self.old_account.save()
        # The new requisition coming back from the bank.
        make_requisition(
            self.user, requisition_id='req-new', status='LN'
        )
        session = self.client.session
        session['requisition_id'] = 'req-new'
        session.save()
        self.details = {
            'iban': 'LV80 BANK 0000 4351 9500 1',
            'name': 'Everyday',
            'currency': 'USD',
        }

    def run_callback(self, details=None, accounts=None):
        client = MagicMock()
        client.get_requisition_data.return_value = {
            'status': 'LN',
            'accounts': (
                ['acc-new'] if accounts is None else accounts
            ),
        }
        client.get_account_details.return_value = (
            self.details if details is None else details
        )
        with patch(
            'finance.views.GoCardlessClient', return_value=client
        ):
            self.client.get(reverse('finance:callback'))
        return client

    def test_iban_match_reattaches_existing_row(self):
        """The original row keeps its pk — transactions, shares,
        limits, alerts and prefs survive; account_id/requisition
        are rewritten and name/currency refreshed."""
        old_pk = self.old_account.pk
        tx = make_transaction(self.old_account, 'tx-1', '-5.00')
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        share = AccountShare.objects.create(
            account=self.old_account, shared_with=other
        )
        limit = make_limit(
            user=self.user,
            account=self.old_account,
            limit_monthly=Decimal('100.00'),
        )
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.old_account,
            threshold=Decimal('10.00'),
        )
        pref = UserAccountPreference.objects.create(
            user=self.user, account=self.old_account
        )

        self.run_callback()

        self.assertEqual(Account.objects.count(), 1)
        account = Account.objects.get(pk=old_pk)
        self.assertEqual(account.account_id, 'acc-new')
        self.assertEqual(
            account.requisition.requisition_id, 'req-new'
        )
        self.assertEqual(account.name, 'Everyday')
        self.assertEqual(account.currency, 'USD')
        # Everything keyed to the pk survived.
        self.assertEqual(tx.account_id, old_pk)
        self.assertEqual(share.account_id, old_pk)
        self.assertEqual(limit.accounts.get().pk, old_pk)
        self.assertEqual(alert.account_id, old_pk)
        self.assertEqual(pref.account_id, old_pk)

    def test_reattach_keeps_name_and_currency_when_payload_omits(
        self,
    ):
        self.details = {
            'iban': 'LV80 BANK 0000 4351 9500 1',
            'currency': 'XXX',
        }
        self.run_callback()
        account = Account.objects.get(pk=self.old_account.pk)
        self.assertEqual(account.account_id, 'acc-new')
        self.assertEqual(account.name, 'Checking')
        self.assertEqual(account.currency, 'EUR')

    def test_no_iban_match_creates_new_row(self):
        self.details = {
            'iban': 'DE89370400440532013000',
            'name': 'New',
            'currency': 'EUR',
        }
        self.run_callback()
        self.assertEqual(Account.objects.count(), 2)
        new_account = Account.objects.get(account_id='acc-new')
        self.assertEqual(
            new_account.iban, 'DE89370400440532013000'
        )
        self.assertEqual(
            new_account.requisition.requisition_id, 'req-new'
        )

    def test_missing_iban_creates_new_row(self):
        self.details = {'name': 'No IBAN'}
        self.run_callback()
        self.assertEqual(Account.objects.count(), 2)
        new_account = Account.objects.get(account_id='acc-new')
        self.assertIsNone(new_account.iban)

    def test_cross_owner_match_creates_new_row(self):
        """An IBAN match on another user's account never
        reattaches — ownership is part of the match."""
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        foreign_req = make_requisition(
            other, requisition_id='req-foreign', status='EX'
        )
        foreign = make_account(
            other, foreign_req, account_id='acc-foreign'
        )
        foreign.iban = 'LV80BANK0000435195001'
        foreign.save()
        # No own dead account with that IBAN → create new.
        self.old_account.iban = 'XX00OTHER0000000000'
        self.old_account.save()
        self.run_callback()
        self.assertEqual(Account.objects.count(), 3)
        self.assertTrue(
            Account.objects.filter(account_id='acc-new').exists()
        )
        foreign.refresh_from_db()
        self.assertEqual(foreign.account_id, 'acc-foreign')

    def test_live_requisition_match_creates_new_row(self):
        """Candidates must sit under a dead (non-LN) requisition —
        a live one stays untouched."""
        live_req = make_requisition(
            self.user, requisition_id='req-live', status='LN'
        )
        live_account = make_account(
            self.user, live_req, account_id='acc-live'
        )
        live_account.iban = 'LV80BANK0000435195001'
        live_account.save()
        # Remove the dead candidate so only the live one matches.
        self.old_account.delete()
        self.run_callback()
        self.assertEqual(Account.objects.count(), 2)
        live_account.refresh_from_db()
        self.assertEqual(live_account.account_id, 'acc-live')

    def test_ambiguous_match_creates_new_row(self):
        """Two dead-requisition rows sharing the IBAN means no
        reattach — a new row is created and a warning logged."""
        twin_req = make_requisition(
            self.user, requisition_id='req-twin', status='SU'
        )
        twin = make_account(
            self.user, twin_req, account_id='acc-twin'
        )
        twin.iban = 'lv80 bank 0000 4351 9500 1'
        twin.save()
        with self.assertLogs('django', level='WARNING') as logs:
            self.run_callback()
        self.assertEqual(Account.objects.count(), 3)
        self.assertTrue(
            Account.objects.filter(account_id='acc-new').exists()
        )
        self.assertTrue(
            any('Ambiguous IBAN' in line for line in logs.output)
        )

    def test_different_institution_creates_new_row(self):
        self.old_account.institution_id = 'OTHER_BANK'
        self.old_account.save()
        self.run_callback()
        self.assertEqual(Account.objects.count(), 2)
        self.old_account.refresh_from_db()
        self.assertEqual(self.old_account.account_id, 'acc-old')


class RequisitionCallbackSameIdRelinkTests(TestCase):
    """Stable-ID institutions (Swedbank) return the SAME
    GoCardless account ids across relinks. When a new LN
    requisition lists an id already stored under a dead
    requisition, the existing row is repointed in place instead
    of being skipped forever by LN-scoped fetch jobs."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        self.client.force_login(self.user)
        self.dead_req = make_requisition(
            self.user, requisition_id='req-dead', status='SU'
        )
        self.account = make_account(
            self.user, self.dead_req, account_id='acc-same'
        )
        self.account.name = 'Checking'
        self.account.save()
        self.new_req = make_requisition(
            self.user, requisition_id='req-new', status='LN'
        )
        session = self.client.session
        session['requisition_id'] = 'req-new'
        session.save()
        self.details = {
            'name': 'Everyday',
            'currency': 'USD',
        }

    def run_callback(self, accounts=None, details=None,
                     details_error=None):
        client = MagicMock()
        client.get_requisition_data.return_value = {
            'status': 'LN',
            'accounts': (
                ['acc-same'] if accounts is None else accounts
            ),
        }
        if details_error is not None:
            client.get_account_details.side_effect = details_error
        else:
            client.get_account_details.return_value = (
                self.details if details is None else details
            )
        with patch(
            'finance.views.GoCardlessClient', return_value=client
        ):
            self.client.get(reverse('finance:callback'))
        return client

    def test_same_id_reattaches_existing_row(self):
        """The row keeps its pk — transactions, shares, limits,
        alerts and prefs survive; only the requisition pointer
        (and name/currency) change."""
        old_pk = self.account.pk
        tx = make_transaction(self.account, 'tx-1', '-5.00')
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        share = AccountShare.objects.create(
            account=self.account, shared_with=other
        )
        limit = make_limit(
            user=self.user,
            account=self.account,
            limit_monthly=Decimal('100.00'),
        )
        alert = BalanceAlert.objects.create(
            user=self.user,
            account=self.account,
            threshold=Decimal('10.00'),
        )
        pref = UserAccountPreference.objects.create(
            user=self.user, account=self.account
        )

        self.run_callback()

        self.assertEqual(Account.objects.count(), 1)
        account = Account.objects.get(pk=old_pk)
        self.assertEqual(account.account_id, 'acc-same')
        self.assertEqual(account.requisition_id, self.new_req.pk)
        self.assertEqual(account.name, 'Everyday')
        self.assertEqual(account.currency, 'USD')
        # Everything keyed to the pk survived.
        self.assertEqual(tx.account_id, old_pk)
        self.assertEqual(share.account_id, old_pk)
        self.assertEqual(limit.accounts.get().pk, old_pk)
        self.assertEqual(alert.account_id, old_pk)
        self.assertEqual(pref.account_id, old_pk)

    def test_reattach_keeps_name_and_currency_when_payload_omits(
        self,
    ):
        self.details = {'currency': 'XXX'}
        self.run_callback()
        account = Account.objects.get(pk=self.account.pk)
        self.assertEqual(account.requisition_id, self.new_req.pk)
        self.assertEqual(account.name, 'Checking')
        self.assertEqual(account.currency, 'EUR')

    def test_reattach_survives_details_fetch_error(self):
        """A GoCardlessError on the details fetch still repoints
        the row — the stored name/currency are kept."""
        self.run_callback(
            details_error=GoCardlessError(500, 'x')
        )
        account = Account.objects.get(pk=self.account.pk)
        self.assertEqual(account.requisition_id, self.new_req.pk)
        self.assertEqual(account.name, 'Checking')
        self.assertEqual(account.currency, 'EUR')

    def test_live_requisition_row_untouched(self):
        """An id already sitting under an LN requisition is not
        repointed — only the caller's preference is ensured."""
        live_req = make_requisition(
            self.user, requisition_id='req-live', status='LN'
        )
        self.account.requisition = live_req
        self.account.save()

        self.run_callback()

        self.account.refresh_from_db()
        self.assertEqual(self.account.requisition_id, live_req.pk)
        self.assertTrue(
            UserAccountPreference.objects.filter(
                user=self.user, account=self.account
            ).exists()
        )

    def test_other_owner_row_untouched_and_no_pref(self):
        """The account_id unique constraint means another user's
        row can collide — it must never be repointed and never
        grants this user a preference on it."""
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        foreign_req = make_requisition(
            other, requisition_id='req-foreign', status='SU'
        )
        self.account.owner = other
        self.account.requisition = foreign_req
        self.account.save()

        self.run_callback()

        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, foreign_req.pk
        )
        self.assertEqual(self.account.owner_id, other.pk)
        self.assertFalse(
            UserAccountPreference.objects.filter(
                user=self.user, account=self.account
            ).exists()
        )

    def test_institution_mismatch_row_untouched(self):
        """Same owner but a different institution — not repointed;
        the caller still gets a preference on their own row."""
        self.account.institution_id = 'OTHER_BANK'
        self.account.save()

        self.run_callback()

        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.dead_req.pk
        )
        self.assertTrue(
            UserAccountPreference.objects.filter(
                user=self.user, account=self.account
            ).exists()
        )


class ReattachRelinkedAccountsTests(TestCase):
    """`reattach_relinked_accounts` repairs rows stranded on dead
    requisitions by stable-ID relinks — the same repoint the
    callback now performs."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        self.dead_req = make_requisition(
            self.user, requisition_id='req-dead', status='SU'
        )
        self.live_req = make_requisition(
            self.user, requisition_id='req-live', status='LN'
        )
        self.account = make_account(
            self.user, self.dead_req, account_id='acc-1'
        )

    def run_command(self, payloads=None, **kwargs):
        client = MagicMock()
        if payloads is None:
            payloads = {
                self.live_req.requisition_id: {
                    'accounts': ['acc-1'],
                },
            }
        client.get_requisition_data.side_effect = (
            lambda requisition_id: payloads.get(
                requisition_id, {'accounts': []}
            )
        )
        with patch(
            'finance.management.commands'
            '.reattach_relinked_accounts.GoCardlessClient',
            return_value=client,
        ):
            call_command('reattach_relinked_accounts', **kwargs)
        return client

    def test_repoints_stranded_accounts(self):
        self.run_command()
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.live_req.pk
        )

    def test_dry_run_logs_but_does_not_write(self):
        with self.assertLogs(
            'finance.management.commands'
            '.reattach_relinked_accounts',
            level='INFO',
        ) as logs:
            self.run_command(dry_run=True)
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.dead_req.pk
        )
        self.assertTrue(
            any('Reattaching' in line for line in logs.output)
        )

    def test_idempotent_second_run(self):
        self.run_command()
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.live_req.pk
        )
        # Second run: the account is already under an LN
        # requisition, so nothing is repointed.
        self.run_command()
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.live_req.pk
        )

    def test_newest_ln_requisition_wins(self):
        """Two live requisitions listing the same id — the newest
        claims the row, the older one then sees it as LN."""
        newer_req = make_requisition(
            self.user, requisition_id='req-live-2', status='LN'
        )
        self.run_command(payloads={
            self.live_req.requisition_id: {
                'accounts': ['acc-1'],
            },
            newer_req.requisition_id: {
                'accounts': ['acc-1'],
            },
        })
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, newer_req.pk
        )

    def test_skips_other_owner(self):
        other = get_user_model().objects.create_user(
            username='bob', password='pw'
        )
        foreign_req = make_requisition(
            other, requisition_id='req-foreign', status='SU'
        )
        self.account.owner = other
        self.account.requisition = foreign_req
        self.account.save()

        self.run_command()

        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, foreign_req.pk
        )

    def test_skips_institution_mismatch(self):
        self.account.institution_id = 'OTHER_BANK'
        self.account.save()

        self.run_command()

        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.dead_req.pk
        )

    def test_skips_accounts_under_live_requisition(self):
        other_live = make_requisition(
            self.user, requisition_id='req-other', status='LN'
        )
        self.account.requisition = other_live
        self.account.save()

        self.run_command()

        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, other_live.pk
        )

    def test_gocardless_error_skips_requisition(self):
        """A failing requisition is logged and skipped — the rest
        still get repaired."""
        failing_req = make_requisition(
            self.user, requisition_id='req-failing', status='LN'
        )

        def fetch(requisition_id):
            if requisition_id == failing_req.requisition_id:
                raise GoCardlessError(500, 'boom')
            return {'accounts': ['acc-1']}

        client = MagicMock()
        client.get_requisition_data.side_effect = fetch
        with patch(
            'finance.management.commands'
            '.reattach_relinked_accounts.GoCardlessClient',
            return_value=client,
        ):
            call_command('reattach_relinked_accounts')

        # req-failing is newest and errored; req-live still
        # repaired the stranded account.
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.live_req.pk
        )

    def test_fresh_non_ln_status_skips_and_stamps(self):
        """A requisition locally LN but no longer linked upstream
        is skipped — and the fresh status is stamped locally so
        later runs leave it out of the LN queryset."""
        self.run_command(payloads={
            self.live_req.requisition_id: {
                'status': 'EX',
                'accounts': ['acc-1'],
            },
        })
        self.live_req.refresh_from_db()
        self.assertEqual(self.live_req.status, 'EX')
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.dead_req.pk
        )

    def test_terminal_error_marks_requisition_dead(self):
        """A terminal consent error (401 AccessExpiredError)
        stamps the requisition dead — via mark_requisition_dead
        when a local account sits under it."""
        make_account(self.user, self.live_req, 'acc-live')
        client = MagicMock()
        client.get_requisition_data.side_effect = GoCardlessError(
            401, '{"summary": "AccessExpiredError"}'
        )
        with patch(
            'finance.management.commands'
            '.reattach_relinked_accounts.GoCardlessClient',
            return_value=client,
        ):
            call_command('reattach_relinked_accounts')

        self.live_req.refresh_from_db()
        self.assertEqual(self.live_req.status, 'EX')
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.requisition_id, self.dead_req.pk
        )


class EnsureExcludedCategoryTests(TestCase):
    """The auto-provisioned 'Excluded' category — post_save signal
    on user creation plus the ensure_excluded_category helper
    (migration 0017 applies the same logic to existing users)."""

    def test_new_user_gets_flagged_excluded_category(self):
        user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        category = Category.objects.get(user=user, name='Excluded')
        self.assertTrue(category.is_excluded)
        self.assertEqual(category.color, '#6c757d')

    def test_existing_name_gets_flagged_not_duplicated(self):
        user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        # The signal already created it — unflag, then re-run the
        # helper to exercise the flag-instead-of-duplicate branch.
        existing = Category.objects.get(user=user, name='Excluded')
        existing.is_excluded = False
        existing.save(update_fields=['is_excluded'])
        returned = ensure_excluded_category(user)
        self.assertEqual(returned.pk, existing.pk)
        self.assertTrue(returned.is_excluded)
        self.assertEqual(
            Category.objects.filter(
                user=user, name='Excluded'
            ).count(),
            1,
        )

    def test_user_with_plain_excluded_category_gets_flagged(self):
        """A user-created 'Excluded' category gains the flag."""
        user = get_user_model().objects.create_user(
            username='alice', password='pw'
        )
        # Same (user, name) — the provisioned row is the one a user
        # would have made; simulate the pre-migration state by
        # unflagging, then ensure() flags it back.
        category = Category.objects.get(user=user, name='Excluded')
        category.is_excluded = False
        category.save(update_fields=['is_excluded'])
        ensure_excluded_category(user)
        category.refresh_from_db()
        self.assertTrue(category.is_excluded)


class CountedAmountTests(TestCase):
    """annotate_counted_amount — per-user partial exclusion math.

    counted = sign(amount) * max(0, |amount| - excluded_amount).
    """

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.other = User.objects.create_user(
            username='bob', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)

    def counted(self, tx, user=None):
        user = user or self.user
        return annotate_counted_amount(
            Transaction.objects.for_user(user), user
        ).get(pk=tx.pk)

    def test_no_assignment_counts_raw_amount(self):
        tx = make_transaction(self.account, 't-1', '-100.00')
        row = self.counted(tx)
        self.assertEqual(row.excluded_amount, Decimal('0'))
        self.assertEqual(row.counted_amount, Decimal('-100.00'))

    def test_partial_exclusion_reduces_spend(self):
        tx = make_transaction(self.account, 't-1', '-100.00')
        make_assignment(
            self.user, tx, None, excluded_amount=Decimal('50.00')
        )
        self.assertEqual(
            self.counted(tx).counted_amount, Decimal('-50.00')
        )

    def test_full_exclusion_clamps_at_zero(self):
        tx = make_transaction(self.account, 't-1', '-100.00')
        make_assignment(
            self.user, tx, None, excluded_amount=Decimal('100.00')
        )
        self.assertEqual(
            self.counted(tx).counted_amount, Decimal('0')
        )

    def test_over_amount_clamps_without_flipping_sign(self):
        tx = make_transaction(self.account, 't-1', '-100.00')
        make_assignment(
            self.user, tx, None, excluded_amount=Decimal('150.00')
        )
        self.assertEqual(
            self.counted(tx).counted_amount, Decimal('0')
        )

    def test_income_partial_exclusion_keeps_sign(self):
        tx = make_transaction(self.account, 't-1', '100.00')
        make_assignment(
            self.user, tx, None, excluded_amount=Decimal('50.00')
        )
        self.assertEqual(
            self.counted(tx).counted_amount, Decimal('50.00')
        )

    def test_exclusion_is_per_user(self):
        AccountShare.objects.create(
            account=self.account, shared_with=self.other
        )
        tx = make_transaction(self.account, 't-1', '-100.00')
        make_assignment(
            self.user, tx, None, excluded_amount=Decimal('60.00')
        )
        self.assertEqual(
            self.counted(tx).counted_amount, Decimal('-40.00')
        )
        sharer_row = self.counted(tx, user=self.other)
        self.assertEqual(sharer_row.excluded_amount, Decimal('0'))
        self.assertEqual(
            sharer_row.counted_amount, Decimal('-100.00')
        )


class RuleExclusionTests(TestCase):
    """A rule's excluded_amount lands on the assignment row; manual
    exclusions survive apply_rules until 'revert to automatic'."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.groceries = make_category(self.user)

    def assignment_for(self, tx):
        return UserTransactionCategory.objects.filter(
            user=self.user, transaction=tx
        ).first()

    def test_apply_rules_writes_rule_excluded_amount(self):
        make_rule(
            self.user, self.groceries, description='shop',
            excluded_amount=Decimal('25.00'),
        )
        tx = make_transaction(
            self.account, 't-1', '-100.00',
            remittance_information='shop',
        )
        apply_rules(self.user)
        self.assertEqual(
            self.assignment_for(tx).excluded_amount,
            Decimal('25.00'),
        )

    def test_rule_without_exclusion_writes_zero(self):
        make_rule(self.user, self.groceries, description='shop')
        tx = make_transaction(
            self.account, 't-1', '-100.00',
            remittance_information='shop',
        )
        apply_rules(self.user)
        self.assertEqual(
            self.assignment_for(tx).excluded_amount, Decimal('0')
        )

    def test_rule_edit_rewrites_existing_assignment(self):
        rule = make_rule(
            self.user, self.groceries, description='shop'
        )
        tx = make_transaction(
            self.account, 't-1', '-100.00',
            remittance_information='shop',
        )
        apply_rules(self.user)
        rule.excluded_amount = Decimal('30.00')
        rule.save(update_fields=['excluded_amount'])
        apply_rules(self.user)
        self.assertEqual(
            self.assignment_for(tx).excluded_amount,
            Decimal('30.00'),
        )

    def test_manual_row_is_never_touched(self):
        tx = make_transaction(
            self.account, 't-1', '-100.00',
            remittance_information='shop',
        )
        make_assignment(
            self.user, tx, self.groceries, is_manual=True,
            excluded_amount=Decimal('10.00'),
        )
        make_rule(
            self.user, self.groceries, description='shop',
            excluded_amount=Decimal('25.00'),
        )
        apply_rules(self.user)
        self.assertEqual(
            self.assignment_for(tx).excluded_amount,
            Decimal('10.00'),
        )


class ExcludedSpendTests(TestCase):
    """_spend_queryset: is_excluded categories drop out of limit
    sums entirely; partial exclusions reduce the counted spend."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.excluded = Category.objects.get(
            user=self.user, name='Excluded'
        )

    def test_excluded_category_ignored_by_limit(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_assignment(
            self.user,
            make_transaction(
                self.account, 't-1', '-150.00', days_ago=0
            ),
            self.excluded,
        )
        make_transaction(self.account, 't-2', '-60.00', days_ago=0)
        start = timezone.now().date() - timezone.timedelta(days=7)
        self.assertEqual(
            spent_in_window(limit, start), Decimal('60.00')
        )

    def test_partial_exclusion_reduces_limit_spend(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        make_assignment(
            self.user,
            make_transaction(
                self.account, 't-1', '-100.00', days_ago=0
            ),
            None,
            excluded_amount=Decimal('60.00'),
        )
        start = timezone.now().date() - timezone.timedelta(days=7)
        self.assertEqual(
            spent_in_window(limit, start), Decimal('40.00')
        )

    def test_monthly_history_uses_counted_amounts(self):
        limit = make_limit(
            account=self.account,
            user=self.user,
            limit_monthly=Decimal('100.00'),
        )
        last_month = (
            monthly_period_start(timezone.now().date())
            - timezone.timedelta(days=1)
        )
        make_assignment(
            self.user,
            make_transaction(
                self.account, 't-1', '-200.00',
                booking_date=last_month,
            ),
            self.excluded,
        )
        make_assignment(
            self.user,
            make_transaction(
                self.account, 't-2', '-80.00',
                booking_date=last_month,
            ),
            None,
            excluded_amount=Decimal('30.00'),
        )
        history = monthly_history(limit)
        self.assertEqual(len(history), 1)
        # −200 fully excluded (category) + −80 with 30 excluded
        # → counted 50.
        self.assertEqual(history[0]['spent'], Decimal('50.00'))

    def test_limit_form_omits_excluded_categories(self):
        normal = make_category(self.user, 'Food')
        form = TransactionLimitForm(user=self.user)
        self.assertIn(normal, form.fields['category'].queryset)
        self.assertNotIn(
            self.excluded, form.fields['category'].queryset
        )


class ExcludedCategoryOverviewTests(TestCase):
    """is_excluded rows still appear in the overview (drill-down
    works) but stay out of totals/share."""

    API = '/api/finance'

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='alice', password='pw'
        )
        self.req = make_requisition(self.user)
        self.account = make_account(self.user, self.req)
        self.client.force_login(self.user)

    def test_excluded_row_present_but_outside_totals(self):
        excluded = Category.objects.get(
            user=self.user, name='Excluded'
        )
        groceries = make_category(self.user, 'Groceries')
        make_assignment(
            self.user,
            make_transaction(self.account, 't-1', '-200.00'),
            excluded,
        )
        make_assignment(
            self.user,
            make_transaction(self.account, 't-2', '-80.00'),
            groceries,
        )
        response = self.client.get(
            f'{self.API}/categories/overview/'
        )
        self.assertEqual(response.status_code, 200)
        rows = {
            row['category_name']: row
            for row in response.json()['rows']
        }
        self.assertTrue(rows['Excluded']['is_excluded'])
        self.assertFalse(rows['Groceries']['is_excluded'])
        # The row keeps its own sums + tx count for drill-down…
        # (numeric compares — sqlite drops the decimal scale).
        self.assertEqual(
            Decimal(rows['Excluded']['spent']), Decimal('200.00')
        )
        self.assertEqual(rows['Excluded']['tx_count'], 1)
        self.assertEqual(rows['Excluded']['share'], 0)
        # …but the totals (StatCards) and share math skip it.
        totals = response.json()['totals']['EUR']
        self.assertEqual(Decimal(totals['spent']), Decimal('80.00'))
        self.assertEqual(Decimal(totals['received']), Decimal('0'))
        self.assertEqual(rows['Groceries']['share'], 100)
        # Excluded rows sort last.
        names = [
            row['category_name']
            for row in response.json()['rows']
        ]
        self.assertEqual(names[-1], 'Excluded')

    def test_partial_exclusion_reduces_row_sums(self):
        groceries = make_category(self.user, 'Groceries')
        make_assignment(
            self.user,
            make_transaction(self.account, 't-1', '-100.00'),
            groceries,
            excluded_amount=Decimal('40.00'),
        )
        response = self.client.get(
            f'{self.API}/categories/overview/'
        )
        row = response.json()['rows'][0]
        self.assertEqual(Decimal(row['spent']), Decimal('60.00'))
