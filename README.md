# Voice Cloud Studio

Standalone local web app (`http://127.0.0.1:5001`) that batches 1 or more scripts, triggers a GitHub Actions cloud runner running `ghcr.io/debpalash/voicestudio:stable`, clones your voice from `voice_ref/`, synthesizes `.wav` voiceovers, and auto-downloads them into `downloads/`.

## 3-Step Setup
1. Create a **private** GitHub repository (e.g. `voice-cloud-studio`).
2. Push this `voice_cloud_studio` folder to it:
   ```bash
   cd "C:\Financy guy\voice_cloud_studio"
   git init
   git add .
   git commit -m "Initial Voice Cloud Studio"
   git branch -M main
   git remote add origin https://github.com/<your-user>/<your-repo>.git
   git push -u origin main
   ```
3. Run `Start_Voice_Cloud_Studio.bat`, enter `<your-user>/<your-repo>` + a GitHub Personal Access Token (`repo` + `workflow` scopes), upload your 10–15s reference voice sample, and paste your scripts.
