# upscale-queue

Self-contained Android library module: a WorkManager + Room queue for background
video-upscaling jobs. Independent of the Python assistant at the repo root.

- Jobs run only while charging and when the device is idle (`setRequiresCharging`,
  `setRequiresDeviceIdle`); the worker also checks `PowerManager.isInteractive` per frame
  and requeues the job (WorkManager exponential backoff) if the screen turns on.
- Room tables: `jobs` (id, inputUri, outputPath, status, priority, createdAt, attempts) and
  `frame_checkpoints` (last completed frame per job, written every N frames).
- `UpscaleScheduler` offers `enqueue`, `cancel`, `list`; unique work `video_upscale_queue`
  keeps a single worker running.
- `VideoUpscaler` is a stub interface; set `UpscaleQueue.upscalerFactory` to wire a real one.
  `UpscaleQueue.checkpointEvery` (default 30) configures checkpoint frequency.

## Build and test

Requires JDK 17, the Android SDK (`ANDROID_HOME` or `android/local.properties`) and Gradle 8.7+.

```sh
cd android
gradle :upscale-queue:testDebugUnitTest
```
