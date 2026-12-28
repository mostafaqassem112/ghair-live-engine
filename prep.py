#!/usr/bin/env python3
"""Turn the segments into the two things the director needs:
build/loop.mp4 (video only, seamless, keyframe every 2s) and build/audio/*.pcm
(48k stereo s16le) for every voice segment, the music bed and every reply clip.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "build")
RATE = "48000"

FF = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("ffmpeg failed: %s\n%s" % (" ".join(cmd[:6]), p.stderr[-2000:]))


def pcm(src, dst):
    run(FF + ["-i", src, "-vn", "-ac", "2", "-ar", RATE, "-f", "s16le", dst])


def main():
    man = json.load(open(os.path.join(ROOT, os.environ.get("MANIFEST","manifest.json")), encoding="utf-8"))
    os.makedirs(os.path.join(BUILD, "audio"), exist_ok=True)
    segs = man["segments"]
    w, h, fps = man.get("width", 1920), man.get("height", 1080), man.get("fps", 30)

    base = os.environ.get("MEDIA_URL", "").rstrip("/")
    if base:
        import urllib.request
        wanted = [s["file"] for s in segs] + [man["bed"]]
        wanted += [n for n in ("clip_hi.wav",)]
        for w in sorted(set(wanted)):
            dst = os.path.join(ROOT, w)
            if os.path.exists(dst):
                continue
            url = base + "/" + w
            print("fetching", url)
            urllib.request.urlretrieve(url, dst)

    inputs, filters, labels = [], [], []
    for i, s in enumerate(segs):
        path = os.path.join(ROOT, s["file"])
        if not os.path.exists(path):
            raise SystemExit("missing segment: " + path)
        inputs += ["-t", str(s["dur"]), "-i", path]
        filters.append(
            "[%d:v]fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v%d]"
            % (i, fps, w, h, w, h, i))
        labels.append("[v%d]" % i)
    filters.append("%sconcat=n=%d:v=1:a=0[vout]" % ("".join(labels), len(segs)))

    loop = os.path.join(BUILD, "loop.mp4")
    run(FF + inputs + ["-filter_complex", ";".join(filters), "-map", "[vout]",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                       "-g", str(fps * 2), "-keyint_min", str(fps * 2),
                       "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                       "-movflags", "+faststart", loop])

    seen = set()
    for s in segs:
        if s.get("voice") and s["file"] not in seen:
            seen.add(s["file"])
            pcm(os.path.join(ROOT, s["file"]),
                os.path.join(BUILD, "audio", s["file"] + ".pcm"))

    bed = os.path.join(ROOT, man["bed"])
    if os.path.exists(bed):
        pcm(bed, os.path.join(BUILD, "audio", "__bed.pcm"))
    else:
        print("WARN no music bed at", bed)

    for name in sorted(os.listdir(ROOT)):
        if name.startswith("clip_") and name.lower().endswith((".wav", ".mp3", ".m4a", ".mp4")):
            pcm(os.path.join(ROOT, name), os.path.join(BUILD, "audio", "reply_" + name + ".pcm"))

    print("PREP OK loop=%s size=%d" % (loop, os.path.getsize(loop)))


if __name__ == "__main__":
    main()
