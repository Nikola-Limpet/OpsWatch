import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chromium } from 'playwright-core';

const fixture = JSON.parse(execFileSync('../.venv/bin/python', ['../scripts/browser-fixture.py']));
const origin = 'https://opswatch.invalid';
const routes = [
  ['/', 'Overview', 'No incidents recorded'],
  ['/projects', 'Projects', 'No monitored services'],
  ['/incidents', 'Incidents', 'No incidents recorded'],
  ['/agents', 'Agent work', 'Investigations & repairs'],
  ['/queries', 'Database queries', 'No query samples recorded'],
  ['/reviews', 'Agent reviews', 'No reviews yet'],
  ['/studio', 'Agent Studio', 'Sessions'],
  ['/reports', 'Reports', 'No saved reports'],
  ['/workflow', 'Workflow', 'Look for recurring problems'],
  ['/reviews', 'Agent reviews', 'Stock can go negative.', true],
];

async function checkReview(page) {
  const confirm = page.getByRole('button', { name: 'Confirmed', exact: true });
  assert.equal(await confirm.count(), 1);
  await confirm.click({ timeout: 5000 });
  await page.getByRole('button', { name: 'Confirmed', pressed: true }).waitFor({ timeout: 5000 });
  await page.getByRole('button', { name: 'Compare local outcomes' }).click({ timeout: 5000 });
  await page.getByRole('row', { name: 'Confirmed findings 1 of 1 Unrated' }).waitFor({ timeout: 5000 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  await page.getByRole('tab', { name: /Repository security/ }).click({ timeout: 5000 });
  await page.getByText('opswatch scan-db', { exact: true }).waitFor({ timeout: 5000 });
}

const browser = await chromium.launch({ channel: 'chrome' });
try {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    for (const [path, heading, content, populated] of routes) {
      const page = await browser.newPage({ viewport, serviceWorkers: 'block' });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      page.on('console', message => {
        if (message.type() === 'error') errors.push(message.text());
      });
      await page.addInitScript(() => {
        window.violations = [];
        document.addEventListener('securitypolicyviolation', event =>
          window.violations.push(event.violatedDirective));
      });
      const seen = new Set();
      let rated = false;
      await page.route('**/*', route => {
        const request = route.request();
        const url = new URL(request.url());
        const name = url.pathname;
        if (populated && url.origin === origin && request.method() === 'POST' && name === '/api/reviews/feedback') {
          assert.equal(request.headers()['x-opswatch-csrf'], 'smoke');
          assert.deepEqual(request.postDataJSON(), fixture.review.request);
          assert.equal(rated, false);
          rated = true;
          return route.fulfill({ json: { decision: 'confirmed' } });
        }
        if (url.origin === origin && request.method() === 'GET') {
          if (name === path) return route.fulfill({
            contentType: 'text/html', body: fixture.html,
            headers: { 'Content-Security-Policy': fixture.policy },
          });
          if (name === '/api/snapshot' || name === '/api/studio') {
            seen.add(name);
            if (populated && name === '/api/snapshot') {
              return route.fulfill({ json: rated ? fixture.review.after : fixture.review.before });
            }
            return route.fulfill({ json: fixture[name.slice(5)] });
          }
          if (populated && rated && url.pathname + url.search === '/api/outcomes?days=7') {
            return route.fulfill({ json: fixture.review.outcomes });
          }
          if (Object.hasOwn(fixture.assets, name)) {
            return route.fulfill({ path: fixture.assets[name] });
          }
        }
        errors.push('Unexpected request ' + url);
        return route.abort();
      });
      await page.goto(origin + path);
      await page.getByRole('heading', { level: 1, name: heading, exact: true }).waitFor({ timeout: 8000 });
      await page.getByText(content, { exact: true }).first().waitFor({ timeout: 8000 });
      if (populated) await checkReview(page);
      await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      });
      assert(seen.has('/api/snapshot'));
      if (['/studio', '/reports', '/workflow'].includes(path)) assert(seen.has('/api/studio'));
      const { overflow, violations } = await page.evaluate(() => ({
        overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        violations: window.violations,
      }));
      assert.deepEqual({ overflow, violations, errors }, { overflow: 0, violations: [], errors: [] });
      await page.close();
      console.log('Passed', viewport.width, path, populated ? 'rating and security' : '');
    }
  }
} finally {
  await browser.close();
}
