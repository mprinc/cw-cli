Synced with commit: 70070f3

# CW Референца команди

Све команде подржавају `-h` / `--help` за помоћ у терминалу.

## `cw list`

Приказује све Context-е са тренутним статусом. Контактира daemon да упореди стање базе са живим iTerm стањем. Ако се не поклапају, пријављује разлике.

```bash
cw list
```

Примјер излаза:
```
CONTEXT              STATUS       WINDOWS      UPDATED
────────────────────────────────────────────────────────────
EcoColabo            ● OPEN       2/3          18:14
Contextual-Walker    ● OPEN       1/1          18:12
HZZ                  ○ CLOSED     0/1          Oct 06
PlayFormers          ◐ PARTIAL    1/3          Oct 04

✓ DB and iTerm state match.
```

Иконе статуса:
- `●` OPEN — сви прозори отворени
- `◐` PARTIAL — неки отворени, неки затворени
- `○` CLOSED — ниједан прозор отворен

Ако daemon не ради, приказује само стање из базе уз упозорење.

---

## `cw create <име>`

Креира нови празан Context. Прозори се додају експлицитно са `cw join`.

```bash
cw create МојПројекат                             # Празан Context
cw create МојПројекат -a                          # Креирај + додај тренутни прозор
cw create МојПројекат -a -d "Frontend развој"     # Креирај + додај + опис
```

Опције:
- `-d`, `--description TEXT` — опциони опис
- `-a`, `--add` — додај и тренутни прозор у нови Context

---

## `cw join <име>[/<име_прозора>] [<циљ>]`

Додаје прозор у постојећи Context. Име може садржати `/ИмеПрозора` за именовање прозора. Циљ може бити број (реф) или iTerm наслов прозора. Без циља додаје тренутни (фокусирани) прозор.

```bash
cw join МојПројекат                       # Додај тренутни прозор
cw join МојПројекат/Dev                   # Додај тренутни, именуј "Dev"
cw join МојПројекат 3                     # Додај по реф броју
cw join МојПројекат IoT                   # Додај по iTerm наслову
cw join МојПројекат/Dev IoT              # Додај IoT, именуј "Dev"
```

Опције:
- `-w`, `--window-name TEXT` — име прозора (преузима приоритет над `/ИмеПрозора`)

Аутокомплит за други аргумент нуди iTerm наслове прозора.

---

## `cw leave [<циљ>]`

Уклони прозор из контекста. Без аргумента уклања тренутни (фокусирани) прозор. Прозор остаје отворен у iTerm-у али CW га више не прати.

```bash
cw leave                         # Тренутни прозор (тражи потврду)
cw leave -y                      # Без потврде
cw leave LitTerra/ДРУЖБА         # По имену Context/Window
cw leave 14                      # По реф броју
cw leave IoT                     # По iTerm наслову
```

Опције:
- `-y`, `--yes` — прескочи потврду

Ово је експлицитна промјена чланства. Затварање прозора НЕ уклања га из контекста — само `cw leave` то ради.

---

## `cw rename <циљ> <ново_име>`

Преименуј Context или Window унутар Context-а.

```bash
cw rename СтароИме НовоИме                       # Преименуј Context
cw rename МојПројекат/СтариПрозор НовоИме        # Преименуј Window
```

Аутокомплит ради за имена контекста и Context/Window путање.

---

## `cw open <име>[/<прозор>]`

Враћа затворене прозоре Context-а. Реконструише прозоре са сачуваним layout-ом: табови, панели, радни директоријуми и геометрија.

```bash
cw open МојПројекат                       # Врати све затворене прозоре
cw open МојПројекат/Инфраструктура        # Врати само један прозор
```

Шта се враћа:
- Позиција, величина и наслов прозора
- Структура табова и називи табова
- Подјела панела и називи сесија
- Радни директоријуми (преко `cd`)
- Величина фонта per-session (чак и ако се разликује од подразумјеване у профилу)

Шта се НЕ покреће аутоматски:
- Претходне команде (из безбједносних разлога). Враћа се задњи CWD тако да можеш ручно покренути.

---

## `cw close [<име>[/<прозор>]]`

Сачува тренутно стање, па затвори прозоре у iTerm-у. Без аргумента затвара тренутни прозор (тражи потврду). Слиједи принцип **save-before-close** — ако save не успије, close се прекида.

```bash
cw close                                  # Затвори тренутни прозор (потврда)
cw close -y                               # Без потврде
cw close МојПројекат                      # Сачувај и затвори све прозоре
cw close МојПројекат/Инфраструктура       # Затвори само један прозор
```

Опције:
- `-y`, `--yes` — прескочи потврду при затварању тренутног прозора

Затворени прозори остају чланови Context-а (`is_member=true`, `is_open=false`) и могу се вратити командом `cw open`.

---

## `cw save [<име>]`

Форсира експлицитан snapshot тренутног стања Context-а.

```bash
cw save МојПројекат    # Snapshot једног Context-а
cw save                # Snapshot свих Context-а
```

Daemon такође аутоматски чува стање на сваку промјену layout-а и периодично (сваких 5 секунди).

---

## `cw history <име>`

Приказује историју снимака стања Context-а. Чита директно из базе — daemon није потребан.

```bash
cw history МојПројекат
cw history МојПројекат -n 50      # Прикажи више уноса
```

Опције:
- `-n`, `--limit INT` — број уноса (подразумевано: 20)

Примјер излаза:
```
History for 'МојПројекат' (newest first):

  TIMESTAMP                EVENT
  ──────────────────────────────────────────────────
  18:17:31                 manual_save
  18:14:02                 before_close
  18:07:12                 layout_change
  18:00:00                 context_created
```

---

## `cw windows [<име>]`

Приказује прозоре Context-а, или прегледа све iTerm прозоре.

Ако се не наведе име, ауто-детектује Context тренутног прозора.

```bash
cw windows                                # Тренутни Context (ауто-детекција)
cw windows МојПројекат                     # Специфичан Context
cw windows МојПројекат -v                  # Са табовима
cw windows МојПројекат -vv                 # Са табовима + панелима + CWD
cw windows --all                           # СВИ iTerm прозори (tracked + untracked)
cw windows --untracked                     # Само прозори НЕ у ниједном Context-у
```

Опције:
- `-v`, `--verbose` — ниво детаља: `-v` табови, `-vv` табови+панели+CWD (кумулативно)
- `--all` — прикажи СВЕ iTerm прозоре са информацијом о Context-у
- `--untracked` — само прозори који не припадају ниједном Context-у

Примјер излаза (`--all`):
```
REF   CONTEXT            WINDOW             ITERM TITLE               TABS  PANES
────────────────────────────────────────────────────────────────────────────────────
1     ● МојПројекат      Development        dev-server                   3      5
2     ● МојПројекат      Инфраструктура     ssh                          1      2
3     ○ —                —                  random-terminal              1      1
```

Референтни бројеви се користе директно: `cw join МојПројекат 3` или `cw go 3`.

---

## `cw go <циљ>`

Скочи на прозор (донеси га у фокус). Циљ може бити име Context-а, Context/Window, реф број, iTerm наслов прозора, или `-` за повратак.

Редослијед претраге: број → Context → iTerm наслов.

Када се наведе само име Context-а, фокусира **задњи кориштени прозор** у том контексту.

```bash
cw go МојПројекат                          # Задњи кориштени прозор у Context-у
cw go МојПројекат/Development               # Специфичан CW прозор
cw go -                                     # Врати се на претходни Context
cw go 3                                     # Прозор по реф броју
cw go IoT                                   # Прозор по iTerm наслову
```

Аутокомплит нуди и имена контекста и iTerm наслове прозора.

Користи `cw go -` за брзо пребацивање између два Context-а (као `cd -` у shell-у).

---

## `cw move <контекст>/<прозор>`

Помјери тренутни таб у Context/Window. Креира контекст и/или прозор ако не постоје (тражи потврду).

```bash
cw move МојПројекат/Dev              # Помјери таб у постојећи или нови прозор
cw move -w CLI/Екстензије            # Помјери цијели прозор у други контекст
cw move НовиПројекат/Main            # Креира контекст + прозор ако треба
```

---

## `cw current`

Прикажи ком контексту припада тренутни прозор.

```bash
cw current
```

Излаз: `LitTerra / ДРУЖБА` или `Current window is not tracked by any Context.`

---

## `cw refresh`

Поново постави CW корисничке варијабле (badge, имена) и наслове прозора на све tracked прозоре.

```bash
cw refresh
```

---

## `cw history-pane`

Приказује историју команди тренутног панела. Сваки панел има изоловану shell историју.

```bash
cw history-pane              # Задњих 20 команди
cw history-pane -n 50        # Задњих 50
cw history-pane --file       # Путања до history фајла
cw history-pane --cat        # Сиров садржај фајла
```

Опције:
- `-n`, `--limit INT` — број команди (подразумевано: 20)
- `--file` — само путања до фајла
- `--cat` — сиров садржај

Историја се чува преко close/open циклуса (стабилан UUID).

---

## `cw reload`

Reload Python модула daemon-а тако да промјене кода одмах раде без рестартовања iTerm-а.

```bash
cw reload
```

Ако су додани нови изворни фајлови (не само измијењени постојећи), reload ће упозорити да је за те модуле потребан рестарт iTerm-а. Reload такође покреће DB миграције (нове колоне одмах доступне).

```
✓ Daemon reloaded (5 modules)
⚠ New modules detected (cw.export) — these require iTerm restart to load
```

---

## `cw status`

Провјерава да ли CW daemon ради.

```bash
cw status
```

Излаз када ради:
```
✓ CW daemon is running.
  Database: /Users/ti/.contextual-walker/cw.sqlite
  Socket:   /Users/ti/.contextual-walker/cw.sock
```

---

## `cw backup`

Бекап CW базе у ZIP архиву. Користи SQLite backup API за конзистентну копију (безбједно и док daemon пише). ZIP компресија смањује величину ~3x.

```bash
cw backup                                       # Користи конфигурисани фолдер
cw backup --target ~/Documents/CW-Backups       # Експлицитна дестинација
```

Опције:
- `-t`, `--target PATH` — бекап фолдер (подразумевано: конфигурисани или `~/.contextual-walker/backups/`)

Сваки бекап прави ZIP фајл са временским печатом:
```
~/.contextual-walker/backups/
  2026-10-07_18-14-32.zip    # садржи: cw.sqlite, config.json, history/
  2026-10-08_09-00-15.zip
```

Деинсталациона скрипта аутоматски позива `cw backup` прије уклањања.

---

## `cw restore-backup <циљ>`

Ресторирај Context или Window из бекап базе. Замјењује тренутно стање са подацима из бекапа.

```bash
cw restore-backup Дружба --from ~/.contextual-walker/backups/2026-10-29_19-00-00.zip
cw restore-backup Дружба/Школа --from /path/to/cw.sqlite
cw restore-backup Дружба --from /path/to/backup-folder -y    # без потврде
```

Опције:
- `--from PATH` — путања до `.zip` архиве, бекап фолдера или `cw.sqlite` фајла (обавезно)
- `-y`, `--yes` — прескочи потврду

Приказује шта ће бити ресторирано прије акције. Деактивира конфликтне mapping-е да преживи daemon checkpoint. Такође враћа per-pane history фајлове за рестауриране панеле.

---

## `cw config`

Прегледај или ажурирај CW конфигурацију.

```bash
cw config --show                                  # Прикажи конфигурацију
cw config --backup-dir ~/Documents/Backups        # Постави бекап фолдер
```

Опције:
- `--show` — прикажи тренутну конфигурацију
- `--backup-dir PATH` — постави подразумевани бекап фолдер

Конфигурација се чува у `~/.contextual-walker/config.json`.

Бекап фолдер се може задати и приликом инсталације:
```bash
bash scripts/install.sh --backup-dir ~/Documents/CW-Backups
```

---

## `cw search <упит>`

Претражује кроз CW хијерархију: имена контекста, прозора, табова, CWD пане-ова, историју команди и садржај терминала.

```bash
cw search docker                          # fuzzy претрага, дубина=history
cw search docker --depth tab              # само контексти + прозори + табови
cw search docker --match regex            # regex
```

Опције:
- `-d`, `--depth` — дубина: `context`, `window`, `tab`, `pane`, `history` (подразумјевано), `content`
- `-m`, `--match` — тип: `exact`, `fuzzy` (подразумјевано), `regex`

Иконице по нивоу: 📂 контекст, 🪟 прозор, 📑 таб, ⊞ pane, 📜 историја, 📄 садржај.

---

## `cw merge <контекст>/<прозор>`

Спаја дупликате прозора (исто име у истом контексту) у један.

```bash
cw merge Colabo/DataTalks
```

---

## `cw delete <име>`

Soft-delete контекста. Затвара отворене прозоре, означава као обрисан (повратив из snapshot-а).

```bash
cw delete СтариПројекат          # тражи потврду
cw delete __e2e_test -y           # без потврде
```

---

## `cw health [--fix]`

Дијагностика CW стања: неупарени прозори, празни табови, застарјели mapping-и, дупликати.

```bash
cw health                     # само извјештај
cw health --fix               # аутоматска поправка
```

---

## `cw menu <подкоманда>`

CW Menu Bar — апликација у системском менију.

```bash
cw menu show                  # покрени
cw menu hide                  # заустави
cw menu status                # статус
cw menu restart               # рестарт
```

Аутоматски се покреће при старту daemon-а.

---

## `cw completion <shell>`

Генерише скрипту за shell completion. Подржава динамско допуњавање имена Context-а и Window-а.

```bash
cw completion bash >> ~/.bashrc
cw completion zsh  >> ~/.zshrc
cw completion fish > ~/.config/fish/completions/cw.fish
```

Након учитавања, tab-completion ради хијерархијски:
```
cw <TAB>                           → list, create, open, close, ...
cw open <TAB>                      → МојПројекат, EcoColabo, ...
cw open МојПројекат/<TAB>          → Development, Инфраструктура, ...
cw close LitTerra/Dr<TAB>          → LitTerra/ДРУЖБА
```

Completion је **case-insensitive** и подржава **бидирекциону латиница ↔ ћирилица транслитерацију** са fuzzy digraph matching-ом:
- `Dr` матчује `ДРУЖБА` (латиница → ћирилица)
- `Лит` матчује `LitTerra` (ћирилица → латиница)
- `Sk` матчује `Школа` (S може бити Sh→Ш)
- `D` матчује `Дружба`, `Ђорђе`, `Џеп` (D може бити Dj→Ђ или Dz→Џ)
- Бејби латиница: `sh`→ш, `ch`→ч, `dzh`→џ, `cj`→ћ

---

## `cw --version`

Приказује инсталирану верзију.

---

## Man страница

Man странице се аутоматски генеришу током `bash scripts/install.sh` (потребан `help2man` — инсталирај са `brew install help2man`).

Након инсталације: `man cw`, `man cw-list`, `man cw-open` итд.

За ручно регенерисање:

```bash
help2man --no-info cw > man/cw.1
help2man --no-info "cw list" > man/cw-list.1
# итд.
cp man/cw*.1 ~/.local/share/man/man1/
```

---

## Деинсталација

```bash
bash scripts/uninstall.sh
```

Скрипта за деинсталацију:
1. **Прво прави бекап** (увијек, прије било каквог брисања)
2. Уклања daemon из iTerm2 AutoLaunch
3. Уклања man странице
4. Уклања shell completion из конфигурације shell-а
5. Пита да ли обрисати `~/.contextual-walker/` (бекапови се чувају чак и ако кажеш да)
6. Пита да ли уклонити `.venv` виртуелно окружење
