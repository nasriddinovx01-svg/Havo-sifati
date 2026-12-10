# Radar monitoring — Telegram yuborish ulangan versiya

## Joylashtirish
- `.github/workflows/radar.yml` — repozitoriy ildizida
- `radar_monitor/radar_monitor.py`
- `radar_monitor/districts.json`
- `radar_monitor/requirements.txt`

## GitHub Secrets
- `TELEGRAM_BOT_TOKEN`
- `CHAT_ID` (masalan `@kanal`)

Bot kanalga administrator qilib qo‘yilishi kerak.

## Nima ishlaydi
- Har 20 daqiqada workflow ishga tushadi.
- radar.meteo.uz saytida 4 radar ko‘rinishini olishga urinadi.
- GeoJSON tumanlar bazasini tekshiradi.
- Telegramga matnli xabar va umumiy radar tasvirini yuboradi.
- `output/radar_60min.gif` mavjud bo‘lsa, uni Telegramga `sendAnimation` bilan yuboradi.

## Muhim texnik cheklov
Hozirgi manba kodda saytning vaqtli radar kadrlarini yuklash endpointi va kadrlarning
geografik extent/proyeksiyasi aniqlanmagan. Shu sababli bu paket haqiqiy 60 daqiqalik
animatsiyani o‘zi yaratmaydi va rangli radar pikselini tuman poligoniga bog‘lab,
yog‘in bor deb xulosa chiqarmaydi. U mavjud bo‘lmagan natijani to‘qib yozmaydi.
