#!/usr/bin/env python3
"""Run the 24/7 stream: one ffmpeg process pushing a silent video loop to RTMP,
with a live audio program written into a FIFO, and a chat watcher that cuts the
program to play a reply clip in the character's own voice.

Video is stream-copied (near zero CPU). Audio is mixed here as raw PCM, so the
stream never reconnects when a reply happens.
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "build")
RATE = 48000
CH = 2
BLOCK = 960  # 20 ms


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def load_pcm(path):
    with open(path, "rb") as f:
        raw = f.read()
    a = np.frombuffer(raw, dtype="<i2")
    n = len(a) // CH
    return a[: n * CH].reshape(-1, CH).astype(np.float32) / 32768.0


class Program:
    def __init__(self, man):
        self.man = man
        self.segs = man["segments"]
        self.total = int(round(sum(s["dur"] for s in self.segs) * RATE))
        self.lines = np.zeros((self.total, CH), np.float32)
        pos = 0
        for s in self.segs:
            n = int(round(s["dur"] * RATE))
            if s.get("voice"):
                p = os.path.join(BUILD, "audio", s["file"] + ".pcm")
                if os.path.exists(p):
                    clip = load_pcm(p)
                    m = min(len(clip), n)
                    self.lines[pos:pos + m] += clip[:m]
            pos += n
        bed_path = os.path.join(BUILD, "audio", "__bed.pcm")
        self.bed = np.zeros((self.total, CH), np.float32)
        if os.path.exists(bed_path):
            bed = load_pcm(bed_path)
            reps = int(np.ceil(self.total / max(1, len(bed))))
            tiled = np.tile(bed, (reps, 1))[: self.total]
            self.bed[: len(tiled)] = tiled
        gain = float(man.get("bed_gain", 0.30))
        self.program = np.clip(self.lines + self.bed * gain, -1.0, 1.0)
        self.duck = float(man.get("duck", 0.10))
        self.pos = 0
        self.reply = None
        self.reply_pos = 0
        self.replies_played = 0

    def start_reply(self, pcm):
        self.reply = pcm
        self.reply_pos = 0
        self.replies_played += 1

    def next_block(self, n=BLOCK):
        idx = (self.pos + np.arange(n)) % self.total
        if self.reply is not None:
            out = self.bed[idx] * self.duck
            take = min(n, len(self.reply) - self.reply_pos)
            if take > 0:
                out[:take] += self.reply[self.reply_pos:self.reply_pos + take]
            self.reply_pos += n
            if self.reply_pos >= len(self.reply):
                self.reply = None
        else:
            out = self.program[idx]
        self.pos = (self.pos + n) % self.total
        return np.clip(out, -1.0, 1.0)


BLOCKED = re.compile(
    r"(فلوس|تمويل|تحويل|حساب|بنك|فيزا|كريدت|اشتكي|شكوى|هاك|اختراق|سيء|زبالة|كره|"
    r"مصطفى|mostafa|رقم|عنوان|بيتك|فين ساكن)", re.IGNORECASE)


def pick_reply(text, rules):
    t = (text or "").strip()
    if not t or BLOCKED.search(t):
        return None
    low = t.lower()
    for r in rules:
        for kw in r.get("match", []):
            if kw.lower() in low:
                return r["clip"]
    return rules[-1]["clip"] if rules else None


def chat_worker(video_id, q, stop):
    sys.path.insert(0, ROOT)
    from chat import LiveChat, ChatError
    backoff = 3
    while not stop.is_set():
        try:
            chat = LiveChat(video_id)
            chat.bootstrap()
            log("chat connected to", video_id)
            backoff = 3
            while not stop.is_set():
                for m in chat.poll():
                    q.put(m)
                time.sleep(2)
        except Exception as e:
            log("chat error:", e)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def main():
    man = json.load(open(os.path.join(ROOT, os.environ.get("MANIFEST","manifest.json")), encoding="utf-8"))
    rules = []
    rp = os.path.join(ROOT, "rules.json")
    if os.path.exists(rp):
        rules = json.load(open(rp, encoding="utf-8"))["rules"]

    key = os.environ.get("STREAM_KEY", "").strip()
    if not key:
        raise SystemExit("STREAM_KEY is empty")
    rtmp = os.environ.get("RTMP_URL", "rtmp://a.rtmp.youtube.com/live2").rstrip("/")
    video_id = os.environ.get("VIDEO_ID", "").strip()
    max_min = float(os.environ.get("MAX_MINUTES", "340"))
    self_test = bool(os.environ.get("SELF_TEST_REPLY"))

    prog = Program(man)
    log("program built: %.1fs loop, %d reply clip(s) ready"
        % (prog.total / RATE, len(os.listdir(os.path.join(BUILD, "audio")))))


    loop = os.path.join(BUILD, "loop.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-re",
           "-stream_loop", "-1", "-i", loop,
           "-f", "s16le", "-ar", str(RATE), "-ac", str(CH), "-i", "pipe:0",
           "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", str(RATE),
           "-f", "flv", "-flvflags", "no_duration_filesize",
           rtmp + "/" + key]
    log("starting ffmpeg ->", rtmp)
    ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    q = queue.Queue()
    stop = threading.Event()
    if video_id:
        threading.Thread(target=chat_worker, args=(video_id, q, stop), daemon=True).start()
    else:
        log("no VIDEO_ID, running as a plain loop")

    start = time.monotonic()
    written = 0
    last_reply = 0.0
    try:
        while True:
            if ff.poll() is not None:
                log("ffmpeg exited with", ff.returncode)
                log(ff.stderr.read().decode("utf-8", "replace")[-1500:])
                return 1
            if time.monotonic() - start > max_min * 60:
                log("run window finished, stopping cleanly")
                return 0
            now = time.monotonic() - start
            target = int(now * RATE)
            guard = 0
            while written + BLOCK <= target and guard < 50:
                ff.stdin.write((prog.next_block() * 32767).astype("<i2").tobytes())
                written += BLOCK
                guard += 1
            if self_test and time.monotonic() - start > 3 and prog.replies_played == 0:
                p = os.path.join(BUILD, "audio", "reply_clip_hi.wav.pcm")
                prog.start_reply(load_pcm(p))
                log("SELF TEST reply injected")
            try:
                m = q.get_nowait()
                if prog.reply is None and time.time() - last_reply > 6:
                    clip = pick_reply(m.get("text", ""), rules)
                    if clip:
                        p = os.path.join(BUILD, "audio", "reply_" + clip + ".pcm")
                        if os.path.exists(p):
                            prog.start_reply(load_pcm(p))
                            last_reply = time.time()
                            log("reply to %s: %s" % (m.get("author"), clip))
                        else:
                            log("missing reply clip", clip)
            except queue.Empty:
                pass
            except BrokenPipeError:
                log("ffmpeg closed its audio pipe")
                return 1
            time.sleep(0.01)
    finally:
        stop.set()
        ff.terminate()
        try:
            ff.wait(timeout=10)
        except Exception:
            ff.kill()
        try:
            ff.stdin.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
