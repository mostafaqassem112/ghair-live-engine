#!/usr/bin/env python3
"""Run the 24/7 stream: one ffmpeg process pushing a silent video loop to RTMP,
with a live audio program written into a FIFO, and a chat watcher that cuts the
program to play a reply clip in the character's own voice.

Video is stream-copied (near zero CPU). Audio is mixed here as raw PCM, so the
stream never reconnects when a reply happens.
"""
import datetime
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(ROOT, "build")
RATE = 48000
CH = 2
BLOCK = 960  # 20 ms
REPLY_LEAD_SEC = 4.0   # how far ahead of the clock the reply track is filled: this
                       # is the delay between choosing a reply and it reaching the air,
                       # and it is the only knob to turn if that buffer ever changes
STALL_SEC = 300.0      # only a five-minute freeze means ffmpeg is really stuck; a
                       # short network stall pauses the file and resumes by itself


def pump_stderr(proc, key):
    """Print ffmpeg's own output line by line, with the stream key masked."""
    for raw in iter(proc.stderr.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip()
        if key:
            line = line.replace(key, "***")
        if line:
            print(line, flush=True)


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def load_pcm(path):
    with open(path, "rb") as f:
        raw = f.read()
    a = np.frombuffer(raw, dtype="<i2")
    n = len(a) // CH
    return a[: n * CH].reshape(-1, CH).astype(np.float32) / 32768.0


class ReplyTrack:
    """The programme's audio and video both live in build/program.mp4, so they share
    one timeline and cannot drift. This track carries only the reply voice: silence
    until a clip is chosen, and the clip ducks the programme while it plays."""

    def __init__(self, man):
        self.duck = float(man.get("duck", 0.12))
        self.reply = None
        self.reply_pos = 0
        self.replies_played = 0
        self.frames = 0

    def start_reply(self, pcm):
        self.reply = pcm
        self.reply_pos = 0
        self.replies_played += 1
        log("reply queued, should reach the air in about %.1fs" % REPLY_LEAD_SEC)

    def next_block(self, n=BLOCK):
        out = np.zeros((n, CH), np.float32)
        if self.reply is not None:
            take = min(n, len(self.reply) - self.reply_pos)
            if take > 0:
                out[:take] += self.reply[self.reply_pos:self.reply_pos + take]
            self.reply_pos += n
            if self.reply_pos >= len(self.reply):
                self.reply = None
                log("reply finished, programme back to full level")
        self.frames += n
        return np.clip(out, -1.0, 1.0)


# Only these eight clips may ever reach the stream. Anything else is refused,
# so no other code path can put audio on the air.
REPLY_MAX_SEC = 5.0      # a single reply never runs longer than this
BURST_GAP_SEC = 45.0     # talk gets the floor back for this long between bursts
BURST_GAP_LONG = 60.0    # and for this long while the queue is still backing up
BURST_MAX = 5            # answer up to five in one go when the queue is short
BURST_SMALL = 3          # when the queue is long, three at a time so the talk resumes

ALLOWED_CLIPS = {
    "clip_hi.wav", "clip_who.wav", "clip_scared.wav", "clip_awake.wav",
    "clip_watch.wav", "clip_talk.wav", "clip_bye.wav", "clip_idle.wav",
    "clip_r_greet.wav", "clip_r_who.wav", "clip_r_story.wav",
    "clip_r_stream.wav", "clip_r_voice.wav", "clip_r_wait.wav",
    "clip_r_thanks.wav", "clip_r_fear.wav", "clip_r_sleep.wav",
    "clip_r_watch.wav", "clip_r_reply.wav", "clip_r_bye.wav",
}

FALLBACK_CLIP = "clip_idle.wav"

BLOCKED = re.compile(
    r"(فلوس|تمويل|تحويل|حساب|بنك|فيزا|كريدت|اشتكي|شكوى|هاك|اختراق|سيء|زبالة|كره|"
    r"مصطفى|mostafa|رقم|عنوان|بيتك|فين ساكن|"
    r"http|www\.|\.com|\.net|لينك|رابط|ملف|صوره|صورة|ابعت|ابعث|حمّل|حمل|تحميل|"
    r"ايميل|إيميل|باسورد|باسوورد|password|email|file|link|download|send me|"
    r"غبي|حمار|تافه|قذر|حقير|وسخ|مقرف|خرا|عبيط|اهبل|كس|شرموط|زفت)",
    re.IGNORECASE)


def pick_reply(text, rules, last_clip=None):
    """Return one of the eight allowed clips, or None. Never anything else."""
    t = (text or "").strip()
    if not t:
        return None
    if BLOCKED.search(t):
        log("skipped a comment (blocked request): %r" % t[:80])
        return None
    low = t.lower()
    choice = None
    for r in rules:
        for kw in r.get("match", []):
            if kw.lower() in low:
                choice = r["clip"]
                break
        if choice:
            break
    if choice is None:
        # nothing matched: the neutral idle line, never the last rule in the file
        choice = FALLBACK_CLIP
    # the same person never hears the same clip twice in a row
    if choice and last_clip and choice == last_clip:
        order = []
        for r in rules:
            if r["clip"] not in order:
                order.append(r["clip"])
        if len(order) > 1 and choice in order:
            choice = order[(order.index(choice) + 1) % len(order)]
    if choice not in ALLOWED_CLIPS:
        log("refused a clip outside the bank: %r" % choice)
        return None
    return choice


def take_burst(q, pending, rules, now, next_burst_at, ignore_authors=(), last_clip=None):
    """Drain the chat queue into the ordered list, then decide whether to answer.

    Returns (items_to_play_or_None, new_next_burst_at). Nothing is ever dropped
    silently: a comment that gets no clip is filtered out, everything else keeps
    its place in line.
    """
    try:
        while True:
            m = q.get_nowait()
            author = (m.get("author") or "").strip()
            if ignore_authors and author.lower() in ignore_authors:
                log("skipped our own channel's comment: %r"
                    % (m.get("text") or "")[:60])
                continue
            if last_clip is None:
                last_clip = {}
            clip = pick_reply(m.get("text", ""), rules, last_clip.get(author.lower()))
            if clip and len(pending) < 50:
                last_clip[author.lower()] = clip
                pending.append((author, clip, (m.get("text") or "")[:60]))
    except queue.Empty:
        pass
    if pending and now >= next_burst_at:
        n = len(pending) if len(pending) <= BURST_MAX else BURST_SMALL
        take, pending[:] = pending[:n], pending[n:]
        gap = BURST_GAP_SEC if len(pending) <= BURST_MAX else BURST_GAP_LONG
        return take, now + gap
    return None, next_burst_at


def build_burst(items):
    """Join up to N clips into one pause: each cut to REPLY_MAX_SEC, 0.25 s apart."""
    gap = np.zeros((int(0.25 * RATE), CH), np.float32)
    parts = []
    for i, (author, clip, text) in enumerate(items):
        p = os.path.join(BUILD, "audio", "reply_" + clip + ".pcm")
        if not os.path.exists(p):
            log("missing reply clip", clip)
            continue
        pcm = load_pcm(p)[: int(REPLY_MAX_SEC * RATE)]
        if parts:
            parts.append(gap)
        parts.append(pcm)
    if not parts:
        return None
    return np.concatenate(parts)


def chat_worker(video_id, q, stop):
    sys.path.insert(0, ROOT)
    from chat import LiveChat, ChatError
    backoff = 3
    while not stop.is_set():
        try:
            chat = LiveChat(video_id)
            chat.bootstrap()
            log("CHAT AVAILABLE -> reading chat of", video_id)
            backoff = 3
            while not stop.is_set():
                for m in chat.poll():
                    q.put(m)
                time.sleep(2)
        except Exception as e:
            log("NO CHAT ->", e)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def main():
    man = json.load(open(os.path.join(ROOT, os.environ.get("MANIFEST","manifest.json")), encoding="utf-8"))
    rules = []
    ignore_authors = set()
    rp = os.path.join(ROOT, "rules.json")
    if os.path.exists(rp):
        _ruleset = json.load(open(rp, encoding="utf-8"))
        rules = _ruleset["rules"]
        ignore_authors = {a.strip().lower() for a in
                          _ruleset.get("ignore_authors", []) if a.strip()}

    key = os.environ.get("STREAM_KEY", "").strip()
    if not key:
        raise SystemExit("STREAM_KEY is empty")
    rtmp = os.environ.get("RTMP_URL", "rtmp://a.rtmp.youtube.com/live2").rstrip("/")
    video_id = os.environ.get("VIDEO_ID", "").strip()
    max_min = float(os.environ.get("MAX_MINUTES", "340"))
    # the job itself has a hard cap (JOB_MINUTES), so the stream restarts ffmpeg
    # in place instead of ending the job: that keeps the gap to the few seconds
    # ffmpeg needs to reconnect. at most MAX_WINDOW_RESTARTS of those, then the
    # job ends and the next run takes over.
    job_min = float(os.environ.get("JOB_MINUTES", "0") or 0)
    job_started = time.monotonic()
    window_restarts = 0
    MAX_WINDOW_RESTARTS = 2
    self_test = bool(os.environ.get("SELF_TEST_REPLY"))

    adir = os.path.join(BUILD, "audio")
    stray = [f for f in os.listdir(adir)
             if f.startswith("reply_")
             and f[len("reply_"):-len(".pcm")] not in ALLOWED_CLIPS]
    if stray:
        raise SystemExit("reply audio outside the allowed bank: %s" % stray)

    prog = ReplyTrack(man)
    program_file = os.path.join(BUILD, "program.mp4")
    if not os.path.exists(program_file):
        raise SystemExit("build/program.mp4 is missing: the muxed programme is required")
    log("programme file: %.1f MB, %d reply clip(s) ready"
        % (os.path.getsize(program_file) / 1048576.0,
           len(os.listdir(os.path.join(BUILD, "audio")))))


    # one input, one timeline: the video is copied and the audio comes out of the
    # same file, so nothing can drift apart. The piped track only adds the reply
    # voice and keys a compressor that ducks the programme under it.
    graph = (
        "[0:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[prog];"
        "[1:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
        "asplit=2[rep1][rep2];"
        "[prog][rep1]sidechaincompress=threshold=0.02:ratio=12:attack=15:release=400[duck];"
        "[duck][rep2]amix=inputs=2:duration=first:dropout_transition=0:weights=1 1[aout]"
    )
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
           "-re", "-i", program_file,
           "-f", "s16le", "-ar", str(RATE), "-ac", str(CH), "-i", "pipe:0",
           "-filter_complex", graph,
           "-map", "0:v:0", "-map", "[aout]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", str(RATE),
           "-f", "flv", "-flvflags", "no_duration_filesize",
           rtmp + "/" + key]
    # one ffmpeg process only: this used to start a second, unmanaged encoder
    # here, so two processes pushed the same stream key at the same instant.
    log("starting ffmpeg ->", rtmp)

    q = queue.Queue()
    stop = threading.Event()
    if video_id:
        threading.Thread(target=chat_worker, args=(video_id, q, stop), daemon=True).start()
    else:
        log("no VIDEO_ID, running as a plain loop")

    def budget_spent():
        return job_min > 0 and (time.monotonic() - job_started) > (job_min - 12) * 60

    fps = int(man.get("fps", 30))
    started = time.monotonic()
    written = 0
    pending = []
    last_clip_by_author = {}
    next_burst_at = 0.0
    last_beat = -1
    attempt = 0
    restart_window = False
    try:
        while True:
            attempt += 1
            if time.monotonic() - started > max_min * 60:
                if window_restarts < MAX_WINDOW_RESTARTS and not budget_spent():
                    window_restarts += 1
                    started = time.monotonic()
                    written = 0
                    log("run window finished, restarting ffmpeg in place "
                        "(%d of %d)" % (window_restarts, MAX_WINDOW_RESTARTS))
                else:
                    log("run window finished, stopping cleanly")
                    return 0
            log("STREAM START %s (attempt %d)"
                % (datetime.datetime.now().astimezone().isoformat(), attempt))
            ff = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            threading.Thread(target=pump_stderr, args=(ff, key), daemon=True).start()
            proc_started = time.monotonic()
            # never block on the pipe: a stalled RTMP socket used to freeze this
            # loop with no log line, no restart and the stream dead for hours
            pipe_fd = ff.stdin.fileno()
            try:
                os.set_blocking(pipe_fd, False)
            except OSError:
                pass
            last_progress = time.monotonic()
            last_written = -1
            last_write_at = time.monotonic()
            pipe_samples = []
            pipe_full_recent = False
            last_sample = time.monotonic()
            try:
                while True:
                    if ff.poll() is not None:
                        log("ffmpeg exited with %s" % ff.returncode)
                        break
                    elapsed = time.monotonic() - started
                    if budget_spent():
                        log("job time budget reached, stopping cleanly")
                        return 0
                    if elapsed > max_min * 60:
                        if window_restarts < MAX_WINDOW_RESTARTS and not budget_spent():
                            window_restarts += 1
                            log("run window finished, restarting ffmpeg in place "
                                "(%d of %d)" % (window_restarts, MAX_WINDOW_RESTARTS))
                            restart_window = True
                            break
                        log("run window finished, stopping cleanly")
                        return 0
                    # no wall-clock pacing: the pipe itself sets the rate, so the
                    # audio timeline advances exactly as fast as ffmpeg consumes it
                    # and can never run ahead of the video timeline
                    if written != last_written:
                        last_written = written
                        last_progress = time.monotonic()
                    elif time.monotonic() - last_progress > STALL_SEC:
                        now_d = time.monotonic()
                        log("WATCHDOG: no audio progress for %.0fs, restarting ffmpeg"
                            % (now_d - last_progress))
                        log("STALL DIAG: ffmpeg age %.1fs, %.1fs of audio written, "
                            "last write %.1fs ago"
                            % (now_d - proc_started, written / RATE,
                               now_d - last_write_at))
                        for t_s, full_s in pipe_samples[-7:]:
                            log("STALL DIAG pipe %.0fs before: %s"
                                % (now_d - t_s, "FULL" if full_s else "draining"))
                        break
                    guard = 0
                    jammed = False
                    # keep the reply track filled to a fixed lead, so a chosen clip
                    # reaches the air after exactly that lead and the queue never grows
                    lead_target = int((elapsed + REPLY_LEAD_SEC) * RATE)
                    if prog.reply is not None:
                        lead_target = written + 50 * BLOCK
                    while guard < 50 and written + BLOCK <= lead_target:
                        buf = memoryview((prog.next_block() * 32767).astype("<i2").tobytes())
                        full = False
                        while len(buf):
                            try:
                                w0 = time.monotonic()
                                n = os.write(pipe_fd, buf)
                                wdt = time.monotonic() - w0
                                if wdt > 2.0:
                                    log("SLOW WRITE %.2fs for %d bytes (pipe was %s)"
                                        % (wdt, n,
                                           "full" if pipe_full_recent else "draining"))
                                last_write_at = time.monotonic()
                            except BlockingIOError:
                                # a full pipe is normal while ffmpeg is still
                                # connecting: retry on the next pass, and let the
                                # stall watchdog decide if it never drains
                                pipe_full_recent = True
                                full = True
                                break
                            except OSError as e:
                                log("audio pipe error: %s" % e)
                                jammed = True
                                break
                            if n <= 0:
                                full = True
                                break
                            buf = buf[n:]
                        if jammed or full:
                            break
                        written += BLOCK
                        guard += 1
                    if jammed:
                        log("WATCHDOG: audio pipe is gone, restarting ffmpeg")
                        break
                    sec = int(elapsed)
                    if sec % 30 == 0 and sec != last_beat:
                        last_beat = sec
                        log("heartbeat %ds: %.1fs of audio written (~%d frames), %d reply(ies)"
                            % (sec, written / RATE, int(written / RATE * fps),
                               prog.replies_played))
                    if self_test and elapsed > 3 and prog.replies_played == 0:
                        prog.start_reply(load_pcm(os.path.join(BUILD, "audio", "reply_clip_hi.wav.pcm")))
                        log("SELF TEST reply injected")
                    take, next_burst_at = take_burst(q, pending, rules, time.time(),
                                                   next_burst_at, ignore_authors,
                                                   last_clip_by_author)
                    if take and prog.reply is None:
                        burst_pcm = build_burst(take)
                        if burst_pcm is not None:
                            prog.start_reply(burst_pcm)
                            for a, c, t in take:
                                log("reply to %s: %s (%d still queued) %r"
                                    % (a, c, len(pending), t))
                    now_s = time.monotonic()
                    if now_s - last_sample >= 5.0:
                        last_sample = now_s
                        pipe_samples.append((now_s, pipe_full_recent))
                        if len(pipe_samples) > 24:
                            del pipe_samples[0]
                        pipe_full_recent = False
                    time.sleep(0.01)
            except (BrokenPipeError, ValueError) as e:
                log("audio pipe broke: %s" % e)
            finally:
                try:
                    ff.stdin.close()
                except Exception:
                    pass
                ff.terminate()
                try:
                    ff.wait(timeout=10)
                except Exception:
                    ff.kill()
            if restart_window:
                # a fresh ffmpeg means a fresh audio timeline, so the window
                # clock and the written counter start again from zero
                restart_window = False
                started = time.monotonic()
            written = int((time.monotonic() - started) * RATE)
            log("restarting ffmpeg in 5s")
            time.sleep(5)
    finally:
        stop.set()


if __name__ == "__main__":
    sys.exit(main())
