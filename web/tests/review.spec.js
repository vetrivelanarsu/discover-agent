import {test, expect} from '@playwright/test';

test.beforeEach(async ({request}) => { await request.post('/test/reset'); });

async function openRun(page, id = 'partial-run') {
  await page.goto(`/?run=${id}`);
  await expect(page.getByRole('heading', {name: 'Suggestions', exact: true})).toBeVisible();
}

test('partial runs show preserved suggestions and unknown usage without conflating reviews', async ({page}) => {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await openRun(page);
  await expect(page.getByText('Partial run', {exact: true})).toBeVisible();
  await expect(page.getByRole('article', {name: 'headline suggestion 1'}).getByText('unreviewed', {exact: true})).toBeVisible();
  await page.getByRole('button', {name: 'Execution trace'}).click();
  await expect(page.getByText('Some requests did not report usage. Unknown tokens are not counted as zero.')).toBeVisible();
  await expect(page.locator('.stage-detail').filter({hasText: 'Gemini request failed (HTTP 503).'})).toBeVisible();
  await page.getByText('Graph routes', {exact: false}).click();
  await expect(page.getByText('join → unreviewed')).toBeVisible();
  expect(errors).toEqual([]);
});

test('accept, reject and refresh retain separate editor events and original machine verdict', async ({page, request}) => {
  await openRun(page);
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Add note'}).click();
  await card.getByRole('textbox').fill('Preserves the proposal wording.');
  await card.getByRole('button', {name: 'Accept', exact: true}).click();
  await expect(card.getByText('Accepted by Test editor')).toBeVisible();
  await expect(card.getByText('unreviewed', {exact: true})).toBeVisible();
  await card.getByRole('button', {name: 'Reject', exact: true}).click();
  await expect(card.getByText('Rejected by Test editor')).toBeVisible();
  await page.reload();
  await expect(card.getByText('Rejected by Test editor')).toBeVisible();
  const body = await (await request.get('/api/runs/partial-run')).json();
  expect(body.decisions.map(item => item.decision)).toEqual(['accept', 'reject']);
  expect(new Set(body.decisions.map(item => item.decision_id)).size).toBe(2);
  expect(body.state.suggestion_history[0].status).toBe('unreviewed');
});

test('a failed save is not shown as accepted and a retry reuses its decision ID', async ({page, request}) => {
  await openRun(page);
  const payloads = [];
  await page.route('**/api/runs/partial-run/decisions', async route => {
    payloads.push(route.request().postDataJSON());
    if (payloads.length === 1) await route.fulfill({status: 503, contentType: 'application/json', body: JSON.stringify({error: 'Database temporarily unavailable.'})});
    else await route.continue();
  });
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Accept', exact: true}).click();
  await expect(card.getByRole('button', {name: 'Retry save'})).toBeVisible();
  await expect(card.getByText('Accepted by Test editor')).toHaveCount(0);
  await card.getByRole('button', {name: 'Retry save'}).click();
  await expect(card.getByText('Accepted by Test editor')).toBeVisible();
  expect(payloads[0]).toEqual(payloads[1]);
  expect((await (await request.get('/api/runs/partial-run')).json()).decisions).toHaveLength(1);
});

test('lost acknowledgement retries the same committed event without duplicating it', async ({page, request}) => {
  await openRun(page);
  let first = true;
  await page.route('**/api/runs/partial-run/decisions', async route => {
    if (first) { first = false; await route.fetch(); await route.abort('failed'); }
    else await route.continue();
  });
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Accept', exact: true}).click();
  await card.getByRole('button', {name: 'Retry save'}).click();
  await expect(card.getByText('Accepted by Test editor')).toBeVisible();
  const writes = (await (await request.get('/test/writes')).json()).writes;
  expect(writes).toHaveLength(2);
  expect(writes[0].decision_id).toBe(writes[1].decision_id);
  expect((await (await request.get('/api/runs/partial-run')).json()).decisions).toHaveLength(1);
});

test('pending saves survive reload and confirmed events are reconciled', async ({page, request}) => {
  await openRun(page);
  await page.route('**/api/runs/partial-run/decisions', async route => { await route.fetch(); await route.abort('failed'); });
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Reject', exact: true}).click();
  await expect(card.getByRole('button', {name: 'Retry save'})).toBeVisible();
  await page.unroute('**/api/runs/partial-run/decisions');
  await page.reload();
  await expect(card.getByText('Rejected by Test editor')).toBeVisible();
  await expect(card.getByRole('button', {name: 'Retry save'})).toHaveCount(0);
  expect((await (await request.get('/test/writes')).json()).writes).toHaveLength(1);
  expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem('discover.pending')))).toEqual({});
});

test('changing run during a save never applies the old response to the new run', async ({page, request}) => {
  await openRun(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route('**/api/runs/partial-run/decisions', async route => { await gate; await route.continue(); });
  await page.getByRole('article', {name: 'headline suggestion 1'}).getByRole('button', {name: 'Accept', exact: true}).click();
  await page.getByLabel('Selected run').selectOption('complete-run');
  await expect(page.getByRole('heading', {name: 'A completed run with replacement history'})).toBeVisible();
  release();
  await expect.poll(async () => (await (await request.get('/api/runs/partial-run')).json()).decisions.length).toBe(1);
  await expect(page.getByText('Accepted by Test editor')).toHaveCount(0);
  expect((await (await request.get('/api/runs/complete-run')).json()).decisions).toHaveLength(0);
});

test('out-of-order save responses preserve every confirmed decision', async ({page, request}) => {
  await openRun(page);
  let release, snapshotReady;
  const gate = new Promise(resolve => { release = resolve; });
  const ready = new Promise(resolve => { snapshotReady = resolve; });
  await page.route('**/api/runs/partial-run/decisions', async route => {
    if (route.request().postDataJSON().version_id === 'headline-1-v0') {
      const response = await route.fetch();
      snapshotReady();
      await gate;
      await route.fulfill({response});
    } else await route.continue();
  });
  const first = page.getByRole('article', {name: 'headline suggestion 1'});
  const second = page.getByRole('article', {name: 'headline suggestion 2'});
  await first.getByRole('button', {name: 'Accept', exact: true}).click();
  await ready;
  await second.getByRole('button', {name: 'Reject', exact: true}).click();
  await expect(second.getByText('Rejected by Test editor')).toBeVisible();
  release();
  await expect(first.getByText('Accepted by Test editor')).toBeVisible();
  await expect(second.getByText('Rejected by Test editor')).toBeVisible();
  expect((await (await request.get('/api/runs/partial-run')).json()).decisions).toHaveLength(2);
});

test('an uncommitted decision can be retried after reload with its original note and ID', async ({page, request}) => {
  await openRun(page);
  let intent;
  await page.route('**/api/runs/partial-run/decisions', async route => {
    intent = route.request().postDataJSON();
    await route.fulfill({status: 503, json: {error: 'Database temporarily unavailable.'}});
  });
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Add note'}).click();
  await card.getByRole('textbox').fill('Retain this judgment across a reload.');
  await card.getByRole('button', {name: 'Reject', exact: true}).click();
  await expect(card.getByRole('button', {name: 'Retry save'})).toBeVisible();
  await page.unroute('**/api/runs/partial-run/decisions');
  await page.reload();
  await card.getByRole('button', {name: 'Retry save'}).click();
  await expect(card.getByText('Rejected by Test editor')).toBeVisible();
  const writes = (await (await request.get('/test/writes')).json()).writes;
  expect(writes).toHaveLength(1);
  expect(writes[0].decision_id).toBe(intent.decision_id);
  expect(writes[0].note).toBe(intent.note);
});

test('links expose saved target evidence and withdrawn versions have no decision controls', async ({page}) => {
  await openRun(page, 'complete-run');
  await page.getByText('Previous versions', {exact: false}).click();
  await expect(page.getByText('Council approves winter fund', {exact: true})).toBeVisible();
  await page.getByRole('button', {name: /^Tags/}).click();
  await expect(page.getByText('This suggestion was withdrawn.')).toBeVisible();
  await expect(page.getByRole('button', {name: 'Accept', exact: true})).toHaveCount(0);
  await page.getByRole('button', {name: /^Links/}).click();
  await page.getByText('Read linked article evidence').click();
  await expect(page.getByText('Saved linked article evidence about help with food costs.')).toBeVisible();
});

test('empty queues, missing source and failed reads have useful states', async ({page}) => {
  await page.route('**/api/runs', route => route.fulfill({json: {runs: [], next_offset: null}}));
  await page.goto('/');
  await expect(page.getByRole('heading', {name: 'Your review queue is empty'})).toBeVisible();
  await page.unroute('**/api/runs');
  await page.goto('/?run=missing-source');
  await expect(page.getByRole('heading', {name: 'Source unavailable'})).toBeVisible();
  await page.goto('/?run=not-present');
  await expect(page.getByRole('heading', {name: 'This run could not be loaded'})).toBeVisible();
  await expect(page.getByText('Run was not found.')).toBeVisible();
});

test('mobile layout stays within the viewport and notes remain keyboard accessible', async ({page}) => {
  await page.setViewportSize({width: 390, height: 844});
  await openRun(page);
  const card = page.getByRole('article', {name: 'headline suggestion 1'});
  await card.getByRole('button', {name: 'Add note'}).focus();
  await page.keyboard.press('Enter');
  await card.getByRole('textbox').fill('Keyboard review.');
  await card.getByRole('button', {name: 'Accept', exact: true}).focus();
  await page.keyboard.press('Enter');
  await expect(card.getByText('Accepted by Test editor')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.screenshot({path: 'test-results/review-mobile.png', fullPage: true});
});

test('article and suggestion strings render as text rather than executable markup', async ({page}) => {
  await page.route('**/api/runs/partial-run', async route => {
    const response = await route.fetch();
    const data = await response.json();
    data.state.source.body = '<img src=x onerror="window.articleExecuted=true">';
    data.state.suggestion_history[0].suggestion = '<script>window.suggestionExecuted=true</script>';
    await route.fulfill({json: data});
  });
  await openRun(page);
  await expect(page.getByText('<img src=x onerror="window.articleExecuted=true">')).toBeVisible();
  expect(await page.evaluate(() => window.articleExecuted || window.suggestionExecuted || false)).toBe(false);
  await expect(page.locator('.article-body img')).toHaveCount(0);
});

test('desktop review layout renders without browser errors or horizontal overflow', async ({page}) => {
  const errors = [];
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  await page.setViewportSize({width: 1440, height: 1050});
  await openRun(page);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.screenshot({path: 'test-results/review-desktop.png', fullPage: true});
  expect(errors).toEqual([]);
});

test('run metrics distinguish unknown partial cost, declared free cost and missing historical timing', async ({page}) => {
  await openRun(page, 'measured-run');
  await page.getByRole('button', {name: 'Execution trace'}).click();
  const trace = page.locator('#trace-content');
  await expect(trace.getByText('12.500 s', {exact: true})).toBeVisible();
  await expect(trace.locator('.trace-metrics').getByText('Unknown', {exact: true})).toBeVisible();
  await expect(page.getByTestId('cost-details')).toContainText('USD 0.00240000');
  await expect(page.getByTestId('cost-details')).toContainText('3/4 requests priced');
  await expect(page.getByTestId('cost-details')).toContainText('Declared billing tier: paid');
  await page.setViewportSize({width: 390, height: 844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await openRun(page, 'free-run');
  await page.getByRole('button', {name: 'Execution trace'}).click();
  await expect(page.locator('.trace-metrics').getByText('USD 0.00000000', {exact: true})).toBeVisible();
  await expect(page.getByTestId('cost-details')).toContainText('Declared billing tier: free');
  await expect(page.getByTestId('cost-details')).toContainText('4/4 requests priced');
  await openRun(page, 'partial-run');
  await page.getByRole('button', {name: 'Execution trace'}).click();
  await expect(page.locator('.trace-metrics').getByText('Not recorded', {exact: true})).toHaveCount(2);
});
