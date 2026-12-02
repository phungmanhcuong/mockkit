# Security

## Recordings and secrets

`--mockkit-record` writes real AWS responses into files you commit. mockkit redacts secret fields, access key ids and
account ids, but it cannot recognise personal data or tokens inside item attributes, payloads or document text.
Record only synthetic data from a sandbox account and review every recording before committing it. See
[docs/recording.md](docs/recording.md).

## Reporting a vulnerability

Please do not put exploit details in a public issue. Open an issue titled "Security contact" with no details, and
the maintainer will reply with a private channel. Then send the version or commit, what you observed, and how to
reproduce it.
