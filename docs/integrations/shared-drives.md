# Shared drives and cloud storage

SCF can read the documents in a Nextcloud or other WebDAV folder, an S3 bucket,
a Notion workspace or a Google Drive folder. An admin adds one on the Knowledge
page under **Add a shared drive or cloud storage**. **Check** tries the key and
names the first documents before anything is kept.

SCF asks each service's own web API, and only reads. The key is kept encrypted,
and is never shown again. **Change key** in the source's row gives it another
one. Deleting the source deletes its key.

> **Not tried on real accounts.** WebDAV and S3 were tested against the servers
> of [rclone](https://rclone.org), and the S3 signature against Amazon's own
> examples. Notion and Google Drive were tested only against stand-ins built
> from their documentation. Use **Check** first, and tell us what differs.

## What is read

- Markdown, text, HTML and CSV files of up to 1 MB, and what the
  [file reader](../self-hosting/knowledge-sync.md) opens, such as PDF, Word,
  PowerPoint and Excel files of up to 25 MB. Other files are left out.
- A sync asks only for the documents that changed. A document that is gone
  leaves search at the next sync.
- A sync that is refused, or that can't list everything, fails and deletes
  nothing. So does one that suddenly finds nothing at all.
- One source holds at most `MCP_INDEX_MAX_RESOURCES` documents (5,000 unless
  you change it) and 5,000 folders. With more, nothing is deleted from it.
- **Everyone in the workspace can read what is synced.** SCF doesn't copy the
  service's own permissions. Share only the folder that all may see.

A server on a private address, or one without `https://`, works only when the
operator names its host in `SCF_OUTBOUND_ALLOWLIST` (or allows all private
addresses with `SCF_SSRF_ALLOW_PRIVATE`).

## Nextcloud and other WebDAV servers

1. In Nextcloud, open **Settings → Security** and create an app password.
2. Give the address of the folder. For Nextcloud it is
   `https://cloud.example.com/remote.php/dav/files/USER/FOLDER`.
3. Give the user name and the app password.

The server must accept a user name with a password ("Basic" sign-in).

## Amazon S3 and other S3 services

1. Create a key that may only list the bucket (`s3:ListBucket`) and read its
   objects (`s3:GetObject`).
2. Give the address of the service in the bucket's region, such as
   `https://s3.eu-west-1.amazonaws.com`, the region and the bucket. A prefix
   such as `docs/` limits it to what begins with that.

SCF puts the bucket in the path of the address. A service that needs it in the
name of the host doesn't work. An object in an archive class can't be read
until it is restored.

## Notion

1. Create an internal integration in Notion that can read content.
2. Share the pages with it: **••• → Connections** on a page includes the pages
   below it.
3. Give the integration's secret.

SCF reads each page as Markdown. It doesn't read files or pictures in a page,
or comments. Notion's search can take a while to list a new page. A page of
which Notion gives only a part is left out, with the reason in the source's row.

## Google Drive

1. In a Google Cloud project, turn on the Google Drive API and create a service
   account with a JSON key.
2. Share the folder with the service account's e-mail address, as **Viewer**.
3. Give the folder's id (what follows `/folders/` in its address) and the key
   file.

Google documents are read as Markdown without their pictures, spreadsheets as
Excel files and presentations as PowerPoint files. Google exports at most 10 MB.
Shortcuts are not followed.

## Through the API

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d @drive.json
```

`drive.json` holds `{"drive": {"connector": "webdav", ...}, "refresh_minutes": 1440}`:

| `connector` | Its place | Its key |
| --- | --- | --- |
| `webdav` | `url` | `user`, `password` |
| `s3` | `url`, `bucket`, and if needed `region` (`us-east-1`) and `prefix` | `access_key`, `secret_key` |
| `notion` | | `token` |
| `gdrive` | `folder` | `key`: the text of the key file |

`POST /knowledge/sources/check` takes `{"drive": ...}` and answers the first
names. `PUT /knowledge/sources/{id}/key` takes `{"key": {...}}` with the fields
of the last column. All three need an admin.
