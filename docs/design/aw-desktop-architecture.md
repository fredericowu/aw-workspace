# aw-desktop: architecture and auth flow

Native macOS shell for **aw-workspace**: a signed, notarized, auto-updating
Electron thin client. Its main window is a Chromium `BrowserWindow` loading
the hosted workspace UI **unmodified**, at `https://<slug>.workspace.<apex>`.
There is no custom dashboard: native (local) screens exist only for splash,
login/signup, and the workspace picker.

## Architecture

- `src/main/`: main process: window lifecycle (`windows.ts`), the
  aw-backend identity client (`apiClient.ts`), encrypted session storage via
  Electron `safeStorage` (`authStore.ts`), cookie injection into the shell
  window's session (`cookie.ts`), the Google SSO custom-scheme handoff
  (`oauth.ts`), and `electron-updater` wiring (`updater.ts`).
- `src/preload/`: exposes a minimal `window.aw` bridge
  (`src/shared/types.ts#AwBridge`) to the **auth window only**. It is never
  attached to the shell window that renders the real workspace UI.
- `src/renderer/`: the local screens (splash, login/signup/forgot-password,
  workspace picker), Vite + React + TS. Visual identity ("Signal Amber",
  Inter, the "❯ aw" wordmark) is reused from the UX-Proto click-through at
  project `aw-desktop-app`, not invented here.

### Auth flow

Login/signup/forgot-password run entirely in the **main process**, not the
renderer: a renderer-origin `fetch()` silently drops the backend's
`SameSite=Lax` cookie, which is exactly the native-app auth bug this design
calls out. The main process:

1. Calls `aw-backend`'s existing identity endpoints directly
   (`/api/identity/login`, `/api/signup`, `/api/identity/refresh`,
   `/api/identity/me`, `/api/identity/email-code/{start,verify}`).
2. Persists the returned JWT via `safeStorage` (Keychain-backed).
3. Injects it as the `aw_id_jwt` cookie into the shell window's session,
   matching `_issue_identity_cookie`/`_cookie_domain_for` in aw-backend
   attribute-for-attribute, so the workspace SPA's own
   `/api/auth/status` gate passes with zero UI changes.
4. Google SSO opens the **system browser** (Google rejects embedded
   webviews) on `/api/identity/google/start?client=mac`, and receives the
   one-time code back on the `awdesktop://auth` custom scheme: see
   "Backend dependency" below.
5. Forgot-password reuses the same passwordless email-code login console
   already has: there is no separate password-reset flow.

### Backend dependency: NATIVE_CLIENTS

The Google SSO handoff needs exactly one change on `aw-backend`:
`"mac": "awdesktop://auth"` added to `NATIVE_CLIENTS` in
`src/api/native_oauth_handoff.py` in `fredericowu/aw-backend`. Without it, the
Google SSO button will open the browser but the sign-in
sheet will never come back (a wrong/missing scheme doesn't error: see that
file's own warning).
