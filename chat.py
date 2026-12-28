#!/usr/bin/env python3
"""Read a YouTube live chat with no API key, no OAuth and no Google project.

GET the public live_chat page -> scrape the innertube key, client version and
first continuation token out of it -> POST that continuation to the internal
live_chat/get_live_chat endpoint -> every response returns the new messages
plus the next continuation token.

`probe` mode prints a one-line verdict so a CI job can prove reachability.
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ar,en;q=0.8",
    "Origin": "https://www.youtube.com",
    "Referer": "https://www.youtube.com/",
    "Cookie": "SOCS=CAI; CONSENT=YES+1",
}


def _fetch(url, data=None, headers=None, timeout=30):
    h = dict(BASE_HEADERS)
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


class ChatError(RuntimeError):
    pass


class LiveChat:
    def __init__(self, video_id):
        self.video_id = video_id
        self.key = None
        self.version = None
        self.continuation = None
        self.seen = set()

    def bootstrap(self):
        url = "https://www.youtube.com/live_chat?is_popout=1&v=" + self.video_id
        status, html = _fetch(url)
        if status != 200:
            raise ChatError("live_chat page HTTP %s" % status)
        m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
        self.key = m.group(1) if m else None
        m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', html)
        self.version = m.group(1) if m else "2.20240701.00.00"
        cont = None
        for pat in (r'"continuation":"([^"]{20,})"',
                    r'\\"continuation\\":\\"([^\\"]{20,})\\"',
                    r'"token":"([^"]{20,})"'):
            m = re.search(pat, html)
            if m:
                cont = m.group(1)
                break
        if not self.key:
            raise ChatError("no INNERTUBE_API_KEY (len=%d) head=%r"
                            % (len(html), html[:300]))
        if not cont:
            if "liveChatRenderer" not in html:
                raise ChatError("no chat on this video (chat disabled, or not live)")
            i = html.find("continuation")
            raise ChatError(
                "no continuation token (len=%d) around=%r"
                % (len(html), html[max(0, i - 100):i + 250] if i >= 0 else "NONE"))
        self.continuation = cont
        return True

    def poll(self):
        if not self.continuation:
            raise ChatError("poll before bootstrap")
        url = ("https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?key="
               + self.key)
        body = {
            "context": {"client": {"clientName": "WEB", "clientVersion": self.version,
                                   "hl": "ar", "gl": "EG"}},
            "continuation": self.continuation,
        }
        status, raw = _fetch(url, data=body)
        if status != 200:
            raise ChatError("get_live_chat HTTP %s" % status)
        data = json.loads(raw)
        out = []
        cont = data.get("continuationContents", {}).get("liveChatContinuation", {})
        for action in cont.get("actions", []):
            item = action.get("addChatItemAction", {}).get("item", {})
            for kind in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer",
                         "liveChatPaidStickerRenderer"):
                r = item.get(kind)
                if not r:
                    continue
                msg_id = r.get("id", "")
                if not msg_id or msg_id in self.seen:
                    continue
                self.seen.add(msg_id)
                text = "".join(run.get("text", "") for run in
                               r.get("message", {}).get("runs", []))
                out.append({
                    "id": msg_id,
                    "author": (r.get("authorName", {}).get("simpleText") or "").strip(),
                    "text": text.strip(),
                    "ts": time.time(),
                })
        nxt = None
        for c in cont.get("continuations", []):
            for k in ("invalidationContinuationData", "timedContinuationData",
                      "reloadContinuationData"):
                if k in c and c[k].get("continuation"):
                    nxt = c[k]["continuation"]
        if nxt:
            self.continuation = nxt
        return out


def probe(video_id, seconds=20):
    chat = LiveChat(video_id)
    try:
        chat.bootstrap()
    except ChatError as e:
        print("RESULT: NO CHAT -> %s" % e)
        return 3
    print("RESULT: CHAT AVAILABLE -> video %s (client %s)" % (video_id, chat.version))
    deadline = time.time() + seconds
    total = 0
    while time.time() < deadline:
        try:
            msgs = chat.poll()
        except urllib.error.HTTPError as e:
            print("RESULT: READ FAILED -> HTTP %s %s" % (e.code, e.read()[:200]))
            return 1
        except Exception as e:
            print("RESULT: READ FAILED -> %s" % e)
            return 1
        total += len(msgs)
        for m in msgs[:5]:
            print("MSG %s: %s" % (m["author"], m["text"][:120]))
        time.sleep(2)
    print("RESULT: READ OK -> %d message(s) in %ds" % (total, seconds))
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "probe":
        sys.exit(probe(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 20))
    print("usage: chat.py probe <video_id> [seconds]")
    sys.exit(2)
