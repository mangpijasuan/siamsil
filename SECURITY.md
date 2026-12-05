# Security Policy

## Report a vulnerability privately

Do not disclose exploitable vulnerabilities, credentials, or private user information in a public issue.

Private vulnerability reporting is enabled on this repository: use **Security → Report a vulnerability**. That is the only supported private channel. Do not email exploit details or post them in an issue, discussion or pull request. This is a community project with a single maintainer, so no response deadline is guaranteed; reports are triaged as time allows.

Include the affected code revision, impact, and a minimal non-destructive reproduction using synthetic data.

## Areas that require particular care

- Authentication and OpenID Connect configuration
- User identities, roles, consent records, and audit events
- Language corpus provenance and data licensing
- Generated-entry review workflow and publication permissions
- Input validation, search endpoints, and exposed configuration

Never use real user data in bug reports or screenshots. Follow [data rights](docs/DATA_RIGHTS.md) and [identity documentation](docs/IDENTITY_AND_AUTHORIZATION.md).
