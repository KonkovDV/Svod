// Запись показа стенда одним дублем: node scripts/record_demo.mjs http://127.0.0.1:8000 <папка> [токен]
// Браузер проходит сценарий из docs/DEMO.md на живом стенде: три сценария заказчика, «Учтите также», ход рассуждения,
// почту службы качества, аналитику и проверку пересказа. Монтажа нет: это непрерывная запись до 2:50, без вырезок и
// склеек (п. 4.5 Положения); подписи к сценам показываются в углу кадра — подписи и пояснения правила разрешают.
// Результат — demo.webm (и demo.mp4, если есть ffmpeg), снимки ключевых экранов и scenes.txt с временем начала
// каждой сцены — по нему удобно наговаривать текст из docs/DEMO.md.
import { createRequire } from 'module';
import { execFileSync } from 'child_process';
import { renameSync, readdirSync, writeFileSync } from 'fs';
const { chromium } = createRequire(import.meta.url)('playwright');
const [, , BASE, OUT, TOKEN = ''] = process.argv;
const W = 1280, H = 720;
const LICENSE = 'Можно ли перенести лицензию на другое юрлицо при реорганизации?';

const b = await chromium.launch();
const ctx = await b.newContext({ viewport: { width: W, height: H }, colorScheme: 'dark', recordVideo: { dir: OUT, size: { width: W, height: H } } });
const p = await ctx.newPage();
const errors = [];
p.on('pageerror', e => errors.push(e.message));
const t0 = Date.now();
const scenes = [];
// Подпись к сцене: плашка в правом нижнем углу, над полем ввода; после перехода на другую вкладку возвращается
const CAP = 'position:fixed;right:18px;bottom:96px;z-index:99999;max-width:46%;padding:12px 16px;border-radius:12px;'
  + 'background:rgba(11,10,8,.9);color:#f5f1e7;font:600 17px/1.35 Manrope,system-ui,sans-serif;'
  + 'border:1px solid rgba(255,200,30,.6);box-shadow:0 12px 30px rgba(0,0,0,.45);pointer-events:none';
let said = '';
// NO_CAPTIONS=1 — запись без подписей: только экран стенда, как есть
const cap = (text = said) => { said = text; if (process.env.NO_CAPTIONS) return Promise.resolve(); return p.evaluate(([t, css]) => {
  let el = document.getElementById('demo-cap');
  if (!el) { el = document.createElement('div'); el.id = 'demo-cap'; el.setAttribute('style', css); document.body.appendChild(el); }
  el.textContent = t;
}, [text, CAP]); };
const scene = async (name, text) => { scenes.push(`${new Date(Date.now() - t0).toISOString().substr(14, 5)}  ${name}`); if (text) await cap(text); };
const go = async url => { await p.goto(url); await cap(); };
const pause = ms => p.waitForTimeout(ms);
const shot = name => p.screenshot({ path: `${OUT}/${name}.png` });
// Ждём, пока агент ответит и (если подключена модель) проверенный пересказ заменит мгновенный ответ
const settle = async () => { await pause(900); for (let i = 0; i < 40 && await p.locator('.wait').count(); i++) await pause(500); await pause(600); };
const ask = async (q, read = 4000) => { await p.fill('#q', ''); await p.type('#q', q, { delay: 14 }); await p.keyboard.press('Enter'); await settle(); await pause(read); };
const pick = async (text, read = 4000) => { await p.getByRole('button', { name: text, exact: false }).last().click(); await settle(); await pause(read); };

await go(BASE + '/');
await scene('1. Стенд: четыре регламента задачи, поиск, модель', '«Свод» — помощник сотрудника и инструмент службы качества. Отвечает только по регламентам задачи');
await pause(5000);
await scene('2. Правила подразделений разные — агент спрашивает, затем отвечает по п. 8.4 и подсказывает, что ещё учесть', 'Правила подразделений разные — агент уточняет подразделение, затем отвечает по пункту и подсказывает, что ещё учесть');
await ask('Можно ли начинать работы без подписанного договора?', 3500);
await pick('ДБРЦТ', 4000);
await p.mouse.wheel(0, 600); await pause(6000);
await shot('1-chat');
await scene('3. Комплексный проект — правила раздельно, чужое правило не подставляется', 'Комплексный проект — правила подразделений раздельно; где правила нет, агент так и говорит');
await ask('Проект комплексный: ИБ и ДБРЦТ. За сколько до подачи предложения заказчику инициировать заявку на пресейл?', 7500);
await scene('4. В пункте два случая — агент спрашивает, какой ваш, и даёт однозначную инструкцию', 'В пункте два сценария — агент спрашивает, какой ваш, и даёт однозначную инструкцию');
await ask('Что делает Архитектор, когда берёт в работу заявку на пресейл в ДБРЦТ?', 4000);
await pick('Данных для оценки недостаточно', 6000);
await scene('5. Другими словами и по-английски; ход рассуждения агента', 'Вопрос по-английски. Ход рассуждения: каждый шаг виден, решение об ответе принимает код, а не модель');
await p.click('#tracesw');
await ask('Who approves the estimate in IB?', 8000);
await p.click('#tracesw');
await scene('6. Ответа в регламентах нет — пример заказчика: письмо в службу качества, сотрудник в копии', 'Пример заказчика: ответа в регламентах нет — агент не выдумывает, а создаёт обращение в службу качества');
await ask(LICENSE, 7000);
await shot('2-escalation');

await scene('7. Служба качества отвечает из почты: промежуточное письмо, затем ответ владельца процесса', 'Служба качества отвечает из своей почты. Просьба к коллеге — не ответ; ответ владельца процесса агент сохраняет');
await go(BASE + '/mail' + (TOKEN ? `?token=${TOKEN}` : ''));
await pause(2000);
const ticket = await p.evaluate(async () => {
  const letters = await (await fetch('/api/mail')).json();
  return (letters.find(m => m.ticket && !m.incoming && /лиценз/i.test(m.subject + m.body)) || {}).ticket;
});
if (!ticket) errors.push('нет письма о лицензии в почте');
const mail = async (text, sender, read) => {
  await p.evaluate(async ([ticket, text, sender, token]) => {
    await fetch('/api/reply', { method: 'POST', headers: token ? { 'X-Admin-Token': token } : {}, body: JSON.stringify({ ticket, text, sender, cc: sender ? 'quality@example.org' : undefined }) });
  }, [ticket, text, sender, TOKEN]);
  await p.reload(); await cap(); await pause(1200);
  const mine = p.locator('#letters li', { hasText: ticket }).first();
  if (await mine.count()) await mine.click();
  await pause(read);
};
try {
  await mail('Иван, добрый день!\nПодскажи, пожалуйста, по вопросу ниже.', undefined, 5500);
  await mail('Добрый день!\n\nПеренос оформляется новым договором, прежняя лицензия аннулируется.\n\nС уважением,\nИван Петров', 'owner.td@example.org', 7000);
  await shot('3-mail');
} catch (e) { errors.push('почта: ' + e.message); }

await scene('8. Другой сотрудник спрашивает то же своими словами — ответ службы качества сразу', 'Другой сотрудник спрашивает своими словами — и сразу получает ответ службы качества');
await go(BASE + '/');
await pause(1200);
await p.selectOption('#user', { index: 1 });
await pause(800);
await ask('А можно перенести лицензию на другое юрлицо, если идёт реорганизация?', 7500);

await scene('9. Аналитика для службы качества: чего нет в регламентах, радар расхождений', 'Для службы качества: на что нет ответа в регламентах, каких документов не хватает, где подразделения расходятся');
await go(BASE + '/quality');
await pause(4500);
await shot('4-quality');
await p.mouse.wheel(0, 1300); await pause(4000);
await p.mouse.wheel(0, 1300); await pause(4500);

await scene('10. Проверка пересказа: подставная модель ошибается — проверка отклоняет каждую ошибку', 'Модель только пересказывает, и каждое её утверждение проверяется: подставные ошибки отклонены все');
await go(BASE + '/proof');
await pause(8000);
await shot('5-proof');
await scene('конец');

const video = p.video();
await ctx.close();
await b.close();
const file = await video.path();
renameSync(file, `${OUT}/demo.webm`);
writeFileSync(`${OUT}/scenes.txt`, scenes.join('\n') + '\n');
try {
  execFileSync('ffmpeg', ['-y', '-loglevel', 'error', '-i', `${OUT}/demo.webm`, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '23', `${OUT}/demo.mp4`]);
} catch (e) { /* без ffmpeg остаётся webm */ }
console.log(scenes.join('\n'));
console.log(errors.length ? 'ОШИБКИ: ' + errors.join(' | ') : 'ошибок на страницах нет', readdirSync(OUT).join(' '));
