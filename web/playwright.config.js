import {defineConfig} from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  testMatch: '*.spec.js',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  use: {baseURL: 'http://127.0.0.1:8173', browserName: 'chromium', trace: 'retain-on-failure'},
  webServer: {
    command: 'uv run --frozen --no-sync python tests/serve_fixture.py',
    url: 'http://127.0.0.1:8173/api/session',
    reuseExistingServer: false,
    timeout: 20000,
  },
});
