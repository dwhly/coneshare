// walk-two-recipients.cjs (bug 5): ONE browser context opens recipient A's personal link, consents, signs and lands on
// the return page; then opens recipient B's link in the SAME context, presses Continue and consents. Prints every
// /s/ response status and the cookie NAMES at each step (never values or link tokens). LINKS=<file of "NAME url" lines>.
const { chromium } = require('playwright');
const fs = require('fs');
const lines = fs.readFileSync(process.env.LINKS, 'utf8').trim().split('\n').filter(l => /^(AVERY|ROBIN) /.test(l));
const links = Object.fromEntries(lines.map(l => l.split(' ')));
const SIGN_A = process.env.SIGN_A !== '0';
const [FIRST, SECOND] = (process.env.ORDER || 'AVERY,ROBIN').split(',');
(async () => {
  const b = await chromium.launch({ executablePath: '/root/.cache/ms-playwright/chromium-1223/chrome-linux64/chrome' });
  const ctx = await b.newContext({ ignoreHTTPSErrors: true });
  const p = await ctx.newPage();
  const seen = [];
  p.on('response', r => { const u = new URL(r.url()); if (u.pathname.startsWith('/s/') || r.status() >= 400)
    seen.push(`${r.request().method()} ${u.pathname.replace(/\/s\/[A-Za-z0-9_-]{43}/, '/s/<cap>').replace(/\/sign\/[^/]+/, '/sign/<tok>')} ${r.status()}`); });
  const cookies = async (label) => console.log('COOKIES', label, (await ctx.cookies()).map(c => c.name).sort().join(','));
  const enter = async (who) => {
    await p.goto(links[who], { waitUntil: 'load', timeout: 60000 }); await p.waitForTimeout(1000);
    await p.getByRole('button', { name: /continue/i }).click(); await p.waitForLoadState('load'); await p.waitForTimeout(2500);
    await cookies(who + ' before consent');
    await p.locator('input[type=checkbox]').check();
    const consent = p.waitForResponse(r => new URL(r.url()).pathname === '/s/session/consent', { timeout: 30000 });
    await p.getByRole('button', { name: /review and sign/i }).click();
    const r = await consent;
    console.log('CONSENT', who, r.status());
    await p.waitForLoadState('load'); await p.waitForTimeout(8000);
    console.log('PAGE', who, (await p.evaluate(() => document.body.innerText)).replace(/\s+/g, ' ').slice(0, 160));
    return r.status();
  };
  const sign = async () => {
    const nf = p.getByRole('button', { name: /next field/i }); if (await nf.count()) { await nf.first().click(); await p.waitForTimeout(1500); }
    const tip = p.getByText('Click to insert field').first();
    if (!(await tip.count())) { console.log('NO TIP'); return; }
    const tb = await tip.boundingBox();
    for (const dy of [28, 44, 60, 80, 14]) {
      await p.mouse.click(tb.x + tb.width / 2, tb.y + tb.height + dy); await p.waitForTimeout(1200);
      if (await p.locator('[role=dialog]').count()) break;
    }
    const typed = p.locator('[role=dialog]').getByRole('tab', { name: /type/i });
    if (await typed.count()) { await typed.click(); await p.locator('[role=dialog] input').first().fill(FIRST === 'AVERY' ? 'Avery Example' : 'Robin Example'); }
    const ok = p.locator('[role=dialog]').getByRole('button', { name: /^(sign|save|insert|next|confirm)$/i }).first();
    if (await ok.count()) { await ok.click(); await p.waitForTimeout(1500); }
    const done = p.getByRole('button', { name: /complete|finish|sign document|submit/i }).last();
    if (await done.count()) { await done.click(); await p.waitForTimeout(1500);
      const yes = p.locator('[role=dialog]').getByRole('button', { name: /sign|complete|confirm|yes/i }).last(); if (await yes.count()) await yes.click();
      await p.waitForTimeout(9000); }
    console.log('AFTER SIGN', p.url().replace(/\/(s|sign)\/[^/?#]+/, '/$1/<tok>'), (await p.evaluate(() => document.body.innerText)).replace(/\s+/g, ' ').slice(0, 120));
  };
  const a = await enter(FIRST);
  if (SIGN_A) await sign();
  await cookies('after A');
  const bStatus = await enter(SECOND);
  console.log('RESPONSES', seen.join(' | '));
  console.log('RESULT A=' + a + ' B=' + bStatus);
  await b.close();
})().catch(e => { console.log('WALK ERROR', String(e).slice(0, 300)); process.exit(2); });
