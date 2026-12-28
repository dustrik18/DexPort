# Contributing to DexPort

DexPort is a solo-maintained Windows desktop project. Bug reports, focused PRs, and documentation improvements are welcome.

## Before You Submit a PR

1. Keep changes small and focused — avoid unrelated refactors or UI redesigns.
2. Never commit secrets, `.env` files, `client_secret*.json`, `token*.json`, `*.dpapi`, `*.db`, or build outputs (`dist_*/`, `build_*/`).
3. Do not log OAuth tokens, API keys, headers, or personal data in any log statement.
4. Run the headless checks locally from a Python 3.14 venv:
   ```powershell
   $env:PYTHONPATH = (Get-Location).Path
   python -m py_compile app.py database.py youtube_auth.py youtube_upload.py shutdown.py
   python tests\test_installer_bridge_security.py
   python tests\test_workspace_browse_and_reminder.py
   python tests\test_open_external_url.py
   ```
5. Avoid using `git add .` or `git add -A`; stage only the exact files you intend to change.

## Security Issues

See [SECURITY.md](SECURITY.md) — please report vulnerabilities privately by email instead of opening a public issue.
