// Снимки стенда для README: node scripts/screenshots.mjs http://127.0.0.1:8765 docs/screenshots
// Проходит сценарий показа на живом стенде: уточнение и ответ, письмо и переписка, аналитика, проверка.
import { createRequire } from 'module';
const { chromium } = createRequire(import.meta.url)('playwright');
const [, , BASE, OUT] = process.argv;
const b = await chromium.launch();
const ctx = await b.newContext({ viewport: { width: 1360, height: 860 }, deviceScaleFactor: 2, colorScheme: 'dark' });
const p = await ctx.newPage();
const errors = [];
p.on('pageerror', e => errors.push(e.message));
p.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
const ask = async t => { await p.fill('#q', t); await p.keyboard.press('Enter'); await p.waitForTimeout(900); };
await p.goto(BASE + '/');
await ask('Можно ли начинать работы без подписанного договора?');
await ask('ДБРЦТ');
await p.screenshot({ path: `${OUT}/1-chat.png` });
await ask('Можно ли перенести лицензию на другое юрлицо при реорганизации?');
await p.screenshot({ path: `${OUT}/2-escalation.png` });
const post = (path, body) => p.evaluate(([u, d]) => fetch(u, { method: 'POST', body: JSON.stringify(d) }).then(r => r.json()), [path, body]);
const mail = await p.evaluate(() => fetch('/api/mail').then(r => r.json()));
const tid = mail.find(m => m.ticket && !m.incoming && /лиценз/i.test(m.subject + m.body))?.ticket; // не демонстрационное обращение
await post('/api/reply', { ticket: tid, text: 'Иван, добрый день!\nПодскажи, пожалуйста, по вопросу ниже.' });
await post('/api/reply', { ticket: tid, text: 'Добрый день!\n\nПеренос оформляется новым договором, прежняя лицензия аннулируется.\n\nС уважением,\nИван Петров', sender: 'owner.td@example.org', cc: 'quality@example.org' });
await p.goto(BASE + '/mail'); await p.waitForTimeout(900);
await p.screenshot({ path: `${OUT}/3-mail.png` });
await p.goto(BASE + '/quality'); await p.waitForTimeout(1500);
await p.screenshot({ path: `${OUT}/4-quality.png` });
await p.goto(BASE + '/proof'); await p.waitForTimeout(900);
await p.screenshot({ path: `${OUT}/5-proof.png` });
console.log(errors.length ? 'ОШИБКИ: ' + errors.join(' | ') : 'ошибок консоли нет');
await b.close();
