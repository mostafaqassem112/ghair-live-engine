#!/usr/bin/env python3
"""Build what the director needs:
  build/loop.mp4     video only, the segments joined in manifest order, keyframe
                     every 2s, seamless because every segment is cut from the
                     same periodic scene.
  build/program.pcm  the loop's audio (each segment's own mix: music + voice),
                     joined in the same order, 48k stereo s16le.
  build/audio/reply_<clip>.pcm  every reply clip in the character's voice.
"""
import json
import os
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(ROOT, "build")
RATE = "48000"
FF = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("ffmpeg failed: %s\n%s" % (" ".join(cmd[:8]), p.stderr[-2000:]))


def to_pcm(src, dst, dur=None):
    """Decode to raw PCM. With dur, pad or trim to exactly that many seconds so
    the audio programme and the video loop always end up the same length."""
    cmd = FF + ["-i", src]
    if dur:
        cmd += ["-af", "apad", "-t", str(dur)]
    cmd += ["-vn", "-ac", "2", "-ar", RATE, "-f", "s16le", dst]
    run(cmd)


def duration_of(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return None


def silence(dst, dur):
    run(FF + ["-f", "lavfi", "-i", "anullsrc=r=%s:cl=stereo" % RATE,
              "-t", str(dur), "-f", "s16le", dst])


def main():
    man = json.load(open(os.path.join(ROOT, "manifest.json"), encoding="utf-8"))
    os.makedirs(os.path.join(BUILD, "audio"), exist_ok=True)
    segs = man["segments"]
    w, h, fps = man.get("width", 1920), man.get("height", 1080), man.get("fps", 30)

    inputs, filters, labels, audio_parts = [], [], [], []
    for i, s in enumerate(segs):
        path = os.path.join(ROOT, s["file"])
        if not os.path.exists(path):
            raise SystemExit("missing segment: " + path)
        # never trust a declared duration that is longer than the real file:
        # a short video with padded audio would drift the whole loop
        real = duration_of(path)
        dur = s.get("dur") or real
        if real and (dur is None or real < dur - 0.05):
            dur = real
        s = dict(s, dur=round(dur, 3))
        segs[i] = s
        inputs += ["-t", str(s["dur"]), "-i", path]
        filters.append(
            "[%d:v]fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v%d]"
            % (i, fps, w, h, w, h, i))
        labels.append("[v%d]" % i)
        ap = os.path.join(BUILD, "audio", "seg%d.pcm" % i)
        if s.get("audio", True):
            to_pcm(path, ap, s["dur"])
        else:
            silence(ap, s["dur"])
        audio_parts.append(ap)
    filters.append("%sconcat=n=%d:v=1:a=0[vout]" % ("".join(labels), len(segs)))

    loop = os.path.join(BUILD, "loop.mp4")
    run(FF + inputs + ["-filter_complex", ";".join(filters), "-map", "[vout]",
                       "-c:v", "libx264", "-preset", "veryfast",
                       "-b:v", "6000k", "-maxrate", "6000k", "-bufsize", "12000k",
                       "-profile:v", "high", "-level", "4.1",
                       "-g", str(fps * 2), "-keyint_min", str(fps * 2),
                       "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                       "-movflags", "+faststart", loop])

    program = os.path.join(BUILD, "program.pcm")
    with open(program, "wb") as out:
        for ap in audio_parts:
            with open(ap, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
        for ap in audio_parts:
            os.remove(ap)

    for name in ("clip_hi.wav", "clip_who.wav", "clip_scared.wav", "clip_awake.wav",
                 "clip_watch.wav", "clip_talk.wav", "clip_bye.wav", "clip_idle.wav"):
            to_pcm(os.path.join(ROOT, name),
                   os.path.join(BUILD, "audio", "reply_" + name + ".pcm"))

    print("PREP OK loop=%d bytes program=%d bytes"
          % (os.path.getsize(loop), os.path.getsize(program)))


if __name__ == "__main__":
    main()
