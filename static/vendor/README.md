# Vendored front-end libraries

Third-party JavaScript is committed here rather than loaded from a CDN,
because the Content-Security-Policy in `edbgs.main` allows scripts from
`'self'` only (`NFR-SEC-02`, "strict CSP"). A CDN would mean either an
external `script-src` or an inline hash — both weaken the policy for the
convenience of not storing a file.

There is no build step (`D-05`: "no SPA build chain"). These files are used
exactly as published.

| File | Version | SHA-256 | Source |
|---|---|---|---|
| `htmx-2.0.4.min.js` | 2.0.4 | `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447` | `https://cdn.jsdelivr.net/npm/htmx.org@2.0.4/dist/htmx.min.js` |

To upgrade: download the new version, add a row above with its digest, and
change the `<script src>` in `templates/base.html`. Keep the version in the
filename so a cached old copy can never be served as the new one.

Verify a file against the table with:

```powershell
python -c "import hashlib; print(hashlib.sha256(open('static/vendor/htmx-2.0.4.min.js','rb').read()).hexdigest())"
```
