import subprocess, sys
from pathlib import Path
import av
d = Path(sys.argv[1]); d.mkdir(parents=True, exist_ok=True)
src = d / "s.mp4"
subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y","-f","lavfi","-i","testsrc2=size=320x240:rate=30:duration=2.0","-f","lavfi","-i","sine=frequency=440:duration=2.0:sample_rate=" + (sys.argv[2] if len(sys.argv) > 2 else "44100"),"-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac","-ac","2",str(src)],check=True)
late = d / "late.mp4"
subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y","-i",str(src),"-c","copy","-output_ts_offset","5.0",str(late)],check=True)
print(subprocess.run(["ffmpeg","-version"],capture_output=True,text=True).stdout.splitlines()[0])
print("pyav", av.__version__, av.library_versions.get("libavformat"))
for p in (src, late):
    print("==", p.name)
    print(subprocess.run(["ffprobe","-v","error","-show_entries","format=start_time,duration:stream=index,codec_type,start_time,duration,duration_ts,time_base,nb_frames:stream_side_data","-of","compact",str(p)],capture_output=True,text=True).stdout)
    out = subprocess.run(["ffprobe","-v","error","-select_streams","a","-show_entries","packet=pts,dts,duration:packet_side_data","-of","compact",str(p)],capture_output=True,text=True).stdout.splitlines()
    print("audio packets", len(out)); print("\n".join(out[:2] + out[-3:]))
    with av.open(str(p)) as c:
        print("pyav container", c.start_time, c.duration)
        for s in c.streams:
            print(" pyav", s.type, s.start_time, s.duration, s.time_base)
        a = c.streams.audio[0]; n = 0; first = None; last = None
        for f in c.decode(a):
            n += f.samples
            if first is None: first = f.pts
            last = (f.pts, f.samples)
        print(" decoded samples", n, "first pts", first, "last", last)
    # mov の elst を ffprobe の trace から抜く
    tr = subprocess.run(["ffprobe","-v","trace",str(p)],capture_output=True,text=True).stderr.splitlines()
    print("\n".join(l for l in tr if "elst" in l.lower() or "edit list" in l.lower() or "skip" in l.lower())[:3000])
