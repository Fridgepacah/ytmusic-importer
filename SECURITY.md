# Security policy

YouTube Music Importer handles something sensitive: the sign-in to your Google account (the YouTube cookies). Security reports are very welcome.

## Reporting a vulnerability

**Please don't open a public issue for security problems.** Report them privately instead:

1. Go to the repository's **Security** tab.
2. Click **Report a vulnerability**.
3. Describe the problem, how to reproduce it, and what an attacker could do with it.

Only the maintainer can see the report. This is a personal, volunteer-run project, so there is no guaranteed response time, but security reports come first. Once a fix is released, you'll be credited in the release notes unless you'd rather not be.

## Supported versions

Only the latest release (and the `main` branch) gets security fixes.

## What counts

Problems in this project's own code, for example:

- the sign-in cookies leaking: written to disk unencrypted, shown in the web page, printed to logs or error messages, or sent anywhere other than YouTube Music;
- weaknesses in the encrypted credentials file or in the keychain storage;
- another website, or another user on the same computer, being able to use or control the local web interface (it is meant to be reachable only by you, from your own browser);
- files written outside the folders you chose, or opened files (song lists, playlists, Spotify exports) being able to run code or harm the computer.

## What doesn't count

- Someone who already controls your user account or computer: they can read your browser's cookies directly.
- Bugs in [ytmusicapi](https://github.com/sigma67/ytmusicapi), [yt-dlp](https://github.com/yt-dlp/yt-dlp), [keyring](https://github.com/jaraco/keyring) or [cryptography](https://github.com/pyca/cryptography): please report them to those projects.
- YouTube Music's own behaviour, or its Terms of Service.

## How the sign-in is protected

See [section 3 of the README](README.md#3-how-your-sign-in-is-protected).
