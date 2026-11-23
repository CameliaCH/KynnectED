# Design backup

`classic/` is a snapshot of the site design before the "clean" redesign (22 Nov 2026).

## Switch back to the classic design (no code changes)

Set an environment variable before starting the app, e.g. in `.env`:

    KYNNECTED_DESIGN=classic

Remove it (or set `KYNNECTED_DESIGN=clean`) to use the new design again. Restart the server after changing it.

How it works: in classic mode, Flask looks in `design_backup/classic/templates/` first, so the old
`base.html`, `index.html` and `dashboard.html` are used. The old `base.html` does not load `static/css/clean.css`,
so every page falls back to the original `style.css` + `redesign.css` (which were not modified).

## Make the classic design permanent again

    cp design_backup/classic/templates/*.html templates/
    git rm static/css/clean.css   # optional

`classic/static/` holds copies of the original CSS/JS for reference; the live `style.css` and `redesign.css`
were left untouched by the redesign. Note: if you later change dashboard functionality, update the classic
`dashboard.html` too, or the classic view will lag behind.

## Earlier draft of the redesign

`clean-v1.css` and `index-v1.html` are the first draft of the new design (closer to the inspiration site).
They are kept for reference only and are not used by the app.
