package com.lumi.upscalequeue

import android.content.Context
import androidx.room.Room
import androidx.test.core.app.ApplicationProvider
import com.lumi.upscalequeue.data.FrameCheckpoint
import com.lumi.upscalequeue.data.JobStatus
import com.lumi.upscalequeue.data.UpscaleDatabase
import com.lumi.upscalequeue.data.UpscaleJob
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class JobDaoTest {
    private lateinit var db: UpscaleDatabase

    @Before
    fun setUp() {
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        db = Room.inMemoryDatabaseBuilder(ctx, UpscaleDatabase::class.java)
            .allowMainThreadQueries().build()
    }

    @After
    fun tearDown() = db.close()

    private fun job(priority: Int, createdAt: Long) =
        UpscaleJob(inputUri = "in", outputPath = "out", priority = priority, createdAt = createdAt)

    @Test
    fun nextQueuedHonorsPriorityThenAge() = runBlocking {
        val dao = db.jobDao()
        dao.insert(job(0, 1))
        val high = dao.insert(job(5, 3))
        val highOlder = dao.insert(job(5, 2))
        assertEquals(highOlder, dao.nextQueued()?.id)
        dao.updateStatus(highOlder, JobStatus.RUNNING)
        assertEquals(high, dao.nextQueued()?.id)
    }

    @Test
    fun nextQueuedIsNullWhenNothingQueued() = runBlocking {
        val id = db.jobDao().insert(job(0, 1))
        db.jobDao().updateStatus(id, JobStatus.COMPLETED)
        assertNull(db.jobDao().nextQueued())
    }

    @Test
    fun transitionOnlyFromExpectedStatus() = runBlocking {
        val dao = db.jobDao()
        val id = dao.insert(job(0, 1))
        assertEquals(0, dao.transition(id, JobStatus.RUNNING, JobStatus.COMPLETED))
        assertEquals(1, dao.transition(id, JobStatus.QUEUED, JobStatus.RUNNING))
        dao.incrementAttempts(id)
        assertEquals(1, dao.get(id)?.attempts)
        assertEquals(1, dao.requeueRunning())
        assertEquals(JobStatus.QUEUED, dao.get(id)?.status)
    }

    @Test
    fun checkpointUpsertReadAndCascadeDelete() = runBlocking {
        val id = db.jobDao().insert(job(0, 1))
        val cp = db.checkpointDao()
        cp.upsert(FrameCheckpoint(id, 10))
        cp.upsert(FrameCheckpoint(id, 20))
        assertEquals(20, cp.get(id)?.lastCompletedFrame)
        cp.delete(id)
        assertNull(cp.get(id))
    }
}
