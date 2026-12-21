import { Disclosure } from "@/components/disclosure";
import { Badge } from "@/components/ui/badge";
import { ArrowUpRight } from "lucide-react";
import { Markdown } from "./components";
import type { PstackCatalog } from "./model";

// Upstream is compared monthly. Guidance older than this has missed a check.
const REVIEW_AFTER_DAYS = 45;

function commitUrl(catalog: PstackCatalog) {
  try {
    const url = new URL(catalog.repository);
    const [owner, repository] = url.pathname.split("/").filter(Boolean);
    url.pathname = `/${owner}/${repository}/commit/${catalog.revision}`;
    url.search = "";
    url.hash = "";
    return url.toString();
  } catch {
    return catalog.repository;
  }
}

function syncedDaysAgo(catalog: PstackCatalog) {
  const synced = Date.parse(catalog.synced ?? "");
  return Number.isNaN(synced)
    ? null
    : Math.max(0, Math.floor((Date.now() - synced) / 86_400_000));
}

function syncLabel(days: number | null) {
  if (days === null) return "Sync date not recorded";
  if (days === 0) return "Synced today";
  return `Synced ${days} day${days === 1 ? "" : "s"} ago`;
}

export function PstackGuide({ catalog }: { catalog: PstackCatalog }) {
  const adaptation = Array.isArray(catalog.adaptation)
    ? catalog.adaptation
    : [catalog.adaptation];
  const days = syncedDaysAgo(catalog);
  const outdated = days !== null && days > REVIEW_AFTER_DAYS;
  return (
    <Disclosure
      className="panel workflow-reference"
      label={
        <>
          <strong>Agent playbooks</strong>
          <Badge variant="outline">{catalog.playbooks.length} playbooks</Badge>
          <span className={outdated ? "warning" : "muted"}>
            {syncLabel(days)}
            {outdated ? ". Check for updates." : ""}
          </span>
        </>
      }
    >
      <p className="muted workflow-reference-intro">
        The method an agent follows for each kind of question. Code fixes and
        pull request reviews use OpsWatch’s own instructions with your
        preferences instead.
      </p>
      {outdated ? (
        <p className="workflow-reference-intro">
          In the OpsWatch repository, run{" "}
          <code>python3 scripts/update-pstack.py --check</code> to compare this
          text with upstream.
        </p>
      ) : null}
      <ul className="workflow-playbooks">
        {catalog.playbooks.map((playbook) => (
          <li key={playbook.id}>
            <Disclosure
              label={
                <>
                  <strong>{playbook.title}</strong>
                  <span className="muted">{playbook.used_for}</span>
                </>
              }
            >
              <p>{playbook.description}</p>
              <ol>
                {playbook.steps.map((step, index) => (
                  <li key={index}>
                    <Markdown>{step}</Markdown>
                  </li>
                ))}
              </ol>
              <a
                className="studio-inline-link"
                href={playbook.url}
                target="_blank"
                rel="noreferrer noopener"
              >
                Read the full {playbook.title.toLowerCase()} playbook
                <ArrowUpRight size={13} aria-hidden="true" />
              </a>
            </Disclosure>
          </li>
        ))}
      </ul>
      <section className="workflow-principles">
        <h3>Principles every playbook includes</h3>
        <dl>
          {catalog.principles.map((principle) => (
            <div key={principle.id}>
              <dt>
                <a
                  href={principle.url}
                  target="_blank"
                  rel="noreferrer noopener"
                >
                  {principle.title}
                </a>
              </dt>
              <dd>{principle.summary}</dd>
            </div>
          ))}
        </dl>
      </section>
      <footer className="workflow-provenance muted">
        {adaptation.map((text, index) => (
          <p key={index}>{text}</p>
        ))}
        <a
          className="studio-inline-link"
          href={commitUrl(catalog)}
          target="_blank"
          rel="noreferrer noopener"
        >
          Source revision <code>{catalog.revision.slice(0, 10)}</code>,{" "}
          {catalog.license} license
          <ArrowUpRight size={13} aria-hidden="true" />
        </a>
      </footer>
    </Disclosure>
  );
}
