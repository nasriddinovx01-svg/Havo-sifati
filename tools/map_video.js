/* Records the live precipitation map (Yog-in-prognoz-3soat) frame by frame and writes an MP4,
   so the video looks exactly like the site — the same style as the temperature video.
   Needs: playwright + ffmpeg. Run:  PAGE_URL=... node tools/map_video.js  */
const { chromium } = require('playwright');
const { execFileSync } = require('child_process');
const fs = require('fs');

const PAGE_URL = process.env.PAGE_URL || 'https://nasriddinovx01-svg.github.io/Yog-in-prognoz-3soat/';
const OUT = process.env.OUT || 'yogin_3soat.mp4';
const DIR = 'frames';
const W = parseInt(process.env.WIDTH || '820', 10);
const H = parseInt(process.env.HEIGHT || '1180', 10);

(async () => {
  fs.rmSync(DIR, { recursive: true, force: true });
  fs.mkdirSync(DIR);

  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: W, height: H }, deviceScaleFactor: 2 });
  page.on('console', m => { if (m.type() === 'error') console.log('page error:', m.text()); });

  console.log('opening', PAGE_URL);
  await page.goto(PAGE_URL, { waitUntil: 'load', timeout: 180000 });

  // wait until the page has its frames ready
  await page.waitForFunction(
    () => typeof NF !== 'undefined' && typeof show === 'function' && document.querySelectorAll('img.leaflet-image-layer').length > 0,
    null, { timeout: 180000 });
  await page.waitForTimeout(4000);

  const total = await page.evaluate(() => { try { stop(); } catch (e) {} return NF; });
  console.log('frames:', total);

  for (let k = 0; k < total; k++) {
    await page.evaluate(i => show(i), k);
    await page.waitForTimeout(700);               // let the overlay image swap finish
    const name = `${DIR}/f${String(k).padStart(3, '0')}.png`;
    await page.screenshot({ path: name });
    process.stdout.write(`.${k === total - 1 ? '\n' : ''}`);
  }
  await browser.close();

  execFileSync('ffmpeg', ['-y', '-framerate', '2', '-i', `${DIR}/f%03d.png`,
    '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2', '-c:v', 'libx264', '-preset', 'veryfast',
    '-pix_fmt', 'yuv420p', OUT], { stdio: 'inherit' });
  console.log('written', OUT, fs.statSync(OUT).size, 'bytes');
})().catch(e => { console.error(e); process.exit(1); });
