import json
import os
import re
import sys
import requests

BASE_URL = "http://127.0.0.1:3900"
API_KEY = os.environ.get("OMNIVOICE_API_KEY", "")
BATCH_ID = os.environ.get("BATCH_ID", "")
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}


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
    raise FileNotFoundError("No reference audio (.wav/.mp3/.m4a) found inside voice_ref/.")


def read_ref_text():
    txt_path = os.path.join("voice_ref", "ref_text.txt")
    if os.path.exists(txt_path):
        with open(txt_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def clone_voice_profile(ref_audio_path: str, ref_text: str) -> str:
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
            data = {"name": "my_channel_voice", "kind": "clone"}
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


def accept_missing_licences(resp_json: dict) -> bool:
    detail = resp_json.get("detail") or {}
    if detail.get("code") != "model_licence_required":
        return False
    models = detail.get("models") or []
    accepted_any = False
    for m in models:
        repo_id = m.get("repo_id")
        fp = m.get("fingerprint")
        if not repo_id:
            continue
        payload = {"repo_id": repo_id, "accepted": True}
        if fp:
            payload["fingerprint"] = fp
        acc = requests.post(
            f"{BASE_URL}/models/licenses/accept",
            headers={**HEADERS, "Content-Type": "application/json"},
            json=payload,
            timeout=30,
        )
        print(f"Accept licence {repo_id} -> {acc.status_code}: {acc.text[:200]}")
        if acc.ok:
            accepted_any = True
    return accepted_any


def synthesize_script(profile_id: str, text: str, out_wav: str):
    payload = {
        "model": "tts-1",
        "voice": profile_id,
        "input": text,
        "response_format": "wav",
    }
    resp = requests.post(
        f"{BASE_URL}/v1/audio/speech",
        headers={**HEADERS, "Content-Type": "application/json"},
        json=payload,
        timeout=600,
    )
    if resp.status_code == 403:
        try:
            if accept_missing_licences(resp.json()):
                resp = requests.post(
                    f"{BASE_URL}/v1/audio/speech",
                    headers={**HEADERS, "Content-Type": "application/json"},
                    json=payload,
                    timeout=900,
                )
        except Exception as exc:
            print(f"Licence accept attempt failed: {exc}")
    if not resp.ok:
        raise RuntimeError(f"Synthesis failed ({resp.status_code}): {resp.text[:400]}")
    with open(out_wav, "wb") as f:
        f.write(resp.content)
    print(f"Saved {out_wav} ({len(resp.content) // 1024} KB)")


def main():
    batch_file = os.path.join("batches", f"{BATCH_ID}.json")
    if not os.path.exists(batch_file):
        raise FileNotFoundError(f"Batch file not found: {batch_file}")

    with open(batch_file, "r", encoding="utf-8") as f:
        batch = json.load(f)

    scripts = batch.get("scripts", [])
    if not scripts:
        raise ValueError("Batch contains 0 scripts.")

    ref_audio = find_ref_audio()
    ref_text = read_ref_text()
    profile_id = clone_voice_profile(ref_audio, ref_text)

    out_dir = os.path.join("outputs", BATCH_ID)
    os.makedirs(out_dir, exist_ok=True)

    for idx, item in enumerate(scripts, start=1):
        title = safe_filename(item.get("title") or f"script_{idx}")
        text = (item.get("text") or "").strip()
        if not text:
            continue
        out_wav = os.path.join(out_dir, f"{idx:02d}_{title}.wav")
        print(f"[{idx}/{len(scripts)}] Synthesizing '{title}' ({len(text.split())} words)...")
        synthesize_script(profile_id, text, out_wav)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
