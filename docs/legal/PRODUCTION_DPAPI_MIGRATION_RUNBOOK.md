# DexPort — Production DPAPI OAuth Migration Runbook

> **DO NOT EXECUTE without explicit separate owner approval.**  
> Uses `credential_store.migrate_plaintext_json_to_dpapi(src, dst, remove_legacy=False)`.

1. **Close DexPort** (`RUNNING_PROCS=0`, `PORT_5000_LISTEN=0`).
2. **Create timestamped backup** of `%LOCALAPPDATA%\ShortsUploader\credentials\token.json` and root `token.json`.
3. **Run migration with `remove_legacy=False`** to write `token.dpapi` via Win32 DPAPI and verify exact decrypt roundtrip equality.
4. **Verify runtime:** Launch DexPort with `SHORTSUPLOADER_USE_DPAPI_TOKENS=1`, confirm `Settings → Connections` shows **Authorized** and run one read-only YouTube History sync.
5. **Confirm & optionally remove legacy plaintext:** Only after owner confirms Step 4 succeeds, remove legacy plaintext `token.json` copies (and keep encrypted backup offline).
6. **Rollback:** Restore backed-up `token.json` and launch with `SHORTSUPLOADER_USE_DPAPI_TOKENS=0`.
