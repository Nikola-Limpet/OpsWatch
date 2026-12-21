import type { ReactNode } from 'react';
import { CodeBlock } from '@/components/code-block';
import { CopyButton } from '@/components/copy-button';
import { Disclosure } from '@/components/disclosure';
import { number, timestamp } from '../../components';

// The order an operator reads a failure in: what failed, where, then who.
const labels: Record<string, string> = {
  http_status: 'HTTP status',
  status: 'HTTP status',
  state: 'Deployment',
  mitigation: 'Edge protection',
  latency_ms: 'Latency',
  threshold_ms: 'Threshold',
  interval_mean_ms: 'Query average',
  interval_total_ms: 'Total query time',
  interval_calls: 'Calls in interval',
  error: 'Error',
  message: 'Message',
  exception: 'Exception',
  reason: 'Reason',
  path: 'Path',
  url: 'URL',
  culprit: 'Location',
  level: 'Level',
  client_ip: 'Client IP',
  requests: 'Probe requests',
  distinct_probe_paths: 'Probe paths',
  window_seconds: 'Detection window',
  first_request: 'First request',
  last_request: 'Last request',
  count: 'Reported events',
  shortId: 'Sentry issue',
  firstSeen: 'First seen',
  lastSeen: 'Last seen',
  observed_at: 'Observed',
  timestamp: 'Logged',
  deployment_id: 'Deployment ID',
  request_id: 'Request ID',
  query: 'Query',
  stacktrace: 'Stack trace',
};
const order = Object.keys(labels);
const times = ['first_request', 'last_request', 'observed_at', 'timestamp'];
const blocks = ['query', 'stacktrace'];
const identifiers = [
  'path', 'url', 'culprit', 'client_ip', 'shortId', 'deployment_id',
  'request_id', 'distinct_probe_paths', 'query_id',
];

function labelFor(key: string, value: unknown) {
  // Railway and Vercel report a deployment state under the same key as HTTP.
  if (key === 'status' && typeof value === 'string') return 'Deployment';
  if (labels[key]) return labels[key];
  const words = key.replaceAll('_', ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function scalar(key: string, value: string | number | boolean, zone?: string) {
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'string') return value;
  if (times.includes(key)) return timestamp(value, zone);
  if (key.endsWith('_ms')) return `${number(value, 2)} ms`;
  if (key.endsWith('_seconds')) return `${number(value)} seconds`;
  return key.endsWith('status') ? String(value) : number(value, 2);
}

const isScalar = (value: unknown): value is string | number | boolean =>
  ['string', 'number', 'boolean'].includes(typeof value);

function display(key: string, value: unknown, zone?: string): ReactNode {
  if (isScalar(value)) {
    const text = scalar(key, value, zone);
    return identifiers.includes(key) ? <code>{text}</code> : text;
  }
  const entries: [string, unknown][] = Array.isArray(value)
    ? value.map((item, index) => [String(index), item])
    : Object.entries(value as object);
  if (!entries.every(([, item]) => isScalar(item))) return 'See Raw JSON';
  return (
    <ul>
      {entries.map(([name, item]) => (
        <li key={name}>
          {Array.isArray(value) ? null : `${name} `}
          <code>{String(item)}</code>
        </li>
      ))}
    </ul>
  );
}

function isRecorded(value: unknown) {
  if (value == null || value === '') return false;
  return typeof value !== 'object' || Object.keys(value).length > 0;
}

/** Shows saved evidence as readable rows. The exact payload stays one step away. */
export function IncidentEvidence({
  evidence,
  omit,
  timezone,
}: {
  readonly evidence: Readonly<Record<string, unknown>>;
  /** The field already shown as the headline. */
  readonly omit?: string;
  readonly timezone?: string;
}) {
  const rank = (key: string) => {
    const index = order.indexOf(key);
    return index < 0 ? order.length : index;
  };
  const rows = Object.entries(evidence)
    .filter(([key, value]) => key !== omit && isRecorded(value))
    .sort(([a], [b]) => rank(a) - rank(b));
  const json = JSON.stringify(evidence, null, 2);
  const fields = rows.filter(
    ([key, value]) => !(blocks.includes(key) && typeof value === 'string'),
  );
  return (
    <section aria-label="Recorded incident data">
      {fields.length ? (
        <dl className="evidence-rows">
          {fields.map(([key, value]) => (
            <div key={key}>
              <dt>{labelFor(key, value)}</dt>
              <dd>
                {display(key, value, timezone)}
                {['client_ip', 'request_id'].includes(key) ? (
                  <CopyButton
                    text={String(value)}
                    label={`Copy ${labels[key]}`}
                  />
                ) : null}
              </dd>
            </div>
          ))}
        </dl>
      ) : null}
      {blocks.map((key) =>
        key !== omit && typeof evidence[key] === 'string' && evidence[key] ? (
          <div className="evidence-block" key={key}>
            <h4>{labels[key]}</h4>
            <CodeBlock text={evidence[key]} label={labels[key].toLowerCase()} />
          </div>
        ) : null,
      )}
      <Disclosure label="Raw JSON">
        <CodeBlock text={json} label="evidence JSON" />
      </Disclosure>
    </section>
  );
}
