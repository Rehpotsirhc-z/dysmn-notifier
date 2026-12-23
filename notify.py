"""Discord webhook delivery that reports whether the message really arrived."""

import re
import time

import requests

ROLE_ID = "1546342118195462197"
LIMIT = 2000


def escape(text):
    return re.sub(r"([\\*_`~|\[\]<>])", r"\\\1", text)


def describe(item):
    name = escape(item.get("name") or "New release")
    details = " – ".join(x for x in (f"({item['type']})" if item.get("type") else "",
                                     item.get("date") or "") if x)
    return f"- [{name}]({item['url']}) {details}".rstrip()


def human_delay(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{max(seconds, 0)}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"


def split_message(header, items):
    """[(message, items in it)], each message under Discord's limit."""
    messages, text, batch = [], header, []
    for item in items:
        line = describe(item)[:LIMIT - len(header) - 1]
        if len(text) + 1 + len(line) > LIMIT:
            messages.append((text, batch))
            text, batch = line, [item]
        else:
            text += "\n" + line
            batch.append(item)
    return messages + [(text, batch)]


class Discord:
    def __init__(self, webhook_url, log=print, sleep=time.sleep, attempts=4):
        self.url, self.log, self.sleep, self.attempts = webhook_url, log, sleep, attempts

    def _request(self, method, url, content, ping):
        for attempt in range(self.attempts):
            wait = 2 ** attempt
            try:
                resp = requests.request(
                    method, url, params={"wait": "true"} if method == "POST" else None, timeout=10,
                    json={"content": content,
                          "allowed_mentions": {"roles": [ROLE_ID]} if ping else {"parse": []}})
                if resp.ok:
                    return resp.json()
                self.log(f"Discord {method} failed: HTTP {resp.status_code} {resp.text[:200]}")
                if resp.status_code == 429:
                    wait = min(float(resp.headers.get("Retry-After", wait)), 60)
                elif resp.status_code < 500:
                    return None
            except (requests.RequestException, ValueError) as e:
                # Never log the exception text: it can contain the webhook URL.
                self.log(f"Discord {method} failed: {type(e).__name__}")
            if attempt + 1 < self.attempts:
                self.sleep(wait)
        return None

    def send(self, content, ping=False):
        """The message id, or None if Discord did not accept it."""
        if not self.url:
            self.log("Discord webhook not configured; would have sent:\n" + content)
            return "dry-run"
        body = self._request("POST", self.url, content, ping)
        return body and body.get("id")

    def edit(self, message_id, content):
        if self.url and message_id and len(content) <= LIMIT:
            self._request("PATCH", f"{self.url.split('?')[0]}/messages/{message_id}", content, True)
