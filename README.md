# Byte Stream

Watch a movie with a friend, in sync, each on your own computer. The movie file is on one computer and streams straight to the other. When either of you plays, pauses or skips, it happens for both.

## Install

You both need to do this once.

1. Unzip `ByteStream.zip`.
2. Open the Terminal app. Type `bash` and a space, drag `install.sh` from the ByteStream folder into the window, and press Enter. If you're already in that folder, that's the same as:

   ```
   bash install.sh
   ```

It downloads a few hundred MB, then tells you how to open the app. On a Mac it opens it for you the first time. On Linux it may also show a command that adds missing system libraries, and it asks before running it.

It works on:

- **Mac** with an Apple or Intel chip, and macOS 13 or later.
- **Linux** on a 64-bit Intel or AMD computer: Ubuntu 22.04, Debian 12, Fedora 35, or anything newer, including Arch.
- **Linux** on a 64-bit ARM computer: Ubuntu 24.04, Debian 13, Fedora 40, or anything newer.

When there's a newer version, an Update button shows up on the first screen. It downloads the new version, installs it and reopens the app. You can also run `install.sh` from the newer zip. It closes Byte Stream if it's open, replaces it, and says which version you have. You should both have the same version.

## Watch together

1. One of you opens the movie in Byte Stream and sends the other the code it shows.
2. The other pastes the code into Byte Stream.
3. Press play. Either of you can play, pause and skip.

## What to expect

- **MP4 and MKV movies work**, with H.264, H.265, VP9 or AV1 video.
- **You can choose the language.** If the movie has more than one audio track, or subtitles, there's a speech bubble next to the volume. The audio changes for both of you, and subtitles only show for whoever turns them on. Their fonts and colors aren't kept, and picture subtitles, which are common in Blu-ray copies, can't be shown.
- **You can send emotes.** Click the face next to the volume, or press 1 to 8. They float up on both screens and take next to no bandwidth.
- **The upload speed of whoever has the movie matters most.** It must be higher than the movie's bitrate. For example, a 2-hour movie that is 4 GB needs about 4.5 Mbps, so an upload speed of 10 Mbps is comfortable and 3 Mbps will keep stopping to load. A speed test website shows your upload speed.
- **You both need to be online**, with Byte Stream open, the whole time.
- **The connection is encrypted and goes directly between your computers.** Public servers run by iroh, the networking library, help the two computers find each other. If a direct connection can't be made, the movie passes through those servers, still encrypted, and may be slower.
- **Your friend doesn't keep the movie.** Their copy is a temporary file, deleted when they leave. If their disk has no room for it, up to 500 MB around the current spot stays in memory instead, and jumping further than that loads again.
- **Treat the code like a key.** Only send it to the person you're watching with.

## If something goes wrong

- **It can't connect.** Check that you're both online, that the movie is still open on the first computer, and that the whole code was copied. If it still fails, try without a VPN, or on another network. Work and school networks often block this kind of connection, and so do security features of some routers and internet providers, such as Spectrum's Security Shield. Allow `iroh.link` there, or turn the feature off while you watch.
- **It keeps stopping to load.** The upload is probably too slow for this movie. Close other uploads and video calls, use a network cable or move closer to the Wi-Fi, or pick a smaller version of the movie.
- **The Mac asks for permission** to find devices on your local network or to read a folder. Choose Allow, so it can reach your friend and open the movie.
- **It isn't in the apps menu on Linux.** Log out and back in, or run `~/.local/bin/byte-stream` in a terminal.
- **It won't open.** Run `install.sh` again, without `sudo`. It checks for missing parts, and on a Mac it opens the app and shows what went wrong. The app's own messages are in `~/Library/Logs/Byte Stream.log`.

## Uninstall

Run `uninstall.sh` the same way as `install.sh`. It removes the app and everything the installer downloaded.

## Thanks

The emotes are from Google's [Noto Emoji](https://github.com/googlefonts/noto-emoji), under the Apache License 2.0.

## For developers

`bash scripts/publish.sh` puts the version on `main` in the public download repository, where the Update button finds it.

Run it with `uv run byte-stream`, and the tests with `uv run pytest`.
`bash scripts/build.sh` makes `dist/ByteStream.zip`. It needs the iroh wheel for Intel Macs in `wheels/`, which is on the GitHub releases page. The Mac workflow builds that wheel.
