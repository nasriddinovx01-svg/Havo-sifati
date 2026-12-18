#!/usr/bin/env python3
"""Saytdan yog'in va harorat MP4 larini olib, Telegram kanalga yuboradi (09:00/09:05 va 15:00/15:05, Toshkent)."""
import array, base64, json, os, shutil, statistics, subprocess, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

SITE = "https://nasriddinovx01-svg.github.io/Yog-in-prognozi/"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("CHAT", "").strip() or "@kuzatuv_meteo"  # air_alert.py bilan bir xil kanal (secret kerak emas)
DRY = os.environ.get("DRY_RUN") == "true"  # sinov: video tayyorlanadi, yuborilmaydi
TK = timezone(timedelta(hours=5))
MM, AREA, FRAMES = 1.0, 0.03, 16  # >=1 mm/3 soat, hududning 3% i, dastlabki 48 soat

NOTE = ("Eslatma: ushbu prognozlar norasmiy bo'lib, xalqaro modellarning umumiy xulosasi asosida tuzilgan.\n"
        "Aniq va rasmiy ma'lumotlarni olish uchun O'zgidrometga murojaat qilishingiz mumkin.")


def get(name):
    with urllib.request.urlopen(f"{SITE}{name}?v={int(time.time())}", timeout=60) as r:
        return json.load(r)


def fresh_data(slot):
    """Bugun slot soatidan (08 yoki 14) keyin yangilangan data.json va temp.json ni kutadi (ko'pi bilan 40 daqiqa)."""
    since = datetime.now(TK).replace(hour=slot, minute=0, second=0, microsecond=0).timestamp() * 1000
    for _ in range(21):
        d, t = get("data.json"), get("temp.json")
        if DRY or min(d["saved"], t["saved"]) >= since:
            return d
        print("Bugungi ma'lumot hali chiqmagan, kutyapman...", flush=True)
        time.sleep(120)
    sys.exit("Bugungi ma'lumot yangilanmagan, hech narsa yuborilmadi")


def inside(x, y, geom):
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    c = False
    for ring in (r for p in polys for r in p):
        for a, b in zip(ring, ring[1:]):
            if (a[1] > y) != (b[1] > y) and x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]:
                c = not c
    return c


def has_rain(d, regions):
    R, C, NF = d["R"], d["C"], d["NF"]
    lat0, lon0, lat1, lon1 = 36.99679506289477, 55.998613833203024, 45.596891962756125, 73.00102100883107
    pts = [i * C + j for i in range(R) for j in range(C)
           if any(inside(lon0 + j * (lon1 - lon0) / (C - 1), lat0 + i * (lat1 - lat0) / (R - 1), f["geometry"])
                  for f in regions["features"])]
    models = [array.array("H", base64.b64decode(s)) for s in d["d"]]
    best = 0
    for k in range(FRAMES):
        wet = 0
        for p in pts:
            v = [m[p * NF + k] for m in models if m[p * NF + k] != 65535]
            wet += bool(v) and statistics.median(v) / 100 >= MM
        best = max(best, wet / len(pts))
    print(f"Yog'inli hudud (eng yuqori): {best:.1%}")
    return best >= AREA


# Serverdagi Chrome (Linux) AAC kodlay olmaydi. Sayt AudioEncoder(mp4a) ni so'raganda PCM ni yig'ib,
# ffmpeg ga beramiz va tayyor AAC kadrlarini saytga qaytaramiz. Boshqa kodeklar (video) o'zgarmaydi.
AAC_SHIM = r"""
(() => {
  const Native = window.AudioEncoder;
  if (!Native) return;
  const isAac = c => c && /^mp4a/i.test(c.codec || "");
  class AacShim {
    constructor(init) { this._i = init; this._state = "unconfigured"; this._cfg = null; this._ch = null; this._t0 = null; this._sr = 48000; this.encodeQueueSize = 0; }
    get state() { return this._state; }
    configure(cfg) { this._cfg = cfg; this._state = "configured"; }
    encode(ad) {
      const n = ad.numberOfChannels, f = ad.numberOfFrames;
      if (this._t0 === null) { this._t0 = ad.timestamp; this._ch = Array.from({length: n}, () => []); }
      for (let c = 0; c < n; c++) {
        const a = new Float32Array(f);
        ad.copyTo(a, {planeIndex: c, format: "f32-planar"});
        this._ch[c].push(a);
      }
      this._sr = ad.sampleRate;
    }
    async flush() {
      if (!this._ch || !this._ch[0].length) return;
      const nch = this._cfg.numberOfChannels || this._ch.length;
      const outSr = this._cfg.sampleRate || this._sr;
      const len = this._ch[0].reduce((s, a) => s + a.length, 0);
      const inter = new Float32Array(len * nch);
      for (let c = 0; c < nch; c++) {
        const src = this._ch[Math.min(c, this._ch.length - 1)];
        let k = 0;
        for (const a of src) for (let i = 0; i < a.length; i++) inter[(k++) * nch + c] = a[i];
      }
      const bytes = new Uint8Array(inter.buffer);
      let bin = "";
      for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      const b64 = await window.__aac(btoa(bin), this._sr, outSr, nch, this._cfg.bitrate || 128000);
      const raw = atob(b64), d = new Uint8Array(raw.length);
      for (let i = 0; i < raw.length; i++) d[i] = raw.charCodeAt(i);
      const frames = []; let pos = 0, asc = null;
      while (pos + 7 <= d.length) {
        if (d[pos] !== 0xFF || (d[pos + 1] & 0xF0) !== 0xF0) { pos++; continue; }
        const hdr = (d[pos + 1] & 1) ? 7 : 9;
        const fl = ((d[pos + 3] & 3) << 11) | (d[pos + 4] << 3) | (d[pos + 5] >> 5);
        if (fl < hdr || pos + fl > d.length) break;
        if (!asc) {
          const obj = (d[pos + 2] >> 6) + 1, fi = (d[pos + 2] >> 2) & 15, cc = ((d[pos + 2] & 1) << 2) | (d[pos + 3] >> 6);
          asc = new Uint8Array([(obj << 3) | (fi >> 1), ((fi & 1) << 7) | (cc << 3)]);
        }
        frames.push(d.slice(pos + hdr, pos + fl));
        pos += fl;
      }
      const dur = Math.round(1024 * 1e6 / outSr);
      frames.forEach((fr, i) => {
        const chunk = new EncodedAudioChunk({type: "key", timestamp: this._t0 + i * dur, duration: dur, data: fr});
        const meta = i === 0 ? {decoderConfig: {codec: this._cfg.codec, sampleRate: outSr, numberOfChannels: nch, description: asc}} : undefined;
        this._i.output(chunk, meta);
      });
      this._ch = null; this._t0 = null;
    }
    close() { this._state = "closed"; }
    reset() { this._ch = null; this._t0 = null; this._state = "unconfigured"; }
  }
  class AE {
    constructor(init) { this._init = init; this._impl = null; }
    configure(cfg) { this._impl = isAac(cfg) ? new AacShim(this._init) : new Native(this._init); this._impl.configure(cfg); }
    encode(x) { this._impl.encode(x); }
    flush() { return this._impl ? this._impl.flush() : Promise.resolve(); }
    reset() { if (this._impl) this._impl.reset(); }
    close() { if (this._impl) this._impl.close(); }
    get state() { return this._impl ? this._impl.state : "unconfigured"; }
    get encodeQueueSize() { return this._impl ? this._impl.encodeQueueSize : 0; }
    static isConfigSupported(cfg) {
      if (isAac(cfg)) return Promise.resolve({supported: true, config: {codec: cfg.codec, sampleRate: cfg.sampleRate, numberOfChannels: cfg.numberOfChannels, bitrate: cfg.bitrate}});
      return Native.isConfigSupported(cfg);
    }
  }
  window.AudioEncoder = AE;
})();
"""


def aac_encode(b64, in_sr, out_sr, nch, bitrate):
    """Brauzerdan kelgan float32 PCM (interleaved) -> ffmpeg -> AAC-LC (ADTS), base64."""
    pcm = base64.b64decode(b64)
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(int(in_sr)), "-ac", str(int(nch)), "-i", "pipe:0",
         "-ar", str(int(out_sr)), "-c:a", "aac", "-b:a", str(int(bitrate)), "-f", "adts", "pipe:1"],
        input=pcm, capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg xatosi: " + p.stderr.decode("utf-8", "ignore")[-300:])
    print(f"Audio AAC ga o'girildi: {len(p.stdout) / 1024:.0f} KB", flush=True)
    return base64.b64encode(p.stdout).decode()


def render(kinds):
    from playwright.sync_api import sync_playwright
    out = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(accept_downloads=True, timezone_id="Asia/Tashkent",
                                viewport={"width": 1200, "height": 900})
        page.on("console", lambda m: m.type in ("error", "warning") and print("sayt:", m.text))
        if shutil.which("ffmpeg"):
            page.expose_function("__aac", aac_encode)
            page.add_init_script(AAC_SHIM)
        else:
            print("OGOHLANTIRISH: ffmpeg topilmadi, audio kodlanmaydi (workflow'ga ffmpeg o'rnating)")
        page.goto(SITE, wait_until="load", timeout=120000)
        # T harorat kodi ichida (IIFE) yopiq, tashqaridan ko'rinmaydi -> tayyorlik #tstatus matni bilan tekshiriladi
        page.wait_for_function(
            "() => typeof D !== 'undefined' && D && "
            "document.getElementById('tstatus') && document.getElementById('tstatus').textContent.trim().length > 0",
            timeout=180000)
        page.wait_for_timeout(10000)  # xarita qatlamlari va momaqaldiroq yuklansin
        for kind in kinds:
            button, menu, msg = ("#vid", "#pMenu", "#vmsg") if kind == "yogin" else ("#tvid", "#tMenu", "#tvmsg")
            try:
                with page.expect_download(timeout=600000) as dl:
                    page.locator(button).evaluate("e => e.click()")
                    page.locator(f'{menu} [data-action="general"]').evaluate("e => e.click()")
            except Exception:
                print("Sayt xabari:", page.locator(msg).text_content())
                raise
            name = dl.value.suggested_filename
            if not name.endswith(".mp4"):
                sys.exit(f"MP4 o'rniga {name} chiqdi")
            dl.value.save_as(name)
            size = os.path.getsize(name) / 1048576
            print(f"{name}: {size:.1f} MB")
            if size > 49:
                sys.exit("Video 50 MB cheklovidan katta")
            out[kind] = name
        browser.close()
    return out


def send(path, title):
    import requests
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendVideo", timeout=300,
                              data={"chat_id": CHAT, "caption": f"{title}\n\n{NOTE}",
                                    "reply_markup": json.dumps({"inline_keyboard": [[{"text": "🗺 Xaritani ochish", "url": SITE}]]}),
                                    "supports_streaming": "true", "width": 1080, "height": 1350},
                              files={"video": f}).json()
    except Exception as e:
        sys.exit(f"Yuborishda xato: {type(e).__name__}")  # token logga chiqmasin
    if not r.get("ok"):
        sys.exit(f"Telegram: {r.get('description')}")
    print("Yuborildi:", path)


def wait_until(hour, minute):
    now = datetime.now(TK)
    seconds = (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - now).total_seconds()
    if seconds > 0 and os.environ.get("NO_WAIT") != "true":
        time.sleep(seconds)


def main():
    if not DRY and not (TOKEN and CHAT):
        sys.exit("TELEGRAM_BOT_TOKEN yoki TELEGRAM_CHAT_ID yo'q")
    slot = 8 if datetime.now(TK).hour < 14 else 14  # ertalabki yoki kunduzgi yuborish
    rain = has_rain(fresh_data(slot), get("regions.json"))
    videos = render((["yogin"] if rain or DRY else []) + ["harorat"])
    if DRY:
        return
    wait_until(slot + 1, 0)
    first = None
    if "yogin" in videos:
        send(videos["yogin"], "🌧 O‘zbekiston bo‘yicha 3 kunlik yog‘in prognozi")
        first = time.time()
    wait_until(slot + 1, 5)
    if first and os.environ.get("NO_WAIT") != "true":
        time.sleep(max(0, first + 300 - time.time()))  # kechiksa ham orada 5 daqiqa
    send(videos["harorat"], "🌡 O‘zbekiston bo‘yicha 3 kunlik harorat prognozi")


if __name__ == "__main__":
    main()
