import hashlib
import json
import os
import re
import subprocess
import sys
import time

import torch
import torchaudio as ta
from chatterbox.tts import ChatterboxTTS, Conditionals
try:
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
except ImportError:
    ChatterboxMultilingualTTS = None

KEEP_ALIVE_SECONDS = int(os.environ.get("KEEP_ALIVE_SECONDS", "7200"))
POLL_INTERVAL = 10
EXAGGERATION = float(os.environ.get("CB_EXAGGERATION", "0.5"))
CFG_WEIGHT = float(os.environ.get("CB_CFG_WEIGHT", "0.45"))


def run_git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def sync_pull():
    run_git("pull", "--rebase", "origin", "main")


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_")
    return cleaned or "script"


def find_ref_audio():
    ref_dir = "voice_ref"
    if not os.path.isdir(ref_dir):
        raise FileNotFoundError("Missing voice_ref/ directory in repository.")
    preferred = os.path.join(ref_dir, "ref_audio.wav")
    if os.path.isfile(preferred):
        return preferred
    for fname in sorted(os.listdir(ref_dir)):
        if fname.lower().endswith((".wav", ".mp3", ".m4a", ".ogg", ".flac")):
            return os.path.join(ref_dir, fname)
    raise FileNotFoundError("No reference audio found in voice_ref/.")


def ref_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


def load_or_prepare_voice(model: ChatterboxTTS, ref_audio_path: str, last_hash: str) -> str:
    cur_hash = ref_hash(ref_audio_path)
    if cur_hash == last_hash and getattr(model, "conds", None) is not None:
        return cur_hash

    conds_file = os.path.join("voice_ref", "chatterbox_conds.pt")
    hash_file = os.path.join("voice_ref", "chatterbox_conds.sha256")
    if os.path.isfile(conds_file) and os.path.isfile(hash_file):
        saved_hash = open(hash_file, "r", encoding="utf-8").read().strip()
        if saved_hash == cur_hash:
            try:
                model.conds = Conditionals.load(conds_file, map_location="cpu").to("cpu")
                print("Loaded pre-saved cloned voice embedding (chatterbox_conds.pt)!")
                return cur_hash
            except Exception as exc:
                print(f"Could not load saved conds ({exc}), recomputing...")

    print(f"Preparing speaker conditionals from {ref_audio_path}...")
    model.prepare_conditionals(ref_audio_path, exaggeration=EXAGGERATION)
    try:
        model.conds.save(conds_file)
        with open(hash_file, "w", encoding="utf-8") as hf:
            hf.write(cur_hash)
        run_git("add", conds_file, hash_file)
        run_git("commit", "-m", "Save pre-computed Chatterbox voice embedding")
        sync_pull()
        run_git("push", "origin", "main")
        print("Saved & pushed chatterbox_conds.pt so future runs skip re-cloning!")
    except Exception as exc:
        print(f"Warning: could not persist chatterbox_conds.pt ({exc})")
    return cur_hash


def chunk_script(text: str, max_chars: int = 240):
    """Splits long scripts into natural sentence-bounded chunks (~240 chars)."""
    paragraphs = [p.strip() for p in re.split(r"\n+", text.strip()) if p.strip()]
    chunks = []
    for p_idx, para in enumerate(paragraphs):
        sentences = re.split(r"(?<=[.!?])\s+", para)
        buf = ""
        for s in sentences:
            s = s.strip()
            if not s:
                continue
            if len(buf) + len(s) + 1 <= max_chars:
                buf = f"{buf} {s}".strip()
            else:
                if buf:
                    chunks.append((buf, False))
                if len(s) <= max_chars:
                    buf = s
                else:
                    # Split overly long sentences at commas
                    parts = re.split(r"(?<=,)\s+", s)
                    sub = ""
                    for pt in parts:
                        if len(sub) + len(pt) + 1 <= max_chars:
                            sub = f"{sub} {pt}".strip()
                        else:
                            if sub:
                                chunks.append((sub, False))
                            sub = pt
                    buf = sub
        if buf:
            chunks.append((buf, p_idx < len(paragraphs) - 1))
    return chunks


def master_to_studio_wav(chunk_files: list, out_wav: str):
    """Concatenates chunks and applies ElevenLabs-style studio EQ + compression + -14 LUFS loudnorm."""
    list_file = out_wav + ".concat.txt"
    with open(list_file, "w", encoding="utf-8") as lf:
        for cf in chunk_files:
            lf.write(f"file '{os.path.abspath(cf)}'\n")

    raw_joined = out_wav + ".raw.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", raw_joined],
        check=True, capture_output=True,
    )
    af = (
        "highpass=f=75,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=10:release=120:makeup=2,"
        "equalizer=f=240:width_type=q:width=1.0:g=1.5,"
        "equalizer=f=3800:width_type=q:width=1.2:g=1.5,"
        "loudnorm=I=-14:TP=-1.5:LRA=9"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-i", raw_joined, "-af", af, "-ar", "24000", "-ac", "1", out_wav],
        check=True, capture_output=True,
    )
    for p in [list_file, raw_joined, *chunk_files]:
        if os.path.exists(p):
            os.remove(p)


def push_outputs(batch_id: str):
    for attempt in range(4):
        run_git("add", f"outputs/{batch_id}")
        st = run_git("status", "--porcelain", f"outputs/{batch_id}")
        if st.stdout.strip():
            run_git("commit", "-m", f"Add Chatterbox outputs for {batch_id}")
        sync_pull()
        res = run_git("push", "origin", "main")
        if res.returncode == 0:
            print(f"Pushed outputs/{batch_id} to origin/main.")
            return
        print(f"git push retry {attempt + 1}: {res.stderr.strip()}")
        time.sleep(2)
    raise RuntimeError(f"Failed to push outputs/{batch_id}")


def process_pending_batches(model: ChatterboxTTS, state: dict):
    if not os.path.isdir("batches"):
        return
    for fname in sorted(f for f in os.listdir("batches") if f.endswith(".json")):
        batch_id = fname[:-5]
        done_marker = os.path.join("outputs", batch_id, "_DONE.json")
        if os.path.exists(done_marker):
            continue

        batch = json.load(open(os.path.join("batches", fname), "r", encoding="utf-8"))
        if batch.get("engine", "omnivoice") != "chatterbox":
            continue

        lang = (batch.get("language") or "").strip().lower()
        use_mtl = bool(lang and lang != "en")
        if use_mtl:
            if ChatterboxMultilingualTTS is None:
                raise RuntimeError("ChatterboxMultilingualTTS is not available in installed chatterbox-tts")
            if "mtl_model" not in state:
                print("Loading ChatterboxMultilingualTTS on CPU...")
                state["mtl_model"] = ChatterboxMultilingualTTS.from_pretrained(device="cpu")
                print("ChatterboxMultilingualTTS ready!")
            active_model = state["mtl_model"]
            ref_audio = find_ref_audio()
            active_model.prepare_conditionals(ref_audio, exaggeration=EXAGGERATION)
        else:
            active_model = model
            ref_audio = find_ref_audio()
            state["ref_hash"] = load_or_prepare_voice(active_model, ref_audio, state["ref_hash"])

        out_dir = os.path.join("outputs", batch_id)
        os.makedirs(out_dir, exist_ok=True)
        generated = []
        error_msg = ""

        try:
            scripts = batch.get("scripts", [])
            for idx, item in enumerate(scripts, start=1):
                title = safe_filename(item.get("title") or f"script_{idx}")
                text = (item.get("text") or "").strip()
                if not text:
                    continue
                wav_name = f"{idx:02d}_{title}.wav"
                out_wav_path = os.path.join(out_dir, wav_name)
                if os.path.exists(out_wav_path) and os.path.getsize(out_wav_path) > 0:
                    print(f"[{batch_id}] Skipping '{title}' (already exists)")
                    generated.append(wav_name)
                    continue
                chunks = chunk_script(text)
                print(f"[{batch_id}] Synthesizing '{title}' in {len(chunks)} chunks...")
                chunk_paths = []
                for c_idx, (chunk_txt, add_pause) in enumerate(chunks, start=1):
                    c_wav = os.path.join(out_dir, f"_tmp_{idx}_{c_idx}.wav")
                    gen_kwargs = {"exaggeration": EXAGGERATION, "cfg_weight": CFG_WEIGHT}
                    if use_mtl:
                        gen_kwargs["language_id"] = lang
                    wav_tensor = active_model.generate(chunk_txt, **gen_kwargs)
                    if add_pause:
                        silence = torch.zeros((wav_tensor.shape[0], int(active_model.sr * 0.22)), dtype=wav_tensor.dtype)
                        wav_tensor = torch.cat([wav_tensor, silence], dim=1)
                    ta.save(c_wav, wav_tensor.cpu(), active_model.sr)
                    chunk_paths.append(c_wav)
                    print(f"  chunk {c_idx}/{len(chunks)} done")

                master_to_studio_wav(chunk_paths, out_wav_path)
                generated.append(wav_name)
                push_outputs(batch_id)
        except Exception as exc:
            error_msg = str(exc)
            print(f"[{batch_id}] Error: {error_msg}", file=sys.stderr)

        with open(done_marker, "w", encoding="utf-8") as f:
            json.dump({"batch_id": batch_id, "ok": not error_msg, "files": generated, "error": error_msg}, f, indent=2)
        push_outputs(batch_id)


def main():
    run_git("config", "user.name", "Chatterbox Runner")
    run_git("config", "user.email", "runner@users.noreply.github.com")

    print("Loading ChatterboxTTS on CPU...")
    model = ChatterboxTTS.from_pretrained(device="cpu")
    print("ChatterboxTTS ready!")

    start_ts = time.time()
    state = {"ref_hash": ""}
    while (time.time() - start_ts) < KEEP_ALIVE_SECONDS:
        try:
            sync_pull()
            if os.path.isdir("voice_ref"):
                process_pending_batches(model, state)
        except Exception as exc:
            print(f"Loop warning: {exc}", file=sys.stderr)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
