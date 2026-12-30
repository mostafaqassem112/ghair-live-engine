#!/usr/bin/env python3
"""Build what the director needs:
  build/program.pcm  the programme audio (each segment's own mix: music + voice),
                     joined in manifest order, 48k stereo s16le.
  build/list.txt     the ffmpeg concat list: every segment in order, repeated
                     enough times to cover a whole streaming run, so the video
                     is streamed with -c copy and nothing has to be encoded.
  build/audio/reply_<clip>.pcm  every reply clip in the character's voice.
  build/loop.mp4     only with --video, for the old single-file path.
"""
import json
import math
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(ROOT, "build")
RATE = "48000"
FF = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("ffmpeg failed: %s\n%s" % (" ".join(cmd[:8]), p.stderr[-2000:]))


# every segment is levelled to the same loudness, otherwise a story cut that
# was mixed 5 dB quieter than a character cut makes the stream sound broken
LOUDNORM = "loudnorm=I=-18:TP=-2:LRA=11"


def to_pcm(src, dst, dur=None, gain=None):
    """Decode to raw PCM. With a measured gain the level is set with one cheap
    volume step (a limiter keeps peaks under -1.5 dBFS); without one it falls
    back to loudnorm. With dur, pad or trim to exactly that many seconds."""
    af = ["apad"] if dur else []
    if gain is None:
        af.append(LOUDNORM)
    else:
        af.append("volume=%.2fdB" % gain)
        af.append("alimiter=level_in=1:level_out=1:limit=0.794:attack=5:release=50:level=0")
    cmd = FF + ["-i", src, "-af", ",".join(af)]
    if dur:
        cmd += ["-t", str(dur)]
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
    rules = json.load(open(os.path.join(ROOT, "rules.json"), encoding="utf-8"))["rules"]
    os.makedirs(os.path.join(BUILD, "audio"), exist_ok=True)
    segs = man["segments"]
    w, h, fps = man.get("width", 1920), man.get("height", 1080), man.get("fps", 30)

    inputs, filters, labels, audio_parts = [], [], [], []
    for i, s in enumerate(segs):
        path = os.path.join(ROOT, s["file"])
        if not os.path.exists(path):
            raise SystemExit("missing segment: " + path)
        # the video is now streamed straight from these files, so the audio
        # programme must follow the files' real length or the two drift apart
        real = duration_of(path)
        dur = real or s.get("dur")
        if dur is None:
            raise SystemExit("no duration for segment: " + path)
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
            to_pcm(path, ap, s["dur"], s.get("gain"))
        else:
            silence(ap, s["dur"])
        audio_parts.append(ap)
    filters.append("%sconcat=n=%d:v=1:a=0[vout]" % ("".join(labels), len(segs)))

    loop = os.path.join(BUILD, "loop.mp4")
    if "--video" in sys.argv:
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

    total = sum(s["dur"] for s in segs)
    passes = max(1, int(math.ceil(float(os.environ.get("COVER_MINUTES", "400")) * 60.0 / total)))
    listing = os.path.join(BUILD, "list.txt")
    with open(listing, "w", encoding="utf-8") as f:
        for _ in range(passes):
            for s in segs:
                f.write("file '%s'\n" % os.path.join(ROOT, s["file"]))

    # one muxed programme: video copied, the level-corrected audio encoded once.
    # the stream plays this single file, so picture and sound share one timeline
    # and cannot drift apart no matter how the network throttles.
    # every input must share one video timescale. the segments come from two
    # different encoders (1/15360 up to seg_40, 1/30000 after it), and a concat
    # copy across that change leaves a hole in the video timeline: the picture
    # freezes for minutes while the audio runs on. remux each one to 1/15360
    # first (stream copy, no re-encode, a fraction of a second each).
    norm_dir = os.path.join(BUILD, "norm")
    os.makedirs(norm_dir, exist_ok=True)
    normed = []
    for s in segs:
        src_file = os.path.join(ROOT, s["file"])
        dst_file = os.path.join(norm_dir, s["file"])
        if not os.path.exists(dst_file) or os.path.getmtime(dst_file) < os.path.getmtime(src_file):
            run(FF + ["-y", "-i", src_file, "-map", "0:v:0", "-c", "copy",
                      "-video_track_timescale", "15360", "-an", dst_file])
        normed.append(dst_file)
    onepass = os.path.join(BUILD, "list1.txt")
    with open(onepass, "w", encoding="utf-8") as f:
        for s, nf in zip(segs, normed):
            f.write("file '%s'\nduration %s\n" % (nf, s["dur"]))
    movie = os.path.join(BUILD, "program.mp4")
    vertical = os.environ.get("VERTICAL", "0") == "1"
    if vertical:
        # a vertical canvas cannot be stream-copied: the picture has to be
        # re-composed (film full width in the middle, the same film enlarged and
        # blurred behind it). that is a real encode of the whole programme, so
        # the result is built once and cached on the release, keyed by the
        # manifest, and every later run downloads it instead of re-encoding.
        import hashlib
        h = hashlib.sha256(open(os.path.join(ROOT, "manifest.json"), "rb").read())
        for name in sorted(os.listdir(ROOT)):
            if name.endswith(".mp4") or name.endswith(".wav"):
                h.update(name.encode())
                h.update(str(os.path.getsize(os.path.join(ROOT, name))).encode())
        tag = "vert-" + h.hexdigest()[:16]
        vert_movie = os.path.join(BUILD, "program_vert.mp4")
        token = os.environ.get("GH_TOKEN", "")
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        have = False
        if token and repo and os.environ.get("VERTICAL_CACHE", "1") == "1":
            probe = subprocess.run(["gh", "release", "view", tag, "-R", repo],
                                   capture_output=True, text=True)
            if probe.returncode == 0:
                print("VERTICAL cache hit %s" % tag, flush=True)
                dl = subprocess.run(["gh", "release", "download", tag, "-R", repo,
                                     "--pattern", "program_vert.mp4", "--dir", BUILD,
                                     "--clobber"], capture_output=True, text=True)
                have = dl.returncode == 0 and os.path.exists(vert_movie)
                if not have:
                    print("VERTICAL cache download failed: %s" % (dl.stderr or "")[-300:],
                          flush=True)
        if not have:
            print("VERTICAL encoding %s (this is the slow one)" % tag, flush=True)
            # the blur runs on a 1/4-size copy and is scaled back up: same look
            # (sigma 12 at 270px wide == sigma 48 at 1080px), a fraction of the
            # cpu. the encoder is the expensive part, so it also runs superfast:
            # measured 30 s of programme in 9 s instead of 17 s, and at 2500k the
            # picture is indistinguishable from veryfast.
            vf = ("[0:v]split[bg][fg];"
                  "[bg]scale=270:480:force_original_aspect_ratio=increase,"
                  "crop=270:480,gblur=sigma=12,scale=1080:1920[bgb];"
                  "[fg]scale=1080:-2[fgs];"
                  "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]")
            run(FF + ["-f", "concat", "-safe", "0", "-i", onepass,
                      "-f", "s16le", "-ar", RATE, "-ac", "2", "-i", program,
                      "-filter_complex", vf, "-map", "[v]", "-map", "1:a:0",
                      "-c:v", "libx264", "-preset", "superfast",
                      "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
                      "-profile:v", "high", "-level", "4.2", "-g", str(fps * 2),
                      "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                      "-shortest", "-movflags", "+faststart", vert_movie])
            if token and repo:
                up = subprocess.run(["gh", "release", "create", tag, "-R", repo,
                                     "--title", "vertical programme " + tag,
                                     "--notes", "1080x1920 build of the programme; "
                                                "safe to delete, it is rebuilt on demand",
                                     vert_movie], capture_output=True, text=True)
                print("VERTICAL published %s rc=%d %s" % (tag, up.returncode,
                                                          (up.stderr or "")[-200:]),
                      flush=True)
        # director.py always streams build/program.mp4, whatever the canvas, so
        # the vertical programme is hard-linked into that name (same bytes, no
        # second copy on disk).
        if os.path.exists(movie):
            os.remove(movie)
        try:
            os.link(vert_movie, movie)
        except OSError:
            import shutil
            shutil.copyfile(vert_movie, movie)
    else:
        run(FF + ["-f", "concat", "-safe", "0", "-i", onepass,
                  "-f", "s16le", "-ar", RATE, "-ac", "2", "-i", program,
                  "-map", "0:v:0", "-map", "1:a:0",
                  "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", movie])

    # every clip the rules can ask for. the new voice bank lives on the release,
    # not in git, so a missing one is pulled down with gh before it is converted.
    wanted = []
    for r in rules:
        c = r.get("clip")
        if c and c not in wanted:
            wanted.append(c)
    if not wanted:
        raise SystemExit("rules.json names no clips")
    for name in wanted:
        path = os.path.join(ROOT, name)
        if not os.path.exists(path):
            # the workflow unpacks a tarball, so there is no .git here and gh
            # needs the repository named explicitly
            cmd = ["gh", "release", "download", "media",
                   "--pattern", name, "--dir", ROOT, "--clobber"]
            repo = os.environ.get("GITHUB_REPOSITORY", "")
            if repo:
                cmd += ["-R", repo]
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0 or not os.path.exists(path):
                raise SystemExit("missing reply clip %s: %s"
                                 % (name, (p.stderr or "")[-500:]))
        to_pcm(path, os.path.join(BUILD, "audio", "reply_" + name + ".pcm"))

    print("PREP OK program=%d bytes %.3fs list=%d passes covering %.1f min, "
          "program.mp4=%.1f MB"
          % (os.path.getsize(program), os.path.getsize(program) / 4.0 / int(RATE),
             passes, passes * total / 60.0, os.path.getsize(movie) / 1048576.0))


if __name__ == "__main__":
    main()
