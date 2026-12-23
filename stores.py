"""Places other than Spotify where a song can appear first (all public, no keys)."""

import re
import unicodedata
import xml.etree.ElementTree as ET

import requests

_ATOM = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
_NOISE = re.compile(
    r"official|video|audio|lyric|visuali[sz]er|warning|epilepsy|explicit|out now|\bmv\b", re.I)


def normalise_title(title, artist="Dysmn"):
    """Reduce a store's spelling of a title to something comparable."""
    text = unicodedata.normalize("NFKC", title)
    text = re.sub(r"【[^】]*】", " ", text)
    text = re.sub(r"[(\[][^)\]]*[)\]]", lambda m: " " if _NOISE.search(m[0]) else m[0], text)
    text = re.sub(r"\s+-\s+(single|ep)\s*$", "", text, flags=re.I)
    text = re.sub(rf"^\s*{re.escape(artist)}\s+[-–—|]\s+", "", text, flags=re.I)
    words = "".join(c if c.isalnum() else " " for c in text.replace("'", "").replace("’", ""))
    return " ".join(words.casefold().split()) or title.casefold().strip()


def _get(url, params):
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    return resp


def parse_youtube(xml):
    return [
        {
            "id": entry.findtext("yt:videoId", namespaces=_ATOM),
            "name": entry.findtext("a:title", default="", namespaces=_ATOM),
            "type": "video",
            "date": (entry.findtext("a:published", default="", namespaces=_ATOM))[:10],
            "url": "https://www.youtube.com/watch?v="
                   + entry.findtext("yt:videoId", default="", namespaces=_ATOM),
        }
        for entry in ET.fromstring(xml).findall("a:entry", _ATOM)
    ]


def youtube(channel_id):
    return parse_youtube(
        _get("https://www.youtube.com/feeds/videos.xml", {"channel_id": channel_id}).content)


def deezer(artist_id):
    out, index = [], 0
    while True:
        body = _get(f"https://api.deezer.com/artist/{artist_id}/albums",
                    {"limit": 100, "index": index}).json()
        if "error" in body:  # Deezer reports errors with HTTP 200
            raise RuntimeError(f"deezer: {body['error']}")
        out += [{"id": str(a["id"]), "name": a["title"], "type": a.get("record_type", "album"),
                 "date": a.get("release_date", ""), "url": a["link"]} for a in body["data"]]
        index += 100
        if not body.get("next") or not body["data"]:
            return out


def itunes(artist_id, country="nz"):
    body = _get("https://itunes.apple.com/lookup",
                {"id": artist_id, "entity": "album", "limit": 200, "country": country}).json()
    return [{"id": str(a["collectionId"]), "name": a["collectionName"], "type": "album",
             "date": a.get("releaseDate", "")[:10], "url": a["collectionViewUrl"]}
            for a in body["results"] if a.get("wrapperType") == "collection"]
