# Releasing Freefall.app

A tag `vX.Y.Z` runs `.github/workflows/release.yml` on a macOS runner. It:

1. builds Freefall.app (release, arm64) with Sparkle,
2. puts a self-contained Python brain inside it (`scripts/bundle-brain.sh`:
   pinned python-build-standalone runtime, `requirements.lock` with hashes),
3. signs everything with your Developer ID and the hardened runtime,
4. makes `Freefall-X.Y.Z.dmg` (`scripts/make-dmg.sh`), notarizes and staples it
   (`scripts/notarize.sh`),
5. writes a Sparkle `appcast.xml` signed with your EdDSA key,
6. publishes both on GitHub Releases, and
7. updates the Homebrew cask in `arnaldinhobjj/homebrew-freefall` when
   `HOMEBREW_TAP_TOKEN` is set.

`workflow_dispatch` with a version builds, signs and notarizes the same way
but publishes nothing; the .dmg is kept as a run artifact.

A tag with a suffix, such as `v0.3.0-rc.1`, is published as a GitHub
prerelease: Sparkle's feed (`releases/latest`) skips it and the cask is not
touched. If the job fails after the release is published (for example the tap
push), rerun it: it keeps the published release and hashes that DMG for the
cask. A release that exists without its files (made by hand on github.com, or
a draft left by a cancelled job) gets the .dmg and `appcast.xml` added. Each secret is passed only to the step that uses it, never to the app
or brain build.

## One-time setup (needs the Apple Developer account)

1. **Developer ID certificate.** In Xcode > Settings > Accounts, or at
   developer.apple.com > Certificates, make a "Developer ID Application"
   certificate. In Keychain Access, export it with its private key as a
   .p12 with a password. Then:
   `base64 -i DeveloperID.p12 | pbcopy` and save it as the secret
   `MACOS_CERT_P12`; the password as `MACOS_CERT_PASSWORD`.
2. **Notarization key.** appstoreconnect.apple.com > Users and Access >
   Integrations > App Store Connect API > Team Keys, make a key with the
   Developer role and download the .p8 (only once). Secrets:
   `NOTARY_KEY_P8` (`base64 -i AuthKey_XXXX.p8`), `NOTARY_KEY_ID` (the key
   id), `NOTARY_ISSUER` (the issuer id at the top of that page).
3. **Sparkle keys.** Build once with `FREEFALL_SPARKLE=1 swift build` in
   `app/`, then run `.build/artifacts/sparkle/Sparkle/bin/generate_keys`
   (stores the private key in your login Keychain and prints the public
   key). Save the public key as the repository **variable**
   `SPARKLE_PUBLIC_KEY`, and export the private key with
   `generate_keys -x sparkle.key` into the secret `SPARKLE_ED_PRIVATE_KEY`.
   Keep a backup: losing it means users cannot update to newer builds.
4. **Homebrew (optional).** Create the public repository
   `arnaldinhobjj/homebrew-freefall`, and a fine-grained token with
   Contents read and write on that repository only, saved as
   `HOMEBREW_TAP_TOKEN`.

Secrets live in GitHub > Settings > Secrets and variables > Actions.

## Cut a release

```bash
git tag v0.3.0 && git push origin v0.3.0
```

## Build a signed .dmg by hand

```bash
cd app
FREEFALL_SIGN_ID="Developer ID Application: Your Name (TEAMID)" \
FREEFALL_BUNDLE_BRAIN=1 FREEFALL_VERSION=0.3.0 scripts/bundle.sh
FREEFALL_SIGN_ID="Developer ID Application: Your Name (TEAMID)" scripts/make-dmg.sh 0.3.0
NOTARY_KEY_PATH=AuthKey_XXXX.p8 NOTARY_KEY_ID=XXXX NOTARY_ISSUER=<uuid> scripts/notarize.sh build/Freefall-0.3.0.dmg
```

## Not done yet

- Intel Macs: the workflow builds arm64 only. `FREEFALL_BRAIN_ARCH=x86_64`
  and a universal Swift build would be needed for one universal .dmg.
- None of this has run yet: the first tag is the first real test.
