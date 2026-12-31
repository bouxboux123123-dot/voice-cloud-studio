import json
import io
import os
import re
import sys
import time
import wave
import requests

BASE_URL = "http://127.0.0.1:3900"
API_KEY = os.environ.get("OMNIVOICE_API_KEY", "")
BATCH_ID = os.environ.get("BATCH_ID", "")
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_")
    return cleaned or "script"


def find_ref_audio(voice_name: str = ""):
    if voice_name:
        prof_dir = os.path.join("voice_ref", "profiles", safe_filename(voice_name))
        if os.path.isdir(prof_dir):
            preferred = os.path.join(prof_dir, "ref_audio.wav")
            if os.path.isfile(preferred):
                return preferred
            for fname in sorted(os.listdir(prof_dir)):
                if fname.lower().endswith((".wav", ".mp3", ".m4a", ".ogg", ".flac")):
                    return os.path.join(prof_dir, fname)
            raise FileNotFoundError(f"No reference audio found inside {prof_dir}/.")
    ref_dir = "voice_ref"
    if not os.path.isdir(ref_dir):
        raise FileNotFoundError("Missing voice_ref/ directory in repository.")
    preferred = os.path.join(ref_dir, "ref_audio.wav")
    if os.path.isfile(preferred):
        return preferred
    for fname in sorted(os.listdir(ref_dir)):
        if fname.lower().endswith((".wav", ".mp3", ".m4a", ".ogg", ".flac")):
            return os.path.join(ref_dir, fname)
    raise FileNotFoundError("No reference audio (.wav/.mp3/.m4a) found inside voice_ref/.")


def read_ref_text(voice_name: str = ""):
    if voice_name:
        prof_txt = os.path.join("voice_ref", "profiles", safe_filename(voice_name), "ref_text.txt")
        if os.path.exists(prof_txt):
            with open(prof_txt, "r", encoding="utf-8") as f:
                return f.read().strip()
    txt_path = os.path.join("voice_ref", "ref_text.txt")
    if os.path.exists(txt_path):
        with open(txt_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def clone_voice_profile(ref_audio_path: str, ref_text: str, profile_name: str = "my_channel_voice") -> str:
    # Inspect OpenAPI schema to pick the matching clone/profile endpoint cleanly
    schema = requests.get(f"{BASE_URL}/openapi.json", headers=HEADERS, timeout=15).json()
    paths = schema.get("paths", {})
    print("Available VoiceStudio paths:", list(paths.keys()))

    candidates = [p for p in ("/profiles", "/api/profiles", "/v1/voices/clone", "/api/v1/voices/clone") if p in paths]
    if not candidates:
        candidates = ["/profiles"]

    endpoint = candidates[0]
    mime = "audio/wav" if ref_audio_path.lower().endswith(".wav") else "application/octet-stream"

    for file_field in ("ref_audio", "ref_audio_file", "file"):
        with open(ref_audio_path, "rb") as af:
            files = {file_field: (os.path.basename(ref_audio_path), af, mime)}
            data = {"name": profile_name, "kind": "clone"}
            if ref_text:
                data["ref_text"] = ref_text
            resp = requests.post(f"{BASE_URL}{endpoint}", headers=HEADERS, data=data, files=files, timeout=180)
        if resp.ok:
            payload = resp.json()
            profile_id = payload.get("id") or payload.get("profile_id") or payload.get("voice") or "my_channel_voice"
            print(f"Cloned voice profile created via {endpoint} ({file_field}): {profile_id}")
            return str(profile_id)
        print(f"Attempt {endpoint} with field={file_field} -> {resp.status_code}: {resp.text[:300]}")

    raise RuntimeError("Failed to register cloned voice profile on VoiceStudio.")


def _discover_license_accept_paths() -> list:
    paths = []
    try:
        r = requests.get(f"{BASE_URL}/openapi.json", headers=HEADERS, timeout=15)
        if r.ok:
            for p, methods in (r.json().get("paths") or {}).items():
                if "licen" in p.lower() and any(m.lower() in ("post", "put") for m in (methods or {})):
                    paths.append(p)
    except Exception as exc:
        print(f"openapi.json lookup failed: {exc}")
    for fallback in ("/models/licenses/accept", "/models/licences/accept", "/v1/models/licenses/accept", "/v1/models/licences/accept"):
        if fallback not in paths:
            paths.append(fallback)
    return paths


def accept_missing_licences(resp_json: dict) -> bool:
    detail = resp_json.get("detail") or {}
    if not isinstance(detail, dict) or detail.get("code") != "model_licence_required":
        return False
    models = detail.get("models") or []
    accept_paths = _discover_license_accept_paths()
    accepted_any = False
    last_err = "no models in detail"
    for m in models:
        repo_id = m.get("repo_id")
        fp = m.get("fingerprint")
        if not repo_id:
            continue
        payload = {"repo_id": repo_id, "accepted": True}
        if fp:
            payload["fingerprint"] = fp
        for path in accept_paths:
            for method in ("POST", "PUT"):
                acc = requests.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers={**HEADERS, "Content-Type": "application/json"},
                    json=payload,
                    timeout=30,
                )
                msg = f"Accept licence {repo_id} via {method} {path} -> {acc.status_code}: {acc.text[:200]}"
                print(msg, file=sys.stderr)
                last_err = msg
                if acc.ok:
                    accepted_any = True
                    break
            if accepted_any:
                break
    if not accepted_any:
        raise RuntimeError(f"Could not accept licence: {last_err}")
    return accepted_any


def split_text_into_chunks(text: str, max_chars: int = 3800) -> list:
    """Split text into chunks of at most max_chars, preferring sentence/newline boundaries."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]

    chunks = []
    while len(text) > max_chars:
        window = text[:max_chars]
        # Prefer splitting at sentence end or newline, then space
        split_at = max(
            window.rfind("\n"),
            window.rfind(". "),
            window.rfind("! "),
            window.rfind("? "),
        )
        if split_at > max_chars // 2:
            split_at += 1
        else:
            space_at = window.rfind(" ")
            split_at = space_at if space_at > 0 else max_chars

        chunk = text[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        text = text[split_at:].strip()

    if text:
        chunks.append(text)
    return chunks


def _synthesize_chunk(profile_id: str, text: str) -> bytes:
    payload = {
        "model": "tts-1",
        "voice": profile_id,
        "input": text,
        "response_format": "wav",
    }
    resp = None
    for attempt in range(1, 4):
        resp = requests.post(
            f"{BASE_URL}/v1/audio/speech",
            headers={**HEADERS, "Content-Type": "application/json"},
            json=payload,
            timeout=600,
        )
        if resp.status_code == 403:
            for _ in range(3):
                try:
                    if not accept_missing_licences(resp.json()):
                        break
                    resp = requests.post(
                        f"{BASE_URL}/v1/audio/speech",
                        headers={**HEADERS, "Content-Type": "application/json"},
                        json=payload,
                        timeout=900,
                    )
                    if resp.status_code != 403:
                        break
                except Exception as exc:
                    print(f"Licence accept attempt failed: {exc}")
                    break
        if resp.status_code == 503 and attempt < 3:
            print(f"503 from VoiceStudio (attempt {attempt}/3), retrying in 15s...")
            time.sleep(15)
            continue
        break
    if not resp.ok:
        raise RuntimeError(f"Synthesis failed ({resp.status_code}): {resp.text[:400]}")
    return resp.content


def synthesize_script(profile_id: str, text: str, out_wav: str):
    chunks = split_text_into_chunks(text, max_chars=3800)
    if len(chunks) == 1:
        wav_bytes = _synthesize_chunk(profile_id, chunks[0])
        with open(out_wav, "wb") as f:
            f.write(wav_bytes)
        print(f"Saved {out_wav} ({len(wav_bytes) // 1024} KB)")
        return

    print(f"Script is {len(text)} chars (>3800); splitting into {len(chunks)} chunks...")
    params = None
    frames = []
    for i, chunk in enumerate(chunks, start=1):
        print(f"  Chunk {i}/{len(chunks)} ({len(chunk)} chars)...")
        wav_bytes = _synthesize_chunk(profile_id, chunk)
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            if params is None:
                params = w.getparams()
            frames.append(w.readframes(w.getnframes()))

    with wave.open(out_wav, "wb") as out_w:
        out_w.setparams(params)
        for frame_data in frames:
            out_w.writeframes(frame_data)
    size_kb = os.path.getsize(out_wav) // 1024
    print(f"Saved {out_wav} ({size_kb} KB, merged {len(chunks)} chunks)")


def main():
    batch_file = os.path.join("batches", f"{BATCH_ID}.json")
    if not os.path.exists(batch_file):
        raise FileNotFoundError(f"Batch file not found: {batch_file}")

    with open(batch_file, "r", encoding="utf-8") as f:
        batch = json.load(f)

    scripts = batch.get("scripts", [])
    if not scripts:
        raise ValueError("Batch contains 0 scripts.")

    out_dir = os.path.join("outputs", BATCH_ID)
    os.makedirs(out_dir, exist_ok=True)

    profile_cache = {}
    for idx, item in enumerate(scripts, start=1):
        title = safe_filename(item.get("title") or f"script_{idx}")
        text = (item.get("text") or "").strip()
        if not text:
            continue
        voice_name = (item.get("voice") or "").strip()
        cache_key = safe_filename(voice_name) if voice_name else "_default"
        if cache_key not in profile_cache:
            ref_audio = find_ref_audio(voice_name)
            ref_text = read_ref_text(voice_name)
            prof_label = f"voice_{cache_key}" if voice_name else "my_channel_voice"
            profile_cache[cache_key] = clone_voice_profile(ref_audio, ref_text, prof_label)
        profile_id = profile_cache[cache_key]
        out_wav = os.path.join(out_dir, f"{idx:02d}_{title}.wav")
        print(f"[{idx}/{len(scripts)}] Synthesizing '{title}' (voice={cache_key}, {len(text.split())} words)...")
        synthesize_script(profile_id, text, out_wav)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
