#!/usr/bin/env python3
"""Watch an artist from several places at once and tell Discord the moment something appears."""

import argparse
import os
import random
import signal
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone

import requests

import stores
from notify import ROLE_ID, Discord, human_delay, split_message
from spotify import RateLimited, SpotifyClient
from state import State

LEGACY_IDS_FILE = "known_album_ids.txt"
MAX_AFTER_IMPORT = 5     # more unseen releases than this means the imported list was stale
OUTAGE_SECONDS = 600


def log(*args):
    print(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def from_pathfinder(release):
    return {"id": release["id"], "name": release["name"], "type": release["album_type"],
            "date": release["release_date"], "url": release["external_urls"]["spotify"]}


def album_url(album_id):
    return f"https://open.spotify.com/album/{album_id}"


class Watcher:
    def __init__(self, artist_id, client, state, discord):
        self.artist_id, self.client = artist_id, client
        self.state, self.discord = state, discord
        self.names_ready = threading.Event()

    # --- Spotify ------------------------------------------------------------

    def on_spotify(self, source, releases, complete=True):
        """Handle one fetch. `complete` means a full listing, which may seed the baseline."""
        if not releases:
            return
        detected = time.time()
        with self.state.lock:
            known = self.state.spotify
            if known is None:
                if complete:
                    self._remember(releases)
                    log(f"{source}: first run, saved {len(releases)} existing releases without alerting")
                return
            new = [r for r in releases if r["id"] not in known]
            if self.state.unverified_import and complete:
                self.state.unverified_import = False
                if len(new) > MAX_AFTER_IMPORT:
                    log(f"{source}: imported list was out of date; saving {len(new)} releases without alerting")
                    self._remember(releases)
                    return
                self.state.save()
            if new:
                self._announce(source, new, detected)
            elif any(r.get("name") and not known[r["id"]] for r in releases):
                self._remember(releases)

    def _announce(self, source, new, detected):
        # Metadata gives ids only and search gives no date; one short lookup fills those in.
        for release in new:
            if not release.get("name") or not release.get("date"):
                self._fill_in(release)
        titles = {id(r): stores.normalise_title(r["name"]) if r.get("name") else None for r in new}
        followups = [r for r in new if titles[id(r)] in self.state.pending]
        fresh = [r for r in new if r not in followups]
        for group, ping in ((fresh, True), (followups, False)):
            if not group:
                continue
            header = (f"<@&{ROLE_ID}> **New release{'s' if len(group) > 1 else ''} found!**"
                      if ping else "**Now on Spotify:**")
            for message, batch in split_message(header, group):
                message_id = self.discord.send(message, ping=ping)
                if not message_id:
                    log(f"{source}: Discord did not accept the alert; will retry on the next poll")
                    return
                log(f"{source}: ALERTED {[r.get('name') or r['id'] for r in batch]}")
                # Saved per message, so a later failure cannot repeat this one.
                for r in batch:
                    self.state.pending.pop(titles[id(r)], None)
                self._remember(batch)
                threading.Thread(target=self._add_timing, daemon=True,
                                 args=(source, batch, detected, message_id, message)).start()

    def _fill_in(self, release):
        try:
            meta = self.client.album_metadata(release["id"], timeout=4)
        except Exception as e:  # the alert matters more than its title
            log(f"could not look up {release['id']}: {type(e).__name__}")
            return
        d = meta.get("date") or {}
        release.update(name=release.get("name") or meta.get("name"), type=(meta.get("type") or "").lower(),
                       date="-".join(f"{d[k]:02d}" for k in ("year", "month", "day") if k in d),
                       live=meta.get("earliest_live_timestamp"))

    def _add_timing(self, source, group, detected, message_id, message):
        """After alerting, record how late we were and show it on single-release alerts."""
        for release in group:
            if not release.get("live"):
                try:
                    release["live"] = self.client.album_metadata(release["id"]).get("earliest_live_timestamp")
                except Exception as e:
                    log(f"no live time for {release['id']}: {type(e).__name__}")
            live = release.get("live")
            log(f"TIMING {release.get('name')!r} printed date {release.get('date')} | "
                f"live {datetime.fromtimestamp(live, timezone.utc) if live else 'unknown'} | "
                f"detected {datetime.fromtimestamp(detected, timezone.utc):%Y-%m-%d %H:%M:%S} | "
                f"delay {human_delay(detected - live) if live else 'unknown'} | {source}")
        if len(group) == 1 and group[0].get("live"):
            live = group[0]["live"]
            self.discord.edit(message_id, f"{message}\n-# Live on Spotify <t:{live}:f> · "
                                          f"spotted {human_delay(detected - live)} later ({source})")

    def _remember(self, releases):
        if self.state.spotify is None:
            self.state.spotify = {}
        for r in releases:
            self.state.spotify[r["id"]] = r.get("name") or self.state.spotify.get(r["id"])
        self.state.save()

    # --- other stores -------------------------------------------------------

    def on_store(self, store, items):
        # Without every known Spotify title, an old song re-posted elsewhere would look new.
        if not items or not self.names_ready.is_set():
            return
        with self.state.lock:
            seen = self.state.stores.get(store)
            if seen is None:
                self.state.stores[store] = {i["id"]: i["name"] for i in items}
                self.state.save()
                log(f"{store}: first run, saved {len(items)} existing items without alerting")
                return
            titles = self.state.titles()
            for item in reversed(items):  # oldest first
                if item["id"] in seen:
                    continue
                title = stores.normalise_title(item["name"])
                if title in titles:
                    log(f"{store}: {item['name']!r} is already known")
                else:
                    header = f"<@&{ROLE_ID}> **New on {store}** (not on Spotify yet)"
                    if not self.discord.send(split_message(header, [item])[0][0], ping=True):
                        return
                    log(f"{store}: ALERTED {item['name']!r}")
                    self.state.pending[title] = store
                    titles.add(title)
                seen[item["id"]] = item["name"]
                self.state.save()

    def learn_names(self, stop, pause=0.5):
        """Look up titles for imported ids, which the old file did not store."""
        while not stop.is_set():
            with self.state.lock:
                missing = [i for i, n in (self.state.spotify or {}).items() if not n]
                ready = self.state.spotify is not None
            failed = False
            for album_id in missing:
                if stop.wait(pause):
                    return
                try:
                    name = self.client.album_metadata(album_id).get("name") or album_id
                except requests.HTTPError as e:
                    if e.response is None or e.response.status_code != 404:
                        failed = True
                        continue
                    name = album_id  # gone for good
                except Exception:
                    failed = True
                    continue
                with self.state.lock:
                    self.state.spotify[album_id] = name
            if ready and not failed:
                with self.state.lock:
                    self.state.save()
                self.names_ready.set()
                log(f"titles ready for {len(self.state.spotify)} releases")
                return
            stop.wait(5)


class Health:
    """Warn once when every Spotify source has been failing, and again on recovery."""

    def __init__(self, discord, heartbeat=None, clock=time.time):
        self.discord, self.heartbeat, self.clock = discord, heartbeat, clock
        self.last_ok, self.warned = clock(), False

    def ok(self):
        self.last_ok = self.clock()
        if self.heartbeat:
            with open(self.heartbeat, "w") as f:
                f.write(str(int(self.last_ok)))

    def check(self):
        down = self.clock() - self.last_ok
        if down > OUTAGE_SECONDS and not self.warned:
            log(f"no successful Spotify check for {human_delay(down)}")
            self.warned = bool(self.discord.send(
                f"⚠️ The release bot can't reach Spotify (last success {human_delay(down)} ago). Still retrying."))
        elif down < OUTAGE_SECONDS and self.warned:
            self.warned = not self.discord.send("✅ The release bot can reach Spotify again.")


def poll_forever(name, interval, fetch, stop, on_success=None):
    failures, polls, last_summary = 0, 0, time.time()
    while not stop.is_set():
        wait = interval * random.uniform(0.9, 1.1)
        try:
            fetch()
            if failures:
                log(f"{name}: working again after {failures} failure(s)")
            failures, polls = 0, polls + 1
            if on_success:
                on_success()
        except RateLimited as e:
            failures += 1
            wait = min(max(e.retry_after, interval * 2 ** min(failures, 8)), 900)
            log(f"{name}: rate limited, waiting {wait:.0f}s")
        except Exception as e:
            failures += 1
            wait = min(interval * 2 ** min(failures, 8), max(120, interval))
            if failures in (1, 10) or failures % 100 == 0:
                log(f"{name}: failed ({failures}x): {type(e).__name__}: {str(e)[:200]}")
                if not isinstance(e, (requests.RequestException, RuntimeError)):
                    traceback.print_exc()
        if time.time() - last_summary > 3600:
            log(f"{name}: {polls} successful checks in the last hour")
            polls, last_summary = 0, time.time()
        stop.wait(wait)


def spotify_sources(watcher, artist_id, artist_name, client, region, speed):
    """(name, interval, fetch) for each way of asking Spotify from one region."""
    etag = [None]

    def metadata():
        ids, new_etag = client.artist_album_ids(artist_id, etag[0])
        if ids is not None:
            watcher.on_spotify(f"metadata/{region}", [{"id": i, "url": album_url(i)} for i in ids])
            known = watcher.state.spotify or {}
            # Keep the old ETag if an alert failed, so the next poll sees the listing again.
            if all(i in known for i in ids):
                etag[0] = new_etag

    def discography():
        watcher.on_spotify(f"discography/{region}",
                           [from_pathfinder(r) for r in client.discography(artist_id)])

    def search():
        hits = client.search_albums(f'artist:"{artist_name}" tag:new')
        watcher.on_spotify(f"search/{region}",
                           [{"id": i, "name": n, "url": album_url(i)} for i, n, artists in hits
                            if artist_id in artists], complete=False)

    return [(f"metadata/{region}", 5 * speed, metadata),
            (f"discography/{region}", 15 * speed, discography),
            (f"search/{region}", 15 * speed, search)]


def run(args):
    artist_id = os.environ["SPOTIFY_ARTIST_ID"]
    artist_name = os.getenv("ARTIST_NAME", "Dysmn")
    data_dir = os.getenv("DATA_DIR", "data")
    discord = Discord("" if args.dry_run else os.getenv("DISCORD_WEBHOOK_URL", ""), log=log)
    state = State(data_dir, LEGACY_IDS_FILE)
    log(f"starting with {'no' if state.spotify is None else len(state.spotify)} known releases")

    direct = SpotifyClient()
    watcher = Watcher(artist_id, direct, state, discord)
    health = Health(discord, os.path.join(data_dir, "heartbeat"))
    jobs = [(*job, health.ok) for job in
            spotify_sources(watcher, artist_id, artist_name, direct, "direct", 1)]
    if os.getenv("NZ_PROXY"):
        nz = SpotifyClient(proxy=os.environ["NZ_PROXY"])
        jobs += [(*job, health.ok) for job in
                 spotify_sources(watcher, artist_id, artist_name, nz, "NZ", 1)]
    for store, interval, variable, fetch in (
            ("YouTube", 60, "YOUTUBE_CHANNEL_ID", stores.youtube),
            ("Deezer", 60, "DEEZER_ARTIST_ID", stores.deezer),
            ("Apple Music", 300, "ITUNES_ARTIST_ID", stores.itunes)):
        if os.getenv(variable):
            jobs.append((store, interval,
                         lambda s=store, f=fetch, i=os.environ[variable]: watcher.on_store(s, f(i)), None))

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    threading.Thread(target=watcher.learn_names, args=(stop,), daemon=True).start()
    for name, interval, fetch, on_success in jobs:
        threading.Thread(target=poll_forever, args=(name, interval, fetch, stop, on_success),
                         name=name, daemon=True).start()
    log("watching:", ", ".join(f"{j[0]} every {j[1]:g}s" for j in jobs))
    while not stop.wait(15):
        health.check()
    with state.lock:  # let an alert in progress finish
        log("stopped")


def replay(album_id, webhook):
    """Pretend one real release is new and push it through the whole pipeline."""
    artist_id = os.environ["SPOTIFY_ARTIST_ID"]
    client = SpotifyClient()
    with tempfile.TemporaryDirectory() as directory:
        state = State(directory)
        ids, _ = client.artist_album_ids(artist_id)
        if album_id not in ids:
            raise SystemExit("that album is not on the artist's page")
        state.spotify = {i: "-" for i in ids if i != album_id}
        watcher = Watcher(artist_id, client, state, Discord(webhook, log=log))
        for _, _, fetch in spotify_sources(watcher, artist_id, "Dysmn", client, "replay", 1):
            fetch()
        for thread in threading.enumerate():
            if thread is not threading.current_thread():
                thread.join(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="log alerts instead of sending them")
    parser.add_argument("--replay", metavar="ALBUM_ID", help="treat a known release as new, in temporary state")
    parser.add_argument("--webhook", default="", help="where --replay sends; without it, it only logs")
    options = parser.parse_args()
    if options.replay:
        replay(options.replay, options.webhook)
    else:
        run(options)
