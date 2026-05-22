# Security

This project handles call recordings and call metadata that may contain personal
data, phone numbers, customer details, and regulated business information.

Before publishing or sharing your fork:

- Never commit `.env`, access tokens, personal access tokens, client secrets, or
  downloaded output.
- Treat `manifest.csv`, `call_metadata.csv`, and `recording_metadata.csv` as
  private unless you have explicitly reviewed and redacted them.
- Rotate any GoTo credential that was accidentally committed or shared.

To report a vulnerability, open a private security advisory if the repository
has advisories enabled, or contact the maintainer privately.
