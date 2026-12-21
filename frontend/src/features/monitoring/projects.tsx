import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Label } from '@/components/ui/label';
import { Hint } from '@/components/hint';
import { SelectMenu } from '@/components/select-menu';
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from '@/components/ui/input-group';
import {
  Table,
  TableHeader,
  TableHead,
  TableBody,
  TableRow,
  TableCell,
} from '@/components/ui/table';
import { Fragment, useMemo, useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import {
  createPaginatedRowModel,
  rowPaginationFeature,
  tableFeatures,
  useTable,
} from '@tanstack/react-table';
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Search,
  Undo2,
  X,
} from 'lucide-react';
import { action, useSnapshot } from '../../api';
import {
  age,
  Avatar,
  Badge,
  Empty,
  number,
  ServiceEvidence,
  serviceHealth,
  timestamp,
} from '../../components';
import type { Project, Service, Snapshot } from '../../types';

type VisibleProject = Project & { visible: Service[] };
type MonitoringChange = {
  scope: 'projects' | 'services';
  id: string;
  enabled: boolean;
};
/** What a project-wide change replaced, so Undo restores only those services. */
type BulkUndo = {
  project: string;
  name: string;
  services: string[];
  enabled: boolean;
};
type Tab = 'monitored' | 'paused';
const features = tableFeatures({
  rowPaginationFeature,
  paginatedRowModel: createPaginatedRowModel(),
});
const columns = [{ accessorKey: 'name', header: 'Project' }];
const emptyProjects: Project[] = [];
const healthOptions = [
  { value: 'all', label: 'All health' },
  { value: 'attention', label: 'Needs attention' },
  { value: 'healthy', label: 'Healthy' },
  { value: 'unknown', label: 'Unverified or stale' },
];

export function ProjectsPage() {
  const query = useSnapshot();
  const data = query.data;
  const fresh = !query.isError && data?.monitor.status === 'running';
  const client = useQueryClient();
  const [tab, setTab] = useState<Tab>('monitored');
  const [search, setSearch] = useState('');
  const [provider, setProvider] = useState('all');
  const [health, setHealth] = useState('all');
  const [pagination, setPagination] = useState({ pageIndex: 0, pageSize: 10 });
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [selected, setSelected] = useState<Service | null>(null);
  const [evidence, setEvidence] = useState<Service | null>(null);
  const [feedback, setFeedback] = useState('');
  const [feedbackError, setFeedbackError] = useState(false);
  const [undo, setUndo] = useState<BulkUndo | null>(null);
  const feedbackRef = useRef<HTMLDivElement>(null);
  const selectedTrigger = useRef<HTMLButtonElement | null>(null);
  const detailsRef = useRef<HTMLElement>(null);
  const projects = data?.projects || emptyProjects;
  const all = useMemo(
    () => projects.flatMap((project) => project.services),
    [projects],
  );
  const providers = useMemo(
    () => [...new Set(all.map((service) => service.provider))].sort(),
    [all],
  );
  const groups = useMemo<VisibleProject[]>(() => {
    const term = search.trim().toLowerCase();
    return projects
      .map((project) => ({
        ...project,
        visible: project.services.filter(
          (service) =>
            (tab === 'paused'
              ? service.enabled === false
              : service.enabled !== false) &&
            `${project.name} ${service.name} ${service.id} ${service.provider}`
              .toLowerCase()
              .includes(term) &&
            (provider === 'all' || service.provider === provider) &&
            (tab === 'paused' ||
              health === 'all' ||
              (health === 'attention'
                ? ['warning', 'critical'].includes(
                    serviceHealth(service, fresh),
                  )
                : health === 'unknown'
                  ? ['unknown', 'stale'].includes(serviceHealth(service, fresh))
                  : serviceHealth(service, fresh) === health)),
        ),
      }))
      .filter((project) => project.visible.length)
      .sort((a, b) => {
        const rank = (project: VisibleProject) =>
          project.visible.some((service) =>
            ['warning', 'critical'].includes(serviceHealth(service, fresh)),
          )
            ? 0
            : 1;
        return rank(a) - rank(b) || a.name.localeCompare(b.name);
      });
  }, [projects, search, tab, provider, health, fresh]);
  const pages = Math.max(1, Math.ceil(groups.length / pagination.pageSize));
  const effectivePagination = useMemo(
    () => ({
      ...pagination,
      pageIndex: Math.min(pagination.pageIndex, pages - 1),
    }),
    [pagination, pages],
  );
  const table = useTable({
    features,
    data: groups,
    columns,
    getRowId: (project) => project.id,
    state: { pagination: effectivePagination },
    onPaginationChange: setPagination,
    autoResetPageIndex: false,
  });
  const mutation = useMutation({
    mutationFn: (change: MonitoringChange) =>
      action<{ targets: string[] }>(
        `/api/${change.scope}/${encodeURIComponent(change.id)}/monitoring`,
        { enabled: change.enabled },
      ),
    onMutate: (change) => {
      setFeedback('');
      setFeedbackError(false);
      setUndo(null);
      const project =
        change.scope === 'projects' &&
        projects.find((item) => item.id === change.id);
      if (!project) return null;
      // Some services may already be in the requested state. Leave them there.
      const services = project.services
        .filter((service) => (service.enabled !== false) !== change.enabled)
        .map((service) => service.id);
      return {
        project: project.id,
        name: project.name,
        services,
        enabled: !change.enabled,
      };
    },
    onSuccess: async (result, change, previous) => {
      if (previous?.services.length) setUndo(previous);
      await client.invalidateQueries({ queryKey: ['snapshot'] });
      const refreshError =
        client.getQueryState(['snapshot'])?.status === 'error';
      setFeedback(
        `${change.enabled ? 'Enabled' : 'Paused'} monitoring for ${result.targets.length} service${result.targets.length === 1 ? '' : 's'}. ${change.enabled ? "Find enabled services in Monitored. Checks follow each service's configured schedule." : 'Find paused services in Paused. Recorded evidence is retained.'}${refreshError ? ' The display could not refresh. Press Refresh to reload the saved state.' : ''}`,
      );
      setFeedbackError(refreshError);
    },
    onError: (error) => {
      setFeedbackError(true);
      setFeedback(
        error instanceof TypeError || error.name === 'TimeoutError'
          ? 'Could not confirm the change. Refresh to check the saved monitoring state.'
          : error.message,
      );
    },
  });
  const restore = useMutation({
    mutationFn: async (change: BulkUndo) => {
      const { project, services, enabled } = change;
      const remaining = new Set(services);
      for (const id of services) {
        const latest = client.getQueryData<Snapshot>(['snapshot']);
        const service = latest?.projects
          .find((item) => item.id === project)
          ?.services.find((item) => item.id === id);
        // A refresh after a failed request can confirm a lost response.
        if (service && (service.enabled !== false) !== enabled) {
          await action(
            '/api/services/' + encodeURIComponent(id) + '/monitoring',
            { enabled },
          );
        }
        remaining.delete(id);
        setUndo(
          remaining.size ? { ...change, services: [...remaining] } : null,
        );
      }
    },
    onSuccess: (_result, { services, enabled, name }) => {
      setUndo(null);
      setFeedbackError(false);
      setFeedback(
        `${enabled ? 'Resumed' : 'Paused'} monitoring again for ${services.length} ${services.length === 1 ? 'service' : 'services'} in ${name}.`,
      );
      feedbackRef.current?.focus();
    },
    onError: () => {
      setFeedbackError(true);
      setFeedback(
        'Could not undo every change. Check the saved monitoring state, then try Undo again.',
      );
    },
    onSettled: () => client.invalidateQueries({ queryKey: ['snapshot'] }),
  });
  const unavailable =
    mutation.isPending ||
    restore.isPending ||
    query.isError ||
    !data?.selection_editable;
  const filtered =
    search.trim() !== '' ||
    provider !== 'all' ||
    (health !== 'all' && tab === 'monitored');
  const monitored = all.filter((service) => service.enabled !== false).length;
  const count = groups.reduce(
    (total, project) => total + project.visible.length,
    0,
  );
  const allCollapsed =
    groups.length > 0 && groups.every((project) => collapsed.has(project.id));
  const selectedProject = projects.find((project) =>
    project.services.some((service) => service.id === selected?.id),
  );
  const current =
    selectedProject?.services.find((service) => service.id === selected?.id) ||
    selected;
  const selectTab = (next: Tab) => {
    setTab(next);
    setPagination({ pageIndex: 0, pageSize: 10 });
    setSelected(null);
  };
  const resetPage = () => {
    setPagination({ pageIndex: 0, pageSize: 10 });
    setSelected(null);
  };
  const closeDetails = () => {
    setSelected(null);
    selectedTrigger.current?.focus();
  };
  const pendingFor = (scope: string, id: string) =>
    mutation.isPending &&
    mutation.variables?.scope === scope &&
    mutation.variables.id === id;
  const toggle = (service: Service) => {
    const projectPending =
      mutation.variables?.scope === 'projects' &&
      projects.some(
        (project) =>
          project.id === mutation.variables?.id &&
          project.services.some((item) => item.id === service.id),
      );
    const pending =
      mutation.isPending &&
      (pendingFor('services', service.id) || projectPending);
    return (
      <Label className="monitoring-switch">
        <Switch
          checked={service.enabled !== false}
          aria-label={`Monitoring for ${service.name}`}
          aria-busy={pending || undefined}
          disabled={unavailable}
          onCheckedChange={(enabled) =>
            mutation.mutate({ scope: 'services', id: service.id, enabled })
          }
        />
        <span className="monitoring-state" aria-hidden="true">
          {pending ? 'Saving…' : service.enabled !== false ? 'On' : 'Paused'}
        </span>
      </Label>
    );
  };
  if (!data) return null;
  return (
    <>
      <section className="panel projects-panel" aria-label="Project monitoring">
        <Tabs
          value={tab}
          onValueChange={(value) => selectTab(value as Tab)}
        >
          <div className="service-tabs-bar">
            <TabsList aria-label="Monitoring status">
              <TabsTrigger value="monitored">
                Monitored <span>{number(monitored)}</span>
              </TabsTrigger>
              <TabsTrigger value="paused">
                Paused <span>{number(all.length - monitored)}</span>
              </TabsTrigger>
            </TabsList>
            <Button
              variant="ghost"
              size="lg"
              disabled={!groups.length}
              onClick={() =>
                setCollapsed((previous) => {
                  const next = new Set(previous);
                  for (const project of groups) {
                    if (allCollapsed) next.delete(project.id);
                    else next.add(project.id);
                  }
                  return next;
                })
              }
            >
              {allCollapsed ? 'Expand all' : 'Collapse all'}
            </Button>
          </div>
          <p className="service-tab-description">
            {tab === 'paused'
              ? 'Checks and alerts are paused for these services. Enable a service to resume them.'
              : 'Paused services are in the Paused tab.'}
          </p>
          <div className="filters service-filters">
            <InputGroup className="search">
              <InputGroupInput
                id="service-search"
                type="search"
                placeholder="Search projects or services…"
                value={search}
                onChange={(event) => {
                  setSearch(event.target.value);
                  resetPage();
                }}
              />
              <InputGroupAddon htmlFor="service-search">
                <Search aria-hidden="true" />
                <span className="sr-only">Search projects or services</span>
              </InputGroupAddon>
            </InputGroup>
            <SelectMenu
              aria-label="Filter by provider"
              value={provider}
              onValueChange={(value) => {
                setProvider(value);
                resetPage();
              }}
              options={[
                { value: 'all', label: 'All providers' },
                ...providers.map((item) => ({ value: item, label: item })),
              ]}
            />
            {tab === 'monitored' ? (
              <SelectMenu
                aria-label="Filter by health"
                value={health}
                onValueChange={(value) => {
                  setHealth(value);
                  resetPage();
                }}
                options={healthOptions}
              />
            ) : null}
          </div>
          {feedback ? (
            <Alert
              ref={feedbackRef}
              tabIndex={-1}
              className="selection-feedback"
              variant={feedbackError ? 'destructive' : 'default'}
              role={feedbackError ? 'alert' : 'status'}
            >
              <AlertDescription>
                <span>{feedback}</span>
                {undo ? (
                  <Button
                    variant="outline"
                    disabled={unavailable}
                    aria-label={`Undo monitoring change for ${undo.name}`}
                    onClick={() => restore.mutate(undo)}
                  >
                    <Undo2 data-icon="inline-start" aria-hidden="true" />
                    {restore.isPending ? 'Undoing…' : 'Undo'}
                  </Button>
                ) : null}
              </AlertDescription>
            </Alert>
          ) : null}
          {query.isError || !data.selection_editable ? (
            <p className="service-tab-description">
              {query.isError
                ? 'Connection lost. Refresh the dashboard before changing monitoring.'
                : 'Monitoring controls are read-only for this workspace.'}
            </p>
          ) : null}
          <div
            className={`services-workspace ${current ? 'has-service-settings' : ''}`}
          >
            <TabsContent value={tab} className="service-list">
              {groups.length ? (
                <Table className="service-management-table">
                  <TableHeader>
                    <TableRow>
                      <TableHead scope="col">Service</TableHead>
                      <TableHead scope="col">Provider</TableHead>
                      <TableHead scope="col">Health</TableHead>
                      <TableHead scope="col">Response</TableHead>
                      <TableHead scope="col">Last checked</TableHead>
                      <TableHead scope="col">Monitoring</TableHead>
                    </TableRow>
                  </TableHeader>
                  {table.getRowModel().rows.map(({ original: project }) => (
                    <Fragment key={project.id}>
                      <TableBody className="project-group">
                        <TableRow className="project-heading-row">
                          <TableCell colSpan={6}>
                            <div className="project-heading">
                              <Button
                                variant="ghost"
                                className="project-disclosure"
                                aria-expanded={!collapsed.has(project.id)}
                                aria-controls={`project-services-${project.id}`}
                                onClick={() =>
                                  setCollapsed((previous) => {
                                    const next = new Set(previous);
                                    if (next.has(project.id))
                                      next.delete(project.id);
                                    else next.add(project.id);
                                    return next;
                                  })
                                }
                              >
                                <ChevronDown
                                  data-icon="inline-start"
                                  aria-hidden="true"
                                />
                                <strong>{project.name}</strong>
                                <span className="project-count">
                                  {project.visible.length} {tab}
                                </span>
                                <span className="project-coverage">
                                  {
                                    project.services.filter(
                                      (service) => service.enabled !== false,
                                    ).length
                                  }{' '}
                                  of {project.services.length} monitored
                                </span>
                              </Button>
                              <Button
                                variant="outline"
                                className="monitoring-button"
                                aria-label={`${tab === 'monitored' ? 'Pause' : 'Enable'} all ${project.services.length} services in ${project.name}`}
                                aria-busy={
                                  pendingFor('projects', project.id) ||
                                  undefined
                                }
                                disabled={unavailable}
                                onClick={() =>
                                  mutation.mutate({
                                    scope: 'projects',
                                    id: project.id,
                                    enabled: tab === 'paused',
                                  })
                                }
                              >
                                {pendingFor('projects', project.id)
                                  ? 'Saving…'
                                  : `${tab === 'monitored' ? 'Pause' : 'Enable'} all ${project.services.length}`}
                              </Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      </TableBody>
                      <TableBody
                        id={`project-services-${project.id}`}
                        hidden={collapsed.has(project.id)}
                      >
                        {project.visible.map((service) => (
                          <TableRow
                            key={service.id}
                            id={`project-services-${project.id}-${service.id}`}
                            className={`managed-service ${service.enabled === false ? 'service-disabled' : ''} ${current?.id === service.id ? 'is-selected' : ''}`}
                          >
                            <TableCell>
                              <div className="service-cell">
                                <Avatar service={service} />
                                <div>
                                  <Button
                                    variant="link"
                                    className="service-button"
                                    aria-label={`Configure ${service.name}`}
                                    aria-describedby={`environment-${service.id}`}
                                    aria-expanded={current?.id === service.id}
                                    aria-controls="service-settings"
                                    onClick={(event) => {
                                      selectedTrigger.current =
                                        event.currentTarget;
                                      setSelected(service);
                                      setTimeout(
                                        () => detailsRef.current?.focus(),
                                        0,
                                      );
                                    }}
                                  >
                                    <span className="service-name">
                                      {service.name}
                                    </span>
                                  </Button>
                                  <span
                                    className="service-sub"
                                    id={`environment-${service.id}`}
                                  >
                                    {service.environment}
                                  </span>
                                </div>
                                <ChevronRight
                                  className="row-arrow"
                                  size={16}
                                  aria-hidden="true"
                                />
                              </div>
                            </TableCell>
                            <TableCell className="provider">
                              {service.provider}
                            </TableCell>
                            <TableCell>
                              <Badge
                                status={serviceHealth(service, fresh)}
                                label={
                                  service.enabled === false
                                    ? 'Paused'
                                    : undefined
                                }
                              />
                            </TableCell>
                            <TableCell
                              className={`latency numeric ${service.latency_ms != null && service.latency_ms > service.threshold_ms ? 'slow' : ''}`}
                            >
                              {service.latency_ms != null ? (
                                <>
                                  {number(service.latency_ms)}{' '}
                                  <span className="inline-unit">ms</span>
                                </>
                              ) : (
                                <span className="muted">No sample</span>
                              )}
                            </TableCell>
                            <TableCell className="time-cell">
                              <Hint
                                label={timestamp(service.checked, data.timezone)}
                              >
                                <span>
                                  {service.enabled === false
                                    ? 'Not scheduled'
                                    : age(service.checked)}
                                </span>
                              </Hint>
                            </TableCell>
                            <TableCell>
                              {toggle(service)}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Fragment>
                  ))}
                </Table>
              ) : (
                <>
                  <Empty
                    title={
                      filtered
                        ? 'No matching services'
                        : tab === 'paused'
                          ? 'No paused services'
                          : 'No monitored services'
                    }
                  >
                    {filtered
                      ? `Try another search or filter, or check ${tab === 'paused' ? 'Monitored' : 'Paused'}.`
                      : tab === 'paused'
                        ? 'Every configured service is monitored.'
                        : all.length
                          ? 'Every configured service is paused. Enable one from Paused to resume checks.'
                          : 'Add a service to the OpsWatch configuration to start monitoring it.'}
                  </Empty>
                  {filtered || all.length ? (
                    <div className="service-empty-action">
                      {filtered ? (
                        <Button
                          variant="outline"
                          onClick={() => {
                            setSearch('');
                            setProvider('all');
                            setHealth('all');
                            resetPage();
                          }}
                        >
                          Clear filters
                        </Button>
                      ) : null}
                      <Button
                        variant="outline"
                        onClick={() =>
                          selectTab(
                            tab === 'monitored' ? 'paused' : 'monitored',
                          )
                        }
                      >
                        View {tab === 'monitored' ? 'Paused' : 'Monitored'}
                      </Button>
                    </div>
                  ) : null}
                </>
              )}
              <div className="service-list-footer">
                <span>
                  {number(count)} {tab} service{count === 1 ? '' : 's'} across{' '}
                  {number(groups.length)} project
                  {groups.length === 1 ? '' : 's'}
                </span>
                {pages > 1 ? (
                  <div
                    className="service-pagination"
                    role="group"
                    aria-label="Project pages"
                  >
                    <Button
                      variant="outline"
                      aria-label="Previous project page"
                      disabled={!table.getCanPreviousPage()}
                      onClick={() => table.previousPage()}
                    >
                      Previous
                    </Button>
                    <span className="numeric">
                      {effectivePagination.pageIndex + 1} / {pages}
                    </span>
                    <Button
                      variant="outline"
                      aria-label="Next project page"
                      disabled={!table.getCanNextPage()}
                      onClick={() => table.nextPage()}
                    >
                      Next
                    </Button>
                  </div>
                ) : null}
              </div>
            </TabsContent>
            {current ? (
              <aside
                id="service-settings"
                ref={detailsRef}
                className="service-settings"
                aria-label="Service details"
                tabIndex={-1}
                onKeyDown={(event) => {
                  if (event.key === 'Escape') closeDetails();
                }}
              >
                <div className="service-settings-heading">
                  <h2>Service details</h2>
                  <Button
                    variant="ghost"
                    size="icon-lg"
                    onClick={closeDetails}
                    aria-label="Close service details"
                  >
                    <X aria-hidden="true" />
                  </Button>
                </div>
                <h3 className="service-settings-title">{current.name}</h3>
                <p className="service-settings-project">
                  {selectedProject?.name} · {current.environment}
                </p>
                <section className="service-setting-section">
                  <div className="service-setting-label">
                    <h3>Monitoring</h3>
                    {toggle(current)}
                  </div>
                  <p>
                    {current.enabled !== false
                      ? "Checks run on this service's configured schedule."
                      : 'Checks, new alerts, and new automatic repairs are paused. Recorded evidence is retained.'}
                  </p>
                  {(current.enabled !== false) !== (tab === 'monitored') ? (
                    <Button
                      variant="ghost"
                      size="lg"
                      onClick={() =>
                        selectTab(
                          current.enabled !== false ? 'monitored' : 'paused',
                        )
                      }
                    >
                      View in{' '}
                      {current.enabled !== false ? 'Monitored' : 'Paused'}
                      <ArrowRight data-icon="inline-end" aria-hidden="true" />
                    </Button>
                  ) : null}
                </section>
                <section className="service-setting-section">
                  <h3>
                    {current.enabled !== false
                      ? 'Recorded health'
                      : 'Monitoring paused'}
                  </h3>
                  <div className="service-settings-status">
                    <Badge
                      status={serviceHealth(current, fresh)}
                      label={current.enabled === false ? 'Paused' : undefined}
                    />
                  </div>
                  <dl className="service-settings-facts">
                    <div>
                      <dt>Provider</dt>
                      <dd>{current.provider}</dd>
                    </div>
                    <div>
                      <dt>Environment</dt>
                      <dd>{current.environment}</dd>
                    </div>
                    <div>
                      <dt>Last checked</dt>
                      <dd>
                        {current.enabled === false
                          ? 'Paused'
                          : age(current.checked)}
                      </dd>
                    </div>
                    <div>
                      <dt>Response</dt>
                      <dd>
                        {current.latency_ms != null
                          ? `${number(current.latency_ms)} ms`
                          : 'No sample'}
                      </dd>
                    </div>
                    {current.enabled !== false ? (
                      <div>
                        <dt>Open incidents</dt>
                        <dd>
                          {current.open_incidents ??
                            data.incidents.filter(
                              (item) =>
                                item.target === current.id &&
                                item.status === 'open',
                            ).length}
                        </dd>
                      </div>
                    ) : null}
                  </dl>
                </section>
                <section className="service-setting-section">
                  <h3>Checks &amp; evidence</h3>
                  <p>
                    {current.enabled !== false
                      ? 'Inspect recorded observations and related incidents.'
                      : 'Enable monitoring to collect current readings. Existing records stay saved.'}
                  </p>
                  <Button
                    variant="outline"
                    onClick={() =>
                      setEvidence({
                        ...current,
                        checks: current.checks.length
                          ? current.checks
                          : selected?.checks || [],
                      })
                    }
                  >
                    View recorded evidence
                    <ArrowRight data-icon="inline-end" aria-hidden="true" />
                  </Button>
                </section>
              </aside>
            ) : null}
          </div>
        </Tabs>
      </section>
      {evidence ? (
        <ServiceEvidence
          service={evidence}
          snapshot={data}
          failed={query.isError}
          onClose={() => setEvidence(null)}
        />
      ) : null}
    </>
  );
}
