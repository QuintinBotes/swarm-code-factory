# scf-reader

Reads files that other programs make: PDF and Word into Markdown, and vocabularies (Turtle,
RDF/XML, JSON-LD) into kinds and relations. The parsing runs in the `file-reader` service, a
process for each file, which gets none of SCF's keys. Whoever runs the service has to keep it
away from the internet and the database: no Compose or Helm service does that yet.
`scf_reader.client.ask_reader` is how the API and the worker call it.
