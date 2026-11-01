"""Hochrechnen mit einem Real-ESRGAN-Modell (kompakte Variante realesr-general-x4v3) auf der Grafikkarte.

Eigenständiges Skript, das in einer Python-Umgebung mit PyTorch läuft (nicht in der von Reat TV):
    python srworker.py --model <pth> --in 1024x576 --out 1920x1080
Es liest rohe RGB24-Bilder der Größe --in von stdin und schreibt rohe yuv420p-Bilder der Größe --out nach stdout,
bis stdin zu Ende ist. `--selftest` lädt das Modell, rechnet ein Testbild und beendet sich mit 0, wenn alles geht.
"""
from __future__ import annotations

import argparse
import sys


def parse_size(text: str) -> tuple[int, int]:
    w, h = text.lower().split("x")
    return int(w), int(h)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--in", dest="src", default="64x64")
    ap.add_argument("--out", dest="dst", default="256x256")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    import numpy as np
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    if not torch.cuda.is_available():
        print("no CUDA GPU", file=sys.stderr)
        return 2

    class SRVGGNetCompact(nn.Module):  # Architektur von realesr-general-x4v3 (wie in Real-ESRGAN)
        def __init__(self, num_in_ch=3, num_out_ch=3, num_feat=64, num_conv=32, upscale=4):
            super().__init__()
            self.upscale = upscale
            body = [nn.Conv2d(num_in_ch, num_feat, 3, 1, 1), nn.PReLU(num_parameters=num_feat)]
            for _ in range(num_conv):
                body += [nn.Conv2d(num_feat, num_feat, 3, 1, 1), nn.PReLU(num_parameters=num_feat)]
            body.append(nn.Conv2d(num_feat, num_out_ch * upscale * upscale, 3, 1, 1))
            self.body = nn.ModuleList(body)
            self.up = nn.PixelShuffle(upscale)

        def forward(self, x):
            out = x
            for layer in self.body:
                out = layer(out)
            return self.up(out) + F.interpolate(x, scale_factor=self.upscale, mode="nearest")

    dev = "cuda"
    net = SRVGGNetCompact().to(dev)
    sd = torch.load(args.model, map_location="cpu")
    net.load_state_dict(sd.get("params", sd))
    net = net.half().eval().to(memory_format=torch.channels_last)
    torch.backends.cudnn.benchmark = True

    iw, ih = parse_size(args.src)
    ow, oh = parse_size(args.dst)
    in_bytes = iw * ih * 3

    # BT.709, begrenzter Bereich (Y 16-235, UV 16-240): so, wie der Encoder es für HD erwartet
    m = torch.tensor([[0.2126, 0.7152, 0.0722], [-0.1146, -0.3854, 0.5], [0.5, -0.4542, -0.0458]], device=dev)

    @torch.no_grad()
    def process(raw: bytes) -> bytes:
        x = torch.frombuffer(bytearray(raw), dtype=torch.uint8).to(dev).view(ih, iw, 3)
        x = x.permute(2, 0, 1).unsqueeze(0).half().div_(255).contiguous(memory_format=torch.channels_last)
        y = net(x).float()
        y = F.interpolate(y, size=(oh, ow), mode="area").clamp_(0, 1)[0]            # 3 x oh x ow
        yuv = torch.einsum("ij,jhw->ihw", m, y)
        luma = (yuv[0] * 219 + 16).round_().clamp_(16, 235)
        chroma = F.avg_pool2d(yuv[1:].unsqueeze(0), 2)[0]                           # 2 x oh/2 x ow/2
        u = (chroma[0] * 224 + 128).round_().clamp_(16, 240)
        v = (chroma[1] * 224 + 128).round_().clamp_(16, 240)
        out = torch.cat([luma.flatten(), u.flatten(), v.flatten()]).to(torch.uint8)
        return out.cpu().numpy().tobytes()

    if args.selftest:
        out = process(np.zeros(in_bytes, np.uint8).tobytes())
        ok = len(out) == ow * oh * 3 // 2
        print("ok" if ok else "wrong size")
        return 0 if ok else 3

    # Ein Lese-Thread nimmt Bilder entgegen, solange der Encoder noch nicht abnimmt (er sondiert beim Start zuerst den
    # Ton, der vom selben Decoder kommt). Ohne diesen Puffer staut sich alles zurück bis in den Decoder, und der
    # Ton, auf den der Encoder wartet, käme nie an.
    import queue
    import threading
    frames: queue.Queue[bytes | None] = queue.Queue(maxsize=max(8, int(200e6 // in_bytes)))

    def reader() -> None:
        src = sys.stdin.buffer
        while True:
            raw = src.read(in_bytes)
            if len(raw) < in_bytes:
                frames.put(None)
                return
            frames.put(raw)

    threading.Thread(target=reader, daemon=True).start()
    stdout = sys.stdout.buffer
    while True:
        raw = frames.get()
        if raw is None:
            return 0
        stdout.write(process(raw))
        stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
