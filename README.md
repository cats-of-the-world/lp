# lp — Discogs LP collector

A small command-line script that adds **Vinyl LP** releases by your favourite
(Brazilian) artists to a [Discogs](https://www.discogs.com) collection folder,
so you can browse the list later and buy copies.

It uses the Discogs API with a personal access token. No third-party packages,
no scraping, no browser automation.

## What it does

1. Reads artists from `config.toml` (or `DISCOGS_*` environment variables).
2. Looks up each artist and searches their releases on Discogs.
3. Keeps only releases whose format is both **Vinyl** and **LP**.
4. Groups pressings by album (`master_id`) and picks one pressing per album —
   by default the version with the most owners, i.e. usually the easiest and
   cheapest copy to find.
5. Adds the chosen release to a collection folder (`1` = "Uncategorized" by
   default), optionally also to the wantlist.
6. Is idempotent: releases already in the collection are skipped, and a second
   run will not create duplicates. API calls are throttled to respect the
   60-requests-per-minute authenticated limit.

## Setup

Requires **Python 3.11+** (for `tomllib`). No `pip install` needed.

1. Create a Discogs personal access token:
   <https://www.discogs.com/settings/developers> → **Generate new token**.
2. Create a local `.env` file:

   ```sh
   cp .env.example .env
   chmod 600 .env
   $EDITOR .env
   ```

   Fill in `DISCOGS_TOKEN` (and optionally `DISCOGS_USERNAME`). `.env` is
   gitignored, so it is never committed. The token is never read from
   `config.toml`.

   Alternatively, export the variables in your shell; already-exported
   variables take precedence over values in `.env`:

   ```sh
   export DISCOGS_TOKEN="your-token-here"
   export DISCOGS_USERNAME="your-discogs-username"   # optional
   ```

   If `DISCOGS_USERNAME` is omitted, the script asks the API which user the
   token belongs to.

3. Edit `config.toml` and add the artists you like:

   ```toml
   artists = [
     "Tim Maia",
     "Cartola",
     "Gal Costa",
   ]
   ```

   A bare name is resolved through Discogs artist search. If a name is
   ambiguous, use an explicit ID:

   ```toml
   artists = [
     { name = "Tim Maia", id = 108713 },
   ]
   ```

   Find IDs with:

   ```sh
   python3 lp.py --find-artist "Tim Maia"
   ```

4. Do a dry run:

   ```sh
   python3 lp.py --dry-run
   ```

5. Run for real:

   ```sh
   python3 lp.py
   ```

## Commands

| Command | What it does |
|---|---|
| `python3 lp.py` | Add matching LPs to the collection. |
| `python3 lp.py --dry-run` | Print what would be added; changes nothing. |
| `python3 lp.py --list-folders` | List collection folders and their IDs. |
| `python3 lp.py --find-artist "Name"` | Search Discogs artists and print IDs. |
| `python3 lp.py --all-pressings` | Add every matching Vinyl LP pressing, not just one per album. |
| `python3 lp.py --wantlist` | Also add new releases to the wantlist. |
| `python3 lp.py --limit 10` | Stop after 10 new releases. |

Useful overrides:

- `--folder 1` or `--folder "LP buying list"` — target collection folder.
- `--pick earliest` — choose the first pressing instead of the most-owned one.
- `--max-per-artist 20` — cap albums per artist (`0` = no cap).
- `--include-unofficial` — include bootlegs/unofficial releases.
- `--config path/to/config.toml` — use another config file.
- `--env-file path/to/file.env` — use another credentials file
  (`LP_ENV_FILE` also works).

## Configuration

`config.toml` is documented inline. The main options:

| Option | Default | Meaning |
|---|---|---|
| `username` | token identity | Discogs username. |
| `folder` | `1` | Collection folder ID or name. Folder `0` is read-only. |
| `wantlist` | `false` | Also add each new release to the wantlist. |
| `one_per_album` | `true` | Group pressings by master and add one per album. |
| `pick` | `"most_owned"` | `"most_owned"` (availability) or `"earliest"` (first pressing). |
| `include_unofficial` | `false` | Include unofficial/bootleg releases. |
| `countries` | `[]` | Only these release countries, e.g. `["Brazil"]`. Empty = all. |
| `max_per_artist` | `0` | Cap albums per artist; `0` = no cap. |
| `artists` | `[]` | Names (strings) and/or `{ name = "...", id = 123 }` tables. |

## Environment and secrets

The token is read only from `DISCOGS_TOKEN`, never from `config.toml`.

Credentials file selection:

1. `--env-file PATH`
2. `LP_ENV_FILE` environment variable
3. `.env` in the current directory
4. `.env` next to `lp.py`

Values already exported in the shell are never overwritten by the file. The
parser accepts `KEY=value`, `export KEY=value`, single/double-quoted values,
and comments. Only `DISCOGS_*` and `LP_*` keys are applied.

`.env` is listed in `.gitignore`; keep it readable only by you
(`chmod 600 .env`) and never commit it. `config.toml` rejects a `token` key on
purpose.

## Collection vs wantlist

Discogs' **Collection** is meant for records you own; the **Wantlist** is the
"records I want to buy" list and can notify you when a copy is listed for sale.

This script writes to the collection because that was the request. If you are
using it as a shopping list, set `wantlist = true` (or pass `--wantlist`) to add
the same releases to the wantlist as well, then enable notifications at
<https://www.discogs.com/settings/notifications> ("when an item in my Wantlist
is for sale").

## How a pressing is chosen

- Only releases with both `Vinyl` and `LP` in their format are considered.
  `12"` singles, EPs, CDs, files, etc. are skipped.
- With `one_per_album = true`, all pressings sharing a Discogs `master_id` are
  one group; the script adds one release from it. `most_owned` uses the
  community "have" count as a proxy for supply/availability; `earliest` picks
  the oldest pressing (ties break toward more owners).
- `countries = ["Brazil"]` restricts to Brazilian pressings. Leave it empty to
  accept pressings from anywhere.
- Use `--all-pressings` if you really want every version.

## Notes and limits

- The Discogs search API stops at page 100 (10,000 results at 100 per page).
  That is far beyond a normal artist's vinyl LP discography, but the script
  prints a warning if it hits the cap.
- Artist names must resolve to exactly one Discogs artist. Use an explicit
  `id` when Discogs has namesakes such as `Artist` and `Artist (2)`.
- The token must belong to the collection owner. It is only read from
  `DISCOGS_TOKEN` (shell or `.env`); `config.toml` rejects a `token` key.
- The script never deletes or moves anything; it only adds.

## Tests

The unit tests use a fake HTTP transport and make no network calls:

```sh
python3 -m unittest discover -s tests -t . -v
```
