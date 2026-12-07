package com.lumi.npubench
import android.graphics.Bitmap
class Upscaler { fun upscale(input: Bitmap): UpscaleResult = UpscaleResult(input, 0.0, 0.0, 0.0) }
data class UpscaleResult(val bitmap: Bitmap, val tileMs: Double, val inferMs: Double, val stitchMs: Double)
