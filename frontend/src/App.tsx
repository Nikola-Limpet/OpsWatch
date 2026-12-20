import { useEffect, useRef, useState } from 'react';
import {
  createRootRoute,
  createRoute,
  createRouter,
  lazyRouteComponent,
  Link,
  Outlet,
  RouterProvider,
  useRouter,
  useRouterState,
} from '@tanstack/react-router';
import type { RouterHistory } from '@tanstack/react-router';
import { useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  Bot,
  ChartNoAxesColumn,
  Database,
  Folder,
  House,
  Menu,
  MessageSquare,
  Moon,
  RefreshCw,
  Settings2,
  Sun,
  X,
} from 'lucide-react';
import { useSnapshot } from './api';
import { age, number, timestamp } from './components';
import { BrandSymbol, Mascot } from './brand';
import {
  healthFor,
  HealthNotice,
  HealthStrip,
} from './components/monitoring-summary';
import { PageActions } from './components/page-actions';
import { Alert, AlertDescription } from './components/ui/alert';
import { Badge } from './components/ui/badge';
import { Button } from './components/ui/button';
import { Separator } from './components/ui/separator';
import {
  Empty,
  EmptyHeader,
  EmptyTitle,
  EmptyDescription,
  EmptyContent,
} from './components/ui/empty';
import { Spinner } from './components/ui/spinner';
import { cn } from './lib/utils';
import {
  IncidentsPage,
  OverviewPage,
  ProjectsPage,
  QueriesPage,
  RepairsPage,
} from './features/monitoring/pages';

const navigation = [
  { to: '/', label: 'Overview', icon: House },
  { to: '/projects', label: 'Projects', icon: Folder },
  { to: '/incidents', label: 'Incidents', icon: AlertTriangle },
  { to: '/agents', label: 'Agent work', icon: Bot },
  { to: '/queries', label: 'Database queries', icon: Database },
  { to: '/studio', label: 'Agent Studio', icon: MessageSquare },
  { to: '/reports', label: 'Reports', icon: ChartNoAxesColumn },
  { to: '/workflow', label: 'Workflow', icon: Settings2 },
] as const;

function ThemeToggle() {
  const [dark, setDark] = useState(() =>
    document.documentElement.classList.contains('dark'),
  );
  const label = dark ? 'Switch to light mode' : 'Switch to dark mode';
  function changeTheme() {
    document.documentElement.classList.toggle('dark', !dark);
    try {
      localStorage.setItem('opswatch-theme', dark ? 'light' : 'dark');
    } catch {
      /* Storage is optional in private browsing. */
    }
    setDark(!dark);
  }
  return (
    <Button
      variant="ghost"
      size="icon-lg"
      onClick={changeTheme}
      aria-label={label}
      title={label}
    >
      {dark ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
    </Button>
  );
}

function monitorLabel(status: string | undefined, disconnected: boolean) {
  if (disconnected) return 'Dashboard disconnected';
  if (!status) return 'Connecting';
  if (status === 'running') return 'Local monitor online';
  if (status === 'stale') return 'Monitor data is stale';
  return 'Monitor not started';
}

function Shell() {
  const path = useRouterState({ select: (state) => state.location.pathname });
  const page = navigation.find((item) => item.to === path);
  const studio = ['/studio', '/reports', '/workflow'].includes(path);
  const query = useSnapshot();
  const client = useQueryClient();
  const data = query.data;
  const health = data ? healthFor(data, query.isError) : null;
  const [menuOpen, setMenuOpen] = useState(false);
  const [lateConfirmation, setLateConfirmation] = useState(false);
  useEffect(() => {
    function confirmed() {
      setLateConfirmation(true);
    }
    window.addEventListener('opswatch:late-confirmation', confirmed);
    return () => window.removeEventListener('opswatch:late-confirmation', confirmed);
  }, []);
  const [actionTarget, setActionTarget] = useState<HTMLDivElement | null>(null);
  const menuButton = useRef<HTMLButtonElement>(null);
  const main = useRef<HTMLElement>(null);
  const nav = useRef<HTMLElement>(null);
  const monitorState = monitorLabel(data?.monitor.status, query.isError);
  const updateLabel = query.isError ? 'Last received ' : 'Updated ';
  useEffect(() => {
    document.title = 'OpsWatch · ' + (page?.label ?? 'Page not found');
    setMenuOpen(false);
  }, [page]);
  useEffect(() => {
    if (!menuOpen) return;
    const current = nav.current?.querySelector<HTMLElement>(
      '[aria-current="page"]',
    );
    (current ?? nav.current?.querySelector('a'))?.focus();
    function dismiss(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        setMenuOpen(false);
        menuButton.current?.focus();
      }
    }
    function outside(event: Event) {
      const target = event.target as Node;
      if (
        !nav.current?.contains(target) &&
        !menuButton.current?.contains(target)
      )
        setMenuOpen(false);
    }
    document.addEventListener('keydown', dismiss);
    document.addEventListener('pointerdown', outside);
    document.addEventListener('focusin', outside);
    return () => {
      document.removeEventListener('keydown', dismiss);
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('focusin', outside);
    };
  }, [menuOpen]);
  const refresh = () => {
    void client.invalidateQueries();
  };
  const counts: Partial<
    Record<(typeof navigation)[number]['to'], number | undefined>
  > = {
    '/projects': data?.projects.length,
    '/incidents': data?.summary.open_incidents,
    '/agents': health
      ? health.active + health.review + health.blocked
      : undefined,
  };
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to dashboard
      </a>
      <div
        className={cn(
          'app-shell',
          studio && 'studio-shell',
          path === '/incidents' && 'incident-shell',
        )}
      >
        <aside className="sidebar" data-open={menuOpen} aria-label="Workspace">
          <Link className="brand" to="/" aria-label="OpsWatch overview">
            <BrandSymbol />
            <span>OpsWatch</span>
          </Link>
          <p className="workspace">Personal monitoring</p>
          <nav ref={nav} id="navigation" aria-label="Main navigation">
            {navigation.map(({ to, label, icon: Icon }) => {
              const count = counts[to];
              return (
                <Link
                  key={to}
                  to={to}
                  className={cn(
                    'nav-link',
                    to === '/studio' && 'nav-section-start',
                  )}
                  activeProps={{ className: 'active', 'aria-current': 'page' }}
                  activeOptions={{ exact: true, includeSearch: false }}
                  onClick={() => {
                    if (menuOpen) {
                      setMenuOpen(false);
                      main.current?.focus();
                    }
                  }}
                >
                  <Icon aria-hidden="true" size={17} />
                  <span className="nav-label">{label}</span>
                  {count != null && count > 0 ? (
                    <span className="nav-count" aria-hidden="true">
                      {number(count)}
                    </span>
                  ) : null}
                </Link>
              );
            })}
          </nav>
          <div className="sidebar-bottom">
            <Separator />
            <div className="local-label">
              <span className={health?.fresh ? 'dot healthy' : 'dot warning'} />
              {monitorState}
            </div>
            <p>
              {data?.monitor.last_cycle
                ? 'Last cycle ' + age(data.monitor.last_cycle)
                : 'Waiting for the first cycle'}
            </p>
          </div>
        </aside>
        <main id="main" ref={main} tabIndex={-1}>
          <header className="page-header">
            <Button
              ref={menuButton}
              size="icon-lg"
              variant="ghost"
              className="menu-trigger"
              aria-expanded={menuOpen}
              aria-controls="navigation"
              aria-label={menuOpen ? 'Close menu' : 'Open menu'}
              onClick={() => setMenuOpen((v) => !v)}
            >
              {menuOpen ? (
                <X aria-hidden="true" />
              ) : (
                <Menu aria-hidden="true" />
              )}
            </Button>
            <BrandSymbol size={22} />
            {page ? <h1>{page.label}</h1> : null}
            {path === '/incidents' && data ? (
              <Badge variant="secondary" className="open-count">
                {number(data.summary.open_incidents)} open
              </Badge>
            ) : null}
            <div className="header-actions">
              {studio ? (
                <div className="page-actions" ref={setActionTarget} />
              ) : null}
              <span
                className="updated"
                title={
                  data ? timestamp(data.generated_at, data.timezone) : undefined
                }
              >
                {data
                  ? updateLabel + age(data.generated_at)
                  : 'Waiting for data'}
              </span>
              <Button
                variant="outline"
                size="lg"
                disabled={query.isFetching}
                onClick={refresh}
                aria-label={studio ? 'Refresh workspace' : 'Refresh'}
                title="Refresh"
              >
                {query.isFetching ? (
                  <Spinner data-icon="inline-start" aria-hidden="true" />
                ) : (
                  <RefreshCw data-icon="inline-start" aria-hidden="true" />
                )}
                <span>Refresh</span>
              </Button>
              <ThemeToggle />
            </div>
          </header>
          {lateConfirmation ? (
            <Alert role="status">
              <AlertDescription className="flex items-center justify-between gap-2">
                Your computer confirmed the request late. It was saved once.
                <Button size="sm" variant="outline" onClick={() => setLateConfirmation(false)}>
                  Dismiss
                </Button>
              </AlertDescription>
            </Alert>
          ) : null}
          {data?.monitor.restart_required ? (
            <Alert>
              <AlertTriangle aria-hidden="true" />
              <AlertDescription>
                Some saved monitoring settings are not active. Check the configuration and restart the
                local monitor before relying on changed services.
              </AlertDescription>
            </Alert>
          ) : null}
          {data?.automation?.telegram_unavailable ? (
            <Alert>
              <AlertTriangle aria-hidden="true" />
              <AlertDescription>
                Telegram commands are unavailable. OpsWatch will retry the connection while monitoring continues.
              </AlertDescription>
            </Alert>
          ) : null}
          {query.isError && !data ? (
            <div className="connection-empty">
              <Mascot pose="disconnected" />
              <Alert variant="destructive" role="alert">
                <AlertTriangle aria-hidden="true" />
                <AlertDescription>
                  Unable to read the monitor. Check that the local dashboard is
                  running, then refresh.
                  <Button variant="outline" onClick={refresh}>
                    Try again
                  </Button>
                </AlertDescription>
              </Alert>
            </div>
          ) : null}
          {!studio && query.isPending ? (
            <div className="loading" role="status">
              <Mascot pose="waiting" size={96} />
              Connecting to your local monitor…
            </div>
          ) : null}
          {!studio && data && health ? (
            <>
              <HealthStrip
                data={data}
                health={health}
                showServices={path === '/incidents'}
              />
              <HealthNotice data={data} failed={query.isError} />
            </>
          ) : null}
          {data || studio ? (
            <PageActions.Provider value={actionTarget}>
              <Outlet />
            </PageActions.Provider>
          ) : null}
          <footer className="page-footer">
            <span>
              <BrandSymbol size={14} />
              OpsWatch
            </span>
            <span className="footer-meta">
              <a
                href="/assets/THIRD-PARTY-LICENSES.txt"
                target="_blank"
                rel="noopener noreferrer"
              >
                Open-source licenses
              </a>
              <span>{data?.timezone.replaceAll('_', ' ')}</span>
            </span>
          </footer>
        </main>
      </div>
    </>
  );
}
const rootRoute = createRootRoute({
  component: Shell,
  notFoundComponent: () => (
    <Empty>
      <EmptyHeader>
        <Mascot pose="investigating" />
        <EmptyTitle>
          <h1>Page not found</h1>
        </EmptyTitle>
        <EmptyDescription>
          This page is not part of your OpsWatch workspace.
        </EmptyDescription>
      </EmptyHeader>
      <EmptyContent>
        <Button asChild>
          <Link to="/">Back to Overview</Link>
        </Button>
      </EmptyContent>
    </Empty>
  ),
  errorComponent: ({ error, reset }) => (
    <Alert variant="destructive" role="alert">
      <AlertTriangle aria-hidden="true" />
      <AlertDescription>
        {error instanceof Error
          ? error.message
          : 'This page could not be loaded.'}
        <Button variant="outline" onClick={reset}>
          Try again
        </Button>
      </AlertDescription>
    </Alert>
  ),
});

const overviewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: OverviewPage,
});
const projectsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects',
  component: ProjectsPage,
});
const incidentsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/incidents',
  validateSearch: (search: Record<string, unknown>): { ref?: string } =>
    typeof search.ref === 'string' && /^OW-\d{1,17}$/.test(search.ref)
      ? { ref: search.ref }
      : {},
  component: function IncidentRoute() {
    const { ref } = incidentsRoute.useSearch();
    const navigate = incidentsRoute.useNavigate();
    const router = useRouter();
    const fromQueue = useRef(false);
    return (
      <IncidentsPage
        initialRef={ref}
        onChangeRef={(next, back) => {
          if (back && fromQueue.current && ref) {
            fromQueue.current = false;
            router.history.back();
            return;
          }
          if (!ref && next) fromQueue.current = true;
          if (!next) fromQueue.current = false;
          void navigate({
            search: next ? { ref: next } : {},
            replace: Boolean(ref),
            resetScroll: false,
          });
        }}
      />
    );
  },
});
const agentsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/agents',
  component: RepairsPage,
});
const queriesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/queries',
  component: QueriesPage,
});
const studioRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/studio',
  component: lazyRouteComponent(
    () => import('./features/studio/pages'),
    'StudioPage',
  ),
});
const reportsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/reports',
  component: lazyRouteComponent(
    () => import('./features/studio/pages'),
    'ReportsPage',
  ),
});
const workflowRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/workflow',
  component: lazyRouteComponent(
    () => import('./features/studio/pages'),
    'WorkflowPage',
  ),
});
const routeTree = rootRoute.addChildren([
  overviewRoute,
  projectsRoute,
  incidentsRoute,
  agentsRoute,
  queriesRoute,
  studioRoute,
  reportsRoute,
  workflowRoute,
]);
export function createAppRouter(history?: RouterHistory) {
  return createRouter({
    routeTree,
    history,
    defaultPreload: 'intent',
    scrollRestoration: true,
  });
}
export function App({
  router,
}: {
  router: ReturnType<typeof createAppRouter>;
}) {
  return <RouterProvider router={router} />;
}
declare module '@tanstack/react-router' {
  interface Register {
    router: ReturnType<typeof createAppRouter>;
  }
}

export function redirectLegacyHash() {
  const legacy: Record<string, string> = {
    overview: '/',
    services: '/projects',
    projects: '/projects',
    incidents: '/incidents',
    agents: '/agents',
    queries: '/queries',
    studio: '/studio',
    reports: '/reports',
    workflow: '/workflow',
  };
  const destination = legacy[window.location.hash.slice(1)];
  if (destination)
    window.history.replaceState(
      window.history.state,
      '',
      destination + window.location.search,
    );
}
