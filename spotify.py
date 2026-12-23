"""Keyless Spotify web-player client: token, rotating constants, release sources."""

import hashlib
import hmac
import json
import re
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter

WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
WEB_URL = "https://open.spotify.com/"
CDN = "https://open.spotifycdn.com/cdn/build/web-player/"
PATHFINDER_URL = "https://api-partner.spotify.com/pathfinder/v1/query"
METADATA_URL = "https://spclient.wg.spotify.com/metadata/4"

# Fallbacks only: Spotify rotates these and refresh_constants() re-reads them.
DEFAULT_TOTP = (',7/*F("rLJ2oxaKL^f+E1xvP@N', 61)
DEFAULT_HASHES = {
    "queryArtistDiscographyAll": "5e07d323febb57b4a56a42abbf781490e58764aa45feb6e3dc0591564fc56599",
    "searchAlbums": "202cb3305e31e5a0767ba7925f28bd728cf8f8b0217e6da43909056071cd70e9",
}
OPERATION_CHUNKS = ("xpui-routes-artist", "xpui-routes-search")

_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


class SpotifyError(RuntimeError):
    pass


class RateLimited(SpotifyError):
    def __init__(self, retry_after):
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


def id_to_gid(spotify_id):
    n = 0
    for c in spotify_id:
        n = n * 62 + _B62.index(c)
    return f"{n:032x}"


def gid_to_id(gid):
    n, out = int(gid, 16), ""
    while n:
        n, r = divmod(n, 62)
        out = _B62[r] + out
    return out.rjust(22, "0")


def compute_totp(secret, timestamp_seconds):
    # XOR each secret char by (i%33+9), join as digits = HMAC key; then TOTP.
    key = "".join(str(ord(c) ^ (i % 33 + 9)) for i, c in enumerate(secret)).encode()
    digest = hmac.new(key, struct.pack(">Q", int(timestamp_seconds) // 30), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % 1_000_000).zfill(6)


def parse_totp_secret(js):
    """Newest (secret, version) in the bundle, or None."""
    found = re.findall(r"""\{secret:(['"`])((?:\\.|(?!\1).)*)\1,version:(\d+)\}""", js)
    if not found:
        return None
    _, secret, version = max(found, key=lambda m: int(m[2]))
    return re.sub(r"\\(.)", r"\1", secret), int(version)


def parse_query_hashes(js):
    return dict(re.findall(r'"(\w+)","query","([0-9a-f]{64})"', js))


def parse_chunk_urls(js, wanted=OPERATION_CHUNKS):
    """Resolve lazy chunk names to URLs from webpack's id->name and id->hash maps."""
    maps = [
        dict(re.findall(r'(\d+):"([^"]+)"', m))
        for m in re.findall(r'\{(?:\d+:"[^"]+",?)+\}', js)
    ]
    hash_maps = [m for m in maps if all(re.fullmatch(r"[0-9a-f]{8}", v) for v in m.values())]
    urls = []
    for name in wanted:
        ids = {k for m in maps for k, v in m.items() if v == name}
        for m in hash_maps:
            urls += [f"{CDN}{name}.{m[i]}.js" for i in ids if i in m]
    return list(dict.fromkeys(urls))


def parse_release(release):
    """Normalise a pathfinder release node to the public Web API's shape."""
    album_id = release["id"]
    date_info = release.get("date") or {}
    iso = date_info.get("isoString")
    if iso:
        release_date = iso[:10]
    else:
        y, m, d = date_info.get("year"), date_info.get("month"), date_info.get("day")
        parts = [f"{p:02d}" if i else f"{p:04d}" for i, p in enumerate([y, m, d]) if p]
        release_date = "-".join(parts) or "0000"
    return {
        "id": album_id,
        "name": release.get("name", ""),
        "album_type": (release.get("type") or "album").lower(),
        "release_date": release_date,
        "external_urls": {"spotify": f"https://open.spotify.com/album/{album_id}"},
    }


class SpotifyClient:
    def __init__(self, session=None, clock=time.time, proxy=None):
        self.session = session or requests.Session()
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}
        self.session.headers.update({"User-Agent": WEB_USER_AGENT})
        if session is None:
            self.session.mount("https://", HTTPAdapter(pool_maxsize=32))
        self.clock = clock
        self.totp = DEFAULT_TOTP
        self.hashes = dict(DEFAULT_HASHES)
        self._token = None
        self._token_expiry = 0
        self._lock = threading.RLock()
        self._constants_checked = None

    # --- rotating constants -------------------------------------------------

    def refresh_constants(self, min_interval=300):
        """Re-read the TOTP secret and query hashes. True if anything changed."""
        with self._lock:
            now = self.clock()
            if self._constants_checked is not None and now - self._constants_checked < min_interval:
                return False
            self._constants_checked = now
            html = self._fetch_text(WEB_URL)
            match = re.search(re.escape(CDN) + r"web-player\.[0-9a-f]+\.js", html)
            if not match:
                raise SpotifyError("web player bundle not found")
            bundle = self._fetch_text(match.group(0))
            with ThreadPoolExecutor(4) as pool:
                chunks = list(pool.map(self._fetch_chunk, parse_chunk_urls(bundle)))
            before = (self.totp, dict(self.hashes))
            self.totp = parse_totp_secret(bundle) or self.totp
            for js in [bundle, *chunks]:
                found = parse_query_hashes(js)
                self.hashes.update({k: found[k] for k in self.hashes if k in found})
            return before != (self.totp, self.hashes)

    def _fetch_text(self, url):
        resp = self.session.get(url, timeout=20)
        resp.raise_for_status()
        return resp.text

    def _fetch_chunk(self, url):
        # The CSS hash map looks identical to the JS one, so some guesses 404.
        try:
            return self._fetch_text(url)
        except requests.HTTPError:
            return ""

    # --- token --------------------------------------------------------------

    def token(self):
        with self._lock:
            if not self._token or self.clock() > self._token_expiry - 300:
                self._new_token()
            return self._token

    def _expire_token(self, stale):
        with self._lock:
            if self._token == stale:
                self._token = None

    def _new_token(self):
        resp = self._request_token()
        if resp.status_code == 400:  # stale TOTP secret
            self.refresh_constants()
            resp = self._request_token()
        self._check(resp)
        body = resp.json()
        if not body.get("accessToken"):
            raise SpotifyError("no accessToken in token response")
        self._token = body["accessToken"]
        expiry_ms = body.get("accessTokenExpirationTimestampMs")
        self._token_expiry = expiry_ms / 1000 if expiry_ms else self.clock() + 1800

    def _request_token(self):
        try:
            resp = self.session.get(WEB_URL + "server-time", timeout=15)
            resp.raise_for_status()
            server_time = int(resp.json()["serverTime"])
        except (requests.RequestException, ValueError, KeyError, TypeError):
            server_time = int(self.clock())
        secret, version = self.totp
        code = compute_totp(secret, server_time)
        return self.session.get(
            WEB_URL + "api/token",
            params={
                "reason": "init",
                "productType": "web-player",
                "totp": code,
                "totpServer": code,
                "totpVer": version,
                "ts": int(self.clock()),
            },
            timeout=15,
        )

    # --- requests -----------------------------------------------------------

    @staticmethod
    def _check(resp):
        if resp.status_code == 429:
            try:
                wait = float(resp.headers.get("Retry-After", 30))
            except ValueError:
                wait = 30.0
            raise RateLimited(wait)
        resp.raise_for_status()

    def _get(self, url, params=None, headers=None, timeout=15):
        """Authorised GET, renewing the token once on 401."""
        for attempt in range(2):
            token = self.token()
            resp = self.session.get(
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "app-platform": "WebPlayer",
                    "accept": "application/json",
                    "content-type": "application/json;charset=UTF-8",
                    **(headers or {}),
                },
                timeout=timeout,
            )
            if resp.status_code != 401 or attempt:
                return resp
            self._expire_token(token)

    def pathfinder(self, operation, variables):
        for attempt in range(2):
            resp = self._get(
                PATHFINDER_URL,
                params={
                    "operationName": operation,
                    "variables": json.dumps(variables),
                    "extensions": json.dumps(
                        {"persistedQuery": {"version": 1, "sha256Hash": self.hashes[operation]}}
                    ),
                },
            )
            if "PersistedQueryNotFound" in resp.text and not attempt:
                self.refresh_constants()
                continue
            self._check(resp)
            payload = resp.json()
            if payload.get("errors"):
                raise SpotifyError(f"pathfinder error: {str(payload['errors'])[:300]}")
            return payload["data"]

    # --- release sources ----------------------------------------------------

    def discography(self, artist_id, limit=100, all_pages=True):
        albums, offset = [], 0
        while True:
            data = self.pathfinder(
                "queryArtistDiscographyAll",
                {"uri": f"spotify:artist:{artist_id}", "offset": offset,
                 "limit": limit, "order": "DATE_DESC"},
            )
            page = data["artistUnion"]["discography"]["all"]
            for group in page["items"]:
                albums += [parse_release(r) for r in group["releases"]["items"]]
            offset += limit
            if not all_pages or not page["items"] or offset >= page.get("totalCount", 0):
                return albums

    def artist_album_ids(self, artist_id, etag=None):
        """(ids, etag) from the metadata service; ids is None if unchanged."""
        resp = self._get(
            f"{METADATA_URL}/artist/{id_to_gid(artist_id)}",
            headers={"If-None-Match": etag} if etag else None,
        )
        if resp.status_code == 304:
            return None, etag
        self._check(resp)
        body = resp.json()
        ids = {
            gid_to_id(album["gid"])
            for key in ("album_group", "single_group", "compilation_group")
            for group in body.get(key, [])
            for album in group.get("album", [])
        }
        return ids, resp.headers.get("ETag")

    def search_albums(self, query, limit=50, offset=0):
        """[(album_id, name, [artist_id, ...])] for a search query."""
        data = self.pathfinder(
            "searchAlbums",
            {"searchTerm": query, "query": query, "offset": offset, "limit": limit,
             "numberOfTopResults": 5, "includeAudiobooks": False, "includePreReleases": True,
             "includeArtistHasConcertsField": False, "includeAuthors": False,
             "includeLocalConcertsField": False},
        )
        results = data.get("searchV2") or {}
        items = (results.get("albumsV2") or results.get("albums") or {}).get("items", [])
        out = []
        for item in items:
            album = item.get("data") or {}
            if not album.get("uri", "").startswith("spotify:album:"):
                continue
            artists = (album.get("artists") or {}).get("items", [])
            out.append((album["uri"].rsplit(":", 1)[1], album.get("name", ""),
                        [a["uri"].rsplit(":", 1)[1] for a in artists if a.get("uri")]))
        return out

    def album_metadata(self, album_id, timeout=15):
        resp = self._get(f"{METADATA_URL}/album/{id_to_gid(album_id)}", timeout=timeout)
        self._check(resp)
        return resp.json()
