# scf-reader

Reads files that other programs make (PDF, Word) and gives back Markdown. The parsing runs in
the `file-reader` service, a process for each file, with no keys, no database and no internet.
`scf_reader.client.ask_reader` is how the API and the worker call it.
