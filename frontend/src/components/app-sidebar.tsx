import { useEffect, useRef, type RefObject } from 'react';
import { Link, useRouterState } from '@tanstack/react-router';
import {
  AlertTriangle,
  Bot,
  ChartNoAxesColumn,
  Database,
  Folder,
  GitPullRequest,
  House,
  Menu,
  MessageSquare,
  Settings2,
} from 'lucide-react';
import { age, number } from '../components';
import { BrandSymbol } from '../brand';
import { Button } from './ui/button';
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarSeparator,
  useSidebar,
} from './ui/sidebar';

const monitoring = [
  { to: '/', label: 'Overview', icon: House },
  { to: '/projects', label: 'Projects', icon: Folder },
  { to: '/incidents', label: 'Incidents', icon: AlertTriangle },
  { to: '/agents', label: 'Agent work', icon: Bot },
  { to: '/reviews', label: 'Agent reviews', icon: GitPullRequest },
  { to: '/queries', label: 'Database queries', icon: Database },
] as const;
const studio = [
  { to: '/studio', label: 'Agent Studio', icon: MessageSquare },
  { to: '/reports', label: 'Reports', icon: ChartNoAxesColumn },
  { to: '/workflow', label: 'Workflow', icon: Settings2 },
] as const;

export const navigation = [...monitoring, ...studio];
type Destination = (typeof navigation)[number];
export type NavigationCounts = Partial<
  Record<Destination['to'], number | undefined>
>;

function NavigationGroup({
  items,
  counts,
  onNavigate,
}: {
  readonly items: readonly Destination[];
  readonly counts: NavigationCounts;
  readonly onNavigate: () => void;
}) {
  const path = useRouterState({ select: (state) => state.location.pathname });
  const { isMobile, setOpenMobile } = useSidebar();
  return (
    <SidebarGroup>
      <SidebarGroupContent>
        <SidebarMenu>
          {items.map(({ to, label, icon: Icon }) => {
            const count = counts[to];
            return (
              <SidebarMenuItem key={to}>
                <SidebarMenuButton
                  asChild
                  isActive={path === to}
                  // A hidden tooltip would take the Escape meant for the sheet.
                  tooltip={isMobile ? undefined : label}
                >
                  <Link
                    to={to}
                    activeOptions={{ exact: true, includeSearch: false }}
                    onClick={() => {
                      onNavigate();
                      setOpenMobile(false);
                    }}
                  >
                    <Icon aria-hidden="true" />
                    <span>{label}</span>
                  </Link>
                </SidebarMenuButton>
                {count ? (
                  <SidebarMenuBadge aria-hidden="true">
                    {number(count)}
                  </SidebarMenuBadge>
                ) : null}
              </SidebarMenuItem>
            );
          })}
        </SidebarMenu>
      </SidebarGroupContent>
    </SidebarGroup>
  );
}

function Navigation({
  counts,
  onNavigate,
}: {
  readonly counts: NavigationCounts;
  readonly onNavigate: () => void;
}) {
  const nav = useRef<HTMLElement>(null);
  const { isMobile } = useSidebar();
  useEffect(() => {
    // The mobile sheet mounts this each time it opens. Start on the current page.
    if (!isMobile) return;
    const current = nav.current?.querySelector<HTMLElement>(
      '[aria-current="page"]',
    );
    (current ?? nav.current?.querySelector('a'))?.focus();
  }, [isMobile]);
  return (
    <nav ref={nav} id="navigation" aria-label="Main navigation">
      <NavigationGroup
        items={monitoring}
        counts={counts}
        onNavigate={onNavigate}
      />
      <SidebarSeparator />
      <NavigationGroup items={studio} counts={counts} onNavigate={onNavigate} />
    </nav>
  );
}

export function AppSidebar({
  counts,
  fresh,
  status,
  lastCycle,
  onNavigate,
}: {
  readonly counts: NavigationCounts;
  readonly onNavigate: () => void;
  readonly fresh: boolean;
  readonly status: string;
  readonly lastCycle?: number | null;
}) {
  return (
    <Sidebar collapsible="icon" aria-label="Workspace">
      <SidebarHeader>
        <Link className="brand" to="/" aria-label="OpsWatch overview">
          <BrandSymbol />
          <span>OpsWatch</span>
        </Link>
        <p className="workspace">Personal monitoring</p>
      </SidebarHeader>
      <SidebarContent>
        <Navigation counts={counts} onNavigate={onNavigate} />
      </SidebarContent>
      <SidebarFooter>
        <SidebarSeparator />
        <div className="local-label">
          <span className={fresh ? 'dot healthy' : 'dot warning'} />
          {status}
        </div>
        <p>
          {lastCycle
            ? 'Last cycle ' + age(lastCycle)
            : 'Waiting for the first cycle'}
        </p>
      </SidebarFooter>
    </Sidebar>
  );
}

export function MenuButton({
  main,
  navigated,
}: {
  readonly main: RefObject<HTMLElement | null>;
  readonly navigated: RefObject<boolean>;
}) {
  const { openMobile, setOpenMobile } = useSidebar();
  const button = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (openMobile) {
      opened.current = true;
      navigated.current = false;
      return;
    }
    if (!opened.current) return;
    opened.current = false;
    // The sheet has no trigger of its own, so return focus after it unmounts.
    const target = navigated.current ? main : button;
    const timer = setTimeout(() => target.current?.focus());
    return () => clearTimeout(timer);
  }, [openMobile, main, navigated]);
  return (
    <Button
      ref={button}
      size="icon-lg"
      variant="ghost"
      className="md:hidden"
      aria-haspopup="dialog"
      aria-expanded={openMobile}
      aria-label="Open menu"
      onClick={() => setOpenMobile(true)}
    >
      <Menu aria-hidden="true" />
    </Button>
  );
}
