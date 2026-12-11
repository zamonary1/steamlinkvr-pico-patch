# steamlinkvr-patcher

Патчер Steam Link VR для **Pico 4**: стрим заполняет весь обзор шлема и идёт в
полном разрешении глазного буфера (2112×2112 на глаз вместо 1088×1088).

Работает **с любой версией** APK: ни один патч не привязан к адресу. Места
поиска находятся по **именам функций** (библиотека не стриплена) и по **форме
инструкций**, а не по байтовым сигнатурам конкретной сборки. Если правило не
нашло своё место — инструмент честно пишет «не найдено» и ничего не портит.

*EN:* patches the Steam Link VR client for Pico 4: the streamed image fills the
eye panel and the stream runs at the eye buffer resolution. Every patch is
located by symbol and instruction shape, so it is not tied to one APK build.

---

## 1. Что чинится

### 1.1 Геометрия: «окошко» вместо полного обзора (3 бага в клиенте)

Рантайм Pico укладывает projection-слой **1:1 пикселями** на панель, а не
растягивает его по FOV. Клиент же создаёт свопчейн стрима по размеру видео
(1088×1088), поэтому картинка занимала 1088/2112 = 52% панели по горизонтали.

| # | Что | Где |
|---|---|---|
| P1 | свопчейн стрима = размер глазного буфера | `QSVLRendererXR::FlipFrame` |
| P2 | не отдавать третий projection-слой (он накрывал кадр полосой) | `QSVLRendererXR::GetProjectionLayers` |
| P3 | `AtlasMode` = то, что реально кодирует хост | `QSVLRendererXR::FlipFrame` |

`AtlasMode` клиент вычисляет сам из геометрии кадра (`ratio <= 1.5 ? 2 : 0`) и
промахивается, поэтому режим прибивается к значению хоста:

| раскладка хоста | `AtlasMode` клиента |
|---|---|
| 4 слайса стопкой (`w × 4h`) | `0` |
| 2 ряда (`w × 2h`) | `2` |

### 1.2 Резкость: потолок 1088 (это не кодек и не APK)

Потолок задаёт хост-драйвер SteamVR. В его `SetStreamSize` высота вида
умножается на число слайсов, а атлас зажимается в 4352 px:

| mode | атлас | при 1344 | итог |
|---|---|---|---|
| 0 | `w × 4h` | 5376 > 4352 | сжатие до **1088** |
| 2 | `w × 2h` | 2688 | **1344** проходит |

Режим выбирает одна функция драйвера по обычной настройке:

```c
if (IVRSettings->GetInt("driver_vrlink", "foveationMode", 0) & ~2)  // 1, 3, ...
    desired = 2;      // атлас w x 2h, потолок 2176
else
    desired = 0;      // 4 слайса, потолок 1088
```

Поэтому со стороны ПК нужны два ключа, а в APK — `--atlas-mode 2`:

```
driver_vrlink.foveationMode              = 1      (1 или 3 — «два ряда»)
driver_vrlink.nonFoveatedStreamFormatWidth = 2112 (ширина в этом режиме)
```

Патчер умеет писать их сам (`--set-vrsettings`).

### 1.3 Старая прошивка (Pico OS 5.8.x): вечная загрузка / чёрный экран

Система узнаёт «activity resumed» только через ~2.2 с после старта VR-активити,
а клиент делает цикл home→return раньше. Сессия OpenXR остаётся в IDLE —
бесконечное кольцо. Два патча:

| # | Что | Где |
|---|---|---|
| T | задержка home→return `300` → `4000` мс | `VRLink.onCreate` (classes.dex) |
| R | на RESUME вместо невозможного `upshift(READY)` — штатный teardown+ready | `libpxrruntime.so` |

DEX-патч не ищет байты: он парсит таблицы dex, находит `postDelayed` и литерал
задержки перед вызовом, поэтому переживает пересборку байткода. Контрольная
сумма и SHA-1 заголовка dex пересчитываются.

---

## 2. Структура проекта

```
patch.py                 точка входа (CLI)
slvr/
  formats.py             ELF64 и DEX: только то, что нужно для поиска
  arm64.py               кодирование/распознавание инструкций AArch64
  scene.py               патчи libvrlink_scene.so (P1/P2/P3)
  runtime.py             патч libpxrruntime.so (RESUME), поиск код-пещеры
  dexfile.py             патч classes*.dex (задержка home→return)
  apk.py                 перепаковка, zipalign, apksigner, adb, pull libs
  settings.py            steamvr.vrsettings (foveationMode и ширина)
  cli.py                 разбор аргументов и отчёт
tools/compare.py         дифф двух APK по членам (и по байтам с --bytes)
```

## 3. Использование

```bash
# 1. посмотреть, что за APK и какие правила к нему применимы (ничего не меняет)
python3 patch.py --info /путь/SteamLinkVR.apk

# 2. собрать резкую сборку (2 ряда) и сразу привести конфиг SteamVR
python3 patch.py /путь/SteamLinkVR.apk \
    --atlas-mode 2 --set-vrsettings --stream-width 2112

# 3. старая прошивка 5.8.x: подложить библиотеки рантайма Pico и починить сессию
python3 patch.py --pull-libs ./pico-libs            # вытащить из шлема по adb
python3 patch.py /путь/SteamLinkVR.apk \
    --bundle-libs ./pico-libs --patch-runtime --dex-delay 4000 \
    --atlas-mode 2 --set-vrsettings --install
```

Полезные флаги: `--eye-size` (по умолчанию 2112), `--atlas-mode {0,2}`,
`--stream-width`, `--dex-delay`, `--ks`, `--no-sign`, `--install`, `--serial`.

После `--set-vrsettings` **перезапустите SteamVR**: `vrserver` читает конфиг на
старте.

### Откат

* APK: поставить штатный (`adb uninstall com.valvesoftware.steamlinkvr` →
  `adb install исходный.apk`).
* Конфиг: `--atlas-mode 0 --set-vrsettings` (или `foveationMode = 0`).

## 3.1. Порядок для Pico OS 5.8.x (проверенный)

На этой прошивке работает **только сборка из Pico Store**: в ней `VRLink`
планирует цикл home→return, без которого рантайм не отдаёт RESUME и приложение
висит на кольце. В APK из комплекта SteamVR этого кода нет вообще (в его dex у
`VRLink` нет ни одного `postDelayed`), поэтому патчер теперь **отказывается**
собирать из него «старую прошивку»:

```
error: this APK has no home->return cycle in VRLink ...
       use the build from the Pico Store instead
```

Шаги с нуля:

```bash
cd steamlinkvr-patcher

# 1) один раз: забрать системные библиотеки OpenXR со шлема
python3 patch.py --pull-libs ./pico-libs

# 2) база — APK из Pico Store.
#    Вариант A: приложение установлено на шлеме и вы его ещё не заменяли
python3 patch.py --pull-apk --pull-apk-dir ./apk
#    Вариант B: у вас уже есть файл store-сборки
#    python3 patch.py ./apk/steamlinkvr-store.apk ...   (см. шаг 3)

# 3) собрать и поставить
python3 patch.py ./apk/steamlinkvr-installed.apk \
    --bundle-libs ./pico-libs --patch-runtime \
    --dex-delay 4000 --atlas-mode 2 --set-vrsettings --install
```

Что должно быть в выводе (признак, что сборка правильная):

```
  [T] VRLink;.onCreate              delay 300 -> 4000 ms
  [R] cave   0x7b16c: flag 0x4048, action 9, manage_state 0x35c08, exit 0x35f98
applied 7 edit(s)
```

Если вместо `[T] VRLink;.onCreate …` стоит `skipped: classes.dex` — база не та,
и на 5.8.x будет вечная загрузка.

Перед заменой приложения сохраните store-APK: после установки нашей сборки
`--pull-apk` будет забирать уже её.

### Проверка после установки

```bash
# 1) SteamVR на ПК должен быть запущен: без него клиент тоже висит в загрузке
pgrep -x vrserver || steam -applaunch 250820

# 2) лог клиента: должно появиться
adb logcat | grep 'Stream was rendered'

# 3) лог драйвера: нужная строка
grep 'Stream views' ~/.steam/steam/logs/driver_vrlink.txt | tail -1
# Stream views 2112x2112, outer 2112x2112 (target square view size 2112,
# aspect ratio 1.00), atlas 2112x4224, mode 2
```

### Если у вас более новая версия Steam Link

Ставьте её из Pico Store, затем:

```bash
python3 patch.py --pull-apk --pull-apk-dir ./apk     # забрать свежую сборку
python3 patch.py --info ./apk/steamlinkvr-installed.apk   # проверить правила
python3 patch.py ./apk/steamlinkvr-installed.apk \
    --bundle-libs ./pico-libs --patch-runtime --atlas-mode 2 --set-vrsettings --install
```

Проверено на 2.0.25. На новой версии правила ищут символы и форму инструкций, а
не адреса; если что-то не совпадёт, `--info` и вывод патчера скажут об этом
прямо, и установка не будет молчаливой поломкой.

## 4. Проверка

Патчер считается рабочим, потому что его вывод **побайтово** совпадает с
эталонной сборкой, которая проверена на устройстве:

```bash
python3 patch.py store.apk --bundle-libs ./pico-libs --patch-runtime \
        --atlas-mode 2 --no-sign -o /tmp/out.apk
python3 tools/compare.py /tmp/out.apk эталон.apk
# identical: 121 of 121 common members
```

Замеры на Pico 4 (стереокомпозит `screencap`, 4320×2160):

| поток на глаз | атлас | заполнение кадра |
|---|---|---|
| 1088×1088 (сток) | 1088×4352 | 51.7% × 37.4% |
| 1088×1088 (P1+P2+P3) | 1088×4352 | 98.3% × 97.1% |
| 1920×1920 (mode 2) | 1920×3840 | 98.3% × 98.2% |
| **2112×2112** (mode 2) | **2112×4224** | 98.2% × 97.1% |

## 5. Что именно меняется в APK

Дифф рабочей сборки со стоковой (`tools/compare.py --bytes`):

| member | сток | патч | что |
|---|---|---|---|
| `lib/arm64-v8a/libvrlink_scene.so` | `8a3f2f09…` | `1d3a7f83…` | P1 (2 слова), P2 (1 слово), P3 (1 слово) |
| `classes.dex` | `fc21875e…` | `4fc28102…` | задержка 300→4000 + заголовок dex |
| `libpxrruntime.so` | нет в стоке | подложен | библиотеки рантайма + патч R |
| `libopenxr_loader.so` и др. | `755272` | `1046856` | библиотеки Pico со шлема (сайдлоад) |

`AndroidManifest.xml` и `resources.arsc` в сравниваемых APK тоже различаются, но
это **не наши правки**: рабочая сборка сделана из APK Pico Store, а не из
комплекта SteamVR — это разные базовые сборки 2.0.25.

## 6. Пределы применимости

* **APK из комплекта SteamVR не запускается на Pico OS 5.8.x** — в его
  `VRLink` вообще нет `postDelayed`/цикла home→return (проверено: в его dex нет
  такой пары, а сессия остаётся в IDLE). Для этой прошивки нужна сборка из Pico
  Store; для более новых прошивок штатный APK должен работать как есть.
* `--atlas-mode` и `foveationMode` обязаны совпадать. Несовпадение даёт
  «растянуто в 2 раза по вертикали / видно половину» — это не поломка патча, а
  рассогласование раскладок.
* `P2` (третий слой) отключён целиком: если в новой версии этот слой несёт
  полезный оверлей/фейд, визуально это может быть заметно.
* Режим 2 на 2112×4224 грузит декодер сильнее: при подвисаниях
  `--stream-width 1920`.
* Патч R (runtime) рассчитан на современные `libpxrruntime.so`; на незнакомой
  сборке он сообщит «site not found» и будет пропущен — APK при этом останется
  валидным.

## 7. Лицензия

Код — MIT. APK Steam Link VR и библиотеки Pico — собственность Valve и Pico;