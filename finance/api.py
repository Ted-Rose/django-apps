"""django-ninja router for finance (mounted at /api/finance/).

Unlike google_tasks — whose JSON views the API delegates to —
finance views are form-POST + ``messages`` + redirect, so there is
nothing to delegate to: mutations are re-implemented here, reusing
the same forms (``CategoryRuleForm``, ``TransactionLimitForm``,
``ShareAccountForm`` — Django forms accept a plain dict), the same
``services/`` functions and the same ``for_user()`` scoping, so the
template UI and the SPA share identical semantics during the
strangler period.

The ``messages.success/error`` strings become the ``message`` of a
successful JSON response (or the ``detail`` of an error) for the
SPA to toast. Errors map onto the shared contract in
``django_apps/api.py``: GoCardlessError → 502, limit-edit
uniqueness conflict → 409, form/validation failures → 400.
"""
import logging
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from ninja import Query, Router, Schema
from pydantic import Field
import requests

from django_apps.api import ApiHttpError
from django_apps.sentry import (
    capture_internal_exception,
    capture_provider_exception,
)

from finance.forms import (
    CategoryRuleForm,
    ShareAccountForm,
    TransactionLimitForm,
)
from finance.models import (
    Account,
    AccountShare,
    BalanceAlert,
    Category,
    CategoryOverviewShare,
    CategoryRule,
    Notification,
    PushSubscription,
    Requisition,
    Transaction,
    TransactionLimit,
    UserAccountPreference,
    UserTransactionCategory,
)
from finance.services.categories import (
    annotate_counted_amount,
    annotate_effective_category,
    annotate_effective_category_name,
)
from finance.services.gocardless import GoCardlessClient, GoCardlessError
from finance.services.limits import limit_window_stats
from finance.services.requisitions import mark_requisition_dead
from finance.services.rules import (
    active_rules_for,
    apply_rules,
    categorize_transaction,
    preview_rule,
)
from finance.services.sync import sync_account_transactions

logger = logging.getLogger('django')

router = Router()

# Ninja router paths aren't reversible by name — literal URLs for
# the push endpoints this router mounts at /api/finance/push/*.
PUSH_SUBSCRIBE_URL = '/api/finance/push/subscribe/'
PUSH_UNSUBSCRIBE_URL = '/api/finance/push/unsubscribe/'

# Sortable transaction columns → ORM field. 'date' orders by the
# occurrence-date annotation (with_occurrence_date) — the day the
# money moved for the user, not the bank's posting date.
TRANSACTION_SORTS = {
    'date': 'occurrence_date',
    'account': 'account__name',
    'description': 'remittance_information',
    'creditor': 'counterparty',
    'category': 'effective_category_name',
    'amount': 'amount',
}


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_date(value):
    try:
        return datetime.strptime(value or '', '%Y-%m-%d').date()
    except ValueError:
        return None


def _flatten_errors(form):
    return '; '.join(
        f'{field}: {", ".join(errors)}'
        for field, errors in form.errors.items()
    )


def _balance_check_accounts(user):
    """Accounts the user opted into the balance check.

    ``visible_for`` keeps excluded accounts off the Balances page
    too — they only exist on the Accounts page.
    """
    return Account.objects.visible_for(user).filter(
        user_preferences__user=user,
        user_preferences__included_in_balance_check=True,
    )


def _not_linked_entry(account, status):
    """The 'bank must be relinked' per-account skipped entry — one
    shape for pre-pass non-LN requisitions and consents that died
    mid-run."""
    return {
        'account': str(account),
        'status': 'skipped',
        'created': 0,
        'updated': 0,
        'detail': (
            f'Requisition status is {status} '
            f'(not LN) — bank must be relinked.'
        ),
        'code': 'requisitionNotLinked',
        'params': {'status': status},
    }


def _sync_failed_entry(account, exc):
    """The per-account failed entry for non-terminal errors —
    the code only says "the account failed"; detail stays
    diagnostic English (exception text is never translated)."""
    logger.exception(
        'Transaction sync failed for account %s: %s',
        account.account_id, exc,
    )
    return {
        'account': str(account),
        'status': 'failed',
        'created': 0,
        'updated': 0,
        'detail': str(exc)[:200],
        'code': 'operationFailed',
    }


def _account_payload(request, account, pref, alert=None):
    """Dict matching AccountOut — adds is_owner/pref/alert fields
    the model doesn't carry."""
    return {
        'id': account.pk,
        'account_id': account.account_id,
        'name': account.name,
        'iban': account.iban,
        'institution_id': account.institution_id,
        'currency': account.currency,
        'display_name': str(account),
        'is_owner': account.owner_id == request.user.pk,
        'owner_username': account.owner.username,
        'included_in_balance_check': (
            pref.included_in_balance_check if pref else False
        ),
        'excluded': pref.excluded if pref else False,
        'balance_alert': alert.threshold if alert else None,
        'last_balance': account.last_balance,
        'balance_updated_at': account.balance_updated_at,
    }


def _balance_alert_map(user, accounts):
    """The caller's BalanceAlert per account, keyed by account pk."""
    return {
        alert.account_id: alert
        for alert in BalanceAlert.objects.filter(
            user=user, account__in=accounts
        )
    }


def _push_config(user):
    return {
        'vapid_public_key': getattr(
            settings, 'VAPID_PUBLIC_KEY', ''
        ),
        'subscription_count': user.push_subscriptions.count(),
        'subscribe_url': PUSH_SUBSCRIBE_URL,
        'unsubscribe_url': PUSH_UNSUBSCRIBE_URL,
    }


def _account_options(user):
    # Limit-form options — excluded accounts contribute no spend,
    # so a limit on one would permanently read 0.
    return _account_labels(Account.objects.visible_for(user))


def _account_labels(accounts):
    return [
        {'id': account.pk, 'label': str(account)}
        for account in accounts
    ]


def _resolve_overview_user(request, owner_username):
    """(view_user, accounts) for the overview being viewed.

    Empty/own username → (request.user, visible_for(request.user)).
    Otherwise requires CategoryOverviewShare(sharer=owner,
    shared_with=request.user) and returns the share's effective
    account set. 404s on unknown usernames and missing shares so
    the endpoint doesn't reveal which usernames exist.

    Excluded accounts stay out of the scope only via the
    viewer's own exclusions — the sharer's hide flag is a
    display preference for their own pages; accounts they
    excluded but still share appear in the viewer's copy.
    """
    owner_username = (owner_username or '').strip()
    if not owner_username or owner_username == request.user.username:
        return (
            request.user,
            Account.objects.visible_for(request.user),
        )
    owner = get_user_model().objects.filter(
        username=owner_username
    ).first()
    share = None
    if owner is not None:
        share = CategoryOverviewShare.objects.filter(
            sharer=owner, shared_with=request.user
        ).first()
    if share is None:
        raise Http404('Overview not shared')
    # Re-intersect on every read: if the sharer loses access to an
    # account (AccountShare revoked), the viewer's scope shrinks
    # without any cleanup of the share row. for_user, not
    # visible_for: the sharer's own exclusions hide accounts from
    # THEIR pages — the shared view is the viewer's, so only the
    # viewer's exclusions apply below.
    scope = Account.objects.for_user(owner)
    if share.accounts.exists():
        scope = share.accounts.filter(pk__in=scope)
    # The viewer's own exclusions hide shared accounts too — but
    # only while the viewer still holds the account (a pref left
    # behind by a revoked AccountShare must not hide it forever;
    # the toggle 404s once it leaves for_user).
    viewer_excluded = Account.objects.for_user(
        request.user
    ).filter(
        user_preferences__user=request.user,
        user_preferences__excluded=True,
    )
    return owner, scope.exclude(pk__in=viewer_excluded)


def _choices(pairs):
    return [
        {'value': value, 'label': label} for value, label in pairs
    ]


# --- Schemas ---

class AccountRef(Schema):
    id: int
    name: str
    iban: Optional[str] = None
    currency: str


class AccountOut(Schema):
    id: int
    account_id: str
    name: str
    iban: Optional[str] = None
    institution_id: str
    currency: str
    display_name: str
    is_owner: bool
    owner_username: str
    included_in_balance_check: bool
    # The caller's per-account hide flag — excluded accounts only
    # exist on the Accounts page; everywhere else filters them out.
    excluded: bool = False
    # The caller's low-balance alert threshold, null when unset.
    balance_alert: Optional[Decimal] = None
    last_balance: Optional[dict] = None
    balance_updated_at: Optional[datetime] = None


class PushConfigOut(Schema):
    vapid_public_key: str
    subscription_count: int
    subscribe_url: str
    unsubscribe_url: str


class AccountsOut(Schema):
    accounts: List[AccountOut]
    push_config: PushConfigOut


class InstitutionOut(Schema):
    id: str
    name: str
    bic: Optional[str] = None
    logo: Optional[str] = None


class InstitutionsOut(Schema):
    institutions: List[InstitutionOut]


class CategoryOut(Schema):
    id: int
    name: str
    color: str
    # True on the auto-provisioned 'Excluded' category (or any
    # category the user flags) — its transactions don't count in
    # statistics.
    is_excluded: bool = False


class TransactionOut(Schema):
    id: int
    transaction_id: str
    # Transactions-list group the entry came from — 'booked' or a
    # transient group like 'pending' (card holds awaiting posting).
    status: str
    # The user's "when it happened" date — the earlier of
    # booking_date/value_date (banks disagree on which carries the
    # event; Swedbank books card purchases days after valueDate).
    occurrence_date: date
    booking_date: date
    account: AccountRef
    remittance_information: Optional[str] = None
    # creditor_name for outgoing payments, debtor_name for incoming.
    counterparty: Optional[str] = None
    effective_category: Optional[CategoryOut] = None
    # True when the caller's own assignment row is a manual
    # override (rules leave it alone); NULL/falsey otherwise.
    category_is_manual: Optional[bool] = None
    amount: Decimal
    currency: str
    # Per-user partial exclusion: `excluded_amount` of `amount`
    # doesn't count in statistics; `counted_amount` is the remainder
    # (sign preserved, clamped at zero).
    excluded_amount: Decimal
    counted_amount: Decimal

    @staticmethod
    def resolve_counterparty(obj):
        return obj.creditor_name or obj.debtor_name


class AccountOptionOut(Schema):
    id: int
    label: str


class TransactionsOut(Schema):
    """One page of transactions plus every filter-dropdown option
    list the page needs — a single endpoint per the rewrite plan."""
    transactions: List[TransactionOut]
    page: int
    num_pages: int
    count: int
    has_next: bool
    has_previous: bool
    accounts: List[AccountOptionOut]
    categories: List[CategoryOut]
    counterparties: List[str]
    selected_account: Optional[int] = None
    selected_category: str = ''
    selected_creditor: str = ''
    selected_source: str = ''
    search_query: str = ''
    sort: str
    direction: str
    filters_active: bool


class CategoryRowOut(Schema):
    # Category pk for the drill-down transaction filter; None for
    # the uncategorized bucket (the SPA sends 'none').
    category_id: Optional[int] = None
    category_name: str
    # 'uncategorized' for the no-category bucket — the SPA maps it
    # to the catalog string; `category_name` stays the EN fallback.
    category_key: Optional[str] = None
    category_color: str
    # Excluded-category rows still list their own sums but hold
    # share 0 and don't feed `totals` — the SPA renders them in a
    # separated muted section.
    is_excluded: bool = False
    spent: Decimal
    received: Decimal
    net: Decimal
    share: float
    currency: str
    tx_count: int


class CurrencyTotalOut(Schema):
    spent: Decimal
    received: Decimal


class PeriodOut(Schema):
    label: str
    # Catalog key under finance:server.periods — the SPA translates
    # it; `label` stays the English fallback.
    key: str
    date_from: str
    date_to: str
    active: bool


class ShareTargetOut(Schema):
    username: str
    # Account display labels the share is limited to;
    # empty = the sharer's whole overview.
    accounts: List[str] = []


class MonthlyRowOut(Schema):
    """One category's per-month spend inside the selected window."""
    category_id: Optional[int] = None
    category_name: str
    category_key: Optional[str] = None
    category_color: str
    is_excluded: bool = False
    currency: str
    # 'YYYY-MM' → spent (positive); months with nothing spent are
    # absent so the SPA renders a dash.
    months: Dict[str, Decimal]
    total: Decimal


class MonthlyTotalOut(Schema):
    months: Dict[str, Decimal]
    total: Decimal


class MonthlyBreakdownOut(Schema):
    """Per-category-per-month spending matrix for the window.

    Shown by the SPA under the breakdown table when a whole-month
    preset ("Last year", "Last calendar year") is active —
    `months` lists every 'YYYY-MM' column chronologically (the
    whole bounded window, or just the months with data when
    unbounded) and `totals` keeps the per-currency overall
    spending row.
    """
    months: List[str]
    rows: List[MonthlyRowOut]
    # currency → per-month spent + grand total; excluded
    # categories contribute nothing, like `totals` above.
    totals: Dict[str, MonthlyTotalOut]


class CategoryOverviewOut(Schema):
    rows: List[CategoryRowOut]
    totals: Dict[str, CurrencyTotalOut]
    periods: List[PeriodOut]
    monthly: MonthlyBreakdownOut
    date_from: str
    date_to: str
    accounts: List[AccountOptionOut]
    selected_account: str = ''
    # The user's full category list (filter-independent) — the page
    # also hosts the category create/edit/delete card.
    categories: List[CategoryOut]
    # Username whose overview is shown; null = the caller's own view.
    view_owner: Optional[str] = None
    # Owners who shared their overview with the caller — drives the
    # subsection nav chips.
    shared_with_me: List[str] = []
    # The caller's outgoing shares — drives the revoke list.
    my_shares: List[ShareTargetOut] = []


class WindowStatBase(Schema):
    label: str
    # i18n hooks: `key` picks a catalog label (server:windows.*) for
    # fixed/current-month windows; `value` is 'YYYY-MM' for history
    # months the SPA formats via fmtMonth. `label` stays English.
    key: Optional[str] = None
    value: Optional[str] = None
    # The inclusive occurrence-date window the spend figure covers —
    # the SPA drill-down feeds these back as ?from=/&to=.
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    spent: Decimal
    threshold: Optional[Decimal] = None
    pct: Decimal
    bar_pct: Decimal
    bar_class: str
    remaining: Decimal
    over: Optional[Decimal] = None


class WindowStatOut(WindowStatBase):
    history: List[WindowStatBase] = []


class LimitOut(Schema):
    id: int
    accounts: List[AccountRef]
    category: Optional[CategoryOut] = None
    is_active: bool
    limit_monthly: Optional[Decimal] = None
    window_stats: List[WindowStatOut] = []


class MonthOptionOut(Schema):
    value: str
    label: str
    active: bool


class LimitsOut(Schema):
    limits: List[LimitOut]
    overview_months: List[MonthOptionOut]
    selected_month: Optional[str] = None
    as_of: Optional[date] = None
    # Option lists for the limit form (same querysets the Django
    # form's fields carry in the template view).
    accounts: List[AccountOptionOut]
    categories: List[CategoryOut]
    push_config: PushConfigOut


class BalancesOut(Schema):
    accounts: List[AccountOut]


class RuleOut(Schema):
    id: int
    category_id: int
    priority: int
    counterparty_scope: str
    counterparty_pattern: str
    counterparty_match_type: str
    description_pattern: str
    description_match_type: str
    description_exclusion: str
    operator: str
    is_active: bool
    # Per matched transaction, this much is excluded from
    # statistics; null = count the whole amount.
    excluded_amount: Optional[Decimal] = None


class ChoiceOut(Schema):
    value: str
    label: str


class RulesOut(Schema):
    rules: List[RuleOut]
    categories: List[CategoryOut]
    match_types: List[ChoiceOut]
    counterparty_scopes: List[ChoiceOut]
    operators: List[ChoiceOut]


class ConnectIn(Schema):
    institution_id: str = Field(min_length=1, max_length=100)


class ConnectOut(Schema):
    link: str
    requisition_id: str


class ShareIn(Schema):
    username: str = ''


class ShareOverviewIn(Schema):
    username: str = ''
    # Account pks the share is limited to; empty = whole overview.
    accounts: List[int] = []


class SyncIn(Schema):
    account: Optional[int] = None


class SyncAccountOut(Schema):
    """Per-account sync outcome — makes 'fetched but empty'
    distinguishable from 'skipped'/'failed' in the UI."""
    account: str
    status: Literal['synced', 'failed', 'skipped']
    created: int = 0
    updated: int = 0
    detail: str = ''
    # i18n hooks — `code` maps to a `server:*` catalog key the SPA
    # interpolates with `params`; `detail` stays the English fallback.
    code: Optional[str] = None
    params: Optional[Dict[str, Any]] = None


class MessageOut(Schema):
    success: bool
    message: str
    # `code`/`params` let the SPA rebuild the message in the user's
    # language; `message` stays as the English fallback.
    code: Optional[str] = None
    params: Optional[Dict[str, Any]] = None


class SuccessOut(Schema):
    success: bool


class ToggleBalanceCheckOut(Schema):
    success: bool
    message: str
    code: Optional[str] = None
    params: Optional[Dict[str, Any]] = None
    included_in_balance_check: bool


class ToggleExcludedOut(Schema):
    success: bool
    message: str
    code: Optional[str] = None
    params: Optional[Dict[str, Any]] = None
    excluded: bool


class SyncOut(MessageOut):
    created: int
    updated: int
    failed: int
    accounts: List[SyncAccountOut] = []


class RefreshOut(MessageOut):
    updated: int
    rate_limited: int
    failed: int


class RulesChangedOut(MessageOut):
    changed: int


class LimitSaveIn(Schema):
    """Mirrors the TransactionLimitForm POST; ``accounts``/``category``
    are resolved against per-user form querysets."""
    limit_id: Optional[int] = None
    accounts: List[int] = []
    category: Optional[int] = None
    limit_monthly: Optional[Decimal] = None
    is_active: bool = False


class RuleSaveIn(Schema):
    """Mirrors the CategoryRuleForm POST (``rule_id`` edits)."""
    rule_id: Optional[int] = None
    category: Optional[int] = None
    priority: Optional[int] = None
    counterparty_scope: str = 'any'
    counterparty_pattern: str = ''
    counterparty_match_type: str = 'contains'
    description_pattern: str = ''
    description_match_type: str = 'contains'
    description_exclusion: str = ''
    operator: str = 'AND'
    is_active: bool = False
    excluded_amount: Optional[Decimal] = None


class MoveRuleIn(Schema):
    direction: Literal['up', 'down']


class RulePreviewIn(Schema):
    rule_id: Optional[int] = None
    category_id: Optional[int] = None
    priority: int = 1
    counterparty_scope: str = 'any'
    counterparty_pattern: str = ''
    counterparty_match_type: str = 'contains'
    description_pattern: str = ''
    description_match_type: str = 'contains'
    description_exclusion: str = ''
    operator: str = 'AND'
    is_active: bool = False
    excluded_amount: Optional[Decimal] = None


class RulePreviewChangeOut(Schema):
    id: int
    occurrence_date: str
    account: str
    counterparty: str
    description: str
    amount: str
    currency: str
    old_category: Optional[str] = None
    new_category: Optional[str] = None


class RulePreviewOut(Schema):
    success: bool
    match_count: int
    apply_count: int
    is_active: bool
    category: str
    changes_total: int
    gains: int
    losses: int
    other_changes: int
    changes: List[RulePreviewChangeOut]


class CategorySaveIn(Schema):
    # Set when editing an existing category — updates that row
    # (name included) instead of upserting by name.
    category_id: Optional[int] = None
    name: str = ''
    color: str = ''
    is_excluded: bool = False


class AssignCategoryIn(Schema):
    # null locks the transaction as uncategorized (is_manual row
    # with a NULL category — rules still leave it alone).
    category: Optional[int] = None


class ExclusionIn(Schema):
    # Part of the amount the caller doesn't count; 0 clears.
    excluded_amount: Decimal


class PushKeysIn(Schema):
    p256dh: str = ''
    auth: str = ''


class PushSubscribeIn(Schema):
    endpoint: str = ''
    keys: Optional[PushKeysIn] = None


class PushUnsubscribeIn(Schema):
    endpoint: str = ''


class BalanceAlertSaveIn(Schema):
    # Negatives are legal (overdraft alerts).
    threshold: Decimal


class NotificationOut(Schema):
    id: int
    title: str
    body: str
    url: str
    created_at: datetime


class NotificationsOut(Schema):
    notifications: List[NotificationOut]


class NotificationsReadIn(Schema):
    ids: List[int]


# --- Read endpoints ---

@router.get('/accounts/', response=AccountsOut)
def account_list(request):
    accounts = Account.objects.for_user(request.user)
    prefs = {
        pref.account_id: pref
        for pref in UserAccountPreference.objects.filter(
            user=request.user, account__in=accounts
        )
    }
    alerts = _balance_alert_map(request.user, accounts)
    return {
        'accounts': [
            _account_payload(
                request, account, prefs.get(account.pk),
                alerts.get(account.pk),
            )
            for account in accounts.select_related('owner')
        ],
        'push_config': _push_config(request.user),
    }


@router.get('/institutions/', response=InstitutionsOut)
def institutions(request, country: str = ''):
    country = country.strip()
    if not country:
        return {'institutions': []}
    client = GoCardlessClient()
    try:
        data = client.list_institutions(country)
    except GoCardlessError as exc:
        capture_provider_exception(exc, tags={'app': 'finance'})
        raise ApiHttpError(
            502,
            f'Could not load institutions: {exc}',
            code='couldNotLoadInstitutions',
            params={'detail': str(exc)},
        )
    return {'institutions': data}


@router.get('/transactions/', response=TransactionsOut)
def transaction_list(request, account: str = '', category: str = '',
                     creditor: str = '', q: str = '',
                     source: str = '', owner: str = '',
                     from_: str = Query('', alias='from'), to: str = '',
                     sort: str = 'date', direction: str = 'desc',
                     page: Optional[str] = None):
    # ?owner=<username> reads another user's view through a
    # CategoryOverviewShare (the category overview's drill-down) —
    # `user` below is the sharer whose taxonomy annotates the rows.
    user, scope_accounts = _resolve_overview_user(request, owner)
    transactions = annotate_counted_amount(
        annotate_effective_category(
            Transaction.objects.filter(account__in=scope_accounts)
            .select_related('account')
            .with_occurrence_date(),
            user,
        ),
        user,
    )

    # `account` accepts a comma-separated pk list — the limits
    # drill-down scopes to a limit's (possibly several) accounts.
    account_ids = [
        parsed
        for parsed in map(_int_or_none, account.split(','))
        if parsed is not None
    ]
    if account_ids:
        transactions = transactions.filter(account_id__in=account_ids)

    # ?from=/&to= bound occurrence_date — used by the category
    # overview's drill-down so the embedded list shares the
    # overview's time window.
    date_from = _parse_date(from_)
    date_to = _parse_date(to)
    if date_from:
        transactions = transactions.filter(
            occurrence_date__gte=date_from
        )
    if date_to:
        transactions = transactions.filter(
            occurrence_date__lte=date_to
        )

    category_id = category or ''
    if category_id != 'none' and _int_or_none(category_id) is None:
        category_id = ''
    if category_id == 'none':
        transactions = transactions.filter(
            effective_category_id__isnull=True
        )
    elif category_id:
        transactions = transactions.filter(
            effective_category_id=category_id
        )

    # ?source=manual is the audit view for manual overrides; it
    # composes with the category filter (category=none + manual
    # shows manually-locked-uncategorized rows).
    if source == 'manual':
        transactions = transactions.filter(category_is_manual=True)
    else:
        source = ''

    creditor = creditor.strip()
    search_query = q.strip()
    if sort not in TRANSACTION_SORTS:
        sort = 'date'
    if direction not in ('asc', 'desc'):
        direction = 'desc'

    if creditor or sort == 'creditor':
        # Counterparty is the creditor for outgoing payments, the
        # debtor for incoming ones.
        transactions = transactions.annotate(
            counterparty=Coalesce('creditor_name', 'debtor_name')
        )
        if creditor:
            transactions = transactions.filter(counterparty=creditor)
    if search_query:
        transactions = transactions.filter(
            remittance_information__icontains=search_query
        )
    if sort == 'category':
        transactions = annotate_effective_category_name(
            transactions, user
        )
    field = TRANSACTION_SORTS[sort]
    ordering = field if direction == 'asc' else f'-{field}'
    transactions = transactions.order_by(ordering, '-pk')

    categories = list(Category.objects.filter(user=user))
    category_by_id = {cat.pk: cat for cat in categories}
    counterparties = (
        Transaction.objects.filter(account__in=scope_accounts)
        .annotate(name=Coalesce('creditor_name', 'debtor_name'))
        .exclude(name__isnull=True)
        .exclude(name='')
        .values_list('name', flat=True)
        .distinct()
        .order_by('name')
    )

    paginator = Paginator(transactions, 100)
    page_obj = paginator.get_page(page)
    for tx in page_obj:
        tx.effective_category = category_by_id.get(
            tx.effective_category_id
        )

    return {
        'transactions': page_obj.object_list,
        'page': page_obj.number,
        'num_pages': paginator.num_pages,
        'count': paginator.count,
        'has_next': page_obj.has_next(),
        'has_previous': page_obj.has_previous(),
        'accounts': _account_labels(scope_accounts),
        'categories': categories,
        'counterparties': list(counterparties),
        'selected_account': (
            account_ids[0] if len(account_ids) == 1 else None
        ),
        'selected_category': category_id,
        'selected_creditor': creditor,
        'selected_source': source,
        'search_query': search_query,
        'sort': sort,
        'direction': direction,
        'filters_active': bool(
            account_ids
            or category_id
            or creditor
            or source
            or search_query
            or date_from
            or date_to
        ),
    }


@router.get('/categories/overview/', response=CategoryOverviewOut)
def category_overview(request,
                      from_: str = Query('', alias='from'),
                      to: str = '', account: str = '',
                      owner: str = ''):
    """Per-category spending totals over a selectable time window.

    ``?owner=<username>`` renders another user's overview through a
    CategoryOverviewShare: ``view_user`` is the sharer, and the
    transaction scope is the share's effective account set (their
    whole ``for_user`` set unless the share limits it).
    """
    view_user, accounts = _resolve_overview_user(request, owner)
    transactions = annotate_counted_amount(
        annotate_effective_category(
            Transaction.objects.filter(account__in=accounts)
            .with_occurrence_date(),
            view_user,
        ),
        view_user,
    )

    today = timezone.localdate()
    date_from = _parse_date(from_)
    date_to = _parse_date(to)
    if date_from is None and date_to is None:
        # A bare link defaults to the current month — "all time"
        # is reached through an explicit early bound (the SPA's
        # All time button sends ?from=2000-01-01).
        date_from = today.replace(day=1)
        date_to = today
    if date_from:
        transactions = transactions.filter(
            occurrence_date__gte=date_from
        )
    if date_to:
        transactions = transactions.filter(
            occurrence_date__lte=date_to
        )
    if account:
        transactions = transactions.filter(account_id=account)

    grouped = (
        transactions
        .values('effective_category_id', 'currency')
        .annotate(
            spent=Sum(
                'counted_amount',
                filter=Q(counted_amount__lt=0),
            ),
            received=Sum(
                'counted_amount',
                filter=Q(counted_amount__gt=0),
            ),
            tx_count=Count('pk'),
        )
        # Clear Meta.ordering — otherwise 'booking_date' leaks into
        # GROUP BY (required by SELECT DISTINCT) and splits the
        # per-category aggregates.
        .order_by()
    )
    category_by_id = {
        category.pk: category
        for category in Category.objects.filter(user=view_user)
    }
    rows = []
    totals = {}
    for row in grouped:
        currency = row['currency']
        row['spent'] = -(row['spent'] or 0)
        row['received'] = row['received'] or 0
        row['net'] = row['received'] - row['spent']
        row['category_id'] = row.pop('effective_category_id')
        category = category_by_id.get(row['category_id'])
        row['category_name'] = (
            category.name if category else 'Uncategorized'
        )
        row['category_key'] = (
            None if category else 'uncategorized'
        )
        row['category_color'] = (
            category.color if category and category.color
            else '#6c757d'
        )
        row['is_excluded'] = bool(
            category and category.is_excluded
        )
        rows.append(row)
        # Excluded categories keep their own row (the drill-down
        # still works) but contribute nothing to the totals that
        # feed the StatCards and the share chart.
        if row['is_excluded']:
            continue
        total = totals.setdefault(
            currency, {'spent': 0, 'received': 0}
        )
        total['spent'] += row['spent']
        total['received'] += row['received']
    # Excluded rows sort last regardless of their sums.
    rows.sort(
        key=lambda row: (row['is_excluded'], -row['spent'])
    )
    for row in rows:
        if row['is_excluded']:
            row['share'] = 0
            continue
        total = totals[row['currency']]['spent']
        row['share'] = row['spent'] / total * 100 if total else 0

    # Same window grouped per calendar month — the SPA's
    # whole-month-presets matrix. Spending only: groups with no
    # outgoing money
    # get no row; excluded categories keep a muted row but feed
    # no totals, matching the main table.
    monthly_grouped = (
        transactions
        .annotate(month=TruncMonth('occurrence_date'))
        .values('effective_category_id', 'currency', 'month')
        .annotate(
            spent=Sum(
                'counted_amount',
                filter=Q(counted_amount__lt=0),
            ),
        )
        .order_by()
    )
    monthly_by_key = {}
    data_months = set()
    for mrow in monthly_grouped:
        period = mrow['month']
        if isinstance(period, datetime):
            period = period.date()
        month_key = period.strftime('%Y-%m')
        data_months.add(month_key)
        spent = -(mrow['spent'] or 0)
        if not spent:
            continue
        key = (mrow['effective_category_id'], mrow['currency'])
        entry = monthly_by_key.setdefault(
            key, {'months': {}, 'total': Decimal('0')}
        )
        entry['months'][month_key] = spent
        entry['total'] += spent

    monthly = {'months': [], 'rows': [], 'totals': {}}
    if date_from and date_to:
        # A bounded window lists every covered month, empty ones
        # included, so the matrix always has a full year of
        # columns under the whole-month presets.
        cursor = date_from.replace(day=1)
        end_month = date_to.replace(day=1)
        while cursor <= end_month:
            monthly['months'].append(cursor.strftime('%Y-%m'))
            cursor = (cursor + timedelta(days=32)).replace(day=1)
    else:
        monthly['months'] = sorted(data_months)
    for (category_id, currency), entry in monthly_by_key.items():
        category = category_by_id.get(category_id)
        is_excluded = bool(category and category.is_excluded)
        monthly['rows'].append({
            'category_id': category_id,
            'category_name': (
                category.name if category else 'Uncategorized'
            ),
            'category_key': None if category else 'uncategorized',
            'category_color': (
                category.color if category and category.color
                else '#6c757d'
            ),
            'is_excluded': is_excluded,
            'currency': currency,
            'months': entry['months'],
            'total': entry['total'],
        })
        if is_excluded:
            continue
        total = monthly['totals'].setdefault(
            currency, {'months': {}, 'total': Decimal('0')}
        )
        for month_key, amount in entry['months'].items():
            total['months'][month_key] = (
                total['months'].get(month_key, Decimal('0'))
                + amount
            )
            total['total'] += amount
    monthly['rows'].sort(
        key=lambda row: (row['is_excluded'], -row['total'])
    )

    month_start = today.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    year_start = month_start.replace(year=month_start.year - 1)
    cal_year_start = date(today.year - 1, 1, 1)
    cal_year_end = date(today.year - 1, 12, 31)
    presets = [
        ('This month', 'thisMonth', month_start, today),
        ('Last month', 'lastMonth', prev_month_start, prev_month_end),
        ('Last year', 'lastYear', year_start, prev_month_end),
        # The previous calendar year, January through December —
        # the SPA shows the per-category monthly matrix for it.
        # In January its bounds coincide with 'lastYear' (both
        # then report active) — kept as a separate preset anyway:
        # for the other eleven months it answers a different
        # question than the rolling window.
        (
            'Last calendar year',
            'lastCalendarYear',
            cal_year_start,
            cal_year_end,
        ),
        ('All time', 'allTime', None, None),
    ]
    current = (date_from, date_to)
    periods = [
        {
            'label': label,
            'key': key,
            'date_from': start.isoformat() if start else '',
            'date_to': end.isoformat() if end else '',
            'active': (start, end) == current,
        }
        for label, key, start, end in presets
    ]

    # my_shares only names accounts the sharer hasn't excluded —
    # hidden accounts stay invisible even in their own share
    # config block.
    my_visible_pks = set(
        Account.objects.visible_for(request.user).values_list(
            'pk', flat=True
        )
    )
    return {
        'rows': rows,
        'totals': totals,
        'periods': periods,
        'monthly': monthly,
        'date_from': date_from.isoformat() if date_from else '',
        'date_to': date_to.isoformat() if date_to else '',
        # The share's effective account set — an account-scoped
        # share must not leak the sharer's other accounts into the
        # dropdown.
        'accounts': _account_labels(accounts),
        'selected_account': account,
        'categories': list(category_by_id.values()),
        'view_owner': (
            view_user.username if view_user != request.user else None
        ),
        'shared_with_me': list(
            CategoryOverviewShare.objects.filter(
                shared_with=request.user
            ).order_by('sharer__username').values_list(
                'sharer__username', flat=True
            )
        ),
        'my_shares': [
            {
                'username': share.shared_with.username,
                'accounts': [
                    str(shared)
                    for shared in share.accounts.all()
                    if shared.pk in my_visible_pks
                ],
            }
            for share in CategoryOverviewShare.objects.filter(
                sharer=request.user
            ).select_related('shared_with').prefetch_related(
                'accounts'
            )
        ],
    }


@router.get('/limits/', response=LimitsOut)
def limits(request, month: str = ''):
    user = request.user
    today = timezone.now().date()
    this_month = today.replace(day=1)
    selected_month = None
    if month:
        try:
            year, mon = (int(p) for p in month.split('-'))
            candidate = date(year, mon, 1)
            if candidate < this_month:
                selected_month = candidate
        except (ValueError, TypeError):
            pass

    # A selected month evaluates every window as of its last day.
    as_of = None
    if selected_month:
        as_of = (
            selected_month + timedelta(days=32)
        ).replace(day=1) - timedelta(days=1)

    limits = user.transactionlimit_set.select_related(
        'category'
    ).prefetch_related('accounts')
    for limit in limits:
        limit.window_stats = limit_window_stats(limit, as_of=as_of)

    month_rows = (
        Transaction.objects.visible_for(user)
        .with_occurrence_date()
        .annotate(period=TruncMonth('occurrence_date'))
        .values_list('period', flat=True)
        .distinct()
        .order_by('-period')
    )
    overview_months = [
        {
            'value': '',
            'label': 'This month',
            'active': selected_month is None,
        }
    ]
    for period in month_rows:
        if isinstance(period, datetime):
            period = period.date()
        period = period.replace(day=1)
        if period >= this_month:
            continue
        overview_months.append({
            'value': period.strftime('%Y-%m'),
            'label': period.strftime('%B %Y'),
            'active': period == selected_month,
        })

    return {
        'limits': limits,
        'overview_months': overview_months,
        'selected_month': (
            selected_month.strftime('%Y-%m')
            if selected_month else None
        ),
        'as_of': as_of,
        'accounts': _account_options(user),
        # Excluded categories are filtered out of the limit form's
        # choices (a limit on one would permanently read 0); the
        # TransactionLimitForm queryset enforces the same on save.
        'categories': Category.objects.filter(
            user=user, is_excluded=False
        ),
        'push_config': _push_config(user),
    }


@router.get('/balances/', response=BalancesOut)
def balances(request):
    """Stored balances for accounts the user included."""
    accounts = _balance_check_accounts(request.user)
    prefs = {
        pref.account_id: pref
        for pref in UserAccountPreference.objects.filter(
            user=request.user, account__in=accounts
        )
    }
    alerts = _balance_alert_map(request.user, accounts)
    return {
        'accounts': [
            _account_payload(
                request, account, prefs.get(account.pk),
                alerts.get(account.pk),
            )
            for account in accounts.select_related('owner')
        ]
    }


@router.get('/rules/', response=RulesOut)
def rules(request):
    """Categories, prioritized rules and the choice lists the rule
    form renders as dropdowns."""
    user = request.user
    return {
        'rules': CategoryRule.objects.filter(
            user=user
        ).select_related('category'),
        'categories': Category.objects.filter(user=user),
        'match_types': _choices(CategoryRule.MATCH_TYPES),
        'counterparty_scopes': _choices(
            CategoryRule.COUNTERPARTY_SCOPES
        ),
        'operators': _choices(CategoryRule.OPERATORS),
    }


@router.get('/notifications/', response=NotificationsOut)
def notifications(request):
    """Unread in-app alerts — the SPA drains these into toasts."""
    unread = request.user.finance_notifications.filter(
        read_at__isnull=True
    )[:20]
    return {'notifications': unread}


# --- Mutation endpoints ---

@router.post('/connect/', response=ConnectOut)
def connect(request, payload: ConnectIn):
    """Create a requisition; the SPA navigates to the returned
    GoCardless link itself (fetch must never follow it)."""
    reference = str(uuid.uuid4())
    redirect_url = f'{settings.BASE_URL}/finance/callback/'
    client = GoCardlessClient()
    try:
        data = client.create_requisition(
            institution_id=payload.institution_id,
            redirect_url=redirect_url,
            reference=reference,
        )
    except GoCardlessError as exc:
        capture_provider_exception(exc, tags={'app': 'finance'})
        raise ApiHttpError(
            502,
            f'Could not start bank link: {exc}',
            code='couldNotStartBankLink',
            params={'detail': str(exc)},
        )
    Requisition.objects.create(
        user=request.user,
        requisition_id=data['id'],
        institution_id=payload.institution_id,
        reference=reference,
        status=data.get('status', 'CR'),
    )
    # /finance/callback/ (a Django view forever) reads this back.
    request.session['requisition_id'] = data['id']
    return {'link': data['link'], 'requisition_id': data['id']}


@router.post(
    '/accounts/{account_id}/toggle-balance-check/',
    response=ToggleBalanceCheckOut,
)
def toggle_balance_check(request, account_id: int):
    account = get_object_or_404(
        Account.objects.for_user(request.user), pk=account_id
    )
    pref, _ = UserAccountPreference.objects.get_or_create(
        user=request.user, account=account
    )
    pref.included_in_balance_check = (
        not pref.included_in_balance_check
    )
    pref.save(update_fields=['included_in_balance_check'])
    return {
        'success': True,
        'message': (
            'Account included in the balance check.'
            if pref.included_in_balance_check
            else 'Account excluded from the balance check.'
        ),
        'code': (
            'accountIncluded'
            if pref.included_in_balance_check
            else 'accountExcluded'
        ),
        'included_in_balance_check': pref.included_in_balance_check,
    }


@router.post(
    '/accounts/{account_id}/toggle-excluded/',
    response=ToggleExcludedOut,
)
def toggle_excluded(request, account_id: int):
    """Flip the caller's per-account excluded flag — an excluded
    account and its transactions vanish from every page except
    Accounts until it is included again."""
    account = get_object_or_404(
        Account.objects.for_user(request.user), pk=account_id
    )
    pref, _ = UserAccountPreference.objects.get_or_create(
        user=request.user, account=account
    )
    pref.excluded = not pref.excluded
    pref.save(update_fields=['excluded'])
    return {
        'success': True,
        'message': (
            'Account excluded — it now shows only on the '
            'Accounts page.'
            if pref.excluded
            else 'Account included again — it shows on all pages.'
        ),
        'code': (
            'accountExcludedFromViews'
            if pref.excluded
            else 'accountIncludedInViews'
        ),
        'excluded': pref.excluded,
    }


@router.post('/accounts/{account_id}/share/', response=MessageOut)
def share_account(request, account_id: int, payload: ShareIn):
    """Owner-only: share an owned account with another user."""
    account = get_object_or_404(
        Account, pk=account_id, owner=request.user
    )
    form = ShareAccountForm(payload.model_dump())
    if not form.is_valid():
        raise ApiHttpError(
            400, 'Please provide a username.', code='provideUsername'
        )
    target = get_user_model().objects.filter(
        username=form.cleaned_data['username']
    ).first()
    if target is None or target == request.user:
        raise ApiHttpError(
            400, 'Unknown or invalid username.', code='unknownUsername'
        )
    AccountShare.objects.get_or_create(
        account=account, shared_with=target
    )
    UserAccountPreference.objects.get_or_create(
        user=target, account=account
    )
    return {
        'success': True,
        'message': f'Account shared with {target.username}.',
        'code': 'accountShared',
        'params': {'username': target.username},
    }


@router.post(
    '/categories/overview/share/', response=MessageOut
)
def share_overview(request, payload: ShareOverviewIn):
    """Share (part of) the caller's category overview — an empty
    ``accounts`` list means the whole overview. Re-sharing an
    existing (sharer, viewer) pair replaces the account set."""
    form = ShareAccountForm({'username': payload.username})
    if not form.is_valid():
        raise ApiHttpError(
            400, 'Please provide a username.', code='provideUsername'
        )
    target = get_user_model().objects.filter(
        username=form.cleaned_data['username']
    ).first()
    if target is None or target == request.user:
        raise ApiHttpError(
            400, 'Unknown or invalid username.', code='unknownUsername'
        )
    # A sharer can only share what they can see — including
    # accounts merely shared with them (re-sharing is supported).
    pks = set(payload.accounts)
    accounts = list(
        Account.objects.for_user(request.user).filter(pk__in=pks)
    )
    if len(accounts) != len(pks):
        raise ApiHttpError(
            400,
            'One or more accounts are not available.',
            code='unknownAccounts',
        )
    share, created = CategoryOverviewShare.objects.get_or_create(
        sharer=request.user, shared_with=target
    )
    # The checkbox list only offers visible accounts — keep
    # excluded ones already in the share so re-including restores
    # them for the viewer. An explicit empty set stays "share
    # everything", so nothing is preserved in that case.
    if not created and pks:
        accounts += list(
            share.accounts.filter(
                pk__in=Account.objects.for_user(request.user),
                user_preferences__user=request.user,
                user_preferences__excluded=True,
            )
        )
    share.accounts.set(accounts)
    if created:
        Notification.objects.create(
            user=target,
            title='Category overview shared',
            body=(
                f'{request.user.username} shared their category '
                f'overview with you.'
            ),
            url=(
                f'/finance/categories/'
                f'?owner={request.user.username}'
            ),
        )
    return {
        'success': True,
        'message': (
            f'Category overview shared with {target.username}.'
        ),
        'code': 'overviewShared',
        'params': {'username': target.username},
    }


@router.post(
    '/categories/overview/unshare/', response=MessageOut
)
def unshare_overview(request, payload: ShareIn):
    """Revoke the caller's overview share to a user — idempotent:
    deleting a non-existent share still succeeds."""
    CategoryOverviewShare.objects.filter(
        sharer=request.user,
        shared_with__username=payload.username,
    ).delete()
    return {
        'success': True,
        'message': 'Category overview share removed.',
        'code': 'overviewUnshared',
        'params': {'username': payload.username},
    }


@router.post('/accounts/{account_id}/balance-alert/',
             response=MessageOut)
def save_balance_alert(request, account_id: int,
                       payload: BalanceAlertSaveIn):
    """Create/update the caller's low-balance alert on an account
    (owned or shared — each viewer keeps their own threshold).
    Saving resets the episode flag so the next breach alerts."""
    account = get_object_or_404(
        Account.objects.for_user(request.user), pk=account_id
    )
    BalanceAlert.objects.update_or_create(
        user=request.user,
        account=account,
        defaults={
            'threshold': payload.threshold,
            'is_active': True,
            'alerted_at': None,
        },
    )
    return {
        'success': True,
        'message': 'Balance alert saved.',
        'code': 'balanceAlertSaved',
    }


@router.post('/accounts/{account_id}/balance-alert/delete/',
             response=MessageOut)
def delete_balance_alert(request, account_id: int):
    account = get_object_or_404(
        Account.objects.for_user(request.user), pk=account_id
    )
    BalanceAlert.objects.filter(
        user=request.user, account=account
    ).delete()
    return {
        'success': True,
        'message': 'Balance alert removed.',
        'code': 'balanceAlertRemoved',
    }


@router.post('/notifications/read/', response=SuccessOut)
def mark_notifications_read(request, payload: NotificationsReadIn):
    """Stamp the caller's notifications as read (rows stay — they
    double as the breach audit trail)."""
    request.user.finance_notifications.filter(
        pk__in=payload.ids, read_at__isnull=True
    ).update(read_at=timezone.now())
    return {'success': True}


@router.post('/transactions/sync/', response=SyncOut)
def sync_transactions(request, payload: Optional[SyncIn] = None):
    """Fetch latest transactions for the user's linked accounts."""
    # Excluded accounts are paused: no fetch and no report entries
    # (their names would leak into the toast). Re-including picks
    # the sync cursor back up — the scheduled job covers them too.
    visible = list(
        Account.objects.visible_for(request.user)
        .select_related('requisition')
    )
    accounts = [
        a for a in visible if a.requisition.status == 'LN'
    ]
    skipped = [
        _not_linked_entry(a, a.requisition.status)
        for a in visible
        if a.requisition.status != 'LN'
    ]
    if not accounts:
        return {
            'success': False,
            'message': 'No linked bank accounts to sync.',
            'code': 'noLinkedAccounts',
            'created': 0,
            'updated': 0,
            'failed': 0,
            'accounts': skipped,
        }

    client = GoCardlessClient()
    created = updated = failed = 0
    results = []
    # Requisition pks whose consent died mid-run — remaining
    # same-requisition accounts report relink-needed without
    # another GoCardless call.
    dead = {}
    for account in accounts:
        dead_status = dead.get(account.requisition_id)
        if dead_status:
            skipped.append(_not_linked_entry(account, dead_status))
            continue
        try:
            c, u = sync_account_transactions(client, account)
            created += c
            updated += u
            results.append({
                'account': str(account),
                'status': 'synced',
                'created': c,
                'updated': u,
                'detail': '',
            })
        except GoCardlessError as exc:
            dead_status = exc.dead_requisition_status
            if dead_status:
                mark_requisition_dead(account, dead_status)
                dead[account.requisition_id] = dead_status
                skipped.append(
                    _not_linked_entry(account, dead_status)
                )
                continue
            failed += 1
            capture_provider_exception(exc, tags={'app': 'finance'})
            results.append(_sync_failed_entry(account, exc))
        except Exception as exc:
            failed += 1
            # Transport failures (connection errors, timeouts) are
            # upstream outages — same routing as push.py's split.
            if isinstance(exc, requests.RequestException):
                capture_provider_exception(exc, tags={'app': 'finance'})
            else:
                capture_internal_exception(exc, tags={'app': 'finance'})
            results.append(_sync_failed_entry(account, exc))

    if failed:
        message = (
            f'Synced {created} new transactions, but '
            f'{failed} account(s) failed.'
        )
    else:
        message = (
            f'Synced {created} new transactions '
            f'({updated} updated).'
        )
    return {
        'success': not failed,
        'message': message,
        # The SPA composes the localized sentence from plural-aware
        # fragments keyed off these counts (see mutations.ts).
        'code': 'synced',
        'params': {
            'created': created,
            'updated': updated,
            'failed': failed,
        },
        'created': created,
        'updated': updated,
        'failed': failed,
        'accounts': results + skipped,
    }


@router.post(
    '/transactions/{tx_id}/category/', response=MessageOut
)
def assign_category(request, tx_id: int, payload: AssignCategoryIn):
    """Manually assign (or lock off) the caller's category for one
    transaction — writes an ``is_manual`` row rules never touch."""
    tx = get_object_or_404(
        Transaction.objects.visible_for(request.user), pk=tx_id
    )
    category = None
    if payload.category is not None:
        category = get_object_or_404(
            Category, pk=payload.category, user=request.user
        )
    UserTransactionCategory.objects.update_or_create(
        user=request.user,
        transaction=tx,
        defaults={'category': category, 'is_manual': True},
    )
    if category is None:
        return {
            'success': True,
            'message': 'Marked as uncategorized.',
            'code': 'markedUncategorized',
        }
    return {
        'success': True,
        'message': f'Category "{category.name}" assigned.',
        'code': 'categoryAssigned',
        'params': {'name': category.name},
    }


@router.post(
    '/transactions/{tx_id}/category/clear/', response=MessageOut
)
def clear_category(request, tx_id: int):
    """Drop the manual flag and re-run the caller's rules on this
    one transaction, so the badge immediately shows what rules
    produce (``categorize_transaction`` keeps the row when a rule
    still matches, deletes it when none does)."""
    tx = get_object_or_404(
        Transaction.objects.visible_for(request.user), pk=tx_id
    )
    assignment = UserTransactionCategory.objects.filter(
        user=request.user, transaction=tx
    ).first()
    if assignment is not None:
        assignment.is_manual = False
        assignment.save(update_fields=['is_manual', 'updated_at'])
    categorize_transaction(
        tx, active_rules_for(request.user), request.user, assignment
    )
    return {
        'success': True,
        'message': 'Reverted to automatic categorization.',
        'code': 'categoryReverted',
    }


@router.post(
    '/transactions/{tx_id}/exclusion/', response=MessageOut
)
def set_exclusion(request, tx_id: int, payload: ExclusionIn):
    """Set the caller's per-transaction excluded amount — the part
    of ``amount`` that doesn't count in statistics. Writing it
    flags the assignment row ``is_manual`` (rules never touch it);
    the current category is preserved. ``0`` clears the exclusion.
    """
    tx = get_object_or_404(
        Transaction.objects.visible_for(request.user), pk=tx_id
    )
    excluded = payload.excluded_amount
    if excluded < 0 or excluded > abs(tx.amount):
        raise ApiHttpError(
            400,
            'Excluded amount must be between 0 and the '
            'transaction amount.',
            code='invalidExcludedAmount',
        )
    UserTransactionCategory.objects.update_or_create(
        user=request.user,
        transaction=tx,
        defaults={
            'is_manual': True,
            'excluded_amount': excluded,
        },
    )
    if excluded == 0:
        return {
            'success': True,
            'message': 'Exclusion removed.',
            'code': 'exclusionCleared',
        }
    return {
        'success': True,
        'message': f'Excluding {excluded} {tx.currency}.',
        'code': 'exclusionSaved',
        'params': {
            'amount': str(excluded),
            'currency': tx.currency,
        },
    }


@router.post('/balances/refresh/', response=RefreshOut)
def refresh_balances(request):
    """Fetch the latest balances from GoCardless on demand."""
    # The fetch set is LN-filtered here — ``_balance_check_accounts``
    # stays unfiltered so GET /balances/ keeps listing dead
    # accounts' stored balances.
    accounts = _balance_check_accounts(request.user)
    if not accounts.exists():
        return {
            'success': False,
            'message': (
                'No accounts are included in the balance check.'
            ),
            'code': 'noBalanceAccounts',
            'updated': 0,
            'rate_limited': 0,
            'failed': 0,
        }

    live_accounts = list(
        accounts.filter(requisition__status='LN')
        .select_related('requisition')
    )
    if not live_accounts:
        dead_status = (
            accounts.exclude(requisition__status='LN')
            .values_list('requisition__status', flat=True)
            .first()
        )
        return {
            'success': False,
            'message': (
                'Bank must be relinked — showing last stored '
                'balance until then.'
            ),
            'code': 'requisitionNotLinked',
            'params': {'status': dead_status},
            'updated': 0,
            'rate_limited': 0,
            'failed': 0,
        }

    client = GoCardlessClient()
    results = client.fetch_balances_parallel(
        [a.account_id for a in live_accounts]
    )
    updated = rate_limited = failed = 0
    for account in live_accounts:
        result = results.get(account.account_id, {})
        if result.get('ok') and result.get('balance'):
            account.last_balance = result['balance']
            account.balance_updated_at = timezone.now()
            account.save(
                update_fields=['last_balance', 'balance_updated_at']
            )
            updated += 1
        elif result.get('rate_limited'):
            rate_limited += 1
        else:
            failed += 1
            # A terminal consent error retires the requisition so
            # future runs skip it — counted failed this run too.
            dead_status = result.get('dead_status')
            if dead_status:
                mark_requisition_dead(account, dead_status)
            elif result.get('exc') is not None:
                capture_provider_exception(
                    result['exc'], tags={'app': 'finance'}
                )
            logger.warning(
                'Balance fetch failed for account %s: %s',
                account.account_id, result.get('error'),
            )

    parts = []
    if updated:
        parts.append(f'Updated {updated} balance(s)')
    if rate_limited:
        parts.append(
            f'{rate_limited} hit the daily API limit — '
            'showing last stored balance'
        )
    if failed:
        parts.append(f'{failed} failed to fetch')
    return {
        'success': not failed,
        'message': '; '.join(parts) + '.',
        # The SPA joins per-outcome plural-aware clauses client-side.
        'code': 'balancesRefreshed',
        'params': {
            'updated': updated,
            'rate_limited': rate_limited,
            'failed': failed,
        },
        'updated': updated,
        'rate_limited': rate_limited,
        'failed': failed,
    }


@router.post('/limits/save/', response=MessageOut)
def save_limit(request, payload: LimitSaveIn):
    """Create (update_or_create) or edit a TransactionLimit — same
    form + messages as the template view's POST branch."""
    editing = None
    if payload.limit_id:
        editing = get_object_or_404(
            TransactionLimit,
            pk=payload.limit_id,
            user=request.user,
        )
    form = TransactionLimitForm(
        payload.model_dump(), instance=editing, user=request.user
    )
    if not form.is_valid():
        raise ApiHttpError(
            400,
            f'Could not save limit: {_flatten_errors(form)}',
            code='couldNotSaveLimit',
            params={'errors': _flatten_errors(form)},
        )
    # The form only offers accounts visible to this user, so
    # save_m2m() would silently strip excluded ones — they are
    # re-attached below to keep the limit's configured account
    # set intact (only accounts still in for_user; an unshared
    # account's stale pref must not resurrect it).
    hidden_pks = []
    if editing is not None:
        hidden_pks = list(
            editing.accounts.filter(
                pk__in=Account.objects.for_user(request.user),
                user_preferences__user=request.user,
                user_preferences__excluded=True,
            ).values_list('pk', flat=True)
        )
    # Limits of the same user+category must cover disjoint account
    # sets — the M2M replacement for the old (account, user,
    # category) unique constraint, which can't span a M2M field.
    # Preserved excluded accounts count toward the overlap too.
    overlap = (
        TransactionLimit.objects
        .filter(
            user=request.user,
            category=form.cleaned_data['category'],
            accounts__in=(
                list(
                    form.cleaned_data['accounts'].values_list(
                        'pk', flat=True
                    )
                ) + hidden_pks
            ),
        )
        .exclude(pk=editing.pk if editing else None)
    )
    if overlap.exists():
        raise ApiHttpError(
            409,
            'A limit already exists for one of these accounts '
            'and this category.',
            code='limitConflict',
        )
    limit = form.save(commit=False)
    limit.user = request.user
    limit.save()
    form.save_m2m()
    if hidden_pks:
        limit.accounts.add(*hidden_pks)
    if editing is not None:
        return {
            'success': True,
            'message': 'Spending limit updated.',
            'code': 'limitUpdated',
        }
    return {
        'success': True,
        'message': 'Spending limit saved.',
        'code': 'limitSaved',
    }


@router.post('/limits/{limit_id}/delete/', response=MessageOut)
def delete_limit(request, limit_id: int):
    limit = get_object_or_404(
        TransactionLimit, pk=limit_id, user=request.user
    )
    limit.delete()
    return {
        'success': True,
        'message': 'Spending limit deleted.',
        'code': 'limitDeleted',
    }


@router.post('/rules/save/', response=RulesChangedOut)
def save_rule(request, payload: RuleSaveIn):
    """Create or update a rule, then re-apply rules over history."""
    rule = None
    if payload.rule_id:
        rule = get_object_or_404(
            CategoryRule, pk=payload.rule_id, user=request.user
        )
    form = CategoryRuleForm(
        payload.model_dump(), instance=rule, user=request.user
    )
    if not form.is_valid():
        raise ApiHttpError(
            400,
            f'Could not save rule: {_flatten_errors(form)}',
            code='couldNotSaveRule',
            params={'errors': _flatten_errors(form)},
        )
    rule = form.save(commit=False)
    rule.user = request.user
    rule.save()
    changed = apply_rules(request.user)
    return {
        'success': True,
        'message': (
            f'Rule saved; {changed} transaction(s) recategorized.'
        ),
        'code': 'ruleSaved',
        'params': {'count': changed},
        'changed': changed,
    }


@router.post('/rules/{rule_id}/delete/', response=RulesChangedOut)
def delete_rule(request, rule_id: int):
    rule = get_object_or_404(
        CategoryRule, pk=rule_id, user=request.user
    )
    rule.delete()
    changed = apply_rules(request.user)
    return {
        'success': True,
        'message': (
            f'Rule deleted; {changed} transaction(s) recategorized.'
        ),
        'code': 'ruleDeleted',
        'params': {'count': changed},
        'changed': changed,
    }


@router.post('/rules/{rule_id}/move/', response=RulesChangedOut)
def move_rule(request, rule_id: int, payload: MoveRuleIn):
    """Move a rule up/down; renumbers all priorities to 1..n."""
    # 404 rather than the view's silent redirect for a foreign or
    # missing rule id.
    get_object_or_404(
        CategoryRule, pk=rule_id, user=request.user
    )
    rules = list(
        CategoryRule.objects.filter(user=request.user)
        .order_by('priority', 'pk')
    )
    index = next(
        i for i, r in enumerate(rules) if r.pk == rule_id
    )
    swap = index - 1 if payload.direction == 'up' else index + 1
    if not 0 <= swap < len(rules):
        return {'success': True, 'message': '', 'changed': 0}
    rules[index], rules[swap] = rules[swap], rules[index]
    for position, rule in enumerate(rules, start=1):
        if rule.priority != position:
            rule.priority = position
            rule.save(update_fields=['priority'])
    changed = apply_rules(request.user)
    return {
        'success': True,
        'message': (
            f'Rule moved; {changed} transaction(s) recategorized.'
        ),
        'code': 'ruleMoved',
        'params': {'count': changed},
        'changed': changed,
    }


@router.post('/rules/apply/', response=RulesChangedOut)
def apply_rules_endpoint(request):
    """Re-run all rules over the user's transaction history."""
    changed = apply_rules(request.user)
    return {
        'success': True,
        'message': f'{changed} transaction(s) recategorized.',
        'code': 'recategorized',
        'params': {'count': changed},
        'changed': changed,
    }


@router.post('/rules/preview/', response=RulePreviewOut)
def preview_rule_endpoint(request, payload: RulePreviewIn):
    """Dry-run a candidate rule against transaction history."""
    result = preview_rule(request.user, payload.model_dump())
    if 'error' in result:
        raise ApiHttpError(
            400, result['error'], code=result.get('code')
        )
    return result


@router.post('/categories/save/', response=MessageOut)
def save_category(request, payload: CategorySaveIn):
    """Create a category, or update it in place when category_id is
    given (rename keeps assignments/rules pointing at the row)."""
    name = payload.name.strip()
    if not name:
        raise ApiHttpError(
            400,
            'Category name is required.',
            code='categoryNameRequired',
        )
    if payload.category_id is not None:
        category = get_object_or_404(
            Category, pk=payload.category_id, user=request.user
        )
        taken = (
            Category.objects
            .filter(user=request.user, name=name)
            .exclude(pk=category.pk)
        )
        if taken.exists():
            raise ApiHttpError(
                409,
                f'A category named "{name}" already exists.',
                code='categoryNameTaken',
                params={'name': name},
            )
        category.name = name
        category.color = payload.color.strip()
        category.is_excluded = payload.is_excluded
        category.save()
    else:
        Category.objects.update_or_create(
            user=request.user,
            name=name,
            defaults={
                'color': payload.color.strip(),
                'is_excluded': payload.is_excluded,
            },
        )
    return {
        'success': True,
        'message': f'Category "{name}" saved.',
        'code': 'categorySaved',
        'params': {'name': name},
    }


@router.post(
    '/categories/{category_id}/delete/', response=RulesChangedOut
)
def delete_category(request, category_id: int):
    category = get_object_or_404(
        Category, pk=category_id, user=request.user
    )
    category.delete()
    changed = apply_rules(request.user)
    return {
        'success': True,
        'message': (
            f'Category deleted; {changed} transaction(s) '
            'recategorized.'
        ),
        'code': 'categoryDeleted',
        'params': {'count': changed},
        'changed': changed,
    }


@router.post('/push/subscribe/', response=SuccessOut)
def push_subscribe(request, payload: PushSubscribeIn):
    """Register this browser's Web Push subscription."""
    if not getattr(settings, 'VAPID_PUBLIC_KEY', ''):
        raise ApiHttpError(
            400,
            'Push notifications are not configured.',
            code='pushNotConfigured',
        )
    endpoint = payload.endpoint
    keys = payload.keys
    if (
        not endpoint.startswith('https://')
        or len(endpoint) > 500
        or keys is None
        or not keys.p256dh
        or not keys.auth
    ):
        raise ApiHttpError(
            400,
            'Missing or invalid subscription fields.',
            code='invalidSubscription',
        )
    # Endpoint is one browser subscription; if it was registered by a
    # different user (shared browser, changed login), reassign it to
    # the current user rather than hitting the unique constraint.
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            'user': request.user,
            'p256dh': keys.p256dh,
            'auth': keys.auth,
        },
    )
    return {'success': True}


@router.post('/push/unsubscribe/', response=SuccessOut)
def push_unsubscribe(request, payload: PushUnsubscribeIn):
    """Drop this browser's Web Push subscription."""
    deleted, _ = PushSubscription.objects.filter(
        user=request.user, endpoint=payload.endpoint
    ).delete()
    if not deleted:
        raise ApiHttpError(
            404, 'Subscription not found.', code='subscriptionNotFound'
        )
    return {'success': True}
