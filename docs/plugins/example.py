"""Example guide plugin for Reat TV. Copy it to data/plugins, then switch it on in the settings.

It gives every channel still without data a two-hour placeholder, so it works without any real source.
Replace the loop with your own source, using ctx.get_json() or ctx.get_text().
"""
NAME = "Example placeholder"


def fetch(ctx):
    ctx.log.info("Placeholders for %d channels", len(ctx.channels))     # also: debug, warning, error
    for channel in ctx.channels:
        start = ctx.start
        while start < ctx.stop:
            yield ctx.programme(channel=channel.id, title=f"{channel.name} live", start=start, stop=start + 7200)
            start += 7200
