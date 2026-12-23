# scf-world

The world model: an append-only, bitemporal fact ledger answering *what is
true*, *since when*, *according to whom*, and *what did we believe when we
decided X*.

- **Two clocks.** Every fact carries a world interval (`valid_from`/`valid_to`
  with per-bound precision) and a record interval (`created_at`/
  `invalidated_at`). `holds_at`/`held_at` exist exactly once in Python
  (`scf_world.time`) and once as SQL (the repository).
- **Known true on.** A statement read from a dated document that gives no start
  is `known_on` that date: it holds from then on, and before it SCF doesn't
  know. Words like "last year" are worked out from the document's own date, and
  stay unknown without one.
- **Values that can be compared.** A relation can say that its values are a
  number, an amount, a date, yes or no, or one of a list. A value keeps its words
  and also what they mean (`value_norm`), which is what counts when two are
  compared: "5 kg" is "5000 g". Units convert only where that is exact, currencies
  never. Words that don't fit, or read two ways, stay text (`scf_world.values`).
- **Append-only with a one-way tombstone.** Facts are never updated except the
  single `invalidated_at` stamp; a correction is invalidate + insert. A
  partial unique index makes duplicate live facts impossible.
- **Machines propose, people decide.** Only a person who is not the proposer can
  accept a proposal. Within the daily limit, a model gives its own opinion on each
  one first. It is kept from the person until they decide, and
  `GET /world/agreement` says how often people decide the same
  (`scf_world.opinions`). Once that is often enough, an admin can let SCF accept
  easy facts or links by itself. That is off by default, one in ten still waits for
  a person, and it switches itself off when people take back two within seven days
  (`scf_world.auto_accept`).
- **Server-verified extraction.** A model proposes statements with verbatim
  quotes; the server checks quote, names and time words, computes offsets, and
  stores every rejection as a coded drop row.
- **A document's words stay, and are linked to the vocabulary.** What a document
  states is kept in its own words. Where a phrase, or a word for a kind, has a
  link to a relation or class, the same fact is also held in the vocabulary's
  words, and reads show that one. The vocabulary's own words are linked without
  asking; for the rest a model only suggests, once per phrase and within a daily
  limit that is 0 until an admin sets it, and a person decides. Undoing a link
  withdraws what it gave (`scf_world.linking`). Changing a relation or
  class puts the links to it that a model suggested back in the queue, and words
  that match nothing but come up often are suggested as new vocabulary.
- **Reasoning and drift.** Symmetric/inverse/sub-property/transitive
  consequences are derived with proofs (asserted always beats derived), and a
  recorded decision can be checked for drift against the facts it rested on.
- **Kept up to date in the background.** Every change marks the workspace's jobs
  (`scf_world.jobs`); the worker runs the rules again at most once a minute.
  Contradictions are worked out on read, and one a person dismissed stays away
  until its facts change. Within the same daily limit as links, a model reads
  doubtful facts again and suggests withdrawing the wrong ones
  (`scf_world.checking`).
- **Two names for one thing are offered to a person.** "Also known as",
  "formerly" and "Name (ABC)" add a name with its quote. Things that changed are
  compared by name, and by likeness when an embedder is set; a model says which
  pairs may be one, and a person merges them (`scf_world.duplicates`).
- **People write rules too.** A rule gives a label, or a value of a relation, to
  the things of a kind that meet its conditions. It is data and is never run as
  code. What it gives is a derived fact with proof `rule:<key>`, for as long as
  its facts hold. A thing the facts can't tell it of is left out, and a rule that
  hits a limit, or that a removal switched off, says so, as do the rules that
  need what it gives. Those don't wait for one that a person switched off
  (`scf_world.rules`).
- **One place to work.** `GET /world/queue` counts what waits for a person,
  `POST /world/proposals/decisions` decides up to 100 suggestions, each on its
  own, `POST /world/facts/{id}/confirm` says a low-confidence fact is right,
  and `GET /world/jobs` lists the background work, which an admin can
  retry or cancel. A cancelled reading leaves nothing behind.

Persistence is `scf_db` (Postgres; SQLite on the unit lane); the HTTP surface
is the `/world` router in `forge-api`. This package never imports the agent
runtime or the API app.
