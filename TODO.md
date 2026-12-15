# CW TODO

## Menu Bar

- [ ] py2app build за CW Menu — custom икона у нотификацијама (macOS захтијева прави .app bundle)
- [ ] `cw menu config` — подешавање нотификација из CLI-ја (persist у config.json)

## Search

- [ ] Fuzzy content matching — `--depth content` читање видљивог текста из iTerm сесија (корисно при daemon reconnect, не при рестарту)

## Reconciliation

- [ ] Fuzzy content fingerprint — сачувати задњих N линија терминала при checkpoint-у за matching при reconnect-у

## Finder интеграција

- [ ] AppleScript контрола Finder прозора — `cw open` отвара и Finder прозоре за пројекат
- [ ] FinderSync Extension (Swift) — badge-ови, context menu, sidebar секција
