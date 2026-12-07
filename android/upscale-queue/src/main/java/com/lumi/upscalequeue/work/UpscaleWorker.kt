package com.lumi.upscalequeue.work

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import com.lumi.upscalequeue.FrameProcessor
import com.lumi.upscalequeue.ProcessResult
import com.lumi.upscalequeue.UpscaleQueue
import com.lumi.upscalequeue.data.JobStatus
import com.lumi.upscalequeue.data.UpscaleDatabase
import com.lumi.upscalequeue.data.UpscaleJob
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext

class UpscaleWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val db = UpscaleDatabase.get(applicationContext)
        val jobs = db.jobDao()
        val screen = UpscaleQueue.screenStateOverride ?: ScreenState.system(applicationContext)
        val processor = FrameProcessor(
            UpscaleQueue.upscalerFactory(),
            db.checkpointDao(),
            UpscaleQueue.checkpointEvery,
        )

        while (true) {
            if (isStopped) return Result.retry()
            if (screen.isInteractive()) return Result.retry()
            val job = jobs.nextQueued() ?: return Result.success()
            if (jobs.transition(job.id, JobStatus.QUEUED, JobStatus.RUNNING) == 0) continue
            jobs.incrementAttempts(job.id)

            when (runJob(job, processor, screen)) {
                Outcome.DONE -> Unit
                Outcome.RETRY -> return Result.retry()
            }
        }
    }

    private enum class Outcome { DONE, RETRY }

    private suspend fun runJob(job: UpscaleJob, processor: FrameProcessor, screen: ScreenState): Outcome {
        val jobs = UpscaleDatabase.get(applicationContext).jobDao()
        val checkpoints = UpscaleDatabase.get(applicationContext).checkpointDao()
        try {
            val result = processor.process(job) {
                !isStopped && !screen.isInteractive() &&
                    jobs.get(job.id)?.status == JobStatus.RUNNING
            }
            return when (result) {
                is ProcessResult.Completed -> {
                    jobs.transition(job.id, JobStatus.RUNNING, JobStatus.COMPLETED)
                    checkpoints.delete(job.id)
                    Outcome.DONE
                }
                is ProcessResult.Paused -> {
                    // Cancelled jobs stay cancelled; otherwise requeue and let backoff retry.
                    if (jobs.get(job.id)?.status == JobStatus.CANCELLED) {
                        checkpoints.delete(job.id)
                        Outcome.DONE
                    } else {
                        jobs.transition(job.id, JobStatus.RUNNING, JobStatus.QUEUED)
                        Outcome.RETRY
                    }
                }
            }
        } catch (e: CancellationException) {
            withContext(NonCancellable) { jobs.transition(job.id, JobStatus.RUNNING, JobStatus.QUEUED) }
            throw e
        } catch (e: Exception) {
            val attempts = jobs.get(job.id)?.attempts ?: UpscaleQueue.MAX_ATTEMPTS
            return if (attempts >= UpscaleQueue.MAX_ATTEMPTS) {
                jobs.transition(job.id, JobStatus.RUNNING, JobStatus.FAILED)
                Outcome.DONE
            } else {
                jobs.transition(job.id, JobStatus.RUNNING, JobStatus.QUEUED)
                Outcome.RETRY
            }
        }
    }
}
