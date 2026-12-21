import { useState } from 'react';
import { SelectMenu } from '@/components/select-menu';
import { useSnapshot } from '../../api';
import { age, Empty } from '../../components';
import type { Snapshot } from '../../types';
import { PullRequestReviewRow, ReviewForm } from './pull-request-review';
import {
  reviewDeliveryFailures,
  reviewWork,
  reviewWorkerOnline,
} from './work-status';

const filters = [
  { value: 'all', label: 'All reviews' },
  { value: 'active', label: 'Active' },
  { value: 'attention', label: 'Needs attention' },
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

export function ReviewsPage({
  initialRepository,
  initialNumber,
}: {
  readonly initialRepository?: string;
  readonly initialNumber?: number;
}) {
  const query = useSnapshot();
  const data = query.data;
  const [filter, setFilter] = useState('all');
  if (!data) return null;
  const online = !query.isError && reviewWorkerOnline(data);
  const fresh = !query.isError && (online || data.monitor.status === 'running');
  const reviews = reviewWork(data);
  const { omitted, notice } = reviewDeliveryFailures(data);
  const attentionCount =
    reviews.filter((entry) => entry.attention).length + omitted;
  const hiddenResults = omitted > 0 && ['all', 'attention'].includes(filter);
  const jobs = reviews
    .filter(({ job, active, attention, current, settled }) => {
      switch (filter) {
        case 'active':
          return active;
        case 'attention':
          return attention;
        case 'passed':
          return job.status === 'passed';
        case 'history':
          return !!settled || !current;
        default:
          return true;
      }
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
            {attentionCount} need attention
          </p>
          <ReviewScope settings={data.auto_reviews} />
          {notice ? (
            <output className="block text-xs warning">{notice}</output>
          ) : null}
        </div>
        <SelectMenu
          aria-label="Filter agent reviews"
          value={filter}
          onValueChange={setFilter}
          options={filters}
        />
      </div>
      <ReviewForm
        data={data}
        fresh={fresh}
        online={online}
        initialRepository={initialRepository}
        initialNumber={initialNumber}
        onQueued={() => setFilter('all')}
      />
      {jobs.map(({ job, current, settled, linked, deliveryOnly }) => (
        <PullRequestReviewRow
          key={job.id}
          data={data}
          job={job}
          current={current}
          settled={settled}
          history={filter === 'history'}
          deliveryOnly={
            deliveryOnly && (filter === 'active' || filter === 'attention')
          }
          linked={linked}
        />
      ))}
      {!jobs.length && !hiddenResults ? (
        <Empty
          title={filter === 'all' ? 'No reviews yet' : 'No matching reviews'}
        >
          {filter === 'all'
            ? 'Queued reviews and findings from both agents will appear here.'
            : 'Choose another filter to see other reviews.'}
        </Empty>
      ) : null}
    </section>
  );
}
