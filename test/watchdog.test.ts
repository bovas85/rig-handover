import { describe, expect, it } from 'vitest';
import { createApp } from '../src/app.js';

const config = {
  adapter: 'shim',
  installed: '2026-10-29T14:06:00+01:00',
  beatEverySeconds: 60,
  runsDir: 'runs',
};

describe('watchdog control center routes', () => {
  it('serves watchdog.html', async () => {
    const res = await createApp(config).request('/watchdog');
    expect(res.status).toBe(200);
    const html = await res.text();
    expect(html).toContain('T3 & Antigravity Self-Healing Control Center');
    expect(html).toContain('id="active-runs-container"');
    expect(html).toContain('id="events-container"');
  });

  it('serves watchdog api status', async () => {
    const res = await createApp(config).request('/watchdog/api/status');
    expect(res.status).toBe(200);
    const data = await res.json();
    expect(data.status).toBe('ok');
    expect(data.snapshot.config.auto_heal_enabled).toBe(true);
    expect(Array.isArray(data.snapshot.active_runs)).toBe(true);
  });
});
