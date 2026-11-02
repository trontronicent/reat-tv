"""Example link plugin for Reat TV, for a source you may use that hands out links with an expiry date.

Copy it to data/plugins, switch it on in the settings, and point a channel in your local list at it:

    #EXTINF:-1 rktv-plugin="example_link" rktv-origin="https://api.example.com/channels/1",My channel
    https://cdn.example.com/stream.m3u8
"""
NAME = "Example link source"


def stream_url(ctx):
    data = ctx.get_json(ctx.channel.origin, headers={"Authorization": "Bearer YOUR_OWN_TOKEN"})
    return {"url": data["stream_url"], "expires": data["expires_at"]}     # a plain address works too
