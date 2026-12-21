import {
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from 'react';
import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from '@tanstack/react-query';
import { Bot, ArrowLeft, Wrench, ChevronRight, Search } from 'lucide-react';
import {
  PullRequestLink,
  RepairOutcome,
  originalEvidence,
} from './repair-outcome';
import {
  IncidentTimelineSection,
  verificationTone,
} from './incident-timeline';
import { action, request, useSnapshot } from '../../api';
import {
  age,
  Badge,
  Empty,
  External,
  incidentState,
  jobPresentation,
  number,
  RepairProgress,
  timestamp,
} from '../../components';
import type { Incident, Repair, Snapshot } from '../../types';
import {
  useIncidentInvestigation,
  InvestigationStatus,
  InvestigationLink,
  investigationActive,
} from './incident-agent';
import { IncidentEvidence } from './incident-evidence';
import { nextStepText } from './next-step';
import { AppLink } from '@/components/app-link';
import { CodeBlock } from '@/components/code-block';
import { Button } from '@/components/ui/button';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Spinner } from '@/components/ui/spinner';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from '@/components/ui/input-group';
import { Disclosure } from '@/components/disclosure';
import { SelectMenu } from '@/components/select-menu';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { cn } from '@/lib/utils';
import { latestRepairs } from './work-status';

type IncidentGroup = { id: string; items: Incident[] };
export function groupsFor(items: Incident[], data: Snapshot): IncidentGroup[] {
  const groups = new Map<string, IncidentGroup>();
  const services = new Map(
    data.services.map((service) => [service.id, service]),
  );
  for (const item of items) {
    const service = services.get(item.target);
    const key =
      item.kind === 'monitoring' &&
      item.status === 'open' &&
      typeof item.evidence.error === 'string' &&
      service?.account
        ? JSON.stringify([
            service.provider,
            service.account,
            item.evidence.error,
          ])
        : item.ref;
    if (!groups.has(key)) groups.set(key, { id: item.ref, items: [] });
    groups.get(key)?.items.push(item);
  }
  return [...groups.values()].sort((a, b) => {
    const rank = (group: IncidentGroup) =>
      (group.items[0].status === 'resolved' ? 10 : 0) +
      (group.items[0].kind === 'monitoring' ? 2 : 0) +
      (group.items[0].severity === 'critical' ? 0 : 1);
    return rank(a) - rank(b) || b.items[0].updated - a.items[0].updated;
  });
}
function ScrollRegion({
  label,
  className,
  ref,
  children,
}: {
  readonly label: string;
  readonly className: string;
  readonly ref?: RefObject<HTMLElement | null>;
  readonly children: ReactNode;
}) {
  const local = useRef<HTMLElement>(null);
  const viewport = ref ?? local;
  useLayoutEffect(() => {
    const node = viewport.current;
    if (!node || !globalThis.ResizeObserver) return;
    // Offer a keyboard scroll target only while the panel actually scrolls.
    // The queue and evidence can grow without the outer pane changing size.
    const observer = new ResizeObserver(() => {
      if (
        node.scrollHeight > node.clientHeight &&
        getComputedStyle(node).overflowY === 'auto'
      )
        node.tabIndex = 0;
      else node.removeAttribute('tabindex');
    });
    observer.observe(node);
    if (node.firstElementChild) observer.observe(node.firstElementChild);
    return () => observer.disconnect();
  }, [viewport]);
  return (
    <section className={className} ref={viewport} aria-label={label}>
      <div>{children}</div>
    </section>
  );
}

export function IncidentsPage({
  initialRef,
  onChangeRef,
}: {
  readonly initialRef?: string;
  readonly onChangeRef?: (ref?: string, back?: boolean) => void;
} = {}) {
  const query = useSnapshot();
  const data = query.data;
  const [filter, setFilter] = useState('open');
  const [search, setSearch] = useState('');
  const [selectedRef, setSelectedRef] = useState<string | null>(
    initialRef || null,
  );
  const [pinned, setPinned] = useState(Boolean(initialRef));
  const [mobileDetail, setMobileDetail] = useState(Boolean(initialRef));
  const [limit, setLimit] = useState(30);
  const opener = useRef<HTMLButtonElement | null>(null);
  const detail = useRef<HTMLElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLElement>(null);
  const queueScroll = useRef({ list: 0, page: 0 });
  const restore = useRef(false);
  useLayoutEffect(() => {
    if (initialRef) {
      setSelectedRef(initialRef);
      setPinned(true);
      setMobileDetail(true);
    } else {
      setPinned(false);
      setMobileDetail(false);
    }
  }, [initialRef]);
  const latestJobs = useMemo(
    () => latestRepairs(data?.repairs ?? []),
    [data?.repairs],
  );
  const services = useMemo(
    () =>
      new Map((data?.services || []).map((service) => [service.id, service])),
    [data?.services],
  );
  const filtered = useMemo(
    () =>
      (data?.incidents || []).filter(
        (item) =>
          (filter === 'all' ||
            (filter === 'active'
              ? jobPresentation(latestJobs.get(item.ref)).active ||
                Boolean(
                  data?.investigations?.some(
                    (job) =>
                      job.incident === item.ref && investigationActive(job),
                  ),
                )
              : item.status === filter)) &&
          `${item.ref} ${item.title} ${services.get(item.target)?.name || item.target} ${item.kind}`
            .toLowerCase()
            .includes(search.trim().toLowerCase()),
      ),
    [
      data?.incidents,
      data?.investigations,
      filter,
      search,
      latestJobs,
      services,
    ],
  );
  const groups = useMemo(
    () => (data ? groupsFor(filtered, data) : []),
    [filtered, data],
  );
  const allGroups = useMemo(
    () => (data ? groupsFor(data.incidents, data) : []),
    [data],
  );
  const selected =
    selectedRef && (pinned || filtered.some((item) => item.ref === selectedRef))
      ? selectedRef
      : groups[0]?.items[0].ref;
  const known = [
    ...(data?.incidents || []),
    ...(data?.repair_incidents || []),
  ].find((item) => item.ref === selected);
  const older = useQuery({
    queryKey: ['incident', selected],
    queryFn: () =>
      request<Incident>(`/api/incidents/${encodeURIComponent(selected || '')}`),
    enabled: Boolean(data && selected && !known),
    staleTime: 30_000,
    retry: false,
  });
  const item = known || older.data;
  useLayoutEffect(() => {
    if (!mobileDetail) {
      if (restore.current) {
        restore.current = false;
        if (list.current) list.current.scrollTop = queueScroll.current.list;
        if (window.scrollY !== queueScroll.current.page)
          window.scrollTo({
            top: queueScroll.current.page,
            behavior: 'instant',
          });
        const focus = opener.current?.isConnected
          ? opener.current
          : searchInput.current;
        focus?.focus({ preventScroll: true });
      }
      return;
    }
    if (detail.current) detail.current.scrollTop = 0;
    const body = detail.current?.querySelector('.detail-body');
    if (body) body.scrollTop = 0;
    if (window.matchMedia?.('(max-width: 1079px)').matches) {
      restore.current = true;
      (
        detail.current?.querySelector<HTMLElement>('h2') ?? detail.current
      )?.focus({ preventScroll: true });
    }
  }, [mobileDetail, selected, item?.ref]);
  const select = (ref: string, trigger?: HTMLButtonElement) => {
    if (trigger) {
      opener.current = trigger;
      queueScroll.current = {
        list: list.current?.scrollTop ?? 0,
        page: window.scrollY,
      };
    }
    setSelectedRef(ref);
    setPinned(!filtered.some((incident) => incident.ref === ref));
    setMobileDetail(true);
    if (ref !== initialRef) onChangeRef?.(ref);
  };
  const resetSelection = () => {
    setSelectedRef(null);
    setPinned(false);
    setMobileDetail(false);
    setLimit(30);
    if (list.current) list.current.scrollTop = 0;
    if (initialRef) onChangeRef?.();
  };
  const changeFilter = (value: string) => {
    if (!value) return;
    setFilter(value);
    resetSelection();
  };
  const back = () => {
    restore.current = true;
    setPinned(false);
    setMobileDetail(false);
    if (initialRef) onChangeRef?.(undefined, true);
  };
  if (!data) return null;
  const openCount = data.incidents.filter(
    (incident) => incident.status === 'open',
  ).length;
  const activeCount = data.incidents.filter(
    (incident) =>
      jobPresentation(latestJobs.get(incident.ref)).active ||
      Boolean(
        data.investigations?.some(
          (job) => job.incident === incident.ref && investigationActive(job),
        ),
      ),
  ).length;
  return (
    <section
      className={cn('incident-workspace', mobileDetail && 'show-detail')}
      aria-label="Incident workspace"
    >
      <div className="incident-list-pane panel">
        <div className="workspace-toolbar">
          <ToggleGroup
            type="single"
            role="radiogroup"
            value={filter === 'resolved' ? 'all' : filter}
            spacing={1}
            onValueChange={changeFilter}
            aria-label="Incident views"
          >
            <ToggleGroupItem value="open">
              Open <span>{number(openCount)}</span>
            </ToggleGroupItem>
            <ToggleGroupItem value="active">
              Agent active <span>{number(activeCount)}</span>
            </ToggleGroupItem>
            <ToggleGroupItem value="all">History</ToggleGroupItem>
          </ToggleGroup>
          <InputGroup>
            <InputGroupInput
              id="incident-search"
              ref={searchInput}
              type="search"
              placeholder="Search incidents, services or IDs"
              value={search}
              onChange={(event) => {
                setSearch(event.target.value);
                resetSelection();
              }}
            />
            <InputGroupAddon htmlFor="incident-search">
              <Search aria-hidden="true" />
              <span className="sr-only">Search incidents</span>
            </InputGroupAddon>
          </InputGroup>
          {filter === 'all' || filter === 'resolved' ? (
            <SelectMenu
              aria-label="Filter incident status"
              value={filter}
              onValueChange={changeFilter}
              options={[
                { value: 'all', label: 'All incidents' },
                { value: 'resolved', label: 'Recovered or quiet' },
              ]}
            />
          ) : null}
        </div>
        <ScrollRegion
          className="incidents-list"
          ref={list}
          label="Incident list"
        >
          {groups.slice(0, limit).map((group) => {
            const incident = group.items[0];
            const service = services.get(incident.target);
            const isSelected = group.items.some(
              (candidate) => candidate.ref === selected,
            );
            const job = latestJobs.get(incident.ref);
            const monitoring =
              incident.kind === 'monitoring' && incident.status === 'open';
            const label =
              group.items.length > 1
                ? `${service?.provider || 'Provider'} collection`
                : service?.name || incident.target;
            return (
              <div
                className={cn('triage-row', isSelected && 'is-selected')}
                key={group.id}
              >
                <span
                  className={cn(
                    'dot',
                    monitoring ? 'warning' : incidentState(incident),
                  )}
                  aria-hidden="true"
                />
                <div className="triage-copy">
                  <Button
                    type="button"
                    variant="link"
                    className="triage-trigger"
                    aria-label={`View ${label} incident ${incident.ref}`}
                    aria-describedby={`issue-${incident.ref}`}
                    aria-current={isSelected ? 'true' : undefined}
                    onClick={(event) =>
                      select(
                        isSelected && selected ? selected : incident.ref,
                        event.currentTarget,
                      )
                    }
                  >
                    {label}
                  </Button>
                  <p id={`issue-${incident.ref}`}>
                    {group.items.length > 1
                      ? 'Production signals unavailable'
                      : incident.title}
                  </p>
                </div>
                <ChevronRight
                  size={15}
                  aria-hidden="true"
                  className="row-arrow"
                />
                <div className="triage-meta">
                  <span className="mono">
                    {incident.ref}
                    {group.items.length > 1
                      ? ` +${group.items.length - 1}`
                      : ''}
                  </span>
                  {job ? (
                    job.status === 'merged' && job.verification ? (
                      <Badge
                        status={verificationTone(job.verification.status)}
                        label={job.verification.label}
                      />
                    ) : (
                      <Badge
                        status={jobPresentation(job).tone}
                        label={jobPresentation(job).label}
                      />
                    )
                  ) : incident.timeline?.status === 'recurred' ? (
                    <Badge status="critical" label="Recurred" />
                  ) : (
                    <Badge
                      status={monitoring ? 'warning' : incidentState(incident)}
                      label={monitoring ? 'Monitoring gap' : undefined}
                    />
                  )}
                  <time>{age(incident.updated)}</time>
                </div>
              </div>
            );
          })}
          {data.incidents.length === 0 && (
            <Empty title="No incidents recorded">
              This snapshot has no incident history.
            </Empty>
          )}
          {data.incidents.length > 0 && groups.length === 0 && (
            <Empty title="No matching incidents">
              Change your search or filter to see other recorded evidence.
            </Empty>
          )}
          {groups.length > limit ? (
            <div className="load-more">
              <Button
                variant="outline"
                onClick={() => setLimit((value) => value + 30)}
              >
                Show more issues
              </Button>
              <span>
                {limit} of {groups.length} shown
              </span>
            </div>
          ) : null}
        </ScrollRegion>
        <p className="workspace-caption">
          {queueCaption(
            filtered.length,
            groups.length,
            filter === 'open' && !search.trim(),
          )}
        </p>
      </div>
      <aside
        ref={detail}
        className="incident-detail panel"
        aria-label="Selected incident"
        tabIndex={-1}
      >
        <Button className="back-to-incidents" variant="ghost" onClick={back}>
          <ArrowLeft data-icon="inline-start" aria-hidden="true" />
          Back to incidents
        </Button>
        {item ? (
          <IncidentDetail
            key={item.ref}
            item={item}
            data={data}
            failed={query.isError}
            group={allGroups.find((group) =>
              group.items.some((candidate) => candidate.ref === item.ref),
            )}
            onSelect={select}
          />
        ) : (
          <IncidentPlaceholder older={older} />
        )}
      </aside>
    </section>
  );
}

function IncidentPlaceholder({
  older,
}: {
  readonly older: UseQueryResult<Incident, Error>;
}) {
  if (older.isFetching)
    return <output className="loading">Loading recorded incident…</output>;
  if (older.isError)
    return (
      <Alert variant="destructive">
        <AlertDescription>
          {older.error.message}
          <Button variant="outline" onClick={() => void older.refetch()}>
            Try again
          </Button>
        </AlertDescription>
      </Alert>
    );
  return (
    <Empty title="No incident selected" mascot="investigating">
      Select an incident to inspect its evidence, next step, and agent activity.
    </Empty>
  );
}

function queueCaption(count: number, groups: number, openOnly: boolean) {
  const scope = openOnly && count === groups ? 'open' : 'matching';
  const incidents = count === 1 ? 'incident' : 'incidents';
  const caption = `${number(count)} ${scope} ${incidents}`;
  if (groups === count) return caption;
  const issues = groups === 1 ? 'issue' : 'issues';
  return `${caption} · ${number(groups)} ${issues}`;
}

function investigationLabel(pending: boolean, retry: boolean) {
  if (pending) return 'Starting agent…';
  if (retry) return 'Investigate again';
  return (
    <>
      Investigate <span className="sr-only">with agent</span>
    </>
  );
}

function dailyLimitLabel(limit?: number | null) {
  if (limit == null) return '';
  const unit = limit === 1 ? 'attempt' : 'attempts';
  return ` · ${number(limit)} ${unit} per day`;
}

function IncidentDetail({
  item,
  data,
  failed,
  group,
  onSelect,
}: {
  readonly item: Incident;
  readonly data: Snapshot;
  readonly failed: boolean;
  readonly group?: IncidentGroup;
  readonly onSelect: (ref: string) => void;
}) {
  const service = data.services.find(
    (candidate) => candidate.id === item.target,
  );
  const quiet = incidentState(item) === 'quiet';
  const evidence = { ...item.evidence };
  const recovery = evidence.recovery;
  delete evidence.recovery;
  const leadKey = ['error', 'message', 'exception', 'reason'].find(
    (key) => evidence[key],
  );
  const lead = leadKey ? evidence[leadKey] : undefined;
  const hasEvidence = originalEvidence(item);
  const investigation = useIncidentInvestigation(item, data);
  const repair = useRepair(
    item,
    data,
    failed,
    investigation.active,
    hasEvidence,
  );
  // An in-flight request outlives its detail panel if the operator switches rows.
  const busy = investigation.pending || repair.pending;
  const monitoringGap = item.kind === 'monitoring' && item.status === 'open';
  const canInvestigate =
    !investigation.active && hasEvidence && !repair.status.active;
  const repairLabel = repair.job ? 'Retry fix' : 'Start fix';
  return (
    <>
      <div className="incident-heading">
        <div className="incident-identity">
          <div className="detail-topline">
            <strong>{service?.name || item.target}</strong>
            <span className="mono">{item.ref}</span>
            <Badge
              status={monitoringGap ? 'warning' : incidentState(item)}
              label={monitoringGap ? 'Monitoring gap' : undefined}
            />
          </div>
          <h2 className="incident-title" tabIndex={-1}>
            {item.title}
          </h2>
        </div>
        {/* Small screens pin only the buttons. The notes scroll with the evidence. */}
        <div className="incident-side">
          <fieldset className="incident-actions" aria-label="Incident actions">
            <div className="action-buttons">
              {canInvestigate ? (
                <Button
                  size="lg"
                  disabled={busy || failed}
                  aria-busy={investigation.pending || undefined}
                  onClick={() => {
                    if (!busy) investigation.start.mutate();
                  }}
                >
                  {investigation.pending ? (
                    <Spinner data-icon="inline-start" aria-hidden="true" />
                  ) : (
                    <Bot data-icon="inline-start" aria-hidden="true" />
                  )}
                  {investigationLabel(
                    investigation.pending,
                    Boolean(investigation.job),
                  )}
                </Button>
              ) : null}
              {repair.available ? (
                <Button
                  variant="outline"
                  size="lg"
                  disabled={busy}
                  aria-busy={repair.pending || undefined}
                  aria-describedby={`fix-policy-${item.ref}`}
                  onClick={() => {
                    if (!busy) repair.mutation.mutate();
                  }}
                >
                  {repair.pending ? (
                    <Spinner data-icon="inline-start" aria-hidden="true" />
                  ) : (
                    <Wrench data-icon="inline-start" aria-hidden="true" />
                  )}
                  {repair.pending ? 'Starting fix…' : repairLabel}
                </Button>
              ) : null}
              {investigation.job ? (
                <InvestigationLink job={investigation.job} />
              ) : null}
              {repair.job ? <PullRequestLink job={repair.job} /> : null}
            </div>
          </fieldset>
          {repair.available ? (
            <div className="action-notes" id={`fix-policy-${item.ref}`}>
              <p className="action-note">
                Opens a draft PR for review
                {dailyLimitLabel(data.automation?.daily_limit)}
                <span>No automatic merge or deploy.</span>
              </p>
              {data.repair_worker?.status !== 'running' ? (
                <p className="warning">
                  Worker offline or unverified. The fix may wait in the queue.
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
      <ScrollRegion className="detail-body" label="Incident details">
        <dl className="incident-facts">
          <div>
            <dt>First seen</dt>
            <dd>{timestamp(item.opened, data.timezone)}</dd>
          </div>
          <div>
            <dt>Last observed</dt>
            <dd>{timestamp(item.updated, data.timezone)}</dd>
          </div>
          <div>
            <dt>Observations</dt>
            <dd>{number(item.occurrences || 1)}</dd>
          </div>
          <div>
            <dt>Source</dt>
            <dd>
              {service?.provider || item.kind} ·{' '}
              {service?.environment || 'production'}
            </dd>
          </div>
        </dl>
        {group && group.items.length > 1 ? (
          <section className="detail-section">
            <h3>Affected services</h3>
            <p>
              These incidents share a provider account and the same collection
              error.
            </p>
            <div className="affected-services">
              {group.items.map((incident) => (
                <Button
                  key={incident.ref}
                  variant="outline"
                  className={cn(
                    'affected-service',
                    incident.ref === item.ref && 'is-selected',
                  )}
                  onClick={() => onSelect(incident.ref)}
                >
                  <span>
                    {data.services.find(
                      (candidate) => candidate.id === incident.target,
                    )?.name || incident.target}
                  </span>{' '}
                  <span className="mono">{incident.ref}</span>
                </Button>
              ))}
            </div>
          </section>
        ) : null}
        {item.kind === 'monitoring' || item.status === 'resolved' ? (
          <p className="detail-intro">
            {item.kind === 'monitoring'
              ? 'The monitor could not verify all production signals. This does not establish that the application is down.'
              : quiet && item.kind === 'query performance'
                ? 'No recent sample. The last measured query is shown below. Current speed is unverified.'
              : quiet
                ? 'Matching events have stopped. Production recovery and a code fix have not been verified.'
                : 'Recovery was confirmed by repeated checks. Review the recorded observations below.'}
          </p>
        ) : null}
        {data.monitor.status !== 'running' || failed ? (
          <p className="detail-intro warning">
            Current health is unverified. The agent can only review recorded
            evidence.
          </p>
        ) : null}
        {repair.message ? (
          <p className="detail-intro">
            <output>{repair.message}</output>
          </p>
        ) : null}
        <IncidentTimelineSection
          timeline={item.timeline}
          timezone={data.timezone}
          onSelect={onSelect}
        />
        {repair.job ? (
          <section className="detail-section repair-section">
            <div className="section-heading">
              <h3>
                Repair activity <span className="ref-tag">{repair.job.id}</span>
              </h3>
              <output>
                <Badge
                  status={repair.status.tone}
                  label={repair.status.label}
                />
              </output>
            </div>
            <RepairOutcome
              job={repair.job}
              incident={repair.eligible ? item : undefined}
            />
            <RepairProgress job={repair.job} />
          </section>
        ) : null}
        {investigation.job ? (
          <section className="detail-section" aria-label="Agent investigation">
            <div className="section-heading">
              <h3>Agent investigation</h3>
              <InvestigationStatus job={investigation.job} />
            </div>
            <p>
              <output>
                {investigation.job.summary ||
                  (investigation.active
                    ? 'The local agent is investigating. You can leave this page while it works.'
                    : 'Open the saved investigation to review the outcome.')}
              </output>
            </p>
          </section>
        ) : null}
        {investigation.job || repair.job ? (
          <AppLink className="text-link agent-work-link" href="/agents">
            All agent work
          </AppLink>
        ) : null}
        {investigation.start.error ? (
          <Alert variant="destructive">
            <AlertDescription>
              {investigation.start.error.message} Refresh to check for saved
              agent work before retrying.
            </AlertDescription>
          </Alert>
        ) : null}
        {repair.mutation.error ? (
          <Alert variant="destructive">
            <AlertDescription>
              {repair.mutation.error instanceof TypeError ||
              repair.mutation.error.name === 'TimeoutError'
                ? 'Could not confirm the repair request. Refresh to check its status before trying again.'
                : repair.mutation.error.message}
            </AlertDescription>
          </Alert>
        ) : null}
        <section className="detail-section evidence-section">
          <div className="section-heading">
            <h3>{recovery ? 'Failure evidence' : 'Recorded evidence'}</h3>
            <span className="muted">{item.kind}</span>
          </div>
          {lead && typeof lead === 'string' ? (
            <p className="evidence-lead">{lead}</p>
          ) : null}
          {!hasEvidence ? (
            <p className="evidence-warning">
              The original failure was not retained for this older incident.
              Inspect provider logs before requesting a repair.
            </p>
          ) : null}
          {Object.keys(evidence).length ? (
            <IncidentEvidence
              evidence={evidence}
              omit={typeof lead === 'string' ? leadKey : undefined}
              timezone={data.timezone}
            />
          ) : null}
          {recovery ? (
            <Disclosure label="Recovery observation">
              <section aria-label="Recorded recovery data">
                <CodeBlock
                  text={JSON.stringify(recovery, null, 2)}
                  label="recovery JSON"
                />
              </section>
            </Disclosure>
          ) : null}
        </section>
        <section className="detail-section">
          <h3>Recommended next step</h3>
          <p>{nextStepText(item.next_step)}</p>
          {item.action && item.action !== 'No action taken' ? (
            <p>Recorded action: {item.action}</p>
          ) : null}
        </section>
        <div className="detail-links">
          {(item.links || []).map((link) => (
            <External key={link.url} href={link.url}>
              {link.text}
            </External>
          ))}
        </div>
      </ScrollRegion>
    </>
  );
}

function repairReadiness(
  item: Incident,
  fresh: boolean,
  hasEvidence: boolean,
  investigating: boolean,
) {
  if (item.status !== 'open') return { allowed: false, reason: null };
  if (!fresh)
    return {
      allowed: false,
      reason:
        'Fresh monitor readings are required before starting a new fix. Refresh after monitoring reconnects.',
    };
  if (!hasEvidence)
    return {
      allowed: false,
      reason:
        'The original failure evidence is unavailable. Wait for a new recorded failure before requesting a repair.',
    };
  if (!item.repair?.available)
    return {
      allowed: false,
      reason:
        item.repair?.reason ||
        'No verified repair mapping is available for this incident.',
    };
  if (investigating)
    return {
      allowed: false,
      reason: 'A fix can be started when the current investigation finishes.',
    };
  return { allowed: true, reason: null };
}

function useRepair(
  item: Incident,
  data: Snapshot,
  failed: boolean,
  investigating: boolean,
  hasEvidence: boolean,
) {
  const client = useQueryClient();
  const attempts = data.repairs.filter(
    (candidate) => candidate.incident === item.ref,
  );
  const job = latestRepairs(attempts).get(item.ref);
  const status = jobPresentation(job);
  const fresh = !failed && data.monitor.status === 'running';
  const readiness = repairReadiness(item, fresh, hasEvidence, investigating);
  // Retained incident links can outlive the current, actionable snapshot.
  const eligible =
    readiness.allowed &&
    data.incidents.some((current) => current.ref === item.ref);
  const available =
    eligible &&
    attempts.every(
      (attempt) =>
        ['blocked', 'cancelled'].includes(attempt.status) &&
        attempt.reviewable !== false &&
        !attempt.legacy_destination &&
        attempt.blocked_phase !== 'publishing' &&
        !attempt.pr_url &&
        !attempt.retried_by &&
        !attempt.superseded_by &&
        !attempt.retry_of &&
        !attempt.prior_pr,
    );
  const mutationKey = ['incident-work', item.ref, 'repair'];
  const pending = useIsMutating({ mutationKey }) > 0;
  const mutation = useMutation({
    mutationKey,
    retry: false,
    mutationFn: () =>
      action<Repair>(`/api/incidents/${encodeURIComponent(item.ref)}/fix`, {}),
    onSuccess: (result) => {
      client.setQueryData<Snapshot>(['snapshot'], (previous) =>
        previous
          ? {
              ...previous,
              repairs: [
                result,
                ...previous.repairs.filter(
                  (candidate) => candidate.id !== result.id,
                ),
              ],
            }
          : previous,
      );
    },
  });
  // Repair activity already identifies the attempt and its state.
  const message = job ? null : readiness.reason;
  return { job, status, eligible, available, mutation, message, pending };
}
