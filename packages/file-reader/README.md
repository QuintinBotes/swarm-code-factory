# scf-reader

Reads files that other programs make: PDF and Word into Markdown, and vocabularies (Turtle,
RDF/XML, JSON-LD) into kinds and relations. The parsing runs in the `file-reader` service, a
process for each file, with no keys, no database and no internet.
`scf_reader.client.ask_reader` is how the API and the worker call it.
