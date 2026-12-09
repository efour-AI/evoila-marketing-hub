"""Animated talking-bubble videos for LinkedIn posts, run by .github/workflows/render-video.yml.

MODE=render-video  RECORD_ID = a LinkedIn Posts - Personal row. The speaker's phone recording is on the row's
                   Video Recording field (uploaded from the hub in 3 MB parts named rec_<upload>_<part>_of_<n>.bin,
                   or one whole MP4/MOV dropped in by hand). The job:
                     1. joins the newest complete upload, turns it upright, makes it 30 fps and evens the voice
                        (about -14 LUFS),
                     2. transcribes it word by word (faster-whisper; the Video Script, when there is one, fixes
                        the spelling of names and product words) and trims the dead air at both ends,
                     3. finds the face for the round bubble,
                     4. has Claude plan the scenes (evoila tech look: stack, query, graph, pipeline, cta) on the
                        spoken words, checks every number, and keeps the plan in Video Plan,
                     5. renders 1080x1920 with video/render_ev.py, keeps it under 4.8 MB, and puts it in Video
                        (the Image stays empty, so the video route posts it).
                   Video Plan is reused when it was made for the same recording, so a hand edit to it and
                   Re-render on the hub changes the scenes without planning again. REPLAN=1 plans afresh.

Public repository: never print the script, the transcript, post copy or plan text to the log.
"""
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time

import ai_steps
import hub_jobs as H

HERE = os.path.dirname(os.path.abspath(__file__))
VIDEO_DIR = os.path.join(HERE, "video")
REC = H.REC
REPLAN = (os.environ.get("REPLAN") or "").strip().lower() in ("1", "true", "yes")
WORK = os.path.join(HERE, "work", "video")

F = {"video": "fldIYiLWy5d1636OI", "rec": "fldHhEDXUp0CQn43i", "script": "fldtMLWzyD6eJjOY1",
     "plan": "fldOdHCHZSfkT5SJW", "note": H.P["note"], "copy": H.P["copy"], "author": H.P["author"],
     "title": H.P["title"]}
MAX_BYTES = int(4.8 * 1024 * 1024)      # Airtable's upload endpoint takes 5 MB
MAX_SECONDS = 95

# Name line under the bubble and on the end card. Tom's matches the video Kevin approved on 2026-12-03.
ROLE = {"Tom MacKay": "VP TECHNICAL SALES & SERVICES",
        "Glen Tindal": "CEO & MANAGING DIRECTOR",
        "Mark Maisano": "VP ALLIANCES & STRATEGY",
        "Andrew Hald": "LEAD SOLUTION ARCHITECT"}
BRAND_WORDS = {"evoila": "evoila", "vcf": "VCF", "vsan": "vSAN", "nsx": "NSX", "vsphere": "vSphere",
               "vmware": "VMware", "broadcom": "Broadcom", "kubernetes": "Kubernetes", "vks": "VKS", "cfo": "CFO",
               "cio": "CIO", "ai": "AI", "gpu": "GPU", "gpus": "GPUs", "vcsp": "VCSP"}
PROMPT_WORDS = "evoila, VMware Cloud Foundation, VCF, vSAN, NSX, vSphere, Broadcom, VKS, CFO."


def sh(*cmd, quiet=True):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed: {r.stderr.strip().splitlines()[-1:] if r.stderr else ''}")
    return r.stdout


def note(text):
    H.api("PATCH", f"https://api.airtable.com/v0/{H.BASE}/{H.T_POST}/{REC}", {"fields": {F["note"]: text[:250]}})


def seconds(path):
    out = sh("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path)
    return float(out.strip() or 0)


# ------------------------------------------------------------------ 1. the recording
PART = re.compile(r"^rec_([0-9a-z]+)_(\d+)_of_(\d+)\.bin$", re.I)


def pick_recording(atts):
    """(upload key, [attachments in order], [attachments to drop]) for the newest complete upload."""
    sets, whole = {}, []
    for a in atts or []:
        m = PART.match(a.get("filename") or "")
        if m:
            sets.setdefault(m.group(1).lower(), {})[int(m.group(2))] = (int(m.group(3)), a)
        else:
            whole.append(a)
    done = []
    for key, parts in sets.items():
        n = next(iter(parts.values()))[0]
        if n > 0 and all(i in parts for i in range(n)):
            done.append((int(key, 36), key, [parts[i][1] for i in range(n)]))
    if done:
        done.sort()
        _, key, chosen = done[-1]
        keep = {a["id"] for a in chosen}
        newer = {a["id"] for k, parts in sets.items() if int(k, 36) > int(key, 36) for _, a in parts.values()}
        return key, chosen, [a for a in atts if a["id"] not in keep and a["id"] not in newer]
    if whole:   # dropped in by hand: the last one
        return "file-" + whole[-1]["id"], [whole[-1]], whole[:-1]
    return None, [], []


def fetch_recording(parts, path):
    with open(path, "wb") as out:
        for a in parts:
            tmp = path + ".part"
            H.download(a["url"], tmp)
            with open(tmp, "rb") as fh:
                shutil.copyfileobj(fh, out)
            os.remove(tmp)


def normalize(raw, out):
    """Upright (ffmpeg applies the phone's rotation), at most 1080 wide and 1920 tall, 30 fps, the voice evened."""
    sh("ffmpeg", "-v", "error", "-y", "-i", raw, "-map", "0:v:0", "-map", "0:a:0",
       "-vf", "scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30",
       "-af", "highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000",
       "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", out)


# ------------------------------------------------------------------ 2. words
def tokens(text):
    return [t for t in re.split(r"\s+", text.replace("—", ", ").replace("–", "-")) if t]


def norm(w):
    return re.sub(r"[^a-z0-9]", "", w.lower())


def transcribe(path, script):
    from faster_whisper import WhisperModel

    model = WhisperModel(os.environ.get("WHISPER_MODEL") or "small.en", device="cpu", compute_type="int8")
    prompt = PROMPT_WORDS + (" " + " ".join(tokens(script)[:120]) if script else "")
    # Decode with ffmpeg ourselves: newer PyAV releases broke faster-whisper's own decoder (metadata_errors).
    import numpy as np
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                         stdout=subprocess.PIPE, check=True).stdout
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    segs, _ = model.transcribe(audio, language="en", word_timestamps=True, vad_filter=True, initial_prompt=prompt,
                               condition_on_previous_text=False)
    words = []
    for s in segs:
        for w in s.words or []:
            t = w.word.strip()
            if t:
                words.append({"word": t, "start": round(w.start, 2), "end": round(w.end, 2)})
    return words


URL_SAID = [["evoila", "dot", "com", "slash", "us"], ["evoilacom", "slash", "us"], ["evoilacomus"], ["evoilacom", "us"]]


def merge_url(words):
    """'evoila dot com slash us' as heard becomes one caption word, evoila.com/us."""
    out, i = [], 0
    while i < len(words):
        for pat in URL_SAID:
            seg = words[i:i + len(pat)]
            if len(seg) == len(pat) and [norm(w["word"]) for w in seg] == pat:
                tail = re.sub(r"^.*?([.,!?;:]*)$", r"\1", seg[-1]["word"])
                out.append({"word": "evoila.com/us" + tail, "start": seg[0]["start"], "end": seg[-1]["end"]})
                i += len(pat)
                break
        else:
            out.append(words[i])
            i += 1
    return out


def fix_spelling(words, script):
    """Where the speaker said the script's words, show the script's spelling (VCF, vSAN, evoila...)."""
    for w in words:   # "evoiler", "evoyla": Whisper doesn't know the name
        k = norm(w["word"])
        if k[:1] in ("e", "i") and k != "evoila" and difflib.SequenceMatcher(a=k[:7], b="evoila").ratio() >= 0.75:
            w["word"] = re.sub(r"^[A-Za-z]+", "evoila", w["word"])
    words = merge_url(words)
    for w in words:
        k = norm(w["word"])
        if k in BRAND_WORDS:
            w["word"] = re.sub(re.escape(k), BRAND_WORDS[k], w["word"], flags=re.I)
    if not script:
        return words
    st = tokens(script)
    sm = difflib.SequenceMatcher(a=[norm(w["word"]) for w in words], b=[norm(t) for t in st], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("equal", "replace") and (i2 - i1) == (j2 - j1):
            for k in range(i2 - i1):
                a, b = norm(words[i1 + k]["word"]), norm(st[j1 + k])
                if tag == "equal" or difflib.SequenceMatcher(a=a, b=b).ratio() >= 0.6:
                    words[i1 + k]["word"] = st[j1 + k]
    return words


def trim(src, words, out):
    """Cuts the dead air before the first word and after the last; returns the shifted words and the length."""
    dur = seconds(src)
    t0 = max(0.0, words[0]["start"] - 0.35)
    t1 = min(dur, words[-1]["end"] + 0.7)
    sh("ffmpeg", "-v", "error", "-y", "-ss", f"{t0:.3f}", "-i", src, "-t", f"{t1 - t0:.3f}",
       "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", out)
    shifted = [{"word": w["word"], "start": round(max(0.0, w["start"] - t0), 2), "end": round(max(0.0, w["end"] - t0), 2)}
               for w in words]
    return shifted, round(seconds(out), 2)


# ------------------------------------------------------------------ 4. the plan
PLAN_RULES = """You plan the animated scenes for a short vertical LinkedIn video (1080x1920) in the evoila look.
The speaker sits in a round bubble that moves aside while a scene plays. Captions show every word at the
bottom, so scenes never repeat the sentence word for word: they show the idea as a technology picture.

Scene templates (use only these; each has start and end in seconds of the video):
- stack: the VMware Cloud Foundation stack builds bottom-up, then up to 2 new capabilities plug in as modules.
  {"template":"stack","start","end","line1":"<=34 chars","line2":"<=30 chars",
   "layers":["Compute|vSphere","Storage|vSAN","Networking|NSX","Ops + automation|VCF Operations"] (2 to 4, "Name|sub"),
   "modules":[{"label":"Name|sub","at":<seconds after scene start when it is said>,"layer":<index of the layer it plugs into>}] (0 to 2)}
- query: a question typed like a query, with up to 4 line items that can't be answered or priced yet.
  {"template":"query","start","end","head":"<=24 chars, caps, who asks","query":"<=38 chars","rows":["<=26 chars", ...] (2 to 4)}
- graph: a network of capabilities; one lights up and a trace runs to the problem it solves.
  {"template":"graph","start","end","pick_label":"<=30 chars","goal_label":"<=40 chars","at_pick":<s after start>,"at_goal":<s after start>}
- pipeline: 2 to 4 stages that go green one by one on their spoken words.
  {"template":"pipeline","start","end","title":"<=30 chars","stages":["Line one|line two", ...] (each line <=14 chars),"at":[<s after start for each stage>]}
- cta: the end card, always last. {"template":"cta","start","end","line":"<=26 chars","url":"evoila.com/us"}

Rules:
- 3 to 5 scenes, in order, not overlapping. The first starts at about 1.5 s (after the speaker is seen).
  Leave a gap of 0.5 to 2 s between some scenes so the speaker comes back big in the middle.
- Every start, end and "at" lands on the word it belongs to: use the word timings below. An "at" is counted
  from the scene's own start and must be less than the scene's length.
- Each non-cta scene lasts 2.5 to 7 seconds. The cta starts when the speaker begins the closing ask
  (contact me, message me, evoila.com/us) or about 5 s before the end, and runs to the end of the video.
- The cta line is what the speaker asks for, for example "Message me on LinkedIn".
- Pick the template that fits each idea: product parts and new features -> stack; a buyer's question or
  costs nobody can explain -> query; one capability tied to one problem -> graph; steps or a process -> pipeline.
- Short words on screen, no full sentences, no em dashes, write evoila in lowercase, use VMware's product
  names correctly (VMware Cloud Foundation, VCF, vSAN, NSX, vSphere). Nothing the speaker doesn't say or imply.
- kicker: a mono label top left, 2 to 4 words, the topic (for example "VMWARE CLOUD FOUNDATION" or "VCF 9.1 READINESS").
Answer with the plan tool only."""

PLAN_TOOL = {"name": "plan", "description": "The scene plan for the video.",
             "input_schema": {"type": "object", "required": ["kicker", "scenes"], "properties": {
                 "kicker": {"type": "string"},
                 "scenes": {"type": "array", "items": {"type": "object"}}}}}


def ask_plan(words, duration, script, copy, author):
    timeline = " ".join(f"{w['word']}[{w['start']:.2f}]" for w in words)
    msg = (f"SPEAKER: {author}, {ROLE.get(author, '')}\nVIDEO LENGTH: {duration:.2f} s\n\n"
           f"WORDS WITH START TIMES (seconds):\n{timeline}\n\n"
           + (f"SCRIPT THEY READ:\n{script}\n\n" if script else "")
           + (f"THE LINKEDIN POST THIS VIDEO GOES WITH:\n{copy[:3000]}\n" if copy else ""))
    resp = ai_steps._call({"model": ai_steps.MODEL, "max_tokens": 4000, "system": PLAN_RULES, "tools": [PLAN_TOOL],
                           "messages": [{"role": "user", "content": msg}]}, timeout=180)
    for b in resp.get("content", []):
        if b.get("type") == "tool_use":
            return b.get("input") or {}
    raise RuntimeError("Claude returned no plan")


def clean_text(v, n):
    t = str(v or "").replace("—", ", ").replace("–", "-").replace("Evoila", "evoila").replace("EVOILA", "evoila")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:n]


def short(t, n):
    """Whole words up to n characters (a stage label line has room for about 14)."""
    out = ""
    for w in t.split():
        if len((out + " " + w).strip()) > n:
            break
        out = (out + " " + w).strip()
    return out or t[:n]


def num(v, d):
    try:
        x = float(v)
        return x if x == x else d
    except (TypeError, ValueError):
        return d


def check_plan(raw, duration, author):
    """Keeps only what the renderer can draw, with every time inside the video and every 'at' inside its scene."""
    scenes = []
    for s in sorted([x for x in (raw.get("scenes") or []) if isinstance(x, dict)], key=lambda x: num(x.get("start"), 0)):
        t = s.get("template")
        if t not in ("stack", "query", "graph", "pipeline", "cta"):
            continue
        a = max(0.6, num(s.get("start"), 0))
        b = min(duration, num(s.get("end"), a + 4))
        if scenes and a < scenes[-1]["end"]:
            a = scenes[-1]["end"]
        if t == "cta":
            b = duration
        if b - a < (2.0 if t != "cta" else 1.5):
            continue
        L = b - a
        at = lambda v, d: round(min(max(0.0, num(v, d)), max(0.2, L - 0.6)), 2)
        o = {"template": t, "start": round(a, 2), "end": round(b, 2)}
        if t == "stack":
            layers = [clean_text(x, 40) for x in (s.get("layers") or []) if str(x).strip()][:4]
            if len(layers) < 2:
                layers = ["Compute|vSphere", "Storage|vSAN", "Networking|NSX", "Ops + automation|VCF Operations"]
            mods = []
            for j, m in enumerate([m for m in (s.get("modules") or []) if isinstance(m, dict)][:2]):
                mods.append({"label": clean_text(m.get("label"), 44), "at": at(m.get("at"), 1.5 + j * 1.5),
                             "y": (300, 520)[j], "layer": int(min(max(0, num(m.get("layer"), 0)), len(layers) - 1))})
            o.update(line1=clean_text(s.get("line1"), 34), line2=clean_text(s.get("line2"), 30), layers=layers, modules=mods)
        elif t == "query":
            rows = [clean_text(x, 26) for x in (s.get("rows") or []) if str(x).strip()][:4]
            o.update(head=clean_text(s.get("head"), 24).upper(), query=clean_text(s.get("query"), 38), rows=rows)
            if not o["query"]:
                continue
        elif t == "graph":
            ap = at(s.get("at_pick"), min(1.4, L * 0.3))
            ag = at(s.get("at_goal"), min(ap + 1.6, L - 0.8))
            o.update(pick=6, goal=13, at_pick=ap, at_goal=max(ag, ap + 0.6) if ap + 0.6 < L - 0.4 else ag,
                     pick_label=clean_text(s.get("pick_label"), 30), goal_label=clean_text(s.get("goal_label"), 40))
        elif t == "pipeline":
            stages = ["|".join(short(part, 14) for part in clean_text(x, 40).split("|")[:2])
                      for x in (s.get("stages") or []) if str(x).strip()][:4]
            if len(stages) < 2:
                continue
            ats = list(s.get("at") or [])
            ats = [at(ats[i] if i < len(ats) else None, min(L - 0.8, 0.3 + i * (L - 1) / len(stages))) for i in range(len(stages))]
            for i in range(1, len(ats)):
                ats[i] = max(ats[i], ats[i - 1] + 0.2)
            o.update(title=clean_text(s.get("title"), 30), stages=stages, at=ats)
        elif t == "cta":
            o.update(line=clean_text(s.get("line"), 26) or "Message me on LinkedIn", url="evoila.com/us",
                     sub=f"{author.upper()} · {ROLE.get(author, '')}".strip(" ·"))
        scenes.append(o)
    # The end card: always there, always last.
    scenes = [x for x in scenes if x["template"] != "cta"] + [x for x in scenes if x["template"] == "cta"][-1:]
    if not scenes or scenes[-1]["template"] != "cta":
        a = max(scenes[-1]["end"] if scenes else 0.6, duration - 5.0)
        if duration - a < 1.5 and scenes:
            scenes[-1]["end"] = round(duration - 4.0, 2)
            a = duration - 4.0
        scenes.append({"template": "cta", "start": round(a, 2), "end": round(duration, 2), "line": "Message me on LinkedIn",
                       "url": "evoila.com/us", "sub": f"{author.upper()} · {ROLE.get(author, '')}".strip(" ·")})
    if len(scenes) < 2:
        raise RuntimeError("the plan had no usable scenes")
    return {"kicker": clean_text(raw.get("kicker"), 30).upper() or "VMWARE CLOUD FOUNDATION", "scenes": scenes}


def fallback_plan(words, duration, author):
    """When Claude can't plan: one graph scene mid-video and the end card."""
    a = 1.5
    b = max(a + 3, min(duration - 6, a + 6))
    return check_plan({"kicker": "VMWARE CLOUD FOUNDATION", "scenes": [
        {"template": "graph", "start": a, "end": b, "pick_label": "One capability", "goal_label": "A problem you already pay for",
         "at_pick": 1.2, "at_goal": 2.6}]}, duration, author)


# ------------------------------------------------------------------ 5. render and size
def fit_size(path, duration):
    if os.path.getsize(path) <= MAX_BYTES:
        return path
    kbps = int((MAX_BYTES * 8 / 1000) / duration * 0.93) - 128
    out = path.replace(".mp4", "_small.mp4")
    for p in (1, 2):
        sh("ffmpeg", "-v", "error", "-y", "-i", path, "-c:v", "libx264", "-preset", "medium", "-b:v", f"{max(kbps, 300)}k",
           "-pass", str(p), "-passlogfile", os.path.join(WORK, "x264"), "-pix_fmt", "yuv420p",
           *(["-an", "-f", "mp4", os.devnull] if p == 1 else ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out]))
    if os.path.getsize(out) > MAX_BYTES:
        raise RuntimeError(f"the video is still {os.path.getsize(out) / 1048576:.1f} MB after compressing; keep recordings under {MAX_SECONDS} s")
    return out


# ------------------------------------------------------------------ the job
def run():
    if not REC:
        raise SystemExit("render-video needs RECORD_ID")
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK)
    rec = H.api("GET", f"https://api.airtable.com/v0/{H.BASE}/{H.T_POST}/{REC}?returnFieldsByFieldId=true")
    f = rec.get("fields", {})
    author = ai_steps._name(f.get(F["author"]))
    if author not in ROLE:
        raise RuntimeError("animated videos are for Glen, Mark, Andrew and Tom's posts")
    key, parts, extra = pick_recording(f.get(F["rec"]))
    if not parts:
        raise RuntimeError("there is no recording on this post yet. Upload one on the hub first")
    script = str(f.get(F["script"]) or "").strip()
    copy = H.clean_copy(f.get(F["copy"]) or "")
    t_start = time.time()

    note("Animating the video: reading the recording…")
    raw, src, clip = (os.path.join(WORK, n) for n in ("raw.bin", "src.mp4", "clip.mp4"))
    fetch_recording(parts, raw)
    print(f"recording: {len(parts)} part(s), {os.path.getsize(raw) / 1048576:.1f} MB")
    normalize(raw, src)

    note("Animating the video: writing the captions…")
    words = fix_spelling(transcribe(src, script), script)
    if len(words) < 8:
        raise RuntimeError("couldn't hear enough words in the recording. Check the sound and upload it again")
    words, duration = trim(src, words, clip)
    if duration > MAX_SECONDS:
        raise RuntimeError(f"the recording is {duration:.0f} s long after trimming; keep it under {MAX_SECONDS} s")
    print(f"words: {len(words)}, length {duration:.1f} s")

    sys.path.insert(0, VIDEO_DIR)
    import render_ev
    face = render_ev.find_face(clip, os.path.join(WORK, "face.json"))
    print("face found" if face.get("face") else "no face found, using the upper middle")

    old = {}
    try:
        old = json.loads(f.get(F["plan"]) or "{}")
    except ValueError:
        pass
    if not REPLAN and old.get("recording") == key and old.get("scenes"):
        plan = check_plan(old, duration, author)
        print("using the saved plan")
    else:
        note("Animating the video: planning the scenes…")
        try:
            plan = check_plan(ask_plan(words, duration, script, copy, author), duration, author)
            print(f"planned {len(plan['scenes'])} scenes")
        except Exception as e:
            print("planning failed, simple plan used:", type(e).__name__, str(e)[:200])
            plan = fallback_plan(words, duration, author)

    note("Animating the video: drawing it (about 3 minutes)…")
    out = os.path.join(WORK, f"{author.split()[0].lower()}_{key}.mp4")
    job = {"source": clip, "duration": duration, "words": words, "kicker": plan["kicker"],
           "plan": {"look": {"layout": "bubble", "style": "classic", "background": "glow", "skin": "light",
                             "captions": "pill", "motion": "rise", "spot": "right", "joins": "fade"},
                    "scenes": plan["scenes"]},
           "name_tag": f"{author}|{ROLE[author]} · EVOILA US", "face": face, "out": out,
           "workers": os.cpu_count() or 4}
    render_ev.render(job)
    final = fit_size(out, duration)
    print(f"rendered {os.path.getsize(final) / 1048576:.1f} MB in {time.time() - t_start:.0f} s")

    H.api("PATCH", f"https://api.airtable.com/v0/{H.BASE}/{H.T_POST}/{REC}", {"fields": {F["video"]: []}})
    H.upload_attachment(REC, F["video"], final, "video/mp4")
    saved = {"recording": key, "kicker": plan["kicker"], "scenes": plan["scenes"],
             "made": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}
    fields = {F["plan"]: json.dumps(saved, indent=1), F["note"]: f"Video ready {time.strftime('%Y-%m-%d')}"}
    if extra:   # older uploads of this post: drop them, keep this recording (and any upload still coming in)
        gone = {a["id"] for a in extra}
        fields[F["rec"]] = [{"id": a["id"]} for a in (f.get(F["rec"]) or []) if a["id"] not in gone]
    H.api("PATCH", f"https://api.airtable.com/v0/{H.BASE}/{H.T_POST}/{REC}", {"fields": fields})
    print("video saved to the post")


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        print("Job failed. Details are on the Airtable row.")
        print(type(e).__name__)
        if REC:
            try:
                note("The video couldn't be made: " + str(e))
            except Exception:
                pass
        sys.exit(1)
