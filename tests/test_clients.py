import json

import pytest
import requests

import notify
import spotify
import stores
from main import poll_forever
from notify import Discord
from spotify import RateLimited, SpotifyClient, compute_totp, gid_to_id, id_to_gid


class Resp:
    def __init__(self, status=200, body=None, text=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = text if text is not None else json.dumps(body)
        self.ok = status < 400

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


class Session:
    """Answers each URL fragment from a queue; the last answer repeats."""

    def __init__(self, routes):
        self.routes, self.headers, self.calls = routes, {}, []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        for part, answers in self.routes.items():
            if part in url:
                return answers.pop(0) if len(answers) > 1 else answers[0]
        raise AssertionError(url)


def token(name="t", expires=10_000):
    return Resp(body={"accessToken": name, "accessTokenExpirationTimestampMs": expires * 1000})


TIME = [Resp(body={"serverTime": 0})]


def client(routes, now):
    return SpotifyClient(Session({"server-time": TIME, **routes}), clock=lambda: now[0])


def tokens_requested(c):
    return sum("api/token" in u for u, _ in c.session.calls)


def test_token_is_reused_then_renewed_before_expiry():
    now = [0]
    c = client({"api/token": [token("a"), token("b", 20_000)]}, now)
    assert c.token() == c.token() == "a"
    now[0] = 9_701
    assert c.token() == "b" and tokens_requested(c) == 2


def test_401_renews_token_once():
    c = client({"api/token": [token("a"), token("b")],
                "/album/": [Resp(401), Resp(body={"name": "x"})]}, [0])
    assert c.album_metadata("1" * 22) == {"name": "x"} and tokens_requested(c) == 2


def test_429_reports_retry_after():
    c = client({"api/token": [token()], "/artist/": [Resp(429, headers={"Retry-After": "77"})]}, [0])
    with pytest.raises(RateLimited) as e:
        c.artist_album_ids("1" * 22)
    assert e.value.retry_after == 77


def test_unchanged_listing_is_none():
    c = client({"api/token": [token()], "/artist/": [Resp(304)]}, [0])
    assert c.artist_album_ids("1" * 22, "tag") == (None, "tag")


BUNDLE = ("""[{secret:'new\\'s"x',version:62},{secret:"old",version:61}];"""
          '''{11:"xpui-routes-artist",22:"xpui-routes-search"};{11:"aaaaaaaa",22:"bbbbbbbb"}''')


def site(artist_js):
    return {
        "web-player.abc123.js": [Resp(text=BUNDLE)],
        "xpui-routes-artist.aaaaaaaa.js": [Resp(text=artist_js)],
        "xpui-routes-search.bbbbbbbb.js": [Resp(404, text="")],
        "open.spotify.com/": [Resp(text=f'<script src="{spotify.CDN}web-player.abc123.js">')],
    }


def test_stale_query_hash_heals_itself():
    fresh = "f" * 64
    page = {"data": {"artistUnion": {"discography": {"all": {"items": [], "totalCount": 0}}}}}
    c = client({"api/token": [token()],
                "pathfinder": [Resp(body={"errors": [{"message": "PersistedQueryNotFound"}]}), Resp(body=page)],
                **site(f'new x("queryArtistDiscographyAll","query","{fresh}")')}, [0])
    assert c.discography("a") == []
    assert c.hashes["queryArtistDiscographyAll"] == fresh
    assert c.hashes["searchAlbums"] == spotify.DEFAULT_HASHES["searchAlbums"]


def test_stale_totp_secret_heals_itself():
    c = client({"api/token": [Resp(400, text="totpVerExpired"), token("ok")], **site("")}, [0])
    assert c.token() == "ok" and c.totp == ("new's\"x", 62)


def test_ids_and_totp():
    assert gid_to_id(id_to_gid("2gYZljdfciXlzkkpuFWdH7")) == "2gYZljdfciXlzkkpuFWdH7"
    assert id_to_gid("2gYZljdfciXlzkkpuFWdH7") == "4ab6d689c3484da08e09a7dcd7523ee5"
    code = compute_totp("secret", 1_700_000_000)
    assert len(code) == 6 and code.isdigit()


@pytest.mark.parametrize("a,b", [
    ("Happiness Is Fiction【𝐄𝐏𝐈𝐋𝐄𝐏𝐒𝐘 𝐖𝐀𝐑𝐍𝐈𝐍𝐆】", "Happiness Is Fiction"),
    ("【WARNING】Orion", "Orion"), ("Dear Creator - Single", "dear creator"), ("ANGEL", "Angel"),
    ("Dysmn - Downcry (Official Video)", "Downcry"), ("Blacklist//Blacklist - EP", "Blacklist//Blacklist"),
])
def test_same_song_different_spelling(a, b):
    assert stores.normalise_title(a) == stores.normalise_title(b)


@pytest.mark.parametrize("a,b", [
    ("VOW", "VOW (Remix)"), ("Suicide Note I", "Suicide Note II"), ("滅 – ego – 滅", "ego"), ("//", "???"),
])
def test_different_songs_stay_different(a, b):
    assert stores.normalise_title(a) != stores.normalise_title(b)


def test_youtube_feed():
    xml = ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
           "<entry><yt:videoId>abc</yt:videoId><title>A &amp; B</title>"
           "<published>2026-12-03T16:00:01+00:00</published></entry></feed>")
    assert stores.parse_youtube(xml) == [{"id": "abc", "name": "A & B", "type": "video", "date": "2026-12-03",
                                          "url": "https://www.youtube.com/watch?v=abc"}]


def discord(monkeypatch, answers):
    calls, sleeps = [], []

    def request(method, url, **kw):
        calls.append((method, url, kw))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(notify.requests, "request", request)
    logs = []
    return Discord("https://hook/SECRET", log=logs.append, sleep=sleeps.append), calls, sleeps, logs


def test_discord_retries_until_delivered(monkeypatch):
    d, calls, sleeps, logs = discord(monkeypatch, [
        requests.ConnectionError("https://hook/SECRET"), Resp(500, text=""),
        Resp(429, text="", headers={"Retry-After": "3.5"}), Resp(body={"id": "9"})])
    assert d.send("hi", ping=True) == "9"
    assert sleeps[-1] == 3.5 and len(calls) == 4
    assert not any("SECRET" in line for line in logs)


def test_discord_rejection_is_not_success(monkeypatch):
    d, calls, _, _ = discord(monkeypatch, [Resp(400, text="too long")])
    assert d.send("hi") is None and len(calls) == 1


class Stop:
    def __init__(self, rounds):
        self.rounds, self.waits = rounds, []

    def is_set(self):
        return len(self.waits) >= self.rounds

    def wait(self, seconds):
        self.waits.append(seconds)


def test_rate_limit_slows_only_that_poller_then_recovers():
    outcomes = [RateLimited(60), RateLimited(60), None, None]

    def fetch():
        outcome = outcomes.pop(0)
        if outcome:
            raise outcome

    stop = Stop(4)
    poll_forever("x", 5, fetch, stop)
    assert stop.waits[0] >= 60 and stop.waits[1] >= 60 and stop.waits[3] < 6


def test_poller_survives_unexpected_errors():
    def fetch():
        raise KeyError("surprise")

    stop = Stop(30)
    poll_forever("x", 5, fetch, stop)
    assert max(stop.waits) <= 120
