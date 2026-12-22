# Ask your own database

An admin can connect a PostgreSQL database under **Settings > Databases** and choose the tables and
columns that may be read. After that, any member can ask about them in **Chat**. The answer shows the
query and the rows it rests on.

SCF never writes to the database, and keeps no copy of it. The rows that a saved chat answer shows are
the only ones it stores. They stay in that chat when you untick a table or remove the connection:
delete the chat to delete them.

## Make a login that can only read

SCF refuses a login that can do more than read, or could give itself that right:

- a superuser, or a role that can make roles, replicate or pass by row security;
- the owner of the database, or of a table you choose or its schema;
- one that can write to a table you choose, to one of its partitions, or put a trigger on it.

What it could do by taking on another role counts too. Make a login for SCF:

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
  number of rows you set at most (200 to begin with, 1,000 at most). After that time SCF breaks the
  connection off, even when the database says nothing any more. Stopping an answer in Chat does the
  same. A database gets one question at a time.

Each of the three keeps a question from changing a table without the other two. None of them looks
inside what you tick. A view runs whatever its owner put in it, and a column whose type has its own
cast to text runs that function, so look at both before you tick them. Subqueries and window functions
can't be asked for.

Every question is in the audit log: who asked, when, the query without its values, the number of rows
and the time it took. The question and its values are stored apart from it, because an audit entry can
never be changed: when you remove a fact for good, SCF also removes the questions that repeat one of
its quotes, names or values. A plain number of up to four digits, such as 40, counts only when the
question names what the fact is about as well.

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
