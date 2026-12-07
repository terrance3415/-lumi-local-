package com.lumi.upscalequeue.data

import android.content.Context
import androidx.room.Database
import androidx.room.Room
import androidx.room.RoomDatabase

@Database(entities = [UpscaleJob::class, FrameCheckpoint::class], version = 1, exportSchema = false)
abstract class UpscaleDatabase : RoomDatabase() {
    abstract fun jobDao(): JobDao
    abstract fun checkpointDao(): CheckpointDao

    companion object {
        @Volatile private var instance: UpscaleDatabase? = null

        fun get(context: Context): UpscaleDatabase =
            instance ?: synchronized(this) {
                instance ?: Room.databaseBuilder(
                    context.applicationContext,
                    UpscaleDatabase::class.java,
                    "upscale_queue.db",
                ).build().also { instance = it }
            }
    }
}
