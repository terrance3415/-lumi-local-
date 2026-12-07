package com.lumi.upscalequeue

import com.lumi.upscalequeue.data.CheckpointDao
import com.lumi.upscalequeue.data.FrameCheckpoint
import com.lumi.upscalequeue.data.UpscaleJob
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

private class FakeCheckpointDao : CheckpointDao {
    val map = mutableMapOf<Long, FrameCheckpoint>()
    override suspend fun upsert(checkpoint: FrameCheckpoint) { map[checkpoint.jobId] = checkpoint }
    override suspend fun get(jobId: Long) = map[jobId]
    override suspend fun delete(jobId: Long) { map.remove(jobId) }
}

private class FakeUpscaler(val total: Int) : VideoUpscaler {
    val frames = mutableListOf<Int>()
    var finished = false
    override suspend fun frameCount(job: UpscaleJob) = total
    override suspend fun upscaleFrame(job: UpscaleJob, frameIndex: Int) { frames += frameIndex }
    override suspend fun finish(job: UpscaleJob) { finished = true }
}

class FrameProcessorTest {
    private val job = UpscaleJob(id = 1, inputUri = "in", outputPath = "out", createdAt = 0)

    @Test
    fun completesAndCheckpointsEveryN() = runBlocking {
        val dao = FakeCheckpointDao()
        val up = FakeUpscaler(10)
        val result = FrameProcessor(up, dao, 4).process(job) { true }
        assertEquals(ProcessResult.Completed, result)
        assertEquals((0..9).toList(), up.frames)
        assertTrue(up.finished)
        assertEquals(7, dao.get(1)?.lastCompletedFrame)
    }

    @Test
    fun pausePersistsLastFrameAndResumeSkipsDoneFrames() = runBlocking {
        val dao = FakeCheckpointDao()
        val first = FakeUpscaler(10)
        var polls = 0
        val paused = FrameProcessor(first, dao, 4).process(job) { polls++ < 6 }
        assertEquals(ProcessResult.Paused(5), paused)
        assertEquals(5, dao.get(1)?.lastCompletedFrame)

        val second = FakeUpscaler(10)
        val result = FrameProcessor(second, dao, 4).process(job) { true }
        assertEquals(ProcessResult.Completed, result)
        assertEquals((6..9).toList(), second.frames)
    }

    @Test
    fun pauseBeforeAnyFrameWritesNoCheckpoint() = runBlocking {
        val dao = FakeCheckpointDao()
        val result = FrameProcessor(FakeUpscaler(5), dao, 4).process(job) { false }
        assertEquals(ProcessResult.Paused(-1), result)
        assertEquals(null, dao.get(1))
    }
}
