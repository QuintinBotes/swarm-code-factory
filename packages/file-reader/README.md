# scf-reader

Reads files that other programs make: PDF and Word into Markdown, and vocabularies (Turtle,
RDF/XML, JSON-LD) into kinds and relations. The parsing runs in the `file-reader` service, a
process for each file, which gets none of SCF's keys. Every Compose file and the Helm chart
start it on a network without a route to the internet, with only the API and the worker on it;
see "The file reader" in `docs/self-hosting/knowledge-sync.md`.
`scf_reader.client.ask_reader` is how the API and the worker call it.
