package com.lumi.upscalequeue

import com.lumi.upscalequeue.data.CheckpointDao
import com.lumi.upscalequeue.data.FrameCheckpoint
import com.lumi.upscalequeue.data.UpscaleJob

sealed interface ProcessResult {
    object Completed : ProcessResult

    /** Stopped early; [lastCompletedFrame] has been persisted. */
    data class Paused(val lastCompletedFrame: Int) : ProcessResult
}

/** Frame loop with checkpoint/resume. Pure Kotlin + DAO so it is easy to test. */
class FrameProcessor(
    private val upscaler: VideoUpscaler,
    private val checkpoints: CheckpointDao,
    private val checkpointEvery: Int = DEFAULT_CHECKPOINT_EVERY,
) {
    init {
        require(checkpointEvery > 0) { "checkpointEvery must be > 0" }
    }

    /**
     * Resumes after the stored checkpoint. [shouldContinue] is polled before each frame
     * (screen state, cancellation, worker stop).
     */
    suspend fun process(job: UpscaleJob, shouldContinue: suspend () -> Boolean): ProcessResult {
        val total = upscaler.frameCount(job)
        var last = checkpoints.get(job.id)?.lastCompletedFrame ?: -1
        var persisted = last
        var frame = last + 1
        while (frame < total) {
            if (!shouldContinue()) {
                save(job.id, last, persisted)
                return ProcessResult.Paused(last)
            }
            upscaler.upscaleFrame(job, frame)
            last = frame
            frame++
            if ((last + 1) % checkpointEvery == 0) {
                save(job.id, last, persisted)
                persisted = last
            }
        }
        upscaler.finish(job)
        return ProcessResult.Completed
    }

    private suspend fun save(jobId: Long, last: Int, persisted: Int) {
        if (last != persisted) checkpoints.upsert(FrameCheckpoint(jobId, last))
    }

    companion object {
        const val DEFAULT_CHECKPOINT_EVERY = 30
    }
}
