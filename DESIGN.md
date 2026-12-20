# OpsWatch interface

OpsWatch is a personal monitoring and repair dashboard. An operator should be able
to see what needs attention, inspect the original evidence, and choose an action
without losing the incident queue.

## Theme and components

The React interface uses shadcn/ui with the [Mira preset](https://ui.shadcn.com/create?preset=b50wJmoGe).
Use the same compact left navigation across all eight routes. On the Incidents
page, show the searchable queue beside the selected incident's evidence on
wide screens. Keep the measured health, collection coverage and repair worker
status visible above the queue.

- Use the preset's zinc surfaces, purple actions, subtle menus, Lucide icons, and
  0.625rem base radius. Keep selection quiet and reserve solid purple for the main action.
- Serve variable DM Sans locally. Use Geist Mono for incident IDs, SQL, commands,
  and evidence. Align numeric measurements with tabular figures.
- Light is the first-visit theme. The header switch stores only the chosen light
  or dark appearance in `opswatch-theme`. Both modes use the same layout.
- Use semantic status colors with text. Green means healthy or recovered, amber
  means a warning or unverified signal, and red marks a critical incident.
  Use threshold colors consistently in tables and charts. Each response bar is
  a recorded sample. The dashboard does not infer uptime or historical trends.
- Preserve the blue open-ring symbol with its mint signal dash in navigation,
  the footer, assistant messages, and the favicon. Kip's poses accompany agent,
  waiting, and report states. Service health always comes from a measurement.
  The shared artwork lives in `frontend/src/assets/brand` and `frontend/src/brand.tsx`.

Preset variables and Tailwind sources live in `frontend/src/theme.css`. Use the
registry components in `frontend/src/components/ui`, shared semantic colors and
navigation in `frontend/src/styles.css`, and page layouts in
`frontend/src/monitoring.css` and `frontend/src/studio.css`.

To reapply the preset from `frontend/`, run the following command and review the
resulting diff. Preserve the explicit Tailwind sources and keep the npm lockfile
in sync with CI.

```sh
bunx --bun shadcn@latest apply --preset b50wJmoGe
```

Build every control from `frontend/src/components/ui`. Do not use native `select`,
`details`, `dialog`, `progress`, date inputs or `title` tooltips: the browser draws
them outside the theme. Use these wrappers for common cases:

- `SelectMenu` for choosing one option. Use a named value such as `all` for "no filter",
  because Radix Select does not accept an empty value.
- `Disclosure` for inline evidence and SQL, `Hint` for tooltips, and `DateTimeField`
  for a date with a time.
- `AppSidebar` for navigation. It becomes an icon rail below 1080px and a sheet on phones.

The content security policy blocks the style tags that Radix adds at runtime. Keep the
scroll lock and select scrollbar rules in `styles.css`.

## Monitoring and repair

- Keep observed health, collection coverage, and the repair worker's heartbeat
  distinct. Mark unavailable readings as unverified. A collection gap alone
  does not establish an outage. A stale snapshot cannot authorize a new fix.
- Keep every open incident reachable, even when the most recent 200 resolved
  records exclude it. Group collection errors only when the provider, known
  account, and error match. Preserve individual service evidence within a group.
- Keep Open, Agent active, History, and search above the queue. Support direct
  links such as `/incidents?ref=OW-1042`. Distinguish original failure evidence
  from recovery observations. Explain missing evidence explicitly.
- Keep Investigate and Start fix visible as the evidence scrolls. A repair
  requires a fresh snapshot, a valid mapping, and failure evidence. Prevent
  overlapping requests for the same incident. Agent work shows recorded job
  progress, outcomes, and review links. A validated fix opens a draft pull request.
  Starting a fix never merges or deploys it.
- In Projects, keep the Monitored and Inactive tabs, search, filters, pagination,
  and service details. State the scope of project actions. Per-service controls
  affect one row. Paused services remain available for restoration.

## Agent Studio

Use adjacent session, conversation, and application context panels on wide screens.
Keep the selected scope, evidence sources, coverage gaps, preference revision, and
pinned pstack source inspectable. Distinguish an empty source from a missing count.
Show pending, failed, interrupted, and cancelled work explicitly. Reports are saved
documents. Improvement runs produce proposals for the owner to review in Workflow.

Workflow leads with recorded state. Its six stages count decisions waiting for the owner,
and the list below offers one action per decision. Derive both from the shared work
status helpers so they agree with the navigation counts. Keep preferences and playbooks
collapsed below the work. Never describe a stage as clear while the monitor is stale.

## Interaction and verification

At widths below 1080px show the incident queue or the detail with a clear return
action. Restore the search, focus, and queue position on return. At widths below
760px provide a keyboard-accessible menu, stack monitoring facts, and keep wide
tables and logs within their own scroll areas. Preserve full evidence, keyboard
focus indicators, touch targets, reduced motion, and 4.5:1 text contrast.

TanStack manages navigation and server state. FastAPI injects the CSRF token and
serves the compiled application. Keep fonts, illustrations, and styles local.
Exercise light and dark modes with fresh, stale, empty, and long evidence. Run the
frontend tests and build before the backend suite so local and cloud packaging
tests check the same assets.
