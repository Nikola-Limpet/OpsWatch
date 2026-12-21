import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import axe from 'axe-core';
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

const issues = new Map();
let audits = 0;

async function audit(page, stage) {
  const results = await page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    // Check the rendered state after finite transitions, including the sheet and popover fades.
    await Promise.allSettled(document.getAnimations()
      .filter(animation => animation.playState === 'running' && animation.effect?.getComputedTiming().endTime <= 1000)
      .map(animation => animation.finished));
    const { violations } = await window.axe.run(document);
    return violations.flatMap(({ id, impact, nodes }) => nodes.map(node => ({
      id, impact, target: node.target.join(' '), reason: node.failureSummary,
    })));
  });
  audits++;
  for (const { id, impact, target, reason } of results) {
    const key = JSON.stringify([id, target, reason]);
    if (issues.has(key)) continue;
    const issue = { id, impact, stage, target, reason };
    issues.set(key, issue);
    console.warn('Accessibility', JSON.stringify(issue));
  }
}

async function checkNavigation(page, mobile, state, inspect) {
  const menu = page.getByRole('button', { name: 'Open menu' });
  const navigation = page.getByRole('navigation', { name: 'Main navigation' });
  if (mobile) {
    await menu.press('Enter');
    await navigation.waitFor();
    await page.waitForFunction(() => document.activeElement?.matches('nav [aria-current="page"]'));
    await inspect('phone navigation');
  }
  assert.equal(await navigation.getByRole('link').count(), routes.length);
  await page.getByRole('button', { name: /System readiness/ }).press('Enter');
  const panel = page.getByRole('dialog', { name: 'System readiness' });
  await panel.waitFor();
  assert(await panel.evaluate(element => element === document.activeElement));
  assert.equal(await panel.getByRole('listitem').count(), 4);
  if (state === 'offline') await panel.getByText('Heartbeat stale', { exact: true }).first().waitFor();
  const delay = panel.getByText(/Check for a busy database/);
  if (state === 'populated') await delay.waitFor();
  else assert.equal(await delay.count(), 0);
  await inspect('worker readiness');
  await page.keyboard.press('Escape');
  await panel.waitFor({ state: 'hidden' });
  if (mobile) {
    await page.keyboard.press('Escape');
    await navigation.waitFor({ state: 'hidden' });
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Open menu');
  }
}

async function checkReview(page, offline, inspect) {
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
    await page.getByText('6 timed calls · Mean 17.0 s · Slowest 28.0 s').waitFor();
    const confirm = page.getByRole('button', { name: 'Confirmed', exact: true });
    assert.equal(await confirm.count(), 1);
    await confirm.click();
    await page.getByRole('button', { name: 'Confirmed', pressed: true }).waitFor();
    const rating = page.getByRole('combobox', { name: 'Finding rating' });
    assert.equal(await rating.getAttribute('aria-haspopup'), 'dialog');
    await rating.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Finding rating' });
    const choices = dialog.getByRole('listbox', { name: 'Finding rating options' });
    await choices.waitFor();
    assert.equal(await dialog.getAttribute('aria-modal'), 'true');
    assert(await dialog.evaluate(element => {
      const trigger = document.querySelector('[aria-label="Finding rating"][role="combobox"]');
      return element.id && trigger?.getAttribute('aria-controls') === element.id;
    }));
    await inspect('rating choices');
    await page.keyboard.press('n');
    await page.waitForFunction(() => document.activeElement?.textContent === 'Needs rating');
    await page.keyboard.press('Enter');
    await choices.waitFor({ state: 'hidden' });
    await page.getByText('No matching reviews', { exact: true }).waitFor();
    await inspect('rating filter');
    await page.getByRole('button', { name: 'Clear finding filters' }).click();
    await page.getByRole('button', { name: 'Confirmed', pressed: true }).waitFor();
    const filter = page.getByRole('combobox', { name: 'Filter agent reviews' });
    await filter.click();
    await page.getByRole('option', { name: 'Lockfiles omitted' }).click();
    await filter.getByText('Lockfiles omitted').waitFor();
    await page.getByRole('button', { name: 'Copy scan command' }).waitFor();
    await inspect('omitted lockfiles');
    await page.getByRole('button', { name: 'Compare local outcomes' }).click();
    await page.getByRole('row', { name: 'Confirmed findings 1 of 1 Unrated' }).waitFor();
    await page.getByRole('row', { name: 'Precision on rated findings 100.0% · 1 rated Unmeasured' }).waitFor();
    await page.getByRole('row', { name: 'Queue wait · median 10.0 s Unmeasured' }).waitFor();
    const calls = page.getByRole('row', { name: /Calls by requested model.*gpt-6\.3-astra.*6 calls · 0 reporting/ });
    await calls.getByText('6 timed calls · Mean 17.0 s · Slowest 28.0 s').waitFor();
    await calls.getByText(/6 via Nightly/).waitFor();
    await page.getByRole('row', { name: /Files omitted.*1 of 7 files/ }).waitFor();
    await inspect('review outcomes');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  }
  await page.getByRole('tab', { name: /Repository security/ }).click();
  if (offline) {
    await page.getByText(/Dependency advisory freshness is unknown/).waitFor();
    assert.equal(await page.getByText(/Dependency advisories updated/).count(), 0);
    return;
  }
  await page.getByText('opswatch scan-db', { exact: true }).waitFor();
  const category = page.getByRole('combobox', { name: 'Security category' });
  await category.press('Enter');
  await page.getByRole('listbox', { name: 'Security category options' }).waitFor();
  await page.getByRole('option', { name: 'Image or font' }).waitFor();
  assert(await page.evaluate(() => {
    const background = document.getElementById('root');
    background.querySelector('button')?.focus();
    return background.inert && !!document.activeElement?.closest('[role="listbox"]');
  }));
  await inspect('security category');
  await page.keyboard.press('Escape');
  await page.getByRole('listbox').waitFor({ state: 'hidden' });
  await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Security category');
  assert(await page.evaluate(() => !document.getElementById('root').inert));
  const input = page.getByRole('searchbox', { name: 'Search security findings' });
  const finding = page.getByRole('list', { name: 'Repository findings' }).getByText(/ADVISORY-FIXTURE/);
  await input.fill('no-match');
  await finding.waitFor({ state: 'hidden' });
  await input.fill('inventory-demo');
  await finding.waitFor();
  await page.getByRole('button', { name: 'Dependency coverage' }).click();
  await page.getByText('app/uv.lock', { exact: true }).last().waitFor();
}

async function checkDetail(page, path, offline, inspect) {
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
      if (offline) {
        assert.equal(await page.getByText('View SQL', { exact: true }).count(), 0);
        await page.getByRole('button', { name: /View 1 stale query/ }).click();
      }
      await page.getByRole('button', { name: /View SQL/ }).click();
      const query = page.getByRole('complementary', { name: 'Query details' });
      const sql = query.getByRole('textbox', { name: 'SQL text' });
      assert(await sql.evaluate(element => element.readOnly));
      assert.equal(await sql.inputValue(), 'SELECT quantity FROM inventory WHERE sku = $1');
      await sql.focus();
      assert(await sql.evaluate(element => element === document.activeElement));
      const trend = query.getByRole('img', { name: /15-minute averages, peak 190/ });
      await trend.waitFor();
      assert.equal(await trend.locator('circle').count(), 4);
      assert.equal(await trend.locator('line').count(), 3);
      break;
    }
    case '/reviews':
      await checkReview(page, offline, inspect);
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
    case '/workflow':
      await page.getByRole('button', { name: /Review 2 waiting Needs you/ }).waitFor();
      if (offline) await page.getByText(/The monitor is not confirmed online/).waitFor();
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

function fixtureState(name, populated, offline, rated) {
  if (!populated) return fixture[name.slice(5)];
  const data = fixture.review;
  const stale = worker => ({ ...worker, status: 'stale', last_cycle: data.before.generated_at - 3600 });
  if (name === '/api/studio') {
    return offline ? { ...data.studio, worker: stale(data.studio.worker) } : data.studio;
  }
  const snapshot = rated ? data.after : data.before;
  if (!offline) return snapshot;
  // A stale relay can serve an old "current" receipt from before disconnection.
  return {
    ...snapshot,
    monitor: stale({}),
    repair_worker: stale(snapshot.repair_worker),
    studio_worker: stale(snapshot.studio_worker),
    review_worker: {
      ...stale(snapshot.review_worker),
      advisories: { status: 'current', updated_at: snapshot.generated_at - 3600 },
    },
  };
}

function intercept(page, path, populated, offline, errors, seen) {
  let rated = false;
  const data = fixture.review;

  function post(name, request) {
    assert.equal(request.headers()['x-opswatch-csrf'], 'smoke');
    const body = request.postDataJSON();
    if (name === '/api/reviews/feedback') {
      assert.deepEqual(body, data.request);
      assert.equal(rated, false);
      rated = true;
      return { json: { decision: 'confirmed' } };
    }
    if (name !== '/api/studio/actions') return;
    if (body.action === 'session_read' && Object.hasOwn(data.sessions, body.payload.session_id)) {
      return { json: data.sessions[body.payload.session_id] };
    }
    if (body.action === 'report_read' && body.payload.report_id === data.report.report.id) {
      return { json: data.report };
    }
  }

  function get(url) {
    const name = url.pathname;
    if (name === path) return {
      contentType: 'text/html', body: fixture.html,
      headers: { 'Content-Security-Policy': fixture.policy },
    };
    if (name === '/api/snapshot' || name === '/api/studio') {
      seen.add(name);
      return { json: fixtureState(name, populated, offline, rated) };
    }
    if (name === '/favicons/cart') return { status: 204 };
    if (populated && rated && url.pathname + url.search === '/api/outcomes?days=7') {
      return { json: data.outcomes };
    }
    if (Object.hasOwn(fixture.assets, name)) return { path: fixture.assets[name] };
  }

  return page.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === origin) {
      let reply;
      if (request.method() === 'GET') reply = get(url);
      if (request.method() === 'POST' && populated) reply = post(url.pathname, request);
      if (reply) return route.fulfill(reply);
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
    // Inject the test dependency in this isolated page only. Keep the production CSP intact.
    await page.addInitScript({ content: axe.source });
    await page.addInitScript(theme => {
      localStorage.setItem('opswatch-theme', theme);
      window.violations = [];
      document.addEventListener('securitypolicyviolation', event =>
        window.violations.push(event.violatedDirective));
    }, theme);
    await intercept(page, path, populated, state === 'offline', errors, seen);
    await page.goto(origin + path);
    await page.getByRole('heading', { level: 1, name: heading, exact: true }).waitFor();
    const expected = state === 'offline' && path === '/queries' ? 'No recent query samples' : content;
    await page.getByText(populated ? expected : empty, { exact: true }).first().waitFor();
    const inspect = stage => audit(page, [viewport.width, theme, state, path, stage].join(' '));
    await inspect('initial');
    if (path === '/') await checkNavigation(page, viewport.width < 768, state, inspect);
    if (populated) {
      await checkDetail(page, path, state === 'offline', inspect);
      if (!['/', '/agents', '/workflow'].includes(path)) await inspect('details');
    }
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
  console.log('Chromium', browser.version());
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    for (const theme of ['light', 'dark']) {
      for (const state of ['populated', 'empty', 'offline']) {
        for (const route of routes) {
          await checkPage(browser, viewport, theme, state, route);
        }
      }
    }
  }
} finally {
  await browser.close();
}
const serious = [...issues.values()].filter(issue => ['serious', 'critical'].includes(issue.impact));
console.log('axe-core', axe.version, 'audits', audits, 'distinct issues', issues.size, 'serious or critical', serious.length);
assert.equal(issues.size, 0, 'Fix all accessibility violations');
