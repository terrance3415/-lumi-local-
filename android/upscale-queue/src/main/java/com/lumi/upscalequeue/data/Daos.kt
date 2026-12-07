package com.lumi.upscalequeue.data

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query

@Dao
interface JobDao {
    @Insert
    suspend fun insert(job: UpscaleJob): Long

    @Query("SELECT * FROM jobs WHERE id = :id")
    suspend fun get(id: Long): UpscaleJob?

    /** Highest priority first, then oldest first. */
    @Query(
        "SELECT * FROM jobs WHERE status = 'QUEUED' " +
            "ORDER BY priority DESC, createdAt ASC, id ASC LIMIT 1",
    )
    suspend fun nextQueued(): UpscaleJob?

    @Query("SELECT * FROM jobs ORDER BY createdAt ASC, id ASC")
    suspend fun listAll(): List<UpscaleJob>

    @Query("SELECT * FROM jobs WHERE status = :status ORDER BY priority DESC, createdAt ASC, id ASC")
    suspend fun listByStatus(status: String): List<UpscaleJob>

    @Query("UPDATE jobs SET status = :status WHERE id = :id")
    suspend fun updateStatus(id: Long, status: String)

    /** Only moves the job if it is currently in [from]; returns rows changed. */
    @Query("UPDATE jobs SET status = :to WHERE id = :id AND status = :from")
    suspend fun transition(id: Long, from: String, to: String): Int

    @Query("UPDATE jobs SET attempts = attempts + 1 WHERE id = :id")
    suspend fun incrementAttempts(id: Long)

    @Query("UPDATE jobs SET status = 'QUEUED' WHERE status = 'RUNNING'")
    suspend fun requeueRunning(): Int
}

@Dao
interface CheckpointDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsert(checkpoint: FrameCheckpoint)

    @Query("SELECT * FROM frame_checkpoints WHERE jobId = :jobId")
    suspend fun get(jobId: Long): FrameCheckpoint?

    @Query("DELETE FROM frame_checkpoints WHERE jobId = :jobId")
    suspend fun delete(jobId: Long)
}
