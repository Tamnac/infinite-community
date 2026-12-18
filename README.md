# Infinite Studio Community archive

Searchable static archive of the public discussions on[infinitestudio.art/community.php](https://www.infinitestudio.art/community.php) and of the community brush catalog listed in the app. A GitHub Action scrapes the forum weekly and deploys the site to GitHub Pages.

```bash
python scrape.py --no-index         # crawl into community.db (resumable)
python brushes.py                   # community brush catalog + properties.json (resumable)
python export.py                    # write web/data/
python -m http.server -d web 8765   # http://127.0.0.1:8765
```

`brushes.py` needs `avifenc`

Forum search results link back to the community post. Brushes are `.prbr` files downloaded straight from infinitestudio.art.

Search splits the query into terms that must all match (`import gif`), `"quotes"` match a phrase, and a trailing space makes the last word match whole (`gif ` skips "gift").

## Disclaimer

This is an unofficial fan archive, not affiliated with or endorsed by Infinite Studio.
All content, names and trademarks, including Infinite Painter and Infinite Design, belong to
Infinite Studio and the respective authors of the posts. Content is copied from the public
forum for search and reference only. For takedown requests, open an issue.
