import { useEffect, useRef, useState, type CSSProperties } from 'react';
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
  Moon,
  RefreshCw,
  Sun,
} from 'lucide-react';
import { useSnapshot } from './api';
import { reviewDeliveryFailures, reviewWork, scanWork } from './features/monitoring/work-status';
import { age, number, timestamp } from './components';
import { BrandSymbol, Mascot } from './brand';
import {
  healthFor,
  HealthNotice,
  HealthStrip,
} from './components/monitoring-summary';
import {
  AppSidebar,
  MenuButton,
  navigation,
  type NavigationCounts,
} from './components/app-sidebar';
import { Hint } from './components/hint';
import { PageActions } from './components/page-actions';
import { Timezone } from './components/timezone';
import { Alert, AlertDescription } from './components/ui/alert';
import { Badge } from './components/ui/badge';
import { Button } from './components/ui/button';
import { SidebarInset, SidebarProvider } from './components/ui/sidebar';
import { TooltipProvider } from './components/ui/tooltip';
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
  ReviewsPage,
} from './features/monitoring/pages';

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
    <Hint label={label}>
      <Button
        variant="ghost"
        size="icon-lg"
        onClick={changeTheme}
        aria-label={label}
      >
        {dark ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
      </Button>
    </Hint>
  );
}

const wideScreen = '(min-width: 1080px)';

/** Shows labels on wide screens and an icon rail on medium ones. */
function useSidebarOpen() {
  const [open, setOpen] = useState(
    () => window.matchMedia(wideScreen).matches,
  );
  useEffect(() => {
    const query = window.matchMedia(wideScreen);
    const change = () => setOpen(query.matches);
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);
  return [open, setOpen] as const;
}

function Shell() {
  const path = useRouterState({ select: (state) => state.location.pathname });
  const page = navigation.find((item) => item.to === path);
  const studio = ['/studio', '/reports', '/workflow'].includes(path);
  const query = useSnapshot();
  const client = useQueryClient();
  const data = query.data;
  const health = data ? healthFor(data, query.isError) : null;
  const [sidebarOpen, setSidebarOpen] = useSidebarOpen();
  const [lateConfirmation, setLateConfirmation] = useState(false);
  useEffect(() => {
    function confirmed() {
      setLateConfirmation(true);
    }
    window.addEventListener('opswatch:late-confirmation', confirmed);
    return () => window.removeEventListener('opswatch:late-confirmation', confirmed);
  }, []);
  const [actionTarget, setActionTarget] = useState<HTMLDivElement | null>(null);
  const main = useRef<HTMLElement>(null);
  const navigated = useRef(false);
  const updateLabel = query.isError ? 'Last received ' : 'Updated ';
  useEffect(() => {
    document.title = 'OpsWatch · ' + (page?.label ?? 'Page not found');
  }, [page]);
  const refresh = () => {
    void client.invalidateQueries();
  };
  const counts: NavigationCounts = {
    '/projects': data?.projects.length,
    '/incidents': data?.summary.open_incidents,
    '/reviews': data
      ? reviewWork(data).filter((item) => item.active || item.attention).length +
        reviewDeliveryFailures(data).omitted + scanWork(data).length
      : undefined,
    '/agents': health
      ? health.active + health.review + health.blocked
      : undefined,
  };
  return (
    <Timezone.Provider value={data?.timezone}>
      <a className="skip-link" href="#main">
        Skip to dashboard
      </a>
      <SidebarProvider
        open={sidebarOpen}
        onOpenChange={setSidebarOpen}
        style={{ '--sidebar-width': '13rem' } as CSSProperties}
        className={cn(
          'app-shell',
          studio && 'studio-shell',
          path === '/incidents' && 'incident-shell',
        )}
      >
        <AppSidebar
          counts={counts}
          data={data}
          failed={query.isError}
          onNavigate={() => {
            navigated.current = true;
          }}
        />
        <SidebarInset id="main" ref={main} tabIndex={-1}>
          <header className="page-header">
            <MenuButton main={main} navigated={navigated} />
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
              <Hint
                label={
                  data?.generated_at
                    ? timestamp(data.generated_at, data.timezone)
                    : undefined
                }
              >
                <span className="updated">
                  {data?.generated_at
                    ? updateLabel + age(data.generated_at)
                    : 'Waiting for data'}
                </span>
              </Hint>
              <Button
                variant="outline"
                size="lg"
                className="transition-colors disabled:opacity-75"
                disabled={query.isFetching}
                onClick={refresh}
                aria-label={studio ? 'Refresh workspace' : 'Refresh'}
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
              {path !== '/reviews' && path !== '/queries' ? (
                <HealthStrip
                  data={data}
                  health={health}
                  showServices={path === '/incidents'}
                />
              ) : null}
              {path !== '/reviews' || query.isError ? (
                <HealthNotice data={data} failed={query.isError} />
              ) : null}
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
        </SidebarInset>
      </SidebarProvider>
    </Timezone.Provider>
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
type ReviewSearch = {
  readonly tab?: 'security';
  readonly repository?: string;
  readonly number?: number;
  readonly scan?: string;
};
const reviewsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/reviews',
  // Every key is returned. The router keeps raw values that this leaves out.
  validateSearch: (search: Record<string, unknown>): ReviewSearch => {
    const repository =
      typeof search.repository === 'string' && search.repository
        ? search.repository
        : undefined;
    const number =
      repository && /^[1-9]\d{0,8}$/.test(String(search.number))
        ? Number(search.number)
        : undefined;
    const scan =
      repository &&
      typeof search.scan === 'string' &&
      /^SC-\d{4,18}$/.test(search.scan)
        ? search.scan
        : undefined;
    const tab = search.tab === 'security' || scan ? 'security' : undefined;
    return {
      tab,
      repository: tab || number ? repository : undefined,
      number: scan ? undefined : number,
      scan,
    };
  },
  component: function ReviewsRoute() {
    const { tab, repository, number, scan } = reviewsRoute.useSearch();
    const navigate = reviewsRoute.useNavigate();
    const show = (search: ReviewSearch) =>
      void navigate({ search, replace: true, resetScroll: false });
    return (
      <ReviewsPage
        tab={tab ?? 'reviews'}
        initialRepository={repository}
        initialNumber={number}
        initialScan={scan}
        onTabChange={(next) =>
          show(
            next === 'security'
              ? { tab: next, repository, number }
              : number
                ? { repository, number }
                : {},
          )
        }
        onScanChange={(nextRepository, nextScan) =>
          show({ tab: 'security', repository: nextRepository, scan: nextScan })
        }
      />
    );
  },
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
  reviewsRoute,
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
  return (
    <TooltipProvider delayDuration={300}>
      <RouterProvider router={router} />
    </TooltipProvider>
  );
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
    reviews: '/reviews',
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
