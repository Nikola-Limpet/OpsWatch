import { useState } from 'react';
import { SelectMenu } from '@/components/select-menu';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  categories,
  filterReview,
  noFilters,
  severities,
} from './review-triage';
import { useSnapshot } from '../../api';
import { age, Empty } from '../../components';
import type { Snapshot } from '../../types';
import {
  PullRequestReviewRow,
  ReviewForm,
  type ReviewSetup,
} from './pull-request-review';
import { RepositorySecurity } from './repository-security';
import { ReviewOutcomes } from './review-outcomes';
import {
  reviewDeliveryFailures,
  reviewWork,
  reviewWorkerOnline,
  scanInProgress,
  scanWork,
} from './work-status';

const filters = [
  { value: 'all', label: 'All reviews' },
  { value: 'active', label: 'Active' },
  { value: 'attention', label: 'Needs attention' },
  { value: 'limited', label: 'Limited coverage' },
  { value: 'locks', label: 'Lockfiles omitted' },
  { value: 'stopped', label: 'Stopped' },
  { value: 'passed', label: 'Passed' },
  { value: 'history', label: 'Earlier reviews' },
];

function LastScan({
  settings,
}: {
  readonly settings: NonNullable<Snapshot['auto_reviews']>;
}) {
  const scan = settings.last_scan;
  if (!scan) return null;
  if (settings.account && scan.failed)
    return (
      <p>
        Last scan {age(scan.finished_at)}
        <span className="warning"> · Account scan failed</span>
      </p>
    );
  const waiting = settings.account && scan.limit_reached ? scan.waiting : null;
  const noun = waiting === 1 ? 'PR' : 'PRs';
  return (
    <p>
      Last scan {age(scan.finished_at)} · {scan.checked}{' '}
      {scan.checked === 1 ? 'repository' : 'repositories'} checked ·{' '}
      {scan.queued} queued
      {waiting != null
        ? ` · ${waiting} ${noun} waiting for a review slot`
        : null}
    </p>
  );
}

function ReviewScope({
  settings,
}: {
  readonly settings: Snapshot['auto_reviews'];
}) {
  if (!settings?.enabled) return null;
  return (
    <>
      {settings.account ? (
        <p className="wrap-anywhere">
          Agents review new non-draft PRs and new commits across all
          repositories owned by @{settings.account}, including those outside
          OpsWatch.{' '}
          {settings.post_comments
            ? 'Automatic reviews post a comment on GitHub without approving the PR or requesting changes.'
            : 'Automatic reviews stay local.'}
        </p>
      ) : null}
      <LastScan settings={settings} />
    </>
  );
}

export type ReviewTab = 'reviews' | 'security';

type ReviewProps = {
  readonly initialRepository?: string;
  readonly initialNumber?: number;
  readonly initialScan?: string;
  /** The route owns the open tab. Without one, the page keeps its own. */
  readonly tab?: ReviewTab;
  readonly onTabChange?: (tab: ReviewTab) => void;
  readonly onScanChange?: (repository: string, scan?: string) => void;
};

export function ReviewsPage(props: ReviewProps) {
  const query = useSnapshot();
  const [localTab, setLocalTab] = useState<ReviewTab>(
    props.initialScan ? 'security' : 'reviews',
  );
  const tab = props.tab ?? localTab;
  const data = query.data;
  if (!data) return null;
  const online = !query.isError && reviewWorkerOnline(data);
  const fresh = !query.isError && (online || data.monitor.status === 'running');
  const active = data.repository_scans?.filter(scanInProgress).length;
  const attention = scanWork(data).filter((job) => !scanInProgress(job)).length;
  return (
    <Tabs
      value={tab}
      onValueChange={(value) => {
        const next = value as ReviewTab;
        setLocalTab(next);
        props.onTabChange?.(next);
      }}
      className="min-w-0 gap-3.5"
    >
      <TabsList aria-label="Review scope">
        <TabsTrigger value="reviews" className="px-3">
          PR reviews
        </TabsTrigger>
        <TabsTrigger value="security" className="px-3">
          Repository security{active ? ` · ${active} active` : ''}
          {attention ? ` · ${attention} to check` : ''}
        </TabsTrigger>
      </TabsList>
      <TabsContent value="reviews" forceMount hidden={tab !== 'reviews'}>
        <PullRequests
          initialRepository={props.initialRepository}
          initialNumber={props.initialNumber}
          data={data}
          online={online}
          fresh={fresh}
        />
      </TabsContent>
      <TabsContent value="security" forceMount hidden={tab !== 'security'}>
        <RepositorySecurity
          data={data}
          online={online}
          fresh={fresh}
          initialRepository={props.initialRepository}
          initialScan={props.initialScan}
          onScanChange={props.onScanChange}
        />
      </TabsContent>
    </Tabs>
  );
}

function PullRequests({
  initialRepository,
  initialNumber,
  data,
  online,
  fresh,
}: {
  readonly initialRepository?: string;
  readonly initialNumber?: number;
  readonly data: Snapshot;
  readonly online: boolean;
  readonly fresh: boolean;
}) {
  // The setup and filters share one identity so a late success cannot reset a newer PR.
  const [view, setView] = useState({
    filter: 'all',
    triage: noFilters,
    setup: {
      repository: initialRepository ?? '',
      number: String(initialNumber ?? ''),
      request: 0,
    } satisfies ReviewSetup,
  });
  const { filter, triage, setup } = view;
  const setFilter = (filter: string) => setView(current => ({ ...current, filter }));
  const setTriage = (triage: typeof noFilters) => setView(current => ({ ...current, triage }));
  const prepare = (target: Omit<ReviewSetup, 'request'>) =>
    setView(current => ({
      ...current,
      setup: { ...target, request: current.setup.request + 1 },
    }));
  const link = initialNumber ? `${initialRepository} ${initialNumber}` : '';
  const [applied, setApplied] = useState(link);
  // Follow a link to another PR without losing filters. Leaving the PR out of
  // the URL, as a tab change does, keeps the prepared request.
  if (link !== applied) {
    setApplied(link);
    if (link)
      prepare({
        repository: initialRepository ?? '',
        number: String(initialNumber),
      });
  }
  const filtering =
    triage.category !== 'all' ||
    triage.severity !== 'all' ||
    triage.rating !== 'all' ||
    !!triage.search.trim();
  const reviews = reviewWork(data);
  const { omitted, notice } = reviewDeliveryFailures(data);
  const attentionCount =
    reviews.filter((entry) => entry.attention).length + omitted;
  const hiddenResults =
    !filtering && omitted > 0 && ['all', 'attention'].includes(filter);
  const jobs = reviews
    .filter(({ job, active, attention, current, settled }) => {
      switch (filter) {
        case 'active':
          return active;
        case 'attention':
          return attention;
        case 'limited':
          return job.status === 'partial' ||
            (job.status === 'changes_requested' && job.coverage_limited);
        case 'locks':
          return !!job.review_progress?.lock_files;
        case 'stopped':
          return job.status === 'blocked' || job.status === 'interrupted';
        case 'passed':
          return job.status === 'passed';
        case 'history':
          return !!settled || !current;
        default:
          return true;
      }
    })
    .flatMap((entry) => {
      if (!filtering) return [entry];
      if (entry.deliveryOnly && (filter === 'active' || filter === 'attention'))
        return [];
      const job = filterReview(entry.job, triage);
      return job ? [{ ...entry, job }] : [];
    })
    .sort(
      (a, b) =>
        Number(b.active) - Number(a.active) ||
        Number(b.attention) - Number(a.attention) ||
        Number(!!a.settled || !a.current) - Number(!!b.settled || !b.current) ||
        b.job.updated - a.job.updated,
    );
  return (
    <section className="panel agent-workspace">
      <div className="panel-header">
        <div className="min-w-0 flex-auto basis-96">
          <h2>Pull request reviews</h2>
          <p>
            {online
              ? 'Review worker online'
              : 'Review worker is not confirmed online'}{' '}
            · {reviews.filter((entry) => entry.active).length} active ·{' '}
            {attentionCount} {attentionCount === 1 ? 'needs' : 'need'} attention
          </p>
          <ReviewScope settings={data.auto_reviews} />
          {notice ? (
            <output className="callout warning">{notice}</output>
          ) : null}
        </div>
        <SelectMenu
          aria-label="Filter agent reviews"
          value={filter}
          onValueChange={setFilter}
          options={filters}
        />
      </div>
      {data.local_outcomes ? <ReviewOutcomes /> : null}
      <ReviewForm
        data={data}
        fresh={fresh}
        online={online}
        setup={setup}
        onQueued={() => {
          // The per-request callback captures the view at submission.
          setView(current => current === view ? { ...current, filter: 'all', triage: noFilters } : current);
        }}
      />
      <div
        className="flex flex-wrap items-center gap-2 border-b px-(--panel-x) py-3"
        role="group"
        aria-label="Filter findings"
      >
        <Input
          type="search"
          aria-label="Search findings"
          placeholder="Search findings or file paths"
          className="flex-1 basis-56"
          value={triage.search}
          onChange={(event) =>
            setTriage({ ...triage, search: event.target.value })
          }
        />
        <SelectMenu
          aria-label="Finding severity"
          value={triage.severity}
          onValueChange={(severity) => setTriage({ ...triage, severity })}
          options={[
            { value: 'all', label: 'All severities' },
            ...severities.map((value) => ({ value, label: value })),
          ]}
        />
        <SelectMenu
          aria-label="Finding category"
          value={triage.category}
          onValueChange={(category) => setTriage({ ...triage, category })}
          options={[
            { value: 'all', label: 'All categories' },
            ...categories.map((value) => ({ value, label: value })),
          ]}
        />
        {data.local_outcomes ? (
          <SelectMenu
            aria-label="Finding rating"
            value={triage.rating}
            onValueChange={(rating) => setTriage({ ...triage, rating })}
            options={[
              { value: 'all', label: 'All ratings' },
              { value: 'pending', label: 'Needs rating' },
              { value: 'confirmed', label: 'Confirmed findings' },
              { value: 'false_positive', label: 'False positives' },
            ]}
          />
        ) : null}
        {filtering ? (
          <>
            <span className="muted text-xs" role="status">
              Showing matches in {jobs.length}{' '}
              {jobs.length === 1 ? 'review' : 'reviews'}
            </span>
            <Button variant="outline" onClick={() => setTriage(noFilters)}>
              Clear finding filters
            </Button>
            {jobs.some(({ job }) => job.fix?.available) ? (
              <p className="muted basis-full text-xs">
                Copy fix brief includes only visible findings. Fix and push
                checks the entire review, including hidden findings.
              </p>
            ) : null}
          </>
        ) : null}
      </div>
      {jobs.map(({ job, current, settled, linked, deliveryOnly }) => (
        <PullRequestReviewRow
          key={job.id}
          data={data}
          job={job}
          current={current}
          settled={settled}
          history={filter === 'history' || filtering}
          deliveryOnly={
            deliveryOnly && (filter === 'active' || filter === 'attention')
          }
          linked={linked}
          onSetUp={prepare}
        />
      ))}
      {!jobs.length && !hiddenResults ? (
        <Empty
          title={
            !filtering && filter === 'all'
              ? 'No reviews yet'
              : 'No matching reviews'
          }
        >
          {!filtering && filter === 'all'
            ? 'Queued reviews and findings from both agents will appear here.'
            : 'Choose another filter to see other reviews.'}
        </Empty>
      ) : null}
    </section>
  );
}
