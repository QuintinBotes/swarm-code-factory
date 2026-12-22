# A workspace's data

## Export

A workspace admin downloads everything the workspace holds:

```bash
curl -fsS https://<host>/api/workspace/export \
  -H "Authorization: Bearer <admin key>" -o workspace-export.ndjson
```

The file has one JSON object per line: a header, one `{"table": ..., "row": {...}}`
line for each database row, one `{"file": ..., "text": ...}` line for each spec
file, and a last line `{"end": true, "rows": ..., "files": ...}`. A file without
that last line is incomplete, so download it again. The rows are one snapshot of
the database, and the export is in the audit log.

Not in it:

- **Secrets.** Stored credentials, API keys, token hashes and private keys are left
  out; the header's `left_out` lists the columns. Text that looks like a
  credential, such as a token pasted into a task, is replaced by `[redacted]`.
- Search vectors, which indexing builds from the text that is in the export.
- Repository checkouts and mirrors, which are on the code host.

The export is for reading and moving data. It is not a [backup](backup.md): SCF
cannot restore from it.
