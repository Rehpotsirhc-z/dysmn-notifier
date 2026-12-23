#!/usr/bin/env python3
"""Measure how soon each Spotify source shows real releases by other artists.

    python bench.py run OUT.jsonl [--hours 4] [--artists 120] [--interval 60]
    python bench.py report OUT.jsonl

Delay = first poll that shows an album minus Spotify's earliest_live_timestamp.
The previous poll that did not show it is kept too, so the true delay is bounded.
"""

import argparse
import json
import math
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

from spotify import METADATA_URL, RateLimited, SpotifyClient, SpotifyError, id_to_gid

SOURCES = ("metadata", "pathfinder", "search")
PANEL_TERMS = (
    "phonk beat lofi rap metal sleep house piano love night dark rain dream life heart "
    "instrumental remix ambient trap drill techno soul demo freestyle ghost moon"
).split()


def log(*args):
    print(time.strftime("%H:%M:%S", time.gmtime()), *args, flush=True)


def build_panel(client, size):
    """Artists with the most releases in the last fortnight."""
    seen = Counter()
    for term in PANEL_TERMS:
        for _, _, artists in client.search_albums(f"tag:new {term}"):
            if artists:
                seen[artists[0]] += 1
        time.sleep(0.3)
    candidates = [a for a, _ in seen.most_common(size * 3)]
    cutoff = (date.today() - timedelta(days=14)).isoformat()

    def score(artist):
        time.sleep(0.5)
        try:
            return artist, sum(r["release_date"] >= cutoff
                               for r in client.discography(artist, limit=50, all_pages=False))
        except (SpotifyError, requests.RequestException, KeyError, TypeError):
            return artist, 0

    with ThreadPoolExecutor(3) as pool:
        scored = sorted(pool.map(score, candidates), key=lambda x: -x[1])
    # Above ~25 a fortnight, new albums can fall off the first page and look like misses.
    chosen = [(a, n) for a, n in scored if 1 <= n <= 25][:size]
    panel = [a for a, _ in chosen]
    log(f"panel: {len(panel)} artists, {sum(n for _, n in chosen)} releases in 14 days")
    return panel


class Bench:
    def __init__(self, client, panel, out, interval):
        self.client, self.panel, self.out, self.interval = client, panel, out, interval
        self.known = {}      # (source, artist) -> ids
        self.last_ok = {}    # (source, artist) -> time of last successful poll
        self.etags = {}
        self.names = {}
        self.paused = defaultdict(float)
        self.stats = Counter()
        self.limits = deque()
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def fetch(self, source, artist):
        if source == "metadata":
            ids, self.etags[artist] = self.client.artist_album_ids(artist, self.etags.get(artist))
            return ids
        if source == "pathfinder":
            return {r["id"] for r in self.client.discography(artist, limit=50, all_pages=False)}
        # Search is by name, so keep only albums credited to this artist.
        return {i for i, _, artists in
                self.client.search_albums(f'artist:"{self.names[artist]}" tag:new')
                if artist in artists}

    def poll(self, source, artist):
        if time.time() < self.paused[source] or self.stop.is_set():
            return
        key = (source, artist)
        try:
            ids = self.fetch(source, artist)
        except RateLimited as e:
            with self.lock:
                now = time.time()
                self.stats[source, "429"] += 1
                self.paused[source] = now + max(e.retry_after, 30)
                self.limits.append(now)
                while self.limits and now - self.limits[0] > 900:
                    self.limits.popleft()
                if len(self.limits) > 20:
                    log("sustained rate limiting: stopping")
                    self.stop.set()
            return
        except (SpotifyError, requests.RequestException, KeyError, TypeError, ValueError) as e:
            with self.lock:
                self.stats[source, type(e).__name__] += 1
            return
        now = time.time()
        with self.lock:
            self.stats[source, "ok"] += 1
            previous, self.last_ok[key] = self.last_ok.get(key), now
            if ids is None:
                return
            if key not in self.known:
                self.known[key] = set(ids)
                return
            fresh = ids - self.known[key]
            self.known[key] |= ids
            for album in fresh:
                self.write(type="seen", source=source, artist=artist, album=album,
                           first_seen=now, previous_poll=previous)
        for album in fresh:
            self.record_live_time(album)

    def record_live_time(self, album):
        try:
            meta = self.client.album_metadata(album)
        except (SpotifyError, requests.RequestException, ValueError) as e:
            log("no live time for", album, type(e).__name__)
            return
        with self.lock:
            self.write(type="live", album=album, live=meta.get("earliest_live_timestamp"),
                       date=meta.get("date"))

    def write(self, **row):
        self.out.write(json.dumps(row) + "\n")
        self.out.flush()

    def load_artist_names(self):
        def name(artist):
            time.sleep(0.5)
            try:
                resp = self.client._get(f"{METADATA_URL}/artist/{id_to_gid(artist)}")
                self.client._check(resp)
                return artist, resp.json()["name"]
            except (SpotifyError, requests.RequestException, KeyError, ValueError):
                return artist, None

        with ThreadPoolExecutor(3) as pool:
            self.names = {a: n.replace('"', "") for a, n in pool.map(name, self.panel) if n}
        self.panel = [a for a in self.panel if a in self.names]

    def run(self, seconds):
        start = time.time()
        self.write(type="start", at=start, artists=len(self.panel), interval=self.interval)
        with ThreadPoolExecutor(8) as pool:
            cycle = 0
            while time.time() - start < seconds and not self.stop.is_set():
                began = time.time()
                for n, artist in enumerate(self.panel):
                    # All sources are asked about an artist together, so none gets a head start.
                    for source in SOURCES:
                        pool.submit(self.poll, source, artist)
                    self.stop.wait(max(0, began + (n + 1) * self.interval / len(self.panel) - time.time()))
                    if self.stop.is_set():
                        break
                cycle += 1
                if cycle % 10 == 1:
                    log(f"cycle {cycle} took {time.time() - began:.0f}s", dict(self.stats))
        self.write(type="end", at=time.time(), stats={"/".join(k): v for k, v in self.stats.items()})
        log("finished", dict(self.stats))


def report(path):
    seen, live, end = {}, {}, None
    with open(path) as f:
        rows = [json.loads(line) for line in f]
    start = rows[0]["at"]
    for row in rows:
        if row["type"] == "seen":
            seen.setdefault((row["album"], row["source"]), row)
        elif row["type"] == "live" and row["live"]:
            live[row["album"]] = row["live"]
        elif row["type"] == "end":
            end = row
    print(f"{(rows[0]['artists'])} artists every {rows[0]['interval']}s; stats:",
          end["stats"] if end else "still running")
    # Older albums that surface now are re-indexing, not releases we could time.
    fresh = {a: t for a, t in live.items() if t >= start}
    print(f"{len(live)} albums appeared, {len(fresh)} of them went live during the run")
    for label, scheduled in (("UNSCHEDULED (like Dysmn's recent ones)", False),
                             ("SCHEDULED (on a quarter hour; also delayed by region)", True)):
        group = {a: t for a, t in fresh.items() if (t % 900 == 0) == scheduled}
        print(f"\n{label}: {len(group)}")
        wins = Counter()
        for source in SOURCES:
            hits = {a: seen[a, source] for a in group if (a, source) in seen}
            if not hits:
                print(f"  {source:<11} saw 0/{len(group)}")
                continue
            delays = [r["first_seen"] - group[a] for a, r in hits.items()]
            lower = [max(0, (r["previous_poll"] or 0) - group[a]) for a, r in hits.items()]
            print(f"  {source:<11} saw {len(hits)}/{len(group)}  median {statistics.median(delays):.0f}s"
                  f"  worst {max(delays):.0f}s  (at least {statistics.median(lower):.0f}s median)")
        cron = []
        for album, went_live in group.items():
            firsts = {s: seen[album, s]["first_seen"] for s in SOURCES if (album, s) in seen}
            wins[min(firsts, key=firsts.get)] += 1
            if "pathfinder" in firsts:
                t = firsts["pathfinder"] - 60
                cron.append(math.ceil(t / 3600) * 3600 + 60 - went_live)
        print("  first to show it:", dict(wins))
        if cron:
            print(f"  hourly cron    median {statistics.median(cron):.0f}s  worst {max(cron):.0f}s")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "report"))
    parser.add_argument("path")
    parser.add_argument("--hours", type=float, default=4)
    parser.add_argument("--artists", type=int, default=120)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.command == "report":
        return report(args.path)
    client = SpotifyClient()
    panel = build_panel(client, args.artists)
    if not panel:
        sys.exit("no artists found")
    with open(args.path, "x") as out:
        bench = Bench(client, panel, out, args.interval)
        bench.load_artist_names()
        bench.run(args.hours * 3600)


if __name__ == "__main__":
    main()
