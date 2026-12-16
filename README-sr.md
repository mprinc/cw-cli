Synced with commit: 70070f3

# Contextual-Walker

Систем за трајно чување и враћање радних контекста у iTerm2. Групише терминалске прозоре по пројекту, континуирано прати њихово стање и враћа их на захтјев.

## Шта

**Contextual-Walker (CW)** додаје слој „Context" изнад iTerm2. Context је именована група прозора који припадају једном пројекту или активности. CW памти који прозори припадају ком Context-у, какав им је layout (табови, панели, радни директоријуми, геометрија) и може их вратити након затварања.

## Зашто

Када радиш на више пројеката, имаш много iTerm прозора, табова и панела. Затварањем губиш layout. Поновно отварање значи ручно реконструисање свега. CW рјешава то — затвори прозоре пројекта, пребаци се на други, и касније врати први тачно какав је био.

## Како

- **Daemon** ради унутар iTerm2 (AutoLaunch скрипта), прати промјене layout-а преко iTerm2 Python API-ја
- Стање се чува у **SQLite** (`~/.contextual-walker/cw.sqlite`) са атомским трансакцијама
- **CLI** (`cw`) омогућава управљање Context-има из било ког терминала
- Затварање прозора означава га као `open=false` — остаје у Context-у и може се вратити
- Ако CW падне, iTerm наставља нормално — daemon ради у засебном процесу са свим грешкама ухваћеним

## Инсталација

```bash
# Уђи у пројекат
cd Contextual-Walker

# Једна команда ради СВЕ:
#   venv, pip install, база, daemon, man странице, completion
bash scripts/install.sh

# Активирај у тренутном shell-у (или отвори нови таб)
source ~/.bashrc   # или ~/.zshrc зависно од shell-а

# Рестартуј iTerm2 (daemon се аутоматски покреће)
```

## Брзи почетак

```bash
cw create МојПројекат           # Празан Context
cw create МојПројекат -a        # Креирај + додај тренутни прозор
cw join МојПројекат             # Додај тренутни прозор
cw join МојПројекат/Dev         # Додај тренутни, именуј "Dev"
cw join МојПројекат 3           # Додај по реф броју
cw join МојПројекат IoT         # Додај по iTerm наслову
cw leave                        # Уклони тренутни прозор из контекста
cw move МојПројекат/Dev         # Помјери таб у Context/Window
cw rename Старо Ново            # Преименуј Context или Context/Window
cw current                      # Прикажи тренутни контекст
cw list                         # Сви Context-и са живим статусом
cw windows                      # Прозори тренутног Context-а
cw windows -vv                  # Са табовима + панелима + CWD
cw windows --all                # СВИ iTerm прозори
cw go МојПројекат               # Скочи на задњи кориштени прозор
cw go 3                         # Скочи по реф броју
cw go IoT                       # Скочи по iTerm наслову
cw go -                         # Врати се на претходни Context
cw close                        # Затвори тренутни прозор (потврда)
cw close МојПројекат            # Сачувај и затвори
cw open МојПројекат             # Врати све назад
cw save                         # Форсирај snapshot
cw history МојПројекат          # Прикажи историју
cw history-pane                 # Историја команди текућег панела
cw backup                       # Бекап базе
cw restore-backup Ctx --from ~/.contextual-walker/backups/2026-10-13
cw refresh                      # Поново постави badge-ове и наслове
cw reload                       # Reload daemon кода (без рестарта iTerm-а)
```

## Инсталација са прилагођеним бекап фолдером

```bash
bash scripts/install.sh --backup-dir ~/Documents/CW-Backups
```

## Деинсталација

```bash
bash scripts/uninstall.sh
```

Скрипта **увијек прво направи бекап**, па тек онда уклања daemon, man странице, completion и опционо податке. Бекапови се чувају.

## Тестови

```bash
source .venv/bin/activate
python -m pytest tests/ -v
```

47 тестова: DB CRUD, модели, CLI помоћне функције, shell completion, конфигурација, DB миграција.

## Приказ имена Context-а у iTerm панелима

CW поставља корисничке варијабле на сваку сесију. За приказ:

```
iTerm → Settings → Profiles → General → Badge:
\(user.cw_context_name) / \(user.cw_window_name)
```

Сваки панел ће тада приказивати нпр. `МојПројекат / Development` као позадински badge.

## Брзи приступ: Hotkey прозор

Подеси iTerm2 Hotkey Window да можеш покренути `cw` команде из било које апликације без тражења слободног таба:

1. **iTerm → Settings → Keys → Hotkey → Create a Dedicated Hotkey Window**
2. Постави пречицу на `⌘⇧C` (Cmd+Shift+C)
3. Подеси стил прозора (нпр. "Floating", "Top of Screen")

Сад притисни `⌘⇧C` из било које апликације → куцај `cw go МојПројекат` → `⌘⇧C` поново да затвориш.

## CW Menu Bar — Accessibility дозвола

CW Menu Bar апликација може toggle-овати Hotkey Window симулацијом пречице. За то је потребна Accessibility дозвола:

1. **System Settings → Privacy & Security → Accessibility**
2. Додати и омогућити **iTerm.app**

## Документација

- [FEATURES.md](FEATURES.md) — преглед функционалности
- [COMMANDS-sr.md](COMMANDS-sr.md) — детаљна референца команди (српски)
- [COMMANDS.md](COMMANDS.md) — command reference (English)
- [ARCHITECTURE-sr.md](ARCHITECTURE-sr.md) — преглед архитектуре
- [DEV/ARCHITECTURE-DISCUSSION.md](DEV/ARCHITECTURE-DISCUSSION.md) — детаљна архитектонска дискусија
- [README.md](README.md) — овај фајл на енглеском

## Лиценца

MIT
