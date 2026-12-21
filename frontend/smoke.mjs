import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chromium } from 'playwright-core';

const fixture = JSON.parse(execFileSync('../.venv/bin/python', ['../scripts/browser-fixture.py']));
const origin = 'https://opswatch.invalid';
const routes = [
  ['/', 'Overview', 'No incidents recorded', 'Cart returned 503'],
  ['/projects', 'Projects', 'No monitored services', 'Cart'],
  ['/incidents', 'Incidents', 'No incidents recorded', 'Cart returned 503'],
  ['/agents', 'Agent work', 'Investigations & repairs', 'RF-0001'],
  ['/queries', 'Database queries', 'No query samples recorded', 'View SQL'],
  ['/reviews', 'Agent reviews', 'No reviews yet', 'Stock can go negative.'],
  ['/studio', 'Agent Studio', 'Sessions', 'Cart investigation'],
  ['/reports', 'Reports', 'No saved reports', 'Cart operations'],
  ['/workflow', 'Workflow', 'Look for recurring problems', 'Look for recurring problems'],
];

async function checkReview(page, offline) {
  if (!offline) {
    await page.getByText(`opswatch scan-repo . --commit ${'a'.repeat(40)}`, { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Copy scan command' }).waitFor();
    await page.getByRole('button', { name: 'Earlier calls (2)' }).click();
    const threads = page.getByRole('group', { name: /T3 Code Nightly threads/ });
    const destinations = await threads.getByRole('link').evaluateAll(nodes => nodes.map(node => node.href));
    assert.equal(new Set(destinations).size, 3);
    assert(destinations.every(href => href.startsWith('t3code://threads/')));
    await page.getByRole('button', { name: 'Review time and usage' }).click();
    await page.getByText('Token usage reported for 0 of 6 calls').waitFor();
    const confirm = page.getByRole('button', { name: 'Confirmed', exact: true });
    assert.equal(await confirm.count(), 1);
    await confirm.click();
    await page.getByRole('button', { name: 'Confirmed', pressed: true }).waitFor();
    await page.getByRole('button', { name: 'Compare local outcomes' }).click();
    await page.getByRole('row', { name: 'Confirmed findings 1 of 1 Unrated' }).waitFor();
    await page.getByRole('row', { name: 'Queue wait · median 10.0 s Unmeasured' }).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  }
  await page.getByRole('tab', { name: /Repository security/ }).click();
  if (offline) {
    await page.getByText(/Dependency advisory freshness is unknown/).waitFor();
    assert.equal(await page.getByText(/Dependency advisories updated/).count(), 0);
    return;
  }
  await page.getByText('opswatch scan-db', { exact: true }).waitFor();
  const input = page.getByRole('searchbox', { name: 'Search security findings' });
  const finding = page.getByRole('list', { name: 'Repository findings' }).getByText(/ADVISORY-FIXTURE/);
  await input.fill('no-match');
  await finding.waitFor({ state: 'hidden' });
  await input.fill('inventory-demo');
  await finding.waitFor();
  await page.getByRole('button', { name: 'Dependency coverage' }).click();
  await page.getByText('app/uv.lock', { exact: true }).last().waitFor();
}

async function checkDetail(page, path, offline) {
  switch (path) {
    case '/projects':
      await page.getByRole('button', { name: 'Configure Cart' }).click();
      await page.getByRole('complementary', { name: 'Service details' }).waitFor();
      break;
    case '/incidents': {
      await page.getByRole('button', { name: /View .* incident OW-0001/ }).click();
      const timeline = page.getByRole('region', { name: 'Incident timeline' });
      await timeline.getByText('Incident recorded', { exact: true }).waitFor();
      await timeline.getByText('Production verification', { exact: true }).waitFor();
      await timeline.getByRole('link', { name: /#4/ }).waitFor();
      break;
    }
    case '/agents':
      assert.equal(await page.getByRole('link', { name: 'Review PR' }).getAttribute('href'),
        'https://github.com/owner/cart/pull/4');
      break;
    case '/queries': {
      await page.getByRole('button', { name: /View SQL/ }).click();
      const query = page.getByRole('complementary', { name: 'Query details' });
      const trend = query.getByRole('img', { name: /15-minute averages, peak 190/ });
      await trend.waitFor();
      assert.equal(await trend.locator('circle').count(), 4);
      assert.equal(await trend.locator('line').count(), 3);
      break;
    }
    case '/reviews':
      await checkReview(page, offline);
      break;
    case '/studio':
      await page.getByRole('button', { name: /Cart investigation/ }).click();
      await page.getByText('What changed in the cart?', { exact: true }).waitFor();
      await page.getByText('cart deployment', { exact: true }).first().waitFor();
      break;
    case '/reports':
      await page.getByRole('button', { name: /Cart operations/ }).click();
      await page.getByRole('heading', { name: 'Cart operations' }).waitFor();
      await page.getByText('503', { exact: true }).first().waitFor();
      break;
  }
}

async function launch() {
  try {
    return await chromium.launch({ channel: 'chrome' });
  } catch (error) {
    if (!/not found|doesn't exist/i.test(error.message)) throw error;
    console.log('Chrome missing. Trying the Playwright Chromium runtime.');
    return chromium.launch();
  }
}

function intercept(page, path, populated, offline, errors, seen) {
  let rated = false;
  const data = fixture.review;
  return page.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    const name = url.pathname;
    if (url.origin === origin && request.method() === 'POST' && populated) {
      assert.equal(request.headers()['x-opswatch-csrf'], 'smoke');
      const body = request.postDataJSON();
      if (name === '/api/reviews/feedback') {
        assert.deepEqual(body, data.request);
        assert.equal(rated, false);
        rated = true;
        return route.fulfill({ json: { decision: 'confirmed' } });
      }
      if (name === '/api/studio/actions') {
        if (body.action === 'session_read' && Object.hasOwn(data.sessions, body.payload.session_id)) {
          return route.fulfill({ json: data.sessions[body.payload.session_id] });
        }
        if (body.action === 'report_read' && body.payload.report_id === data.report.report.id) {
          return route.fulfill({ json: data.report });
        }
      }
    }
    if (url.origin === origin && request.method() === 'GET') {
      if (name === path) return route.fulfill({
        contentType: 'text/html', body: fixture.html,
        headers: { 'Content-Security-Policy': fixture.policy },
      });
      if (name === '/api/snapshot' || name === '/api/studio') {
        seen.add(name);
        if (!populated) return route.fulfill({ json: fixture[name.slice(5)] });
        if (name === '/api/studio') return route.fulfill({ json: data.studio });
        const snapshot = rated ? data.after : data.before;
        if (!offline) return route.fulfill({ json: snapshot });
        // A stale relay can serve an old "current" receipt from before disconnection.
        return route.fulfill({ json: {
          ...snapshot,
          review_worker: {
            status: 'stale', last_cycle: snapshot.generated_at - 3600,
            advisories: { status: 'current', updated_at: snapshot.generated_at - 3600 },
          },
        } });
      }
      if (name === '/favicons/cart') return route.fulfill({ status: 204 });
      if (populated && rated && url.pathname + url.search === '/api/outcomes?days=7') {
        return route.fulfill({ json: data.outcomes });
      }
      if (Object.hasOwn(fixture.assets, name)) return route.fulfill({ path: fixture.assets[name] });
    }
    errors.push('Unexpected request ' + url);
    return route.abort();
  });
}

async function checkPage(browser, viewport, theme, state, [path, heading, empty, content]) {
  const populated = state !== 'empty';
  const page = await browser.newPage({ viewport, colorScheme: theme, serviceWorkers: 'block' });
  const errors = [];
  const seen = new Set();
  page.setDefaultTimeout(8000);
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => {
    if (message.type() === 'error') errors.push(message.text());
  });
  try {
    await page.clock.setFixedTime(new Date(1000 * fixture.review.before.generated_at));
    await page.addInitScript(theme => {
      localStorage.setItem('opswatch-theme', theme);
      window.violations = [];
      document.addEventListener('securitypolicyviolation', event =>
        window.violations.push(event.violatedDirective));
    }, theme);
    await intercept(page, path, populated, state === 'offline', errors, seen);
    await page.goto(origin + path);
    await page.getByRole('heading', { level: 1, name: heading, exact: true }).waitFor();
    await page.getByText(populated ? content : empty, { exact: true }).first().waitFor();
    if (populated) await checkDetail(page, path, state === 'offline');
    assert(seen.has('/api/snapshot'));
    if (['/studio', '/reports', '/workflow'].includes(path)) assert(seen.has('/api/studio'));
    const { overflow, violations, dark, contrast } = await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const root = document.documentElement;
      // Resolve theme colors, including OKLCH, in the rendering engine.
      const context = document.createElement('canvas').getContext('2d');
      function luminance(color) {
        context.clearRect(0, 0, 1, 1);
        context.fillStyle = color;
        context.fillRect(0, 0, 1, 1);
        const [r, g, b, alpha] = context.getImageData(0, 0, 1, 1).data;
        if (alpha !== 255) throw new Error('Expected opaque dashboard base colors');
        const linear = x => x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4;
        return 0.2126 * linear(r / 255) + 0.7152 * linear(g / 255) + 0.0722 * linear(b / 255);
      }
      const style = getComputedStyle(document.body);
      const fg = luminance(style.color);
      const bg = luminance(style.backgroundColor);
      return {
        overflow: Math.max(0, root.scrollWidth - root.clientWidth),
        violations: window.violations,
        dark: root.classList.contains('dark'),
        contrast: (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05),
      };
    });
    assert.equal(dark, theme === 'dark');
    assert(contrast >= 4.5, 'Insufficient base text contrast');
    assert.deepEqual({ overflow, violations, errors }, { overflow: 0, violations: [], errors: [] });
    console.log('Passed', viewport.width, theme, state, path);
  } catch (error) {
    console.error('Failed', viewport.width, theme, state, path, errors);
    throw error;
  } finally {
    await page.close();
  }
}

const browser = await launch();
try {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    for (const theme of ['light', 'dark']) {
      for (const state of ['populated', 'empty', 'offline']) {
        for (const route of routes) {
          if (state === 'offline' && route[0] !== '/reviews') continue;
          await checkPage(browser, viewport, theme, state, route);
        }
      }
    }
  }
} finally {
  await browser.close();
}
