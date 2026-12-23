"""What has already been announced. Only ever grows, so nothing alerts twice."""

import json
import os
import threading

from stores import normalise_title


class State:
    """
    spotify: {album_id: name or None}, or None before the first successful fetch.
             None (never seeded) and {} (seeded, empty) must stay distinct.
    stores:  {store: {item_id: name}}; a missing store has not been seeded.
    pending: {title: store} announced elsewhere, not yet on Spotify.
    """

    def __init__(self, directory, legacy_file=None):
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, "state.json")
        self.lock = threading.RLock()
        self.spotify, self.stores, self.pending = None, {}, {}
        # Set until one full listing has been checked against an imported baseline.
        self.unverified_import = False
        if os.path.exists(self.path):
            with open(self.path) as f:  # a corrupt file must fail loudly, not re-seed
                data = json.load(f)
            self.spotify, self.stores = data["spotify"], data["stores"]
            self.pending = data["pending"]
            self.unverified_import = data["unverified_import"]
        elif legacy_file and os.path.isfile(legacy_file):
            with open(legacy_file) as f:
                ids = {line.strip() for line in f if line.strip()}
            if ids:
                self.spotify = dict.fromkeys(ids)
                self.unverified_import = True
                self.save()

    def save(self):
        with self.lock:
            temp = self.path + ".tmp"
            with open(temp, "w") as f:
                json.dump({"spotify": self.spotify, "stores": self.stores, "pending": self.pending,
                           "unverified_import": self.unverified_import}, f, indent=1, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)

    def titles(self):
        with self.lock:
            names = list((self.spotify or {}).values())
            for items in self.stores.values():
                names += items.values()
            return {normalise_title(n) for n in names if n}
