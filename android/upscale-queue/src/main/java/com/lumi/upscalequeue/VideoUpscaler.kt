package com.lumi.upscalequeue

import com.lumi.upscalequeue.data.UpscaleJob

/**
 * Stub seam for the real upscaler/dispatcher, which does not exist on main yet.
 * Wire an implementation via [UpscaleQueue.upscalerFactory].
 */
interface VideoUpscaler {
    /** Total number of frames in the job's input video. */
    suspend fun frameCount(job: UpscaleJob): Int

    /** Upscale and write a single frame. Must be idempotent for a given index. */
    suspend fun upscaleFrame(job: UpscaleJob, frameIndex: Int)

    /** Called once all frames are done (e.g. mux output). */
    suspend fun finish(job: UpscaleJob)
}

/** Default no-op implementation so the module works until a real one is wired. */
class NoOpVideoUpscaler : VideoUpscaler {
    override suspend fun frameCount(job: UpscaleJob): Int = 0
    override suspend fun upscaleFrame(job: UpscaleJob, frameIndex: Int) = Unit
    override suspend fun finish(job: UpscaleJob) = Unit
}
