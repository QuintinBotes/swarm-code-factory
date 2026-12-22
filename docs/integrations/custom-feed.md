# Custom feed

SCF can read documents from any system that can serve them as JSON at a public
web address. Each entry becomes a document in the knowledge index. Add it on
the Knowledge page under **Add a web page or feed**, as **Custom feed (JSON)**,
or through the API:

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://docs.example.com/scf.json", "format": "json_feed", "refresh_minutes": 1440}'
```

## The format

```json
{
  "items": [
    {
      "id": "handbook-12",
      "title": "How we ship",
      "url": "https://docs.example.com/handbook/12",
      "updated": "2026-12-01T09:00:00Z",
      "markdown": "# How we ship\n\nEvery change is reviewed."
    }
  ],
  "next": "https://docs.example.com/scf.json?page=2"
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `items` | yes | The entries. An empty list is fine |
| `items[].id` | yes | Text or a whole number that never changes for this entry. A new `id` is a new document |
| `items[].markdown`, `html` or `text` | one of these or `url` | What it says. The first of the three that has text is used |
| `items[].url` | see above | Where a person opens it. Without any text, SCF reads the page at this address |
| `items[].title` | no | Its name |
| `items[].updated` | no | Any text that changes when the entry does. SCF also compares the text itself |
| `next` | no | The next page of the feed, on the same host |

An entry without an `id`, or with neither text nor a `url`, fails the whole
sync and the message names its number. Nothing that was indexed is lost.

## What to know

- **Leaving an entry out does not delete it.** A feed usually lists only its
  newest entries. Delete a document on the Knowledge page, or the whole source.
- **Limits**: 10 MB for one page of the feed, 200 pages and 50 MB in all, 1 MB
  for an entry (a larger one is left out) and for a page that an entry links to, and 50 such pages in one sync. The rest follow in the next.
- **No sign-in.** SCF sends no key and no cookie. An address with a user name or
  password in it is refused. A key in the query (`?key=...`) works for a feed; the
  Knowledge page shows the address without its query.
- **Only public addresses** are read, and `robots.txt` is respected for the
  user agent `scf-knowledge`.
- Serve an `ETag` or `Last-Modified` header and answer `304` when nothing
  changed, and SCF does not download the feed again.
