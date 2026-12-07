package com.lumi.upscalequeue.data

import androidx.room.Entity
import androidx.room.ForeignKey
import androidx.room.Index
import androidx.room.PrimaryKey

object JobStatus {
    const val QUEUED = "QUEUED"
    const val RUNNING = "RUNNING"
    const val COMPLETED = "COMPLETED"
    const val FAILED = "FAILED"
    const val CANCELLED = "CANCELLED"
}

@Entity(tableName = "jobs", indices = [Index(value = ["status", "priority", "createdAt"])])
data class UpscaleJob(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val inputUri: String,
    val outputPath: String,
    val status: String = JobStatus.QUEUED,
    /** Higher value runs first. */
    val priority: Int = 0,
    val createdAt: Long,
    val attempts: Int = 0,
)

@Entity(
    tableName = "frame_checkpoints",
    foreignKeys = [
        ForeignKey(
            entity = UpscaleJob::class,
            parentColumns = ["id"],
            childColumns = ["jobId"],
            onDelete = ForeignKey.CASCADE,
        ),
    ],
)
data class FrameCheckpoint(
    @PrimaryKey val jobId: Long,
    /** Index of the last frame fully written; -1 means none. */
    val lastCompletedFrame: Int,
)
