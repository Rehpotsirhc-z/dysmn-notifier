# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

An always-running Python bot that watches one artist (Dysmn) and pings a Discord role the moment a release appears. It polls several places in parallel, every few seconds; whichever sees a release first sends the alert. There is no cron and no Spotify API key.

## Files

- `main.py` - `Watcher` (what is new, what to send), `Health` (outage warnings), `poll_forever` (one thread per source), `--dry-run` and `--replay`.
- `spotify.py` - `SpotifyClient`: anonymous web-player token, self-refreshing constants, the three Spotify sources, album metadata.
- `stores.py` - YouTube, Deezer and Apple Music feeds, and `normalise_title` for matching songs between them.
- `state.py` - what has been announced (`data/state.json`, written atomically).
- `notify.py` - Discord delivery with retries, message splitting and edits.
- `bench.py` - measures how quickly each Spotify source shows other artists' real releases.

## Sources

Spotify is polled from the server's own connection (`direct`) and through the gluetun VPN's HTTP proxy (`NZ`, set by `NZ_PROXY`).

- **metadata** (5s) - `spclient.wg.spotify.com/metadata/4/artist/{gid}`. Ids only, supports ETag/304. **Not region-filtered**: from the US it already lists songs that are only live in NZ.
- **discography** (15s) - pathfinder `queryArtistDiscographyAll`, what the web player shows. Region-filtered.
- **search** (15s) - pathfinder `searchAlbums` with `artist:"Dysmn" tag:new`. Region-filtered, and partial, so it never seeds the baseline.
- **YouTube / Deezer / Apple Music** - alert if a song title appears there before Spotify. The Spotify link then follows without a second ping (`state.pending`).

## Facts about release timing (measured December 2026)

- Album metadata has `earliest_live_timestamp`: when Spotify put the album live, to the second. Undocumented; the meaning is inferred. Every alert logs it as a `TIMING` line, with the printed date and our own delay, so it is always clear whether the bot or the release was late.
- The date printed on Spotify is chosen by the artist or distributor. It can be days before the song is really there (`Downcry`: printed Dec 10, live Dec 12 15:52 UTC).
- Midnight releases go live at 11:00 UTC (NZ midnight in summer) and reach the Americas many hours later. Dysmn's releases since October 2026 are not like that: they go live everywhere at once, at any hour. Do not optimise for NZ midnight only.

## Rules to preserve

- `state.spotify is None` (never seeded) and `{}` (seeded, empty) are different. The first full listing is saved **without alerting**, so the back catalogue never floods the channel.
- The known set only grows. Listings shrink (takedowns, region differences), and that must neither re-alert nor block new releases.
- Empty or failed fetches change nothing.
- A release is marked as seen only **after** Discord accepts the message. If delivery fails, the next poll tries again.
- A new Spotify ID pings even if the song is an old one re-uploaded. This is what the owner wants.
- `known_album_ids.txt` is the previous bot's list, imported once if `data/state.json` does not exist. If more than 5 releases are missing from it, it was stale, and they are saved without alerting.

## Rotating constants

Spotify rotates the TOTP secret and the pathfinder query hashes. `SpotifyClient.refresh_constants` re-reads them from the live web player when a request fails because of them; the values in `spotify.py` are only fallbacks. If that stops working, the page layout changed:

- `open.spotify.com` -> `web-player.<hash>.js` contains `{secret:'...',version:61}`; the highest version is current.
- Query hashes are in lazy chunks (`xpui-routes-artist`, `xpui-routes-search`), as `"<operation>","query","<64 hex>"`. Chunk URLs come from the id->name and id->hash maps in the main bundle.

## Configuration

Environment variables: `SPOTIFY_ARTIST_ID` (compose maps it from `ARTIST_ID`), `DISCORD_WEBHOOK_URL` (unset: alerts are only logged), `NZ_PROXY`, `ARTIST_NAME`, `YOUTUBE_CHANNEL_ID`, `DEEZER_ARTIST_ID`, `ITUNES_ARTIST_ID` (empty: not watched), `DATA_DIR`. `.env` also holds the gluetun VPN settings. `CLIENT_ID` and `CLIENT_SECRET` are unused.

## Commands

```bash
python -m pytest tests                      # no network
python main.py --dry-run                    # run for real, but only log alerts
python main.py --replay ALBUM_ID --webhook URL   # push one existing release through the whole pipeline
python bench.py run out.jsonl --hours 4     # then: python bench.py report out.jsonl
docker compose up -d --build
```

`--replay` uses temporary state and never uses the configured webhook, but a `--webhook` pointing at the real channel does ping people.
