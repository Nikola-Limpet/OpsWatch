import { useState } from 'react';
import { ArrowRight } from 'lucide-react';
import { useSnapshot } from '../../api';
import {
  age,
  Avatar,
  Badge,
  Empty,
  incidentState,
  number,
  ServiceEvidence,
  serviceHealth,
  timestamp,
} from '../../components';
import { orderedServices } from '@/components/monitoring-summary';
import { AppLink } from '@/components/app-link';
import { Hint } from '@/components/hint';
import { Button } from '@/components/ui/button';
import { Progress } from '@/components/ui/progress';
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  CardDescription,
  CardFooter,
  CardAction,
} from '@/components/ui/card';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import type { Service } from '../../types';

export function OverviewPage() {
  const { data, isError } = useSnapshot();
  const [evidence, setEvidence] = useState<Service | null>(null);
  if (!data) return null;
  const current = !isError && data.monitor.status === 'running';
  const services = orderedServices(data.services);
  const samples = data.services
    .filter((service) => service.latency_ms != null)
    .sort((a, b) => (b.latency_ms ?? 0) - (a.latency_ms ?? 0))
    .slice(0, 6);
  const scale = Math.max(
    1,
    ...samples.map((service) => service.latency_ms ?? 0),
  );
  const recent = [...data.incidents]
    .sort(
      (a, b) =>
        Number(b.status === 'open') - Number(a.status === 'open') ||
        b.updated - a.updated,
    )
    .slice(0, 4);
  return (
    <>
      <div className="overview-grid">
        <Card>
          <CardHeader>
            <CardTitle>
              <h2>Service health</h2>
            </CardTitle>
            <CardDescription>
              {number(data.summary.total)} monitored · Attention first
            </CardDescription>
            <CardAction>
              <Button asChild variant="outline">
                <AppLink href="/projects">
                  All services{' '}
                  <ArrowRight data-icon="inline-end" aria-hidden="true" />
                </AppLink>
              </Button>
            </CardAction>
          </CardHeader>
          <CardContent className="px-0">
            {services.length ? (
              <Table className="overview-services">
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">Service</TableHead>
                    <TableHead scope="col">Provider</TableHead>
                    <TableHead scope="col">Status</TableHead>
                    <TableHead scope="col">Response</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {services.slice(0, 6).map((service) => (
                    <TableRow key={service.id}>
                      <TableCell>
                        <div className="service-cell">
                          <Avatar service={service} />
                          <div>
                            <Button
                              variant="link"
                              className="service-button"
                              aria-label={`View ${service.name} evidence`}
                              aria-describedby={`environment-${service.id}`}
                              onClick={() => setEvidence(service)}
                            >
                              {service.name}
                            </Button>
                            <span
                              className="service-sub"
                              id={`environment-${service.id}`}
                            >
                              {service.environment}
                            </span>
                          </div>
                        </div>
                      </TableCell>
                      <TableCell className="provider">
                        {service.provider}
                      </TableCell>
                      <TableCell>
                        <Badge status={serviceHealth(service, current)} />
                      </TableCell>
                      <TableCell
                        className="numeric"
                        data-slow={
                          service.latency_ms != null &&
                          service.latency_ms > service.threshold_ms
                        }
                      >
                        {service.latency_ms != null
                          ? `${number(service.latency_ms)} ms`
                          : 'No sample'}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : (
              <Empty
                title="No monitored services"
                mascot="welcome"
                action={
                  <Button asChild>
                    <AppLink href="/projects">
                      Go to Projects
                      <ArrowRight data-icon="inline-end" aria-hidden="true" />
                    </AppLink>
                  </Button>
                }
              >
                Turn on monitoring for a service in Projects. Its recorded
                checks will appear here.
              </Empty>
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>
              <h2>Recent incidents</h2>
            </CardTitle>
            <CardDescription>
              {number(data.summary.open_incidents)} open · Latest activity
            </CardDescription>
            <CardAction>
              <Button asChild variant="outline">
                <AppLink href="/incidents">
                  View all{' '}
                  <ArrowRight data-icon="inline-end" aria-hidden="true" />
                </AppLink>
              </Button>
            </CardAction>
          </CardHeader>
          <CardContent className="px-0">
            {recent.map((incident) => {
              const gap =
                incident.kind === 'monitoring' && incident.status === 'open';
              return (
                <AppLink
                  className="incident-card"
                  key={incident.ref}
                  href={`/incidents?ref=${encodeURIComponent(incident.ref)}`}
                >
                  <div>
                    <strong>
                      {data.services.find((s) => s.id === incident.target)
                        ?.name || incident.target}
                    </strong>
                    <Hint label={timestamp(incident.updated, data.timezone)}>
                      <time>{age(incident.updated)}</time>
                    </Hint>
                  </div>
                  <p>{incident.title}</p>
                  <div>
                    <span className="mono">{incident.ref}</span>
                    <Badge
                      status={gap ? 'warning' : incidentState(incident)}
                      label={gap ? 'Monitoring gap' : undefined}
                    />
                  </div>
                </AppLink>
              );
            })}
            {!recent.length ? (
              <Empty title="No incidents recorded" mascot="waiting">
                Incidents will appear here as the monitor records them.
              </Empty>
            ) : null}
          </CardContent>
        </Card>
      </div>
      <Card className="response-panel">
        <CardHeader>
          <CardTitle>
            <h2>Response times</h2>
          </CardTitle>
          <CardDescription>
            {current
              ? 'Latest HTTP measurement per service.'
              : 'Last recorded samples. Current response times are unverified.'}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {samples.length ? (
            <div className="response-grid">
              {samples.map((service) => {
                const value = service.latency_ms ?? 0;
                return (
                  <div key={service.id}>
                    <div className="response-label">
                      <span>{service.name}</span>
                      <strong>{number(value)} ms</strong>
                    </div>
                    <Progress
                      className="response-track"
                      data-slow={value > service.threshold_ms}
                      aria-label={`${service.name} response in milliseconds`}
                      value={(value / scale) * 100}
                      aria-valuetext={`${number(value)} milliseconds, threshold ${number(service.threshold_ms)} milliseconds`}
                    />
                  </div>
                );
              })}
            </div>
          ) : (
            <Empty title="No current HTTP samples">
              Response times appear after a reachable HTTP endpoint is checked.
            </Empty>
          )}
        </CardContent>
        {samples.length ? (
          <CardFooter>
            Each bar shows one recorded sample. Amber marks a response above its
            service threshold.
          </CardFooter>
        ) : null}
      </Card>
      {evidence ? (
        <ServiceEvidence
          service={data.services.find((s) => s.id === evidence.id) ?? evidence}
          snapshot={data}
          failed={isError}
          onClose={() => setEvidence(null)}
        />
      ) : null}
    </>
  );
}
