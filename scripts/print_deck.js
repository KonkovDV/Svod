// Печать презентации в PDF: по слайду на страницу 1280×720, с фоном. Вызывается из scripts/build_deck.py --pdf.
// Запуск вручную:  node scripts/print_deck.js docs/deck/index.html docs/deck/svod-deck.pdf
const { chromium } = require('playwright');
const path = require('path');

(async () => {
  const [, , src, out] = process.argv;
  if (!src || !out) { console.error('нужны два пути: исходный HTML и PDF'); process.exit(2); }
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 720 }, locale: 'ru-RU' });
  await page.goto('file://' + path.resolve(src), { waitUntil: 'load' });
  await page.evaluate(() => document.fonts.ready);
  await page.emulateMedia({ media: 'print', reducedMotion: 'reduce' });
  await page.evaluate(() => { window.dispatchEvent(new Event('beforeprint')); });
  await page.waitForTimeout(300);
  await page.pdf({ path: path.resolve(out), width: '1280px', height: '720px', printBackground: true, preferCSSPageSize: true });
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
