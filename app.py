import base64
import datetime
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import zipfile

import requests
from flask import Flask, jsonify, render_template_string, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "local_config.json")
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

app = Flask(__name__)
jobs_lock = threading.Lock()
jobs = {}


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"repo": "", "branch": "main", "token": ""}


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def gh_headers(token: str):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def gh_put_file(repo: str, branch: str, token: str, repo_path: str, raw_bytes: bytes, message: str):
    url = f"https://api.github.com/repos/{repo}/contents/{repo_path}"
    headers = gh_headers(token)
    sha = None
    existing = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
    if existing.status_code == 200:
        sha = existing.json().get("sha")

    payload = {
        "message": message,
        "content": base64.b64encode(raw_bytes).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    resp = requests.put(url, headers=headers, json=payload, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"GitHub upload failed ({resp.status_code}): {resp.text[:300]}")


def workflow_for_engine(engine: str) -> str:
    return "synthesize_chatterbox.yml" if engine == "chatterbox" else "synthesize_voice.yml"


def gh_dispatch_workflow(repo: str, branch: str, token: str, batch_id: str, workflow_file: str):
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    resp = requests.post(
        url,
        headers=gh_headers(token),
        json={"ref": branch, "inputs": {"batch_id": batch_id}},
        timeout=20,
    )
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"Workflow dispatch failed ({resp.status_code}): {resp.text[:300]}")


def find_active_runner(repo: str, headers: dict, workflow_file: str):
    resp = requests.get(
        f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/runs",
        headers=headers,
        params={"per_page": 10},
        timeout=15,
    )
    if resp.ok:
        for run in resp.json().get("workflow_runs", []):
            if run.get("status") in ("queued", "in_progress", "waiting"):
                return run["id"], run.get("html_url", ""), run.get("status")
    return None, "", ""


def gh_download_raw(repo: str, branch: str, token: str, repo_path: str) -> bytes:
    url = f"https://api.github.com/repos/{repo}/contents/{repo_path}"
    headers = {**gh_headers(token), "Accept": "application/vnd.github.raw"}
    resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=120)
    resp.raise_for_status()
    return resp.content


def cloud_job_worker(batch_id: str, repo: str, branch: str, token: str, scripts: list, engine: str = "chatterbox"):
    headers = gh_headers(token)
    wf_file = workflow_for_engine(engine)
    try:
        with jobs_lock:
            jobs[batch_id]["status"] = "uploading"
            jobs[batch_id]["message"] = f"Uploading script batch ({engine}) to GitHub..."

        batch_bytes = json.dumps(
            {"batch_id": batch_id, "engine": engine, "created_at": datetime.datetime.utcnow().isoformat(), "scripts": scripts},
            indent=2,
            ensure_ascii=False,
        ).encode("utf-8")
        gh_put_file(repo, branch, token, f"batches/{batch_id}.json", batch_bytes, f"Add {engine} batch {batch_id}")

        run_id, run_url, runner_state = find_active_runner(repo, headers, wf_file)
        if run_id:
            with jobs_lock:
                jobs[batch_id]["status"] = runner_state
                jobs[batch_id]["run_id"] = run_id
                jobs[batch_id]["run_url"] = run_url
                jobs[batch_id]["message"] = f"Attached to active 2h {engine} runner ({runner_state})..."
        else:
            with jobs_lock:
                jobs[batch_id]["status"] = "dispatching"
                jobs[batch_id]["message"] = f"No runner spinning — starting 2h {engine} cloud runner..."

            dispatch_ts = datetime.datetime.utcnow() - datetime.timedelta(seconds=5)
            gh_dispatch_workflow(repo, branch, token, batch_id, wf_file)

            for _ in range(36):
                time.sleep(5)
                runs_resp = requests.get(
                    f"https://api.github.com/repos/{repo}/actions/workflows/{wf_file}/runs",
                    headers=headers,
                    params={"per_page": 5},
                    timeout=15,
                )
                if runs_resp.ok:
                    for run in runs_resp.json().get("workflow_runs", []):
                        created = datetime.datetime.strptime(run["created_at"], "%Y-%m-%dT%H:%M:%SZ")
                        if created >= dispatch_ts:
                            run_id = run["id"]
                            run_url = run.get("html_url", "")
                            break
                if run_id:
                    break

            if not run_id:
                raise RuntimeError("Could not locate triggered GitHub Actions workflow run.")

            with jobs_lock:
                jobs[batch_id]["run_id"] = run_id
                jobs[batch_id]["run_url"] = run_url

        done_info = None
        while True:
            # Check if batch outputs have been pushed by the spinning runner
            try:
                done_bytes = gh_download_raw(repo, branch, token, f"outputs/{batch_id}/_DONE.json")
                done_info = json.loads(done_bytes.decode("utf-8"))
                break
            except requests.HTTPError:
                pass

            # Verify the attached runner hasn't failed/stopped before producing outputs
            r = requests.get(f"https://api.github.com/repos/{repo}/actions/runs/{run_id}", headers=headers, timeout=15)
            if r.ok:
                data = r.json()
                status = data.get("status", "queued")
                conclusion = data.get("conclusion")
                with jobs_lock:
                    jobs[batch_id]["status"] = status
                    jobs[batch_id]["message"] = f"Runner ({status}): waiting for VoiceStudio output..."
                if status == "completed":
                    # One final check in case outputs landed right as runner exited
                    try:
                        done_bytes = gh_download_raw(repo, branch, token, f"outputs/{batch_id}/_DONE.json")
                        done_info = json.loads(done_bytes.decode("utf-8"))
                        break
                    except requests.HTTPError:
                        raise RuntimeError(f"Cloud runner ended ({conclusion}) before finishing batch.")

            time.sleep(6)

        if not done_info.get("ok"):
            raise RuntimeError(done_info.get("error") or "Cloud synthesis failed.")

        with jobs_lock:
            jobs[batch_id]["status"] = "downloading"
            jobs[batch_id]["message"] = "Downloading synthesized .wav files..."

        out_dir = os.path.join(DOWNLOADS_DIR, batch_id)
        os.makedirs(out_dir, exist_ok=True)
        files = []
        for fname in done_info.get("files", []):
            wav_bytes = gh_download_raw(repo, branch, token, f"outputs/{batch_id}/{fname}")
            with open(os.path.join(out_dir, fname), "wb") as wf:
                wf.write(wav_bytes)
            files.append(fname)

        with jobs_lock:
            jobs[batch_id]["status"] = "completed"
            jobs[batch_id]["files"] = files
            jobs[batch_id]["message"] = f"Ready! Downloaded {len(files)} voiceover(s) (runner stays warm for 2h)."
    except Exception as exc:
        with jobs_lock:
            jobs[batch_id]["status"] = "failed"
            jobs[batch_id]["message"] = str(exc)


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Voice Cloud Studio</title>
<style>
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  body { background: #0f1117; color: #e8ecf2; margin: 0; padding: 20px; }
  .wrap { max-width: 820px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 6px; color: #fff; }
  .sub { color: #8c96a8; font-size: 13px; margin-bottom: 18px; }
  .card { background: #181c26; border: 1px solid #272d3d; border-radius: 14px; padding: 16px; margin-bottom: 16px; }
  .card h2 { font-size: 15px; margin: 0 0 12px; color: #cfd7e6; display: flex; justify-content: space-between; align-items: center; }
  label { display: block; font-size: 12px; color: #9aa4b5; margin-bottom: 5px; }
  input[type="text"], input[type="password"], textarea {
    width: 100%; background: #10131a; border: 1px solid #2d3548; color: #fff;
    border-radius: 9px; padding: 10px 12px; font-size: 13px; margin-bottom: 10px;
  }
  textarea { min-height: 110px; resize: vertical; line-height: 1.45; }
  .row { display: grid; grid-template-columns: 1fr 130px; gap: 10px; }
  button {
    background: #3b82f6; color: #fff; border: 0; border-radius: 9px;
    padding: 10px 16px; font-weight: 600; font-size: 13px; cursor: pointer;
  }
  button.sec { background: #262d3d; color: #dce3ef; }
  button.danger { background: #3f1f27; color: #fca5a5; padding: 6px 10px; font-size: 12px; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .script-box { background: #121620; border: 1px solid #272f42; border-radius: 10px; padding: 12px; margin-bottom: 10px; }
  .script-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; gap: 8px; }
  .meta { font-size: 11px; color: #7e8aa0; }
  .job-card { background: #121620; border: 1px solid #272f42; border-radius: 10px; padding: 12px; margin-top: 10px; }
  .badge { display: inline-block; padding: 3px 8px; border-radius: 99px; font-size: 11px; font-weight: 600; background: #263147; color: #93c5fd; }
  .badge.done { background: #153827; color: #6ee7b7; }
  .badge.err { background: #3e1b22; color: #fca5a5; }
  .audio-row { display: flex; align-items: center; gap: 10px; margin-top: 8px; flex-wrap: wrap; }
  audio { height: 34px; flex: 1; min-width: 220px; }
  a.dl { color: #60a5fa; font-size: 12px; text-decoration: none; font-weight: 600; }
</style>
</head>
<body>
<div class="wrap">
  <h1>🎙️ Voice Cloud Studio</h1>
  <div class="sub">Batch clone your voice & synthesize voiceovers on GitHub Actions cloud runners</div>

  <div class="card">
    <h2>⚙️ GitHub Cloud Settings</h2>
    <div class="row">
      <div>
        <label>Private GitHub Repo (owner/repo)</label>
        <input type="text" id="repoInput" placeholder="e.g. yourname/voice-cloud-studio" value="{{ cfg.repo }}">
      </div>
      <div>
        <label>Branch</label>
        <input type="text" id="branchInput" value="{{ cfg.branch or 'main' }}">
      </div>
    </div>
    <label>GitHub Personal Access Token (repo + workflow scopes, saved locally only)</label>
    <input type="password" id="tokenInput" placeholder="ghp_..." value="{{ cfg.token }}">
    <button class="sec" onclick="saveSettings()">Save Settings</button>
    <span id="cfgMsg" class="meta" style="margin-left:10px;"></span>
  </div>

  <div class="card">
    <h2>🗣️ Reference Voice Sample (Your Own Voice, 10–15s Clean Clip)</h2>
    <input type="file" id="refFile" accept=".wav,.mp3,.m4a,.ogg" style="margin-bottom:10px;">
    <label>Optional Reference Transcript (what you say in the 10–15s clip — improves clone quality)</label>
    <input type="text" id="refText" placeholder="Exact sentence spoken in your sample clip...">
    <button class="sec" onclick="uploadRef()">Upload Voice Sample to GitHub</button>
    <span id="refMsg" class="meta" style="margin-left:10px;"></span>
  </div>

  <div class="card">
    <h2>
      <span>📝 Script Batch</span>
      <button class="sec" onclick="addScript()">+ Add Script</button>
    </h2>
    <label>Voice Engine</label>
    <select id="engineSelect" style="width:100%; background:#10131a; border:1px solid #2d3548; color:#fff; border-radius:9px; padding:10px 12px; font-size:13px; margin-bottom:12px;">
      <option value="chatterbox">✨ Chatterbox (English • Natural ElevenLabs Style + Saved Voice)</option>
      <option value="omnivoice">🌍 OmniVoice (VoiceStudio • Darija + 600 Languages)</option>
    </select>
    <div id="scriptsContainer"></div>
    <button id="runBtn" onclick="startBatch()">🚀 Start Cloud Synthesis</button>
  </div>

  <div class="card">
    <h2>📦 Cloud Jobs & Downloads</h2>
    <div id="jobsList" class="meta">No cloud jobs started in this session yet.</div>
  </div>
</div>

<script>
let scriptCounter = 0;

function addScript(title = '', text = '') {
  scriptCounter++;
  const id = scriptCounter;
  const div = document.createElement('div');
  div.className = 'script-box';
  div.id = 'sb_' + id;
  div.innerHTML = `
    <div class="script-head">
      <input type="text" placeholder="Story title (e.g. story_1)" value="${title}" style="margin:0; flex:1;" class="stitle">
      <span class="meta swc">0 words • ~0s</span>
      <button class="danger" onclick="document.getElementById('sb_${id}').remove()">Remove</button>
    </div>
    <textarea placeholder="Paste full narration script here..." class="stext" oninput="updateCount(this)">${text}</textarea>
  `;
  document.getElementById('scriptsContainer').appendChild(div);
}

function updateCount(el) {
  const words = el.value.trim() ? el.value.trim().split(/\\s+/).length : 0;
  const secs = Math.round((words / 145) * 60);
  el.closest('.script-box').querySelector('.swc').innerText = `${words} words • ~${secs}s`;
}

async function saveSettings() {
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      repo: document.getElementById('repoInput').value.trim(),
      branch: document.getElementById('branchInput').value.trim() || 'main',
      token: document.getElementById('tokenInput').value.trim()
    })
  });
  const d = await res.json();
  document.getElementById('cfgMsg').innerText = d.ok ? 'Saved!' : (d.error || 'Error');
}

async function uploadRef() {
  const fileInput = document.getElementById('refFile');
  if (!fileInput.files.length) { alert('Choose a .wav/.mp3/.m4a file first.'); return false; }
  const fd = new FormData();
  fd.append('file', fileInput.files[0]);
  fd.append('ref_text', document.getElementById('refText').value.trim());
  document.getElementById('refMsg').innerText = 'Uploading to GitHub...';
  const res = await fetch('/api/upload_ref', { method: 'POST', body: fd });
  const d = await res.json();
  document.getElementById('refMsg').innerText = d.ok ? 'Uploaded to voice_ref/!' : (d.error || 'Upload failed');
  if (d.ok) { fileInput.value = ''; }
  return !!d.ok;
}

async function startBatch() {
  const boxes = [...document.querySelectorAll('.script-box')];
  const scripts = boxes.map((b, i) => ({
    title: b.querySelector('.stitle').value.trim() || `story_${i+1}`,
    text: b.querySelector('.stext').value.trim()
  })).filter(s => s.text.length > 0);

  if (!scripts.length) { alert('Paste at least one script.'); return; }
  const btn = document.getElementById('runBtn');
  btn.disabled = true;

  if (document.getElementById('refFile').files.length > 0) {
    const ok = await uploadRef();
    if (!ok) { btn.disabled = false; return; }
  }

  const engine = document.getElementById('engineSelect').value;
  const res = await fetch('/api/synthesize', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ scripts, engine })
  });
  const d = await res.json();
  btn.disabled = false;
  if (!d.ok) { alert(d.error || 'Failed to start batch'); return; }
  refreshJobs();
}

async function refreshJobs() {
  const res = await fetch('/api/jobs');
  const list = await res.json();
  const el = document.getElementById('jobsList');
  if (!list.length) return;
  el.innerHTML = list.map(j => {
    const cls = j.status === 'completed' ? 'done' : (j.status === 'failed' ? 'err' : '');
    const filesHtml = (j.files || []).map(f => `
      <div class="audio-row">
        <span style="font-size:12px;">${f}</span>
        <audio controls src="/downloads/${j.batch_id}/${encodeURIComponent(f)}"></audio>
        <a class="dl" href="/downloads/${j.batch_id}/${encodeURIComponent(f)}" download>Download</a>
      </div>
    `).join('');
    const link = j.run_url ? `<a class="dl" href="${j.run_url}" target="_blank" style="margin-left:8px;">View GitHub Run ↗</a>` : '';
    return `
      <div class="job-card">
        <div>
          <strong>${j.batch_id}</strong> (${j.count} script${j.count > 1 ? 's' : ''})
          <span class="badge ${cls}" style="margin-left:8px;">${j.status}</span>
          ${link}
        </div>
        <div class="meta" style="margin-top:4px;">${j.message}</div>
        ${filesHtml}
      </div>
    `;
  }).join('');
}

addScript('story_1', '');
setInterval(refreshJobs, 4000);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_PAGE, cfg=load_config())


@app.route("/api/config", methods=["POST"])
def api_config():
    data = request.json or {}
    cfg = {
        "repo": str(data.get("repo", "")).strip(),
        "branch": str(data.get("branch", "main")).strip() or "main",
        "token": str(data.get("token", "")).strip(),
    }
    save_config(cfg)
    return jsonify({"ok": True})


@app.route("/api/upload_ref", methods=["POST"])
def api_upload_ref():
    cfg = load_config()
    if not cfg.get("repo") or not cfg.get("token"):
        return jsonify({"ok": False, "error": "Save GitHub repo and token first."}), 400
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No audio file provided."}), 400

    ext = os.path.splitext(f.filename or "ref.wav")[1].lower() or ".wav"
    raw = f.read()
    ref_text = (request.form.get("ref_text") or "").strip()

    # Auto-trim any reference audio to <= 9.5s clean mono WAV so VoiceStudio cloning never hits clone_ref_too_long
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, f"in{ext}")
        out_path = os.path.join(tmpdir, "ref_audio.wav")
        with open(in_path, "wb") as tf:
            tf.write(raw)
        trim_res = subprocess.run(
            ["ffmpeg", "-y", "-i", in_path, "-t", "9.5", "-ar", "24000", "-ac", "1", out_path],
            capture_output=True,
        )
        if trim_res.returncode == 0 and os.path.exists(out_path):
            upload_name = "voice_ref/ref_audio.wav"
            upload_bytes = open(out_path, "rb").read()
        else:
            upload_name = f"voice_ref/ref_audio{ext}"
            upload_bytes = raw

    try:
        # Remove any stale ref_audio.* files with a different filename so VoiceStudio always uses the latest clip
        existing_ref = requests.get(
            f"https://api.github.com/repos/{cfg['repo']}/contents/voice_ref",
            headers=gh_headers(cfg["token"]),
            params={"ref": cfg["branch"]},
            timeout=15,
        )
        if existing_ref.status_code == 200:
            for item in existing_ref.json():
                if (item["path"].startswith("voice_ref/ref_audio") and item["path"] != upload_name) or item["name"].startswith("chatterbox_conds"):
                    requests.delete(
                        f"https://api.github.com/repos/{cfg['repo']}/contents/{item['path']}",
                        headers=gh_headers(cfg["token"]),
                        json={"message": f"Remove stale {item['name']}", "sha": item["sha"], "branch": cfg["branch"]},
                        timeout=15,
                    )
        gh_put_file(cfg["repo"], cfg["branch"], cfg["token"], upload_name, upload_bytes, "Upload reference voice audio")
        if ref_text:
            gh_put_file(cfg["repo"], cfg["branch"], cfg["token"], "voice_ref/ref_text.txt", ref_text.encode("utf-8"), "Upload reference voice transcript")
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/synthesize", methods=["POST"])
def api_synthesize():
    cfg = load_config()
    if not cfg.get("repo") or not cfg.get("token"):
        return jsonify({"ok": False, "error": "Save GitHub repo and token in Settings first."}), 400
    scripts = (request.json or {}).get("scripts", [])
    engine = str((request.json or {}).get("engine", "chatterbox")).strip().lower()
    if engine not in ("chatterbox", "omnivoice"):
        engine = "chatterbox"
    if not scripts:
        return jsonify({"ok": False, "error": "No scripts provided."}), 400

    # Pre-flight check: confirm voice_ref/ exists in the repo before starting a cloud runner
    ref_check = requests.get(
        f"https://api.github.com/repos/{cfg['repo']}/contents/voice_ref",
        headers=gh_headers(cfg["token"]),
        params={"ref": cfg["branch"]},
        timeout=15,
    )
    if ref_check.status_code != 200 or not ref_check.json():
        return jsonify({"ok": False, "error": "No reference voice uploaded yet! Upload your voice sample first."}), 400

    batch_id = datetime.datetime.now().strftime("batch_%Y%m%d_%H%M%S")
    with jobs_lock:
        jobs[batch_id] = {
            "batch_id": batch_id,
            "count": len(scripts),
            "status": "starting",
            "message": "Preparing batch...",
            "files": [],
            "run_url": "",
            "created": time.time(),
        }

    t = threading.Thread(
        target=cloud_job_worker,
        args=(batch_id, cfg["repo"], cfg["branch"], cfg["token"], scripts, engine),
        daemon=True,
    )
    t.start()
    return jsonify({"ok": True, "batch_id": batch_id})


@app.route("/api/jobs")
def api_jobs():
    with jobs_lock:
        items = sorted(jobs.values(), key=lambda x: x["created"], reverse=True)
    return jsonify(items)


@app.route("/downloads/<batch_id>/<path:filename>")
def serve_download(batch_id, filename):
    return send_from_directory(os.path.join(DOWNLOADS_DIR, batch_id), filename)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False)
