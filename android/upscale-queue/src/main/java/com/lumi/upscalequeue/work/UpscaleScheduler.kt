package com.lumi.upscalequeue.work

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import com.lumi.upscalequeue.data.JobStatus
import com.lumi.upscalequeue.data.UpscaleDatabase
import com.lumi.upscalequeue.data.UpscaleJob
import java.util.concurrent.TimeUnit

class UpscaleScheduler(
    context: Context,
    private val db: UpscaleDatabase = UpscaleDatabase.get(context),
    private val workManager: WorkManager = WorkManager.getInstance(context),
    private val clock: () -> Long = System::currentTimeMillis,
) {
    suspend fun enqueue(inputUri: String, outputPath: String, priority: Int = 0): Long {
        val id = db.jobDao().insert(
            UpscaleJob(inputUri = inputUri, outputPath = outputPath, priority = priority, createdAt = clock()),
        )
        schedule()
        return id
    }

    /** Marks the job cancelled; a running worker notices at its next frame. */
    suspend fun cancel(jobId: Long) {
        val dao = db.jobDao()
        val job = dao.get(jobId) ?: return
        if (job.status == JobStatus.QUEUED || job.status == JobStatus.RUNNING) {
            dao.updateStatus(jobId, JobStatus.CANCELLED)
        }
    }

    suspend fun list(status: String? = null): List<UpscaleJob> =
        if (status == null) db.jobDao().listAll() else db.jobDao().listByStatus(status)

    /** Unique work: only one worker runs at a time, new requests chain behind it. */
    fun schedule() {
        val request = OneTimeWorkRequestBuilder<UpscaleWorker>()
            .setConstraints(constraints())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
            .build()
        workManager.enqueueUniqueWork(UNIQUE_WORK_NAME, ExistingWorkPolicy.APPEND_OR_REPLACE, request)
    }

    companion object {
        const val UNIQUE_WORK_NAME = "video_upscale_queue"

        fun constraints(): Constraints = Constraints.Builder()
            .setRequiresCharging(true)
            .setRequiresDeviceIdle(true)
            .build()
    }
}
