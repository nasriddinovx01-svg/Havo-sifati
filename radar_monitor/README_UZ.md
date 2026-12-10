# Radar monitoring — 1-bosqich

Bu paket `radar.meteo.uz` sahifasiga kirib, quyidagi radarlarni bittadan tanlashga
urinadi va har biri uchun skrinshot oladi:

- Bekobod
- Urganch
- Buxoro (Vaisala)
- Namangan (Vaisala)

## Muhim holat

Bu hozircha **sayt interfeysini tekshirish va radarlarni avtomatik tanlash prototipi**.
U hali:
- oxirgi 60 daqiqaning haqiqiy radar kadrlarini yuklab olmaydi;
- to'rtta radar tasvirini geografik koordinatalar bo'yicha birlashtirmaydi;
- GIF/MP4 animatsiya yaratmaydi;
- tuman chegaralari bo'yicha yog'in tahlili yoki 0–60 daqiqalik nowcast bermaydi;
- Telegramga xabar yubormaydi.

Bularni ishonchli qilish uchun saytning vaqtli radar kadrlarini beruvchi API/Network so'rovlari,
har bir radar qamrovining koordinatalari/proyeksiyasi va tumanlar GeoJSON chegaralari
aniqlanishi shart. Skrinshotlarni shunchaki qo'shib yuborish geografik jihatdan noto'g'ri
natija berishi mumkin.

## O'rnatish

Python 3.10+ kerak.

```bash
python -m venv .venv
# Windows:
.venv\\Scripts\\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

## Ishga tushirish

```bash
python radar_monitor.py
```

Natijalar `output/` papkasida:
- `site_inspection.json` — sahifadagi select, slider, button va canvas elementlari;
- `debug_initial.png` — boshlang'ich sahifa;
- radarlar bo'yicha PNG skrinshotlar;
- `run_report.json` — bajarilish holati.

Agar radar tanlanmasa, `output/site_inspection.json` va `output/debug_*.png`
fayllarini yuboring. Keyingi bosqichda aniq UI selektorlarini moslaymiz.

## Rejalashtirilgan yakuniy oqim

Har 20 daqiqada:
1. 4 radar bo'yicha so'nggi 60 daqiqalik radar kadrlarini olish.
2. Kadrlarni bir xil geografik koordinata tizimiga o'tkazish.
3. Qamrovlar ustma-ust tushgan joylarda dublikatlarni hisobga olib bitta mozaika tuzish.
4. Reflektivlikni (dBZ) saqlagan holda bitta MP4 animatsiya yaratish.
5. Kadrlar harakatidan ehtiyotkor 0–60 daqiqalik ekstrapolyatsion nowcast hisoblash.
6. Tuman GeoJSON chegaralari bilan kesishma qilib, kuzatilgan va kutilayotgan hududlarni alohida yozish.
7. Bitta umumiy Telegram xabari + bitta animatsiya yuborish.

Nowcast — radar aks-sadosining harakatini qisqa muddatga davom ettirib baholash; bu kafolatlangan
yog'in prognozi emas. Xabarda kuzatuv vaqti, ma'lumot yangiligi va ishonchlilik cheklovi ko'rsatiladi.
