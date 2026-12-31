import hashlib
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from synthesize_batch import clone_voice_profile, find_ref_audio, read_ref_text, safe_filename, synthesize_script

KEEP_ALIVE_SECONDS = int(os.environ.get("KEEP_ALIVE_SECONDS", "7200"))  # 2 hours
POLL_INTERVAL = 10


def voice_ref_signature(voice_name: str = "") -> str:
    h = hashlib.sha256()
    target_dir = os.path.join("voice_ref", "profiles", safe_filename(voice_name)) if voice_name else "voice_ref"
    if os.path.isdir(target_dir):
        for name in sorted(os.listdir(target_dir)):
            p = os.path.join(target_dir, name)
            if os.path.isfile(p):
                h.update(name.encode())
                h.update(open(p, "rb").read())
    return h.hexdigest()


def run_git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def sync_pull():
    run_git("pull", "--rebase", "origin", "main")


def push_outputs(batch_id: str):
    for attempt in range(4):
        run_git("add", f"outputs/{batch_id}")
        st = run_git("status", "--porcelain", f"outputs/{batch_id}")
        if st.stdout.strip():
            run_git("commit", "-m", f"Add synthesized outputs for {batch_id}")
        sync_pull()
        res = run_git("push", "origin", "main")
        if res.returncode == 0:
            print(f"Pushed outputs/{batch_id} to origin/main.")
            return
        print(f"git push retry {attempt + 1}: {res.stderr.strip()}")
        time.sleep(2)
    raise RuntimeError(f"Failed to push outputs/{batch_id} after retries.")


def process_pending_batches(profile_id_box: list):
    if not os.path.isdir("batches"):
        return
    batch_files = sorted(f for f in os.listdir("batches") if f.endswith(".json"))
    for fname in batch_files:
        batch_id = fname[:-5]
        done_marker = os.path.join("outputs", batch_id, "_DONE.json")
        if os.path.exists(done_marker):
            continue

        batch_path = os.path.join("batches", fname)
        with open(batch_path, "r", encoding="utf-8") as f:
            batch = json.load(f)
        if batch.get("engine", "omnivoice") != "omnivoice":
            continue

        if not isinstance(profile_id_box[0], dict):
            profile_id_box[0] = {}
        profile_cache = profile_id_box[0]

        scripts = batch.get("scripts", [])
        out_dir = os.path.join("outputs", batch_id)
        os.makedirs(out_dir, exist_ok=True)

        generated = []
        error_msg = ""
        try:
            for idx, item in enumerate(scripts, start=1):
                title = safe_filename(item.get("title") or f"script_{idx}")
                text = (item.get("text") or "").strip()
                if not text:
                    continue
                voice_name = (item.get("voice") or "").strip()
                cache_key = safe_filename(voice_name) if voice_name else "_default"
                sig = voice_ref_signature(voice_name)
                cached = profile_cache.get(cache_key)
                if not cached or cached[1] != sig:
                    ref_audio = find_ref_audio(voice_name)
                    ref_text = read_ref_text(voice_name)
                    prof_label = f"voice_{cache_key}" if voice_name else "my_channel_voice"
                    profile_cache[cache_key] = (clone_voice_profile(ref_audio, ref_text, prof_label), sig)
                profile_id = profile_cache[cache_key][0]
                wav_name = f"{idx:02d}_{title}.wav"
                out_wav = os.path.join(out_dir, wav_name)
                print(f"[{batch_id}] [{idx}/{len(scripts)}] Synthesizing '{title}' (voice={cache_key})...")
                synthesize_script(profile_id, text, out_wav)
                generated.append(wav_name)
        except Exception as exc:
            error_msg = str(exc)
            print(f"[{batch_id}] Synthesis error: {error_msg}", file=sys.stderr)

        with open(done_marker, "w", encoding="utf-8") as f:
            json.dump({"batch_id": batch_id, "ok": not error_msg, "files": generated, "error": error_msg}, f, indent=2)

        push_outputs(batch_id)


def main():
    run_git("config", "user.name", "VoiceStudio Runner")
    run_git("config", "user.email", "runner@users.noreply.github.com")

    start_ts = time.time()
    profile_id_box = [None, ""]
    print(f"VoiceStudio 2-hour runner started (keep-alive={KEEP_ALIVE_SECONDS}s)...")

    while (time.time() - start_ts) < KEEP_ALIVE_SECONDS:
        try:
            sync_pull()
            if os.path.isdir("voice_ref"):
                process_pending_batches(profile_id_box)
        except Exception as exc:
            print(f"Loop iteration warning: {exc}", file=sys.stderr)
        time.sleep(POLL_INTERVAL)

    print("2-hour keep-alive window completed. Shutting down cleanly.")


if __name__ == "__main__":
    main()
