import {test, expect} from '@playwright/test';
import {spawnSync} from 'node:child_process';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
let directory;
let kit;

test.beforeAll(() => {
  directory = mkdtempSync(join(tmpdir(), 'discover-quality-browser-'));
  kit = join(directory, 'kit');
  const build = spawnSync('uv', ['run', '--frozen', '--no-sync', 'python', '-c', `
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "tests"))
from test_eval_quality import make_fixture
from eval_quality import prepare, write_package
base = Path(sys.argv[1])
key = prepare(make_fixture(base))
key["packets"]["headlines"]["cases"][0]["source_body"] += '\\n</script><script>window.injected=true</script>'
write_package(key, base / "kit")
`, directory], {cwd: root, encoding: 'utf8'});
  if (build.status !== 0) throw Error(`Synthetic evaluation fixture failed: ${build.stderr}`);
});
test.afterAll(() => {if (directory) rmSync(directory, {recursive: true, force: true});});

async function openPage(page, section = 'headlines') {
  await page.goto(pathToFileURL(join(kit, `${section}.html`)).href);
}
async function downloadRatings(page) {
  const event = page.waitForEvent('download');
  await page.getByRole('button', {name: 'Download ratings'}).click();
  const download = await event;
  return JSON.parse(readFileSync(await download.path(), 'utf8'));
}
async function upload(page, data) {
  await page.getByLabel('Resume from a ratings file').setInputFiles({
    name: 'ratings.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(data)),
  });
}

test('masked pages start blank, render source text safely and make no network requests', async ({page}) => {
  const errors = [], requests = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {if (/^https?:/.test(request.url())) requests.push(request.url());});
  await openPage(page);
  await expect(page.getByRole('heading', {name: 'Rate the headlines'})).toBeVisible();
  await expect(page.locator('article')).toHaveCount(4);
  await expect(page.locator('#progress')).toHaveText('0 / 4 items completed');
  await expect(page.locator('aside')).not.toContainText('Council considers support');
  await expect(page.locator('aside')).toContainText('</script><script>window.injected=true</script>');
  expect(await page.evaluate(() => window.injected)).toBeUndefined();
  const packet = await page.locator('#packet').textContent();
  for (const hidden of ['fixture-generator', 'fixture-machine-reason', 'machine_verdict', 'origins']) expect(packet).not.toContain(hidden);
  for (const select of await page.locator('select').all()) await expect(select).toHaveValue('');
  await page.screenshot({path: test.info().outputPath('headline-rating-desktop.png'), fullPage: true});
  await page.setViewportSize({width: 390, height: 844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(requests).toEqual([]);
  expect(errors).toEqual([]);
});

test('partial downloads preserve explicit scores and leave unfilled items unrated', async ({page}) => {
  await openPage(page);
  await page.getByRole('button', {name: 'Download ratings'}).click();
  await expect(page.getByRole('status')).toContainText('Enter your name');
  await page.getByLabel('Your name').fill('Test rater');
  const card = page.locator('article').first();
  await card.getByLabel('Factual support').selectOption('supported');
  await card.getByLabel('Clarity', {exact: true}).selectOption('4');
  await card.getByLabel('Usefulness', {exact: true}).selectOption('3');
  await card.getByLabel('Seen this example before?').selectOption('new');
  await card.getByLabel('Optional note or reason').fill('Synthetic browser rating');
  await expect(page.locator('#progress')).toHaveText('1 / 4 items completed');
  const data = await downloadRatings(page);
  expect(data.rater).toBe('Test rater');
  expect(data.section).toBe('headlines');
  expect(data.ratings[0]).toMatchObject({accuracy: 'supported', clarity: 4, usefulness: 3, familiarity: 'new', decision: null});
  expect(data.ratings.slice(1).every(row => row.accuracy === null && row.clarity === null && row.usefulness === null)).toBe(true);
  expect(JSON.stringify(data)).not.toContain('machine_verdict');
});

test('browser drafts and imports restore ratings while invalid files preserve current work', async ({page}) => {
  await openPage(page);
  await page.getByLabel('Your name').fill('Draft rater');
  await page.locator('article').first().getByLabel('Clarity', {exact: true}).selectOption('2');
  await page.reload();
  await expect(page.getByLabel('Your name')).toHaveValue('Draft rater');
  await expect(page.locator('article').first().getByLabel('Clarity', {exact: true})).toHaveValue('2');
  const data = await downloadRatings(page);
  await upload(page, {...data, package_id: 'wrong-package'});
  await expect(page.getByRole('status')).toContainText('Could not import');
  await expect(page.locator('article').first().getByLabel('Clarity', {exact: true})).toHaveValue('2');
  await upload(page, {...data, ratings: [...data.ratings, data.ratings[0]]});
  await expect(page.getByRole('status')).toContainText('Could not import');
  const invalid = structuredClone(data); invalid.ratings[0].clarity = true;
  await upload(page, invalid);
  await expect(page.getByRole('status')).toContainText('Could not import');
  data.ratings[0].clarity = 5;
  await upload(page, data);
  await expect(page.getByRole('status')).toContainText('Ratings imported');
  await expect(page.locator('article').first().getByLabel('Clarity', {exact: true})).toHaveValue('5');
});

test('Reviewer page shows required evidence and exports human decisions without machine verdicts', async ({page}) => {
  await openPage(page, 'reviewer');
  await expect(page.locator('article')).toHaveCount(4);
  await expect(page.getByText('Target excerpt is truncated. Do not infer omitted text.')).toBeVisible();
  await expect(page.getByText('Proposed category: related;', {exact: false})).toBeVisible();
  await expect(page.getByText('Definition: Government or regulator', {exact: false})).toBeVisible();
  await expect(page.locator('aside')).toContainText('Evidence reconstructed');
  await expect(page.locator('aside')).toContainText('Council considers support');
  expect(await page.locator('#packet').textContent()).not.toContain('fixture-machine-reason');
  await page.getByLabel('Your name').fill('Reviewer test rater');
  const card = page.locator('article').first();
  await card.getByLabel('Your judgment').selectOption('unsure');
  await card.getByLabel('Seen this example before?').selectOption('seen');
  const data = await downloadRatings(page);
  expect(data.ratings[0]).toMatchObject({decision: 'unsure', familiarity: 'seen', accuracy: null, clarity: null, usefulness: null});
  expect(data.ratings.slice(1).every(row => row.decision === null)).toBe(true);
});
