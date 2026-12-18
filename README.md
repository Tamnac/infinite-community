# Infinite Studio Community archive

Searchable static archive of the public discussions on
[infinitestudio.art/community.php](https://www.infinitestudio.art/community.php)
and of the community brush catalog listed in the app. A GitHub Action scrapes the
forum weekly and deploys the site to GitHub Pages.

```bash
python scrape.py --no-index         # crawl into community.db (resumable)
python brushes.py                   # community brush catalog + properties.json (resumable)
python export.py                    # write web/data/
python -m http.server -d web 8765   # http://127.0.0.1:8765
```

`brushes.py` needs `avifenc` (Ubuntu `libavif-bin`, macOS `brew install libavif`,
Windows `scoop install libavif`).

For each of the ~3,800 brushes it fetches the `.prbr` from `users/<loc>`, reads the
brush's `properties.json` (head, texture, spacing, flow, ...) from the zip and encodes the
512x128 preview to AVIF once; both are stored in `community.db` and exported to
`brushes.json` and `preview/<id>.avif`. Downloads of the `.prbr` itself link to
infinitestudio.art. 48 brushes have no preview on the server and are listed with a
placeholder; 3 files return 404 and are left out.

The brush page has its own search box in the top bar and filters by uploader, date and a
few flags read from `properties.json` (scatter, color variation, speed-sensitive,
watercolor bleed, pixel grid, texture image). Built-in head and texture names are shown
on each card but not offered as filters: 73% of brushes use a custom head image and 61%
have no texture at all.

Search splits the query into terms that must all match (`import gif`), `"quotes"` match a
phrase, and a trailing space makes the last word match whole (`gif ` skips "gift").

## Disclaimer

This is an unofficial fan archive, not affiliated with or endorsed by Infinite Studio.
All content, names and trademarks, including Infinite Painter and Infinite Design, belong to
Infinite Studio and the respective authors of the posts. Content is copied from the public
forum for search and reference only. For takedown requests, open an issue.
