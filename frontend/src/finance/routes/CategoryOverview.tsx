import { Fragment, Suspense, lazy, useState, type FormEvent } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import FinanceNavBar from '../components/FinanceNavBar';
import PageShell from '../components/PageShell';
import StatCard from '../components/StatCard';
import EmptyState from '../components/EmptyState';
import LoadingSkeleton from '../components/LoadingSkeleton';
import ErrorState from '../components/ErrorState';
import CategoryBadge from '../components/CategoryBadge';
import CategoriesCard from '../components/CategoriesCard';
// Lazy-loaded so recharts stays out of the main finance chunk.
const CategoryChart = lazy(() => import('../components/CategoryChart'));
import MoneyText from '../components/MoneyText';
import Toasts from '../../shared/components/Toasts';
import TransactionDrilldown from '../components/TransactionDrilldown';
import type { ParamUpdates } from '../components/TransactionTable';
import { useShareOverview, useUnshareOverview } from '../mutations';
import { fmtMonth } from '../../shared/format';
import {
  fetchCategoryOverview,
  type AccountOptionOut,
  type CategoryRowOut,
  type MonthlyBreakdownOut,
  type MonthlyRowOut,
  type ShareTargetOut,
} from '../api';
import './categories.css';
// .acct-shared-badge/.acct-icon-btn/.acct-share-form — the share
// chip and inline form reuse the accounts page's chrome.
import './accounts.css';
// .tx-panel/.tx-table styles — the drill-down reuses the
// transactions page's table chrome.
import './transactions.css';

/** The wide presets that only appear inside the filter form —
    the chip row keeps just the month shortcuts. */
const FORM_ONLY_PERIODS = new Set(['lastYear', 'lastCalendarYear', 'allTime']);

/** Presets whose window maps onto whole months — the per-month
    matrix only shows under one of these. */
const MONTHLY_PERIODS = new Set(['lastYear', 'lastCalendarYear']);

/** Local-time `YYYY-MM-DD` — `toISOString()` would shift a day
    in positive UTC offsets. */
const localIso = (date: Date) =>
  `${date.getFullYear()}-` +
  `${String(date.getMonth() + 1).padStart(2, '0')}-` +
  `${String(date.getDate()).padStart(2, '0')}`;

/**
 * React port of category_overview.html — per-category spending
 * totals over a selectable time window, plus the collapsible
 * categories management card (create/edit/delete, moved here from
 * the rules page). `from`/`to`/`account` live
 * in the URL (the template's GET form + preset hrefs become
 * `useSearchParams` writes); a bare URL defaults to the current
 * month server-side, the month presets render as chips and the
 * wider Last year/Last calendar year/All time ranges live inside
 * the filter form —
 * "All time" sends an explicit 2000-01-01 start since empty
 * dates now mean "this month". The table groups rows + totals by
 * currency exactly like the template's `totals` dict.
 *
 * Money arrives as Decimal-serialized strings and renders as-is;
 * each row shows a single spent column — income surfaces once in
 * the per-currency Spent/Received StatCards at the bottom of the
 * page, after the table and monthly matrix. A recharts donut
 * (CategoryChart) shows the spending share, and the breakdown
 * table stays three slim columns so it fits narrow screens — the
 * tx count is secondary text under the badge.
 */
export default function CategoryOverview() {
  const { t } = useTranslation('finance');
  const [searchParams, setSearchParams] = useSearchParams();
  const params = {
    from: searchParams.get('from') ?? '',
    to: searchParams.get('to') ?? '',
    account: searchParams.get('account') ?? '',
    // The category drill-down and everything the embedded
    // transaction table can write (sort/filter/page) share the
    // same URL so drilled-down views stay deep-linkable.
    category: searchParams.get('category') ?? '',
    creditor: searchParams.get('creditor'),
    q: searchParams.get('q'),
    source: searchParams.get('source'),
    sort: searchParams.get('sort'),
    direction: searchParams.get('direction'),
    page: searchParams.get('page'),
    // Whose overview is shown — null = the caller's own; a
    // username selects a CategoryOverviewShare'd view.
    owner: searchParams.get('owner'),
  };
  // The account filter is a PK — ignore non-numeric garbage the
  // same way the ORM-side int lookup would.
  const accountId = /^\d+$/.test(params.account)
    ? Number(params.account)
    : null;
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);

  // The overview query keys on its own window params only — the
  // drill-down params (category/sort/page/…) must not refetch it.
  const overviewParams = {
    from: params.from,
    to: params.to,
    account: params.account,
    owner: params.owner,
  };

  /** Merge updates into the URL; `null`/'' removes the key. Any
      change other than explicit pagination lands back on page 1. */
  const updateParams = (updates: ParamUpdates) => {
    const next = new URLSearchParams(searchParams);
    for (const [key, value] of Object.entries(updates)) {
      if (value === null || value === '') next.delete(key);
      else next.set(key, value);
    }
    if (!('page' in updates)) next.delete('page');
    setSearchParams(next);
  };

  /** Row click — the drill-down's `?category=` value ('none' for
      the uncategorized bucket, like the transactions filter). */
  const selectCategory = (row: CategoryRowOut) => {
    const value = row.category_id != null ? String(row.category_id) : 'none';
    updateParams({
      category: value === params.category ? null : value,
    });
  };

  const { data, isPending, isError, error, refetch } = useQuery({
    queryKey: ['finance', 'category-overview', overviewParams],
    queryFn: () =>
      fetchCategoryOverview({
        from: params.from,
        to: params.to,
        account: accountId,
        owner: params.owner,
      }),
  });
  const isSharedView = data?.view_owner != null;

  /** Subsection nav — pick another user's shared overview (or the
      caller's own). The open drill-down and page reset: a category
      id only makes sense within its owner's taxonomy. */
  const selectOwner = (name: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (name) next.set('owner', name);
    else next.delete('owner');
    next.delete('category');
    next.delete('page');
    setSearchParams(next);
  };

  const applyFilters = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const next = new URLSearchParams(searchParams);
    for (const key of ['from', 'to', 'account'] as const) {
      const value = String(form.get(key) ?? '').trim();
      if (value) next.set(key, value);
      else next.delete(key);
    }
    next.delete('page');
    setSearchParams(next);
    setFiltersOpen(false);
  };

  /** Preset period click — the template's `?from=&to=` hrefs. */
  const selectPeriod = (dateFrom: string, dateTo: string) => {
    const next = new URLSearchParams(searchParams);
    if (dateFrom) next.set('from', dateFrom);
    else next.delete('from');
    if (dateTo) next.set('to', dateTo);
    else next.delete('to');
    next.delete('page');
    setSearchParams(next);
  };

  /** Wide quick ranges inside the filter form — the presets that
      don't earn a chip. "All time" sends an explicit 2000 start:
      empty dates would hit the current-month default. */
  const selectQuickRange = (
    key: 'lastYear' | 'lastCalendarYear' | 'allTime',
  ) => {
    const preset = data?.periods.find((p) => p.key === key);
    let dateFrom = preset?.date_from ?? '';
    let dateTo = preset?.date_to ?? '';
    if (!dateFrom || !dateTo) {
      // Fallback while the overview is still loading — the same
      // bounds the server computes for these presets.
      const now = new Date();
      if (key === 'allTime') {
        dateFrom = '2000-01-01';
        dateTo = localIso(now);
      } else if (key === 'lastCalendarYear') {
        dateFrom = `${now.getFullYear() - 1}-01-01`;
        dateTo = `${now.getFullYear() - 1}-12-31`;
      } else {
        dateFrom = localIso(
          new Date(now.getFullYear(), now.getMonth() - 12, 1),
        );
        dateTo = localIso(new Date(now.getFullYear(), now.getMonth(), 0));
      }
    }
    selectPeriod(dateFrom, dateTo);
    setFiltersOpen(false);
  };

  // Remount key for the account select — flips when the account
  // list first arrives so defaultValue picks up a deep-linked
  // account even when the form was opened mid-load.
  const accountSelectKey =
    `account-${params.account}-` + (data ? 'ready' : 'loading');

  // The per-month matrix only makes sense under the whole-month
  // presets — bounded windows with full month columns. In January
  // 'lastYear' and 'lastCalendarYear' coincide and both report
  // active; the matrix renders under either. Server-computed
  // `active` also fires for a manually entered equivalent range.
  const showMonthly =
    data?.periods.some(
      (period) => MONTHLY_PERIODS.has(period.key ?? '') && period.active,
    ) ?? false;

  // Display name for the drill-down heading — resolved from the
  // breakdown rows (covers the translated 'uncategorized' bucket);
  // a deep-linked category with no rows in this window falls back
  // to the categories list.
  const selectedLabel =
    params.category === 'none'
      ? t('transactions.uncategorized')
      : (data?.rows.find((row) => String(row.category_id) === params.category)
          ?.category_name ??
        data?.categories.find(
          (category) => String(category.id) === params.category,
        )?.name ??
        '');

  return (
    <>
      <FinanceNavBar />
      <PageShell
        title={t('categories.title')}
        subtitle={t('categories.subtitle')}
        actions={
          data &&
          !isSharedView && (
            <button
              type="button"
              className="btn btn-sm acct-icon-btn"
              title={t('categories.shareOverview')}
              aria-label={t('categories.shareOverview')}
              aria-expanded={shareOpen}
              onClick={() => setShareOpen((open) => !open)}
            >
              <i className="bi bi-share" />
            </button>
          )
        }
      >
        {data && (data.shared_with_me.length > 0 || isSharedView) && (
          <div className="d-flex flex-wrap align-items-center gap-2 mb-3">
            <button
              type="button"
              className={`fin-chip${params.owner ? '' : ' active'}`}
              aria-pressed={!params.owner}
              onClick={() => selectOwner(null)}
            >
              {t('categories.myOverview')}
            </button>
            {data.shared_with_me.map((name) => (
              <button
                key={name}
                type="button"
                className={`fin-chip${params.owner === name ? ' active' : ''}`}
                aria-pressed={params.owner === name}
                onClick={() => selectOwner(name)}
              >
                {name}
              </button>
            ))}
            {isSharedView && (
              <span className="badge acct-shared-badge">
                {t('categories.sharedBy', { username: data.view_owner })}
              </span>
            )}
          </div>
        )}
        {data && !isSharedView && shareOpen && (
          <ShareOverviewCard accounts={data.accounts} shares={data.my_shares} />
        )}

        {/* The period chips and the collapsed from/to/account
            form render unconditionally — gating them on `data`
            left no way to change the window while the query was
            loading or had failed. Only the month presets earn a
            chip — the wider ranges sit inside the form. */}
        <div className="mb-4">
          <div className="d-flex flex-wrap align-items-center gap-2">
            {(data?.periods ?? [])
              .filter((period) => !FORM_ONLY_PERIODS.has(period.key ?? ''))
              .map((period) => (
                <button
                  key={period.key ?? period.label}
                  type="button"
                  className={`fin-chip${period.active ? ' active' : ''}`}
                  aria-pressed={period.active}
                  onClick={() => selectPeriod(period.date_from, period.date_to)}
                >
                  {period.key
                    ? t(`server:periods.${period.key}`, {
                        defaultValue: period.label,
                      })
                    : period.label}
                </button>
              ))}
            <button
              type="button"
              className="btn btn-sm acct-icon-btn"
              title={t('categories.filtersToggle')}
              aria-label={t('categories.filtersToggle')}
              aria-expanded={filtersOpen}
              onClick={() => setFiltersOpen((open) => !open)}
            >
              <i className="bi bi-calendar3" aria-hidden="true" />
            </button>
          </div>
          {filtersOpen && (
            <form className="mt-3" onSubmit={applyFilters}>
              {/* The wide presets removed from the chip row —
                  clicking one applies its range immediately. */}
              <div className="d-flex flex-wrap gap-2 mb-3">
                {(['lastYear', 'lastCalendarYear', 'allTime'] as const).map(
                  (key) => (
                    <button
                      key={key}
                      type="button"
                      className="fin-chip"
                      onClick={() => selectQuickRange(key)}
                    >
                      {t(`server:periods.${key}`, {
                        defaultValue: key,
                      })}
                    </button>
                  ),
                )}
              </div>
              <div className="row g-2 align-items-end mb-0">
                <div className="col-6 col-sm-auto">
                  <label htmlFor="date-from" className="form-label">
                    {t('categories.dateFrom')}
                  </label>
                  <input
                    type="date"
                    name="from"
                    id="date-from"
                    className="form-control"
                    // The server echoes the effective window, so a
                    // bare-URL load (the current-month default)
                    // still fills the field.
                    key={`from-${params.from || data?.date_from || ''}`}
                    defaultValue={params.from || data?.date_from || ''}
                  />
                </div>
                <div className="col-6 col-sm-auto">
                  <label htmlFor="date-to" className="form-label">
                    {t('categories.dateTo')}
                  </label>
                  <input
                    type="date"
                    name="to"
                    id="date-to"
                    className="form-control"
                    key={`to-${params.to || data?.date_to || ''}`}
                    defaultValue={params.to || data?.date_to || ''}
                  />
                </div>
                <div className="col-12 col-sm-auto">
                  <label htmlFor="account-filter" className="form-label">
                    {t('categories.account')}
                  </label>
                  <select
                    name="account"
                    id="account-filter"
                    className="form-select"
                    // Remount on param change or first data
                    // arrival so defaultValue picks up a
                    // deep-linked account.
                    key={accountSelectKey}
                    defaultValue={params.account}
                  >
                    <option value="">{t('categories.allAccounts')}</option>
                    {(data?.accounts ?? []).map((account) => (
                      <option key={account.id} value={account.id}>
                        {account.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="col-12 col-sm-auto">
                  <button type="submit" className="btn btn-primary w-100">
                    {t('common:common.apply')}
                  </button>
                </div>
              </div>
            </form>
          )}
        </div>

        {isPending && (
          <LoadingSkeleton label={t('categories.loading')} rows={5} />
        )}
        {isError && (
          <ErrorState
            error={error}
            onRetry={() => refetch()}
            label={t('categories.loadLabel')}
          />
        )}
        {data && (
          <>
            {data.rows.length > 0 ? (
              <div className="row g-3">
                <div className="col-12">
                  <div className="fin-card p-3 h-100">
                    <table className="table table-hover cat-table mb-0">
                      <thead>
                        <tr>
                          <th>{t('transactions.columns.category')}</th>
                          <th style={{ width: '3rem' }}>
                            {t('categories.share')}
                          </th>
                          <th className="text-end" style={{ width: '6rem' }}>
                            {t('categories.spentCol')}
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {(() => {
                          // Excluded rows sort last server-side; a
                          // muted section header splits them off.
                          const firstExcluded = data.rows.findIndex(
                            (row) => row.is_excluded,
                          );
                          return data.rows.map((row, index) => (
                            <Fragment key={`${row.category_name}-${index}`}>
                              {index === firstExcluded && (
                                <tr>
                                  <td
                                    colSpan={3}
                                    className="text-muted small border-0 pt-3"
                                  >
                                    {t('categories.excludedSection')}
                                  </td>
                                </tr>
                              )}
                              <OverviewRow
                                row={row}
                                index={index}
                                selected={
                                  (row.category_id != null
                                    ? String(row.category_id)
                                    : 'none') === params.category
                                }
                                onSelect={() => selectCategory(row)}
                              />
                            </Fragment>
                          ));
                        })()}
                      </tbody>
                    </table>
                  </div>
                </div>
                {/* Clicked-category transactions open right beneath
                    the table — the panel scrolls itself into view
                    and its close button clears ?category=. */}
                {params.category && (
                  <div className="col-12">
                    <TransactionDrilldown
                      // Remount per category so the panel scrolls
                      // into view on every selection change.
                      key={params.category}
                      label={selectedLabel}
                      params={{
                        ...params,
                        // A bare URL leaves from/to empty even
                        // though the overview defaulted to the
                        // current month server-side — forward the
                        // echoed effective window so the
                        // drill-down lists the same period's rows.
                        from: data.date_from,
                        to: data.date_to,
                      }}
                      owner={params.owner}
                      readOnly={isSharedView}
                      onUpdate={updateParams}
                      onClose={() => updateParams({ category: null })}
                    />
                  </div>
                )}
                {/* The donut sits under the breakdown — it reads
                    as a summary of the table, not its peer. */}
                <div className="col-12 col-lg-6">
                  <div className="fin-card p-3 h-100">
                    <h2 className="h6 text-muted">
                      {t('categories.chartTitle')}
                    </h2>
                    <Suspense
                      fallback={
                        <div
                          className="fin-skeleton"
                          style={{ height: '17.5rem' }}
                        />
                      }
                    >
                      <CategoryChart rows={data.rows} />
                    </Suspense>
                  </div>
                </div>
              </div>
            ) : (
              <EmptyState icon="pie-chart" title={t('categories.emptyTitle')} />
            )}
            {showMonthly && data.monthly.rows.length > 0 && (
              <MonthlyCard monthly={data.monthly} />
            )}
            {Object.keys(data.totals).length > 0 && (
              <div className="row g-3 mt-1 mb-4">
                {Object.entries(data.totals).flatMap(([currency, total]) => [
                  <div
                    className="col-12 col-sm-6 col-lg-3"
                    key={`${currency}-spent`}
                  >
                    <StatCard
                      label={t('categories.spent', { currency })}
                      icon="arrow-up-circle"
                      value={
                        <MoneyText
                          amount={`-${total.spent}`}
                          currency={currency}
                        />
                      }
                    />
                  </div>,
                  <div
                    className="col-12 col-sm-6 col-lg-3"
                    key={`${currency}-received`}
                  >
                    <StatCard
                      label={t('categories.received', { currency })}
                      icon="arrow-down-circle"
                      value={
                        <MoneyText
                          amount={`+${total.received}`}
                          currency={currency}
                        />
                      }
                    />
                  </div>,
                ])}
              </div>
            )}
            {/* Category management sits at the bottom, right
                beneath the spent/received totals. */}
            {!isSharedView && (
              <div className="mb-3">
                <CategoriesCard categories={data.categories} />
              </div>
            )}
          </>
        )}
      </PageShell>
      <Toasts />
    </>
  );
}

/**
 * The overview-share card — the accounts page's inline share form
 * extended with an account checklist (empty selection = the whole
 * overview) and the caller's outgoing shares as removable chips.
 * Only rendered in the caller's own view.
 */
function ShareOverviewCard({
  accounts,
  shares,
}: {
  /** The caller's visible accounts — any of them may be shared,
      including ones only shared with the caller. */
  accounts: AccountOptionOut[];
  shares: ShareTargetOut[];
}) {
  const { t } = useTranslation('finance');
  const share = useShareOverview();
  const unshare = useUnshareOverview();
  const [username, setUsername] = useState('');
  const [selected, setSelected] = useState<Set<number>>(new Set());

  const toggleAccount = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = username.trim();
    if (!trimmed) return;
    share.mutate(
      { username: trimmed, accounts: [...selected] },
      {
        onSuccess: (result) => {
          if (!result?.success) return;
          setUsername('');
          setSelected(new Set());
        },
      },
    );
  };

  return (
    <div className="fin-card p-3 mb-3">
      <form className="d-flex gap-2 flex-wrap" onSubmit={submit}>
        <input
          type="text"
          className="form-control form-control-sm w-auto"
          placeholder={t('categories.username')}
          aria-label={t('categories.username')}
          required
          autoFocus
          value={username}
          onChange={(event) => setUsername(event.target.value)}
        />
        <button
          type="submit"
          className="btn btn-sm btn-primary"
          disabled={share.isPending}
        >
          {share.isPending ? (
            <span className="spinner-border spinner-border-sm" role="status" />
          ) : (
            <i className="bi bi-share" />
          )}{' '}
          {t('common:common.share')}
        </button>
      </form>
      <fieldset className="mt-2">
        <legend className="form-text mb-1">
          {t('categories.onlyTheseAccounts')}
        </legend>
        <div className="d-flex flex-wrap gap-2">
          {accounts.map((account) => (
            <label
              key={account.id}
              className="form-check fin-chip m-0"
              style={{ cursor: 'pointer' }}
            >
              <input
                type="checkbox"
                className="form-check-input m-0"
                checked={selected.has(account.id)}
                onChange={() => toggleAccount(account.id)}
              />
              <span className="form-check-label">{account.label}</span>
            </label>
          ))}
        </div>
      </fieldset>
      {shares.length > 0 && (
        <div className="mt-3 pt-2 border-top">
          <div className="form-text mb-1">{t('categories.sharedWith')}</div>
          <div className="d-flex flex-wrap gap-2">
            {shares.map((target) => (
              <span key={target.username} className="fin-chip">
                {target.username}
                {target.accounts.length > 0 &&
                  ` (${target.accounts.join(', ')})`}
                <button
                  type="button"
                  className="btn-close btn-close-sm ms-1"
                  style={{ fontSize: '0.6rem' }}
                  aria-label={t('categories.unshare', {
                    username: target.username,
                  })}
                  disabled={
                    unshare.isPending && unshare.variables === target.username
                  }
                  onClick={() => unshare.mutate(target.username)}
                />
              </span>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

/**
 * One breakdown row: category badge + tx count, a share bar tinted
 * with the category color over its whole-number percentage, and
 * the spent amount — income shows up once in the totals cards
 * instead of a per-category column.
 * The row is a click target: selecting it opens the transaction
 * drill-down below the table (`?category=` in the URL).
 */
function OverviewRow({
  row,
  index,
  selected,
  onSelect,
}: {
  row: CategoryRowOut;
  index: number;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t } = useTranslation('finance');
  const color = /^#[0-9a-f]{6}$/i.test(row.category_color)
    ? row.category_color
    : '#6c757d';
  return (
    <tr
      className={
        `${selected ? 'table-active' : ''}${
          row.is_excluded ? ' text-muted' : ''
        }`.trim() || undefined
      }
      style={{ cursor: 'pointer' }}
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onSelect();
        }
      }}
    >
      <td>
        <CategoryBadge
          category={{
            id: index,
            name:
              row.category_key === 'uncategorized'
                ? t('transactions.uncategorized')
                : row.category_name,
            color: row.category_color,
            is_excluded: row.is_excluded,
          }}
        />
        <div className="small text-muted">
          {t('categories.txCount', { count: row.tx_count })}
        </div>
      </td>
      <td className="align-middle">
        {row.is_excluded ? (
          <small>
            <i className="bi bi-eye-slash me-1" aria-hidden="true" />
            {t('categories.excludedFromStats')}
          </small>
        ) : (
          <div>
            <div
              className="progress w-100"
              role="progressbar"
              aria-valuenow={row.share}
              aria-valuemin={0}
              aria-valuemax={100}
              style={{ height: '0.5rem' }}
            >
              <div
                className="progress-bar"
                style={{
                  width: `${row.share.toFixed(0)}%`,
                  backgroundColor: color,
                }}
              />
            </div>
            {/* Whole-number share under the bar — stacking keeps
                the column narrow enough for phone screens. */}
            <small>{Math.round(row.share)}%</small>
          </div>
        )}
      </td>
      {/* No text-nowrap: .fin-money keeps one line on desktop,
          and categories.css relaxes it under sm so the amount
          wraps at the currency gap instead of overflowing. */}
      <td className="text-end fin-money">
        {Number(row.spent) > 0 ? (
          <span className="text-danger">
            -{row.spent} {row.currency}
          </span>
        ) : (
          <span className="text-muted">—</span>
        )}
      </td>
    </tr>
  );
}

/**
 * The monthly matrix — spending per category per month, one
 * column per month of the window plus a per-category total; the
 * footer rows keep the overall spend per currency. Excluded
 * categories render muted and feed no totals, matching the main
 * table. Twelve month columns don't fit narrow screens, so the
 * table scrolls horizontally.
 */
function MonthlyCard({ monthly }: { monthly: MonthlyBreakdownOut }) {
  const { t } = useTranslation('finance');
  return (
    <div className="fin-card p-3">
      <h2 className="h6 text-muted">{t('categories.monthlyTitle')}</h2>
      <div className="table-responsive">
        <table className="table cat-table mb-0">
          <thead>
            <tr>
              <th>{t('transactions.columns.category')}</th>
              {monthly.months.map((month) => (
                <th key={month} className="text-end text-nowrap">
                  {fmtMonth(month)}
                </th>
              ))}
              <th className="text-end">{t('categories.totalCol')}</th>
            </tr>
          </thead>
          <tbody>
            {(() => {
              // Excluded rows sort last server-side; a muted
              // section header splits them off like the main
              // table's.
              const firstExcluded = monthly.rows.findIndex(
                (row) => row.is_excluded,
              );
              return monthly.rows.map((row, index) => (
                <Fragment key={`${row.category_name}-${index}`}>
                  {index === firstExcluded && (
                    <tr>
                      <td
                        colSpan={monthly.months.length + 2}
                        className="text-muted small border-0 pt-3"
                      >
                        {t('categories.excludedSection')}
                      </td>
                    </tr>
                  )}
                  <MonthlyRow row={row} months={monthly.months} />
                </Fragment>
              ));
            })()}
          </tbody>
          <tfoot>
            {Object.entries(monthly.totals).map(([currency, total]) => (
              <tr className="fw-bold" key={currency}>
                <td>{t('categories.total', { currency })}</td>
                {monthly.months.map((month) => (
                  <SpentCell key={month} value={total.months[month]} />
                ))}
                <td className="text-end text-nowrap text-danger fin-money">
                  -{total.total} {currency}
                </td>
              </tr>
            ))}
          </tfoot>
        </table>
      </div>
    </div>
  );
}

type MonthlyRowProps = {
  row: MonthlyRowOut;
  months: string[];
};

/** One matrix row: the category badge + currency, then a spent
    cell per month column and the window total. */
function MonthlyRow({ row, months }: MonthlyRowProps) {
  const { t } = useTranslation('finance');
  return (
    <tr className={row.is_excluded ? 'text-muted' : undefined}>
      <td>
        <CategoryBadge
          category={{
            id: row.category_id ?? 0,
            name:
              row.category_key === 'uncategorized'
                ? t('transactions.uncategorized')
                : row.category_name,
            color: row.category_color,
            is_excluded: row.is_excluded,
          }}
        />
        <div className="small text-muted">{row.currency}</div>
      </td>
      {months.map((month) => (
        <SpentCell key={month} value={row.months[month]} />
      ))}
      <td className="text-end text-nowrap fin-money">
        <span className="text-danger fw-semibold">
          -{row.total} {row.currency}
        </span>
      </td>
    </tr>
  );
}

/** One spend figure — negative red like the main table's spent
    column, a muted dash when the month had none. */
function SpentCell({ value }: { value?: string }) {
  return (
    <td className="text-end text-nowrap fin-money">
      {value ? (
        <span className="text-danger">-{value}</span>
      ) : (
        <span className="text-muted">—</span>
      )}
    </td>
  );
}
