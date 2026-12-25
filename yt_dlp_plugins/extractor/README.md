# Custom yt-dlp Extractors

Drop custom `yt-dlp` extractor plugins into this directory.

The backend automatically registers the parent `yt_dlp_plugins/` directory when creating `yt_dlp.YoutubeDL` instances, so any standard plugin layout placed under `yt_dlp_plugins/extractor/` (for example, `bgutil-ytdlp-pot-provider` or your own site extractor modules) is discovered without editing application code.

## Example

```text
yt_dlp_plugins/
└── extractor/
    └── my_custom_ie.py
```

Plugins follow the official `yt-dlp` plugin specification:
https://github.com/yt-dlp/yt-dlp#plugins
