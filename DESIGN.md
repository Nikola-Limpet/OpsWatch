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
  Findings and proposals share one severity scale: critical and high are red,
  medium is amber and low stays neutral. A finished scan is green only when it
  found nothing. Inline warnings use a tinted `.callout`, never a one-sided border.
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
  Its footer holds System Readiness: one status dot with the monitor, repair, review and
  Studio worker heartbeats behind it, and the command that starts a missing worker.
- `AppLink` for links between dashboard pages, so navigation keeps the query cache and
  drafts. It falls back to a plain link when a test renders a page without the router.
- `CopyButton` and `CopyableCode` for commands, IDs and commit SHAs, and `CodeBlock` for
  SQL, JSON and traces. Code keeps its lines and scrolls unless the reader wraps it.
- For a control that must explain why it is unavailable, use `aria-disabled` with a
  `Hint`, or point `aria-describedby` at a one-line notice beside the form.

Body text is 14px with a 1.55 line height. Metadata is 12-13px and badges 11px. Keep prose
within 72ch: 1.6 line height for summaries, findings and tasks, and 1.7 for Studio chat and
reports. Normal text wraps at spaces. Only code, paths and IDs break anywhere. Spacing sits on
a 4px grid. Every panel header, filter bar, form and table row starts on the `--panel-x`
rail: 16px, or 12px below 760px.

Local and relay pages each receive a fresh style nonce for Radix scroll locks and select
viewports. Pass it to any new component that creates a style element. Keep inline scripts
blocked and verify the production policy with `npm run smoke --prefix frontend`.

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
- In Projects, keep the Monitored and Paused tabs, search, filters, pagination,
  and service details. State the scope of project actions. Per-service controls
  affect one row. After **Pause all** or **Enable all**, offer **Undo**. It restores
  only the services that the bulk change altered. Paused services remain available
  for restoration. Show **Clear filters** only while a filter hides services.
- On small screens pin only the incident action buttons. Policy notes and worker
  warnings scroll with the evidence. Show evidence as labelled rows with the exact
  payload behind **Raw JSON**.
- In Agent reviews, keep the open tab, repository and scan in the URL. Collapse
  **Review a pull request** once reviews exist, unless a link prepared one. With two
  or more scanned repositories, rank them by critical and high findings above the
  selected scan.

## Agent Studio

Use adjacent session, conversation, and application context panels on wide screens.
Keep the selected scope, evidence sources, coverage gaps, preference revision, and
pinned pstack source inspectable. Distinguish an empty source from a missing count.
Show pending, failed, interrupted, and cancelled work explicitly. Role, scope and
playbook belong to **New session**, never to the open conversation. Archiving offers
**Undo** and keeps the messages. Reports are saved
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
