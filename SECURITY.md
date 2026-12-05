# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub: open the repository's **Security** tab and
choose **Report a vulnerability**. Please don't open a public issue.

Include what you found, how to reproduce it, and what an attacker could do with it.
I'll acknowledge a report within 3 days and keep you updated until it's fixed.

## Scope

In scope: this repository and the live SyncWatch deployment linked from the README.

Out of scope:
- SnapTrade's own API, OAuth server and dashboard. Report those to SnapTrade.
- Denial of service by volume against the free hosting tier.
- Findings that need a compromised device or browser.

Please test only with your own SnapTrade account, and don't access other people's data.

## How the app is secured

[docs/THREAT-MODEL.md](docs/THREAT-MODEL.md) lists the assets, trust boundaries, threats and the
control and test that covers each one.
