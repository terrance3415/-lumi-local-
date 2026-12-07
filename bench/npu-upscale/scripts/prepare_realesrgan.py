#!/usr/bin/env python3
"""Export the official Real-ESRGAN general x4v3 checkpoint to ONNX."""

# SRVGGNetCompact is adapted from Real-ESRGAN:
# https://github.com/xinntao/Real-ESRGAN/blob/master/realesrgan/archs/srvgg_arch.py
#
# BSD 3-Clause License
#
# Copyright (c) 2021, Xintao Wang
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# 3. Neither the name of the copyright holder nor the names of its
#    contributors may be used to endorse or promote products derived from
#    this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

import argparse
import hashlib
from pathlib import Path

import numpy as np
import onnx
import torch
from onnxconverter_common import float16
from onnxruntime.quantization import (
    CalibrationDataReader,
    QuantFormat,
    QuantType,
    quantize_static,
)
from PIL import Image, ImageOps
from torch import nn
from torch.nn import functional as F


CHECKPOINT_SHA256 = "8dc7edb9ac80ccdc30c3a5dca6616509367f05fbc184ad95b731f05bece96292"


class SRVGGNetCompact(nn.Module):
    """The general x4v3 variant of upstream SRVGGNetCompact (BSD-3-Clause)."""

    def __init__(self):
        super().__init__()
        self.body = nn.ModuleList([nn.Conv2d(3, 64, 3, 1, 1), nn.PReLU(64)])
        for _ in range(32):
            self.body.extend([nn.Conv2d(64, 64, 3, 1, 1), nn.PReLU(64)])
        self.body.append(nn.Conv2d(64, 48, 3, 1, 1))
        self.upsampler = nn.PixelShuffle(4)

    def forward(self, x):
        out = x
        for layer in self.body:
            out = layer(out)
        return self.upsampler(out) + F.interpolate(x, scale_factor=4, mode="nearest")


class ImageReader(CalibrationDataReader):
    def __init__(self, directory, height, width):
        self.paths = sorted(
            p for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
        )
        if not self.paths:
            raise ValueError(f"No calibration images found in {directory}")
        self.height, self.width = height, width
        self.rewind()

    def get_next(self):
        path = next(self._paths, None)
        if path is None:
            return None
        with Image.open(path) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image = image.resize((self.width, self.height), Image.Resampling.BICUBIC)
            data = np.asarray(image, dtype=np.float32) / 255.0
        return {"input": np.ascontiguousarray(data.transpose(2, 0, 1)[None])}

    def rewind(self):
        self._paths = iter(self.paths)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True, help="Official realesr-general-x4v3.pth")
    parser.add_argument("--calibration-dir", type=Path, required=True, help="Representative low-resolution RGB images")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--height", type=int, default=128, help="Export/calibration input height (default: 128)")
    parser.add_argument("--width", type=int, default=128, help="Export/calibration input width (default: 128)")
    args = parser.parse_args()
    if args.height < 1 or args.width < 1:
        parser.error("height and width must be positive")

    digest = hashlib.sha256(args.weights.read_bytes()).hexdigest()
    if digest != CHECKPOINT_SHA256:
        raise ValueError(f"Unexpected checkpoint SHA-256: {digest}; expected {CHECKPOINT_SHA256}")
    reader = ImageReader(args.calibration_dir, args.height, args.width)
    checkpoint = torch.load(args.weights, map_location="cpu", weights_only=True)
    model = SRVGGNetCompact().eval()
    model.load_state_dict(checkpoint.get("params_ema", checkpoint.get("params", checkpoint)), strict=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    fp32 = args.output_dir / "realesr-general-x4v3-fp32.onnx"
    fp16 = args.output_dir / "realesr-general-x4v3-fp16.onnx"
    int8 = args.output_dir / "realesr-general-x4v3-int8.onnx"

    torch.onnx.export(
        model, torch.zeros(1, 3, args.height, args.width), str(fp32),
        input_names=["input"], output_names=["output"], opset_version=17,
        dynamic_axes={"input": {2: "height", 3: "width"}, "output": {2: "out_height", 3: "out_width"}},
        dynamo=False,
    )
    graph = onnx.load(str(fp32))
    onnx.checker.check_model(graph)
    half = float16.convert_float_to_float16(graph, keep_io_types=True)
    onnx.checker.check_model(half)
    onnx.save(half, str(fp16))
    quantize_static(
        str(fp32), str(int8), reader, quant_format=QuantFormat.QDQ,
        activation_type=QuantType.QUInt8, weight_type=QuantType.QInt8,
        per_channel=True, op_types_to_quantize=["Conv"],
    )
    onnx.checker.check_model(str(int8))
    print(f"Calibration images: {len(reader.paths)}")
    print(f"Created: {fp32}\n         {fp16}\n         {int8}")


if __name__ == "__main__":
    main()
