# Ask your own database

An admin can connect a PostgreSQL database under **Settings > Databases** and choose the tables and
columns that may be read. After that, any member can ask about them in **Chat**. The answer shows the
query and the rows it rests on.

SCF never writes to the database, and keeps no copy of it. The rows that a saved chat answer shows are
the only ones it stores.

## Make a login that can only read

SCF refuses a superuser, and a login that can write to a table you choose. Make one for SCF:

```sql
CREATE ROLE scf_reader LOGIN PASSWORD 'a long password';
GRANT CONNECT ON DATABASE shop TO scf_reader;
GRANT USAGE ON SCHEMA public TO scf_reader;
GRANT SELECT ON public.orders, public.customers TO scf_reader;
```

## What holds a question back

- **The login** is checked at every question, not only when you connect.
- **SCF writes the query.** The model fills in a form with a table, columns, conditions, joins along
  foreign keys, totals and an order. Every name must be one you ticked. To allow a join, tick the
  columns at both ends of the foreign key.
- **The session** is read-only and always rolled back. One question takes 10 seconds, 1 MB and the
  number of rows you set at most (200 to begin with, 1,000 at most). A database gets one question at
  a time.

A view you tick runs whatever its owner put in it, so look at the view before you tick it. Subqueries
and window functions can't be asked for.

Every question is in the audit log, with its query, its values and the number of rows, but not the rows.

## Say what a table means

On the same screen, a member can link a table to a kind in the vocabulary: which column holds the name of
the thing, and which columns give a relation. When a chat answer is about a thing of that kind, SCF then
reads its row and shows it beside the facts. Where a relation has one value and the two differ, both are
marked as disputed. The row is found by the exact name of the thing, or one of its other names.

SCF suggests a link when a table or column has the name of a kind or relation. It looks at the names only,
never at the rows, and nothing is linked until a person accepts. A rejected suggestion doesn't come back.
Nothing from the database is copied into the world model.

A column that holds a foreign key gives a number, not a name, so linking one is rarely useful.

## Where SCF may connect

The connection is encrypted, and the certificate must match the name of the host. For a certificate from
your own authority, point `SSL_CERT_FILE` of the API at a file with that authority.

A host with a private address needs the operator's consent: list its name in `SCF_OUTBOUND_ALLOWLIST`.
Only a host on that list can be used without encryption.
