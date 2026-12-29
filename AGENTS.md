# Albion Online Icons

A collection, published as a public GitHub repository, of every weapon, off-hand and armor (head, chest, feet) icon, in every tier, enchantment and quality combination listed in the `download` project's catalogue: 256 items, 32,240 PNGs at 217 × 217, about 3 GB.

## Layout

- `items.csv`: master list, one row per icon (path, category, name, tier, enchantment, quality, Render Service identifier). Generated; do not edit by hand.
- `Icons/Weapons/<item>/`, `Icons/Off-hands/<item>/`, `Icons/Armor/{Head,Chest,Feet}/<item>/`: the PNGs, named as `download` names them, e.g. `Broadsword 8.4 Masterpiece.png`. No suffix means Unenchanted (.0) or Normal quality. Enchantments: Unenchanted (.0), Uncommon (.1), Rare (.2), Exceptional (.3), Pristine (.4). Qualities 1–5: Normal, Good, Outstanding, Excellent, Masterpiece.
- `Tools/icons.py`: the bulk downloader (Python standard library only).
- `Logs/`: `probe.jsonl` and `run.jsonl` (one line per batch), `run.log` (background output), `failures.json` (icons the last completed run could not fetch).
- `.incoming/`: temporary staging, cleared at the start of each run.

## Git

- Everything is tracked except `Logs/`, `.incoming/` and `.DS_Store` files, which stay on the local machine.
- GitHub rejects pushes over 2 GB. Split large icon changes into several commits and push them one at a time.
- Committing and pushing need explicit approval.

## Resuming

A saved file is the only record of completion, so nothing needs restoring after a lost session:

```bash
python3 Tools/icons.py status
```

```bash
python3 Tools/icons.py start
```

`start` detaches from the session and prevents idle sleep; it downloads only what is missing. `stop` ends it safely. When it finishes, run `verify`, which checks every PNG, deletes damaged ones and reports missing or unlisted files. Repeat `start` if any are missing.

After the catalogue changes, run `list` and then `start`. Files dropped from the list are reported by `verify`, never deleted.

## How it works

- Imports `~/Projects/download/download.py` (override with `DOWNLOAD_PROJECT`) for the catalogue, URLs, filenames and downloads. Do not modify that project from here. The `download` command itself is not used because it is fixed at 6 workers and hides rate-limit headers.
- Scope comes from that project's `lists/weapons.txt`, `offhands.txt` and `armour.txt`, which include gathering armor. Aliases are not downloaded twice.
- Each PNG is checked for a valid start and end before it moves into `Icons/`.
- On HTTP 403, 429 or 503 the batch stops at once, workers are halved, and the run waits (honouring `Retry-After`). It also slows down if over 5% of a batch fails. Workers climb back after clean batches. Each icon gets up to 6 attempts.

## Rate testing, 28 December 2026

Random samples of missing icons, no errors at any level:

| Workers | Icons/s | Median latency |
| ---: | ---: | ---: |
| 2 | 2.8 | 0.59 s |
| 8 | 14.9 | 0.47 s |
| 16 | 28.9 | 0.48 s |
| 32 | 47.2 | 0.51 s |
| 64 | 102.0 | 0.49 s |
| 128 | 195.1 | 0.50 s |

Rate limiting was never reached, so the actual limit is unknown. Higher levels were not tried: the full set takes only minutes at 128, and macOS commonly limits a process to 256 open files.
