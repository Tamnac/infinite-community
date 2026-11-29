# Infinite Studio Community archive

Searchable static archive of the public discussions on
[infinitestudio.art/community.php](https://www.infinitestudio.art/community.php).
A GitHub Action scrapes the forum weekly and deploys the site to GitHub Pages.

```bash
python scrape.py --no-index         # crawl into community.db (resumable)
python export.py                    # write web/data/
python -m http.server -d web 8765   # http://127.0.0.1:8765
```

Search splits the query into terms that must all match (`import gif`), `"quotes"` match a
phrase, and a trailing space makes the last word match whole (`gif ` skips "gift").
