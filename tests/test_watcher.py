import json
import threading

import pytest

import main
from main import Health, Watcher
from state import State


class FakeDiscord:
    def __init__(self):
        self.sent, self.edits, self.up = [], [], True

    def send(self, content, ping=False):
        if not self.up:
            return None
        self.sent.append((content, ping))
        return str(len(self.sent))

    def edit(self, message_id, content):
        self.edits.append((message_id, content))


class FakeClient:
    def __init__(self):
        self.meta, self.fail = {}, False

    def album_metadata(self, album_id, timeout=15):
        if self.fail:
            raise RuntimeError("down")
        return self.meta.get(album_id, {"name": album_id.upper(), "type": "SINGLE",
                                        "date": {"year": 2026, "month": 12, "day": 10},
                                        "earliest_live_timestamp": 1797090724})


def rel(i, name=None):
    return {"id": i, "url": f"https://x/{i}", **({"name": name} if name else {})}


@pytest.fixture
def w(tmp_path):
    watcher = Watcher("artist", FakeClient(), State(str(tmp_path)), FakeDiscord())
    watcher.names_ready.set()
    return watcher


@pytest.fixture
def seeded(w):
    w.on_spotify("metadata", [rel("old", "Old Song")])
    return w


def settle():
    for t in threading.enumerate():
        if t is not threading.current_thread():
            t.join(5)


def reload(w):
    return State(w.state.path.rsplit("/", 1)[0])


def test_first_run_saves_without_alerting(w):
    w.on_spotify("metadata", [rel("a"), rel("b")])
    assert w.discord.sent == [] and set(reload(w).spotify) == {"a", "b"}


def test_partial_or_empty_results_never_seed(w):
    w.on_spotify("search", [rel("a")], complete=False)
    w.on_spotify("metadata", [])
    assert w.state.spotify is None


def test_one_ping_however_many_sources_see_it(seeded):
    threads = [threading.Thread(target=seeded.on_spotify, args=(f"s{n}", [rel("old"), rel("new", "New")]))
               for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(seeded.discord.sent) == 1 and seeded.discord.sent[0][1] is True


def test_reupload_under_new_id_pings(seeded):
    seeded.on_spotify("metadata", [rel("old2", "Old Song")])
    assert [p for _, p in seeded.discord.sent] == [True]


def test_shrinking_listing_forgets_nothing(seeded):
    seeded.on_spotify("metadata", [rel("b", "B")])
    seeded.on_spotify("metadata", [rel("old"), rel("b")])
    assert len(seeded.discord.sent) == 1


def test_failed_delivery_is_retried_not_lost(seeded):
    seeded.discord.up = False
    seeded.on_spotify("metadata", [rel("new", "New")])
    assert "new" not in reload(seeded).spotify
    seeded.discord.up = True
    seeded.on_spotify("search", [rel("new", "New")], complete=False)
    assert len(seeded.discord.sent) == 1 and "new" in reload(seeded).spotify


def test_split_alert_failing_halfway_does_not_repeat_first_half(seeded):
    batch = [rel(f"id{n}", "x" * 200) for n in range(20)]
    real, calls = seeded.discord.send, []

    def flaky(content, ping=False):
        calls.append(content)
        return real(content, ping) if len(calls) != 2 else None

    seeded.discord.send = flaky
    seeded.on_spotify("metadata", batch)
    seeded.on_spotify("metadata", batch)
    text = "\n".join(c for c, _ in seeded.discord.sent)
    assert all(text.count(f"https://x/id{n})") == 1 for n in range(20))
    assert all(len(c) <= 2000 for c, _ in seeded.discord.sent)


def test_alert_goes_out_when_title_lookup_fails(seeded):
    seeded.client.fail = True
    seeded.on_spotify("metadata", [rel("new")])
    assert "https://x/new" in seeded.discord.sent[0][0]


def test_timing_is_added_after_the_ping(seeded):
    seeded.on_spotify("metadata", [rel("new")])
    settle()
    assert "2026-12-10" in seeded.discord.sent[0][0]
    assert "<t:1797090724:f>" in seeded.discord.edits[0][1]


def imported(tmp_path, ids):
    legacy = tmp_path / "known.txt"
    legacy.write_text("\n".join(ids) + "\n")
    return Watcher("artist", FakeClient(), State(str(tmp_path / "data"), str(legacy)), FakeDiscord())


def test_import_then_new_release_pings(tmp_path):
    w = imported(tmp_path, ["a", "b"])
    w.on_spotify("metadata", [rel("a"), rel("b"), rel("c")])
    assert len(w.discord.sent) == 1


def test_stale_import_does_not_flood(tmp_path):
    w = imported(tmp_path, ["a"])
    w.on_spotify("metadata", [rel("a")] + [rel(f"n{i}") for i in range(39)])
    assert w.discord.sent == [] and len(w.state.spotify) == 40
    w.on_spotify("metadata", [rel("later")])
    assert len(w.discord.sent) == 1


def test_corrupt_state_fails_loudly(tmp_path):
    (tmp_path / "state.json").write_text("{broken")
    with pytest.raises(json.JSONDecodeError):
        State(str(tmp_path))


def test_youtube_first_then_spotify_pings_once(seeded):
    seeded.on_store("YouTube", [rel("v1", "Old Song")])
    assert seeded.discord.sent == []
    feed = [rel("v3", "Life Ends Now【WARNING】"), rel("v2", "Life Ends Now"), rel("v1", "Old Song")]
    seeded.on_store("YouTube", feed)
    seeded.on_store("YouTube", feed)
    assert [p for _, p in seeded.discord.sent] == [True]
    seeded.on_store("Deezer", [rel("d0", "Old Song")])
    seeded.on_store("Deezer", [rel("d1", "Life Ends Now - Single")])
    seeded.on_spotify("metadata", [rel("sp", "Life Ends Now")])
    assert [p for _, p in seeded.discord.sent] == [True, False]
    seeded.on_spotify("metadata", [rel("sp2", "Life Ends Now")])  # a later re-upload
    assert [p for _, p in seeded.discord.sent] == [True, False, True]


def test_store_repeating_a_known_song_is_silent(seeded):
    seeded.on_store("YouTube", [rel("v1", "Something")])
    seeded.on_store("YouTube", [rel("v2", "OLD SONG (Official Video)")])
    assert seeded.discord.sent == []


def test_stores_wait_for_spotify_titles(seeded):
    seeded.names_ready.clear()
    seeded.on_store("YouTube", [rel("v1", "X")])
    assert seeded.state.stores == {}


def test_learn_names_fills_imported_titles(tmp_path):
    w = imported(tmp_path, ["a", "b"])
    w.learn_names(threading.Event(), pause=0)
    assert w.names_ready.is_set() and reload(w).spotify == {"a": "A", "b": "B"}


def test_metadata_source_retries_after_failed_alert(seeded):
    class Client(FakeClient):
        def artist_album_ids(self, artist, etag=None):
            return (None, etag) if etag == "e2" else ({"old", "new"}, "e2")

    client = Client()
    fetch = main.spotify_sources(seeded, "artist", "Dysmn", client, "direct", 1)[0][2]
    seeded.discord.up = False
    fetch()
    seeded.discord.up = True
    fetch()
    fetch()
    assert len(seeded.discord.sent) == 1


def test_search_ignores_other_artists(seeded):
    class Client(FakeClient):
        def search_albums(self, query):
            return [("x", "Cover", ["someone"]), ("y", "Mine", ["feat", "artist"])]

    main.spotify_sources(seeded, "artist", "Dysmn", Client(), "NZ", 1)[2][2]()
    assert len(seeded.discord.sent) == 1 and "Mine" in seeded.discord.sent[0][0]


def test_outage_warns_once_and_recovers():
    now, discord = [0], FakeDiscord()
    health = Health(discord, clock=lambda: now[0])
    for now[0] in (300, 700, 900):
        health.check()
    health.ok()
    health.check()
    health.check()
    assert len(discord.sent) == 2 and not any(p for _, p in discord.sent)
