# Third-party software

[MIT](LICENSE) covers Orchard's own code. See [NOTICE](NOTICE) for brand assets. The license choices below apply to version 0.1.0 for Windows x64. 第三方组件按各自许可分发，项目自身的 MIT 许可不覆盖第三方组件。

The Orchard source license, brand assets and third-party terms are separate. See the binary distribution for `THIRD-PARTY-NOTICES.txt` (package inventory), `THIRD-PARTY-LICENSES.txt` (indexed texts), `icloud/LICENSE.txt` (Python) and `third-party/` (supplements). Retain these files when redistributing. The inventory includes build tools for transparency.

## Desktop

- Slint 1.19.1 and its eligible framework components use the [Royalty-free desktop license 2.0](https://slint.dev/legal/royalty-free/2.0/). Keep the built-in AboutSlint attribution visible in Settings. This distribution embeds the UI in the desktop application and does not offer the toolkit or its API separately.
- The Windows MSVC build graph comes from Cargo.lock. Supplemental files include clipboard-win (BSL-1.0), taffy and rspolib (MIT), and lyon (Apache-2.0 notices, full terms in openssl.txt). Other packages retain their own terms.
- SQLite is [public domain](https://sqlite.org/copyright.html). The Rust bindings have separate notices. The installer uses [Inno Setup](https://jrsoftware.org/) under the included license. Obtain the Visual C++ runtime separately from Microsoft.

## Python runtime

The Windows package includes CPython 3.12.14, PyiCloud (MIT), and CalDAV dependencies. For caldav, calendaring_config, icalendar_searcher and tinyhtml we use the Apache-2.0 option. The embedded interpreter does not run .pth startup code. Packaging applies urllib3-future's module precedence by copying its files into the urllib3 directory.

- **LGPLv3 or later** applies to recurring-ical-events and x-wr-timezone. Users may modify or replace these libraries with interface-compatible versions in `icloud/Lib/site-packages` and reverse engineer the application for debugging such modifications. Close Orchard before replacing files. The license collection includes the LGPL and the supplements include GPLv3.
- **MPL 2.0** applies to covered files of certifi and fido2. Original source archives for all four packages above accompany the binaries in `third-party/sources`. The packager checks them against `providers/icloud/uv.lock`.
- Native components include OpenSSL, libffi, zlib, libxml2, libxslt and libyaml. See the supplemental notices and `wheel-native.txt`. The latter conservatively includes dependencies from upstream source lockfiles, including optional and platform-specific crates. It is not a byte-level inventory of prebuilt wheels.

Regenerate the notices when changing the target, dependency versions, features or runtime. Review native components separately. Apple, iCloud and other marks belong to their respective owners. Orchard is independent of Apple.
