import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chromium } from 'playwright-core';

const fixture = JSON.parse(execFileSync('../.venv/bin/python', ['../scripts/browser-fixture.py']));
const origin = 'https://opswatch.invalid';
const routes = [
  ['/', 'Overview', 'No incidents recorded'],
  ['/incidents', 'Incidents', 'No incidents recorded'],
  ['/queries', 'Database queries', 'No query samples recorded'],
  ['/reviews', 'Agent reviews', 'No reviews yet'],
  ['/studio', 'Agent Studio', 'Sessions'],
];
const browser = await chromium.launch({ channel: 'chrome' });
try {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    for (const [path, heading, content] of routes) {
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
      await page.route('**/*', route => {
        const url = new URL(route.request().url());
        const name = url.pathname;
        if (url.origin === origin && route.request().method() === 'GET') {
          if (name === path) return route.fulfill({
            contentType: 'text/html', body: fixture.html,
            headers: { 'Content-Security-Policy': fixture.policy },
          });
          if (name === '/api/snapshot' || name === '/api/studio') {
            seen.add(name);
            return route.fulfill({ json: fixture[name.slice(5)] });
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
      await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      });
      assert(seen.has('/api/snapshot'));
      if (path === '/studio') assert(seen.has('/api/studio'));
      const { overflow, violations } = await page.evaluate(() => ({
        overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        violations: window.violations,
      }));
      assert.deepEqual({ overflow, violations, errors }, { overflow: 0, violations: [], errors: [] });
      await page.close();
      console.log('Passed', viewport.width, path);
    }
  }
} finally {
  await browser.close();
}
