# Security and privacy

This project demonstrates order verification on synthetic fixtures. Use a trusted, single-user computer and the bundled mock ERP. It has no production ERP connection.

## Running the demo

- Keep the console on loopback. Anyone who can reach the home page can start a local session. Session checks do not identify individual operators.
- Use fictional orders only. Keep customer files, screenshots of real systems, access tokens and production configuration out of the checkout, test fixtures and issue reports.
- The standard console command uses a temporary directory. Stopping the server normally discards the ledger. A simulated interrupted write leaves it available for inspection until the process stops. A custom data directory can retain orders, notes and journals in plain text.
- The default demo uses mocks. Explicit live CLI comparisons send synthetic source material and evidence to the provider and may incur charges. Keep keys in your shell or secret manager. Never put credentials in a command argument, recording or committed file.
- Treat the attachment readers as examples for trusted fixtures. They are not a sandbox for unsolicited files. The optional image and developer extras install Pillow. Keep these isolated from the base environment and check dependency advisories before using them.

## Reporting a concern

Use GitHub private vulnerability reporting if available. Otherwise contact the maintainer privately through the contact details on their GitHub profile. Include the affected version and a minimal synthetic example. Omit secrets, customer material, private logs and identifying screenshots. Do not put sensitive details in a public issue.
