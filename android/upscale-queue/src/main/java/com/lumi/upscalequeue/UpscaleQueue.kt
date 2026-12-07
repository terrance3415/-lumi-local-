package com.lumi.upscalequeue

import com.lumi.upscalequeue.work.ScreenState

/** Process-wide hooks; set from Application.onCreate to plug in the real upscaler. */
object UpscaleQueue {
    @Volatile var upscalerFactory: () -> VideoUpscaler = { NoOpVideoUpscaler() }
    @Volatile var screenStateOverride: ScreenState? = null
    @Volatile var checkpointEvery: Int = FrameProcessor.DEFAULT_CHECKPOINT_EVERY
    const val MAX_ATTEMPTS = 5
}
